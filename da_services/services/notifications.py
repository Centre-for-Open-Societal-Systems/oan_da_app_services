"""In-app notifications (data-model 5.10): the bell on the portal and mobile app.

Other services call ``notify(...)`` (or ``notify_da(...)`` when they only know the DA-ID);
the API reads a user's own rows. SMS / Telegram delivery is a later concern recorded on
the same row (channel, delivery_status) so one event can go out on several channels.
"""

from __future__ import annotations

import hashlib
from typing import NamedTuple

import frappe
from frappe import _
from frappe.utils import now_datetime, today
from oan_messaging_service.outbox import enabled as sms_enabled
from oan_messaging_service.sms import fits_one_sms

from da_services.services import broadcast_delivery, geo, storage, utils
from da_services.services import constants as C
from da_services.utils import audit as audit_log
from da_services.utils.permissions import require_permission


class BroadcastEvidenceFile(NamedTuple):
	"""One multipart evidence part for a broadcast send."""

	filename: str
	content: bytes


KINDS = (
	"Visit",
	"Task",
	"Sync",
	"Grievance",
	"Broadcast",
	"Issue",
	"Assignment",
	"Onboarding",
	"Approval",
	"System",
)

FIELDS = [
	"name",
	"kind",
	"title",
	"body",
	"href",
	"source",
	"read",
	"read_at",
	"event",
	"reference_doctype",
	"reference_name",
	"creation",
]


def serialize(row, *, evidence_by_broadcast: dict[str, list[dict]] | None = None) -> dict:
	out = {f: row.get(f) for f in FIELDS}
	out["id"] = out.pop("name")
	out["read"] = bool(out["read"])
	out["at"] = out.pop("creation")
	for f in ("at", "read_at"):
		if out.get(f) is not None and hasattr(out[f], "isoformat"):
			out[f] = out[f].isoformat()
	if (
		out.get("kind") == "Broadcast"
		and out.get("reference_doctype") == "DA Broadcast"
		and out.get("reference_name")
	):
		# Prefer a preloaded map from list paths; single-row callers still hit one query.
		if evidence_by_broadcast is not None:
			out["evidence"] = evidence_by_broadcast.get(out["reference_name"], [])
		else:
			out["evidence"] = _evidence_list(out["reference_name"])
	return out


def _evidence_by_broadcast(broadcast_names: list[str]) -> dict[str, list[dict]]:
	"""One Attachment query for many broadcasts: {broadcast_name: [{document_id, file_name}, ...]}."""
	names = list(dict.fromkeys(n for n in broadcast_names if n))
	if not names:
		return {}
	rows = frappe.get_all(
		"DA Broadcast Attachment",
		filters={"parent": ("in", names), "parenttype": "DA Broadcast", "parentfield": "evidence"},
		fields=["name", "file_name", "parent"],
		order_by="parent asc, idx asc",
	)
	by_parent: dict[str, list[dict]] = {name: [] for name in names}
	for row in rows:
		by_parent.setdefault(row.parent, []).append(
			{"document_id": row.name, "file_name": row.file_name or ""}
		)
	return by_parent


def _evidence_list(broadcast_name: str) -> list[dict]:
	"""Public evidence rows for one DA Broadcast: document_id + file_name only."""
	return _evidence_by_broadcast([broadcast_name]).get(broadcast_name, [])


def user_for_da(da_id: str) -> str | None:
	"""The user bound to a DA-ID through an active Development Agent assignment."""
	rows = frappe.get_all(
		"DA RBAC Assignment",
		filters={"da_id": da_id, "role": C.ROLE_DA, "active": 1},
		fields=["user"],
		order_by="modified desc",
		limit_page_length=1,
	)
	return rows[0].user if rows else None


def notify(
	user: str,
	*,
	kind: str,
	title: str,
	body: str | None = None,
	href: str | None = None,
	event: str | None = None,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	da_id: str | None = None,
	channel: str = "App",
	source: str | None = None,
) -> str:
	"""Create one notification row for `user`. Returns its name."""
	if kind not in KINDS:
		frappe.throw(_("Unknown notification kind {0}.").format(kind))
	doc = frappe.get_doc(
		{
			"doctype": "DA Notification",
			"user": user,
			"kind": kind,
			"title": title[:140],
			"body": body,
			"href": href,
			"source": source,
			"event": event,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"da_id": da_id,
			"channel": channel,
			"delivery_status": "Not sent",
		}
	)
	doc.flags.ignore_permissions = True
	doc.insert()
	return doc.name


def administrators() -> list[str]:
	"""The enabled OAN Administrators, for a notification that asks for their approval."""
	users = frappe.get_all(
		"Has Role", filters={"role": C.ROLE_ADMIN, "parenttype": "User"}, pluck="parent", distinct=True
	)
	enabled = (
		set(frappe.get_all("User", filters={"name": ("in", users), "enabled": 1}, pluck="name"))
		if users
		else set()
	)
	return sorted(enabled - {"Administrator", "Guest"})


def administrators_above(user: str) -> list[str]:
	"""The enabled OAN Administrators above ``user`` in the DA Hierarchy, at any level.

	With none there: the ones who have no DA Hierarchy node, so that someone is asked. An
	Administrator elsewhere in the tree cannot open ``user``'s records (User Permissions on
	User, services/hierarchy_user_permissions.py), nor can one whose node is Inactive.
	"""
	from da_services.services import hierarchy_user_permissions as hierarchy

	admins = administrators()
	status = dict(
		frappe.get_all(
			hierarchy.HIERARCHY, filters={"user": ("in", admins)}, fields=["user", "status"], as_list=True
		)
		if admins
		else []
	)
	node = frappe.db.get_value(hierarchy.HIERARCHY, {"user": user}, "parent_da_hierarchy")
	above = hierarchy.users_above(node)
	return [a for a in admins if a in above and status.get(a) != hierarchy.INACTIVE] or [
		a for a in admins if a not in status
	]


def notify_da(da_id: str, **kwargs) -> str | None:
	"""notify() addressed by DA-ID; skips silently when no user is bound yet (pre-provisioning)."""
	user = user_for_da(da_id)
	if not user:
		return None
	return notify(user, da_id=da_id, **kwargs)


def list_notifications(*, unread: bool = False, limit: int = 20, start: int = 0) -> tuple[list[dict], dict]:
	"""A user's own notifications, newest first, plus meta {unread_count, limit, start}."""
	require_permission("DA Notification", "read")
	filters: dict = {"user": frappe.session.user}
	if unread:
		filters["read"] = 0
	limit = max(1, min(int(limit), 100))
	start = max(0, int(start))
	rows = frappe.get_all(
		"DA Notification",
		filters=filters,
		fields=FIELDS,
		order_by="creation desc",
		limit_page_length=limit,
		limit_start=start,
	)
	unread_count = frappe.db.count("DA Notification", {"user": frappe.session.user, "read": 0})
	evidence = _evidence_by_broadcast(
		[
			r.reference_name
			for r in rows
			if r.kind == "Broadcast" and r.reference_doctype == "DA Broadcast" and r.reference_name
		]
	)
	return (
		[serialize(r, evidence_by_broadcast=evidence) for r in rows],
		{"unread_count": unread_count, "limit": limit, "start": start},
	)


def mark_read(name: str) -> dict:
	require_permission("DA Notification", "read")
	doc = frappe.get_doc("DA Notification", name)
	if doc.user != frappe.session.user:
		frappe.throw(_("Notification {0} is not yours.").format(name), frappe.PermissionError)
	if not doc.read:
		doc.read = 1
		doc.read_at = now_datetime()
		doc.flags.ignore_permissions = True
		doc.save()
	return serialize(doc)


def mark_all_read() -> dict:
	require_permission("DA Notification", "read")
	names = frappe.get_all("DA Notification", filters={"user": frappe.session.user, "read": 0}, pluck="name")
	now = now_datetime()
	for name in names:
		frappe.db.set_value("DA Notification", name, {"read": 1, "read_at": now}, update_modified=True)
	return {"updated": len(names)}


# ---------------------------------------------------------------------------
# Broadcast (Communications Officer -> DAs)
# ---------------------------------------------------------------------------

# The signal sources of the Broadcast form; the recipient's notification is tagged with the one chosen.
BROADCAST_SOURCES = ("Knowledge", "Emergency", "Weather", "Informational")
# Who a broadcast is for, and how it goes out, as the Broadcast form offers them.
BROADCAST_GROUPS = ("Development Agents", "Farmers")
BROADCAST_CHANNELS = ("in_app", "sms", "telegram")
# The channels that reach farmers: they have no In-App bell.
FARMER_CHANNELS = ("sms", "telegram")
# Telegram's limit on one message, in UTF-16 code units (as OAN Messaging counts it).
TELEGRAM_MAX_UNITS = 4096
BROADCAST_SENT = "notification.broadcast.sent"
BROADCAST_SUBMITTED = "notification.broadcast.submitted"
APPROVAL_PENDING = "Pending"
APPROVAL_APPROVED = "Approved"
APPROVAL_REJECTED = "Rejected"
# Immediate create-and-send (skip supervisor approval). DA-only creators wait for Approve.
_PRIVILEGED_BROADCAST_ROLES = frozenset(
	{C.ROLE_SUPERVISOR, C.ROLE_COMMS, C.ROLE_EXECUTIVE, C.ROLE_ADMIN, "System Manager"}
)
BROADCAST_FIELDS = [
	"name",
	"owner",
	"title",
	"body",
	"href",
	"source",
	*geo.LEVEL_DOCTYPE,
	"recipient_group",
	*BROADCAST_CHANNELS,
	"recipients",
	"approval_status",
	"delivery_status",
	"creation",
]


def own_kebeles() -> list[str]:
	"""The Kebeles a DA is posted to: their Effective DA Kebele Assignment rows."""
	if not frappe.session.user:
		return []
	rows = frappe.get_all(
		"DA Kebele Assignment",
		filters={"state": "Effective", "user": frappe.session.user},
		pluck="kebele",
	)
	return sorted({k for k in rows if k})


def _kebele_recipients(kebele: str) -> list[str]:
	"""Users with an active Development Agent grant and an Effective assignment to the Kebele."""
	assigned = frappe.get_all(
		"DA Kebele Assignment",
		filters={"kebele": kebele, "state": "Effective"},
		fields=["user", "da_id"],
	)
	users = {r.user for r in assigned if r.user}
	da_ids = {r.da_id for r in assigned if r.da_id}
	if not users and not da_ids:
		return []
	grants = frappe.get_all(
		"DA RBAC Assignment",
		filters={"role": C.ROLE_DA, "active": 1, "effective_from": ("<=", today())},
		or_filters=[["effective_to", "is", "not set"], ["effective_to", ">=", today()]],
		fields=["user", "da_id"],
	)
	return sorted({g.user for g in grants if g.user and (g.user in users or g.da_id in da_ids)})


def _broadcast_recipients(scope: str, scope_value: str | None) -> list[str]:
	"""Users holding an active Development Agent grant inside the scope, de-duplicated."""
	if scope == "kebele":
		return _kebele_recipients(scope_value)
	filters: dict = {
		"role": C.ROLE_DA,
		"active": 1,
		"effective_from": ("<=", today()),
	}
	if scope == "region":
		filters["region_scope"] = scope_value
	elif scope == "zone":
		filters["zone_scope"] = scope_value
	elif scope == "woreda":
		filters["woreda_scope"] = scope_value

	rows = frappe.get_all(
		"DA RBAC Assignment",
		filters=filters,
		or_filters=[["effective_to", "is", "not set"], ["effective_to", ">=", today()]],
		fields=["user"],
	)
	return sorted({r.user for r in rows if r.user})


def broadcast_area(scope: str, scope_value: str | None) -> dict:
	"""Region / Zone / Woreda / Kebele of a broadcast's scope, for the DA Broadcast Link fields.

	The level picked and the levels above it, read from the geo masters.
	"""
	area = dict.fromkeys(geo.LEVEL_DOCTYPE)
	if scope == "all":
		return area
	if scope == "kebele":
		area.update(geo.ancestors_of_kebele(scope_value))
	elif scope == "woreda":
		area.update(geo.ancestors_of_woreda(scope_value))
	elif scope == "zone":
		area.update(geo.ancestors_of_zone(scope_value))
	else:
		area["region"] = scope_value
	return area


def _requested_area(**codes) -> dict:
	"""The Region / Zone / Woreda / Kebele to record for the area codes a sender named: the lowest
	level named and the levels above it. All empty when none is named.

	A code the geo masters do not hold is refused: recorded, its area would be empty, which means
	every area.
	A level above it may be named too, as the form does, and must be its parent in the geo masters.
	"""
	for level, code in codes.items():
		if code is not None and not isinstance(code, str):
			frappe.throw(_("{0} must be an area code.").format(level), frappe.ValidationError)
	named = {level: code.strip() for level, code in codes.items() if code and code.strip()}
	scope = next((level for level in reversed(geo.LEVEL_DOCTYPE) if level in named), "all")
	code = named.get(scope)
	if scope != "all" and not frappe.db.exists(geo.LEVEL_DOCTYPE[scope], code):
		frappe.throw(_("{0} {1} was not found.").format(scope.capitalize(), code), frappe.ValidationError)
	area = broadcast_area(scope, code)
	for level, parent in named.items():
		if level != scope and area[level] != parent:
			frappe.throw(
				_("{0} {1} is not in {2} {3}.").format(scope.capitalize(), code, level.capitalize(), parent),
				frappe.ValidationError,
			)
	return area


def _validate_channels(channels: list[str] | None) -> list[str]:
	"""The channels a broadcast goes out on, in the order of BROADCAST_CHANNELS: In-App when
	none is named.

	In-App (the notification bell), SMS and Telegram (both OAN Messaging) deliver. Telegram goes
	to the chat linked to the recipient's phone number (``queue_sms(channel="Telegram",
	by="phone")``): a recipient whose number has no linked chat gets nothing on Telegram, and
	their log row says Not sent.
	"""
	if channels in (None, "", []):
		return ["in_app"]
	known = isinstance(channels, list) and all(
		isinstance(c, str) and c in BROADCAST_CHANNELS for c in channels
	)
	if not known:
		frappe.throw(
			_("channels must be a list of: {0}").format(", ".join(BROADCAST_CHANNELS)), frappe.ValidationError
		)
	return [c for c in BROADCAST_CHANNELS if c in channels]


def sms_text(title: str, body: str | None) -> str:
	"""The text of a broadcast's SMS: its message, or its title when it has none."""
	return (body or "").strip() or title


def _validate_sms(title: str, body: str | None) -> None:
	"""Refuse an SMS this site cannot send, or one that does not fit one SMS part: OAN Messaging
	queues nothing longer."""
	if not sms_enabled("SMS"):
		frappe.throw(_("SMS is not set up on this site; send In-App instead."), frappe.ValidationError)
	if not fits_one_sms(sms_text(title, body)):
		frappe.throw(
			_("The message is too long for one SMS: 160 characters, or 70 when it has Amharic text."),
			frappe.ValidationError,
		)


def _validate_telegram(text: str) -> None:
	"""Refuse a Telegram message this site cannot send, or one longer than Telegram takes."""
	if not sms_enabled("Telegram"):
		frappe.throw(
			_("Telegram is not set up on this site; choose another channel."), frappe.ValidationError
		)
	if len(text.encode("utf-16-le")) // 2 > TELEGRAM_MAX_UNITS:
		frappe.throw(
			_("The message is too long for Telegram: {0} characters at most.").format(TELEGRAM_MAX_UNITS),
			frappe.ValidationError,
		)


def _validate_every_area() -> None:
	"""A broadcast to every area is for a sender no User Permission limits to some areas.

	Frappe checks the area Links of the record when it is saved, but lets an empty one through
	unless strict User Permissions are on.
	"""
	if any(utils.permitted_geo_values(frappe.session.user, dt) for dt in geo.LEVEL_DOCTYPE.values()):
		frappe.throw(
			_("Your User Permissions limit you to some areas; choose an area you cover."),
			frappe.PermissionError,
		)


def _needs_broadcast_approval() -> bool:
	"""True when the caller is a Development Agent without a privileged broadcast role."""
	roles = set(frappe.get_roles())
	if C.ROLE_DA not in roles:
		return False
	return not roles.intersection(_PRIVILEGED_BROADCAST_ROLES)


_SEND_ADMIN_ROLES = frozenset({C.ROLE_ADMIN, "System Manager"})


def _is_respective_supervisor_of_owner(*, owner: str, woreda: str | None) -> bool:
	"""True when the caller is the owner's hierarchy boss, or (no boss) supervises their woreda."""
	from da_services.services.da_service import _boss_of
	from da_services.services.profile import _supervises

	boss = _boss_of(owner)
	if boss and boss.user == frappe.session.user:
		return True
	scope_woreda = woreda or frappe.db.get_value("DA Hierarchy", {"user": owner}, "woreda")
	return _supervises(scope_woreda)


def _is_broadcast_sender(record) -> bool:
	"""Owner, Admin/System Manager, or the owner's respective Supervisor may Send."""
	user = frappe.session.user
	if record.get("owner") == user:
		return True
	roles = set(frappe.get_roles())
	if roles.intersection(_SEND_ADMIN_ROLES):
		return True
	if C.ROLE_SUPERVISOR not in roles:
		return False
	return _is_respective_supervisor_of_owner(owner=record.get("owner"), woreda=record.get("woreda"))


def _can_send_broadcast(record) -> bool:
	"""FE Send button: Approved, not yet queued, and caller may Send."""
	approval_status = record.get("approval_status") or APPROVAL_APPROVED
	if approval_status != APPROVAL_APPROVED or record.get("delivery_status"):
		return False
	return _is_broadcast_sender(record)


def _notify_owner_broadcast_live(record) -> None:
	"""Tell the owning DA their broadcast is live after Supervisor/Admin Send.

	Best effort: never fails the Send.
	"""
	owner = record.get("owner")
	if not owner or owner in ("Administrator", "Guest") or owner == frappe.session.user:
		return
	try:
		notify(
			owner,
			kind="Broadcast",
			title=_("Your broadcast is live"),
			body=record.get("title") or None,
			href="/broadcast",
			event="broadcast_live",
			reference_doctype="DA Broadcast",
			reference_name=record.name,
		)
	except Exception:
		frappe.log_error(title=f"DA Broadcast {record.name}: live notification failed")


def _claim_broadcast_send(name: str) -> bool:
	"""Set delivery_status to Queued only while still empty. Returns False if already claimed.

	Caller must hold a row lock (``for_update``) so two Sends cannot both pass the empty check.
	"""
	if frappe.db.get_value("DA Broadcast", name, "delivery_status"):
		return False
	frappe.db.set_value("DA Broadcast", name, "delivery_status", "Queued")
	return True


def _broadcast_payload(record) -> dict:
	"""Create/send response shape for one DA Broadcast."""
	approval_status = record.get("approval_status") or APPROVAL_APPROVED
	delivery_status = record.get("delivery_status") or None
	return {
		"broadcast_id": record.name,
		**{level: record.get(level) for level in geo.LEVEL_DOCTYPE},
		"recipients": int(record.recipients or 0),
		"approval_status": approval_status,
		"delivery_status": delivery_status,
		"can_send": _can_send_broadcast(record),
		"evidence": _evidence_list(record.name),
	}


def broadcast(
	*,
	title: str | None,
	body: str | None = None,
	href: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
	source: str | None = None,
	recipient_group: str | None = None,
	channels: list[str] | None = None,
	files: list[BroadcastEvidenceFile] | None = None,
) -> dict:
	"""Validate and save a DA Broadcast; returns what the sender is told.

	Development Agents submit for supervisor approval (``approval_status=Pending``); delivery
	starts only after Approve and ``POST …/broadcast/<id>/send``. Privileged senders
	(Comms / Admin / Supervisor / Executive / System Manager) create as Approved with ``delivery_status=Queued``;
	``after_insert`` then queues ``broadcast_delivery`` jobs.

	Returns {broadcast_id, region, zone, woreda, kebele, recipients, approval_status,
	delivery_status, can_send, evidence}.
	"""
	area = _requested_area(region=region, zone=zone, woreda=woreda, kebele=kebele)
	title = (title or "").strip()
	if not title:
		frappe.throw(_("title is required."), frappe.ValidationError)
	if len(title) > 140:
		frappe.throw(_("title must be 140 characters or fewer."), frappe.ValidationError)

	source = (source or "").strip() or None
	if source and source not in BROADCAST_SOURCES:
		frappe.throw(
			_("source must be one of: {0}").format(", ".join(BROADCAST_SOURCES)), frappe.ValidationError
		)

	recipient_group = recipient_group or BROADCAST_GROUPS[0]
	if recipient_group not in BROADCAST_GROUPS:
		frappe.throw(
			_("recipient_group must be one of: {0}").format(", ".join(BROADCAST_GROUPS)),
			frappe.ValidationError,
		)
	channels = _validate_channels(channels)
	if recipient_group == "Farmers" and not set(channels) <= set(FARMER_CHANNELS):
		frappe.throw(
			_("Farmers are reached by SMS or Telegram; choose one or both of those channels."),
			frappe.ValidationError,
		)
	if "sms" in channels:
		_validate_sms(title, body)
	if "telegram" in channels:
		_validate_telegram(sms_text(title, body))
	href = _validate_href(href)
	if not any(area.values()):
		_validate_every_area()
	files = list(files or [])
	_validate_evidence_files(files)

	needs_approval = _needs_broadcast_approval()
	# Always insert Pending so an active site Workflow accepts the create; privileged
	# senders are then marked Approved + Queued below (db_set), without a fake transition.
	record = frappe.get_doc(
		{
			"doctype": "DA Broadcast",
			"title": title,
			"body": body,
			"href": href,
			"source": source,
			**area,
			"recipient_group": recipient_group,
			**{channel: int(channel in channels) for channel in BROADCAST_CHANNELS},
			"approval_status": APPROVAL_PENDING,
			"delivery_status": "",
		}
	).insert()
	_attach_evidence(record, files)

	if needs_approval:
		approval_status = APPROVAL_PENDING
	else:
		approval_status = APPROVAL_APPROVED
		_auto_approve_privileged(record)
		frappe.db.set_value("DA Broadcast", record.name, "delivery_status", "Queued", update_modified=False)
		record.delivery_status = "Queued"
		broadcast_delivery.enqueue_job("build_recipient_logs", record.name)

	saved_area = {level: record.get(level) for level in geo.LEVEL_DOCTYPE}
	audit_log.record(
		BROADCAST_SUBMITTED if needs_approval else BROADCAST_SENT,
		entity_type="DA Broadcast",
		entity_name=record.name,
		details={
			**saved_area,
			"title": title,
			"recipient_group": recipient_group,
			"channels": channels,
			"recipients": record.recipients,
			"approval_status": approval_status,
			"evidence_count": len(record.get("evidence") or []),
		},
		user=frappe.session.user,
	)
	return _broadcast_payload(record)


def _auto_approve_privileged(record) -> None:
	"""Mark a privileged create Approved without a Supervisor click.

	Uses ``db_set`` so Comms/Admin (who may lack the Workflow Approve role) are not
	blocked by Workflow transitions; open Approvals inbox rows are closed.
	"""
	frappe.db.set_value(
		"DA Broadcast",
		record.name,
		"approval_status",
		APPROVAL_APPROVED,
		update_modified=False,
	)
	record.approval_status = APPROVAL_APPROVED
	for name in frappe.get_all(
		"Workflow Action",
		filters={
			"reference_doctype": "DA Broadcast",
			"reference_name": record.name,
			"status": "Open",
		},
		pluck="name",
	):
		frappe.db.set_value("Workflow Action", name, "status", "Completed", update_modified=False)


def send_broadcast(broadcast_id: str) -> dict:
	"""Queue delivery for an Approved broadcast (owner, respective Supervisor, or Admin).

	Requires ``approval_status=Approved`` and empty ``delivery_status``. Sets Queued once
	(compare-and-set), enqueues ``build_recipient_logs``, and notifies the owning DA when
	someone else Sends (``broadcast_live``). Records ``BROADCAST_SENT``.
	"""
	# Lock the row so two concurrent Sends cannot both claim Queued.
	frappe.db.get_value("DA Broadcast", broadcast_id, "name", for_update=True)
	record = frappe.get_doc("DA Broadcast", broadcast_id)
	if record.approval_status != APPROVAL_APPROVED:
		frappe.throw(
			_("This broadcast must be approved before it can be sent."),
			frappe.ValidationError,
		)
	if record.delivery_status:
		frappe.throw(_("This broadcast has already been sent."), frappe.ValidationError)
	if not _is_broadcast_sender(record):
		frappe.throw(
			_("Only the owner, their supervisor, or an administrator may send this broadcast."),
			frappe.PermissionError,
		)

	if not _claim_broadcast_send(record.name):
		frappe.throw(_("This broadcast has already been sent."), frappe.ValidationError)
	record.delivery_status = "Queued"
	broadcast_delivery.enqueue_job("build_recipient_logs", record.name)
	_notify_owner_broadcast_live(record)
	saved_area = {level: record.get(level) for level in geo.LEVEL_DOCTYPE}
	channels = [channel for channel in BROADCAST_CHANNELS if record.get(channel)]
	audit_log.record(
		BROADCAST_SENT,
		entity_type="DA Broadcast",
		entity_name=record.name,
		details={
			**saved_area,
			"title": record.title,
			"recipient_group": record.recipient_group,
			"channels": channels,
			"recipients": record.recipients,
			"evidence_count": len(record.get("evidence") or []),
		},
		user=frappe.session.user,
	)
	return _broadcast_payload(record)


def _validate_evidence_files(files: list[BroadcastEvidenceFile]) -> None:
	"""Refuse invalid evidence before the DA Broadcast row is created."""
	if not files:
		return
	# Lazy import: visits ↔ notifications would otherwise cycle at module load.
	from da_services.services.visits import validate_evidence

	for part in files:
		validate_evidence(part.content, part.filename)


def _attach_evidence(record, files: list[BroadcastEvidenceFile]) -> None:
	"""Store each upload in Garage and append DA Broadcast Attachment rows.

	Garage writes are outside the DB transaction: if a later upload or save fails, delete
	every object stored in this attempt so nothing is left without a parent row.
	"""
	if not files:
		return
	from da_services.services.visits import EVIDENCE_MIME

	stored_urls: list[str] = []
	try:
		for part in files:
			digest = hashlib.sha256(part.content).hexdigest()
			safe_name = part.filename or f"{record.name}-{digest[:8]}"
			ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
			stored = storage.store_bytes(
				record.name,
				safe_name,
				part.content,
				EVIDENCE_MIME.get(ext, "application/octet-stream"),
			)
			stored_urls.append(stored.file_url)
			record.append(
				"evidence",
				{
					"file": stored.file_url,
					"file_name": safe_name,
					"content_hash": digest,
				},
			)
		record.flags.ignore_permissions = True
		record.save()
	except Exception:
		for url in stored_urls:
			try:
				storage.delete_object(file_url=url)
			except Exception:
				frappe.log_error(title="da_services: broadcast evidence cleanup failed")
		raise


def list_broadcasts(*, limit: int = 20, start: int = 0) -> tuple[list[dict], dict]:
	"""The DA Broadcast rows the signed-in user may read, newest first, plus meta {total, limit, start}.

	DocPerm and User Permissions decide: the area Links limit a user to the broadcasts of
	their own areas, and a row with no area (sent to everyone) is open to every reader.
	"""
	limit = max(1, min(int(limit), 100))
	start = max(0, int(start))
	rows = frappe.get_list(
		"DA Broadcast",
		fields=BROADCAST_FIELDS,
		order_by="creation desc, name desc",
		limit_page_length=limit,
		limit_start=start,
	)
	# The same permission-aware query, counted. order_by="" drops the default ORDER BY, which
	# PostgreSQL refuses next to COUNT(*).
	total = frappe.get_list("DA Broadcast", fields=[{"COUNT": "*", "as": "total"}], order_by="")[0].total
	evidence = _evidence_by_broadcast([r.name for r in rows])
	broadcasts = []
	for r in rows:
		approval_status = r.get("approval_status") or APPROVAL_APPROVED
		delivery_status = r.delivery_status or None
		broadcasts.append(
			{
				"id": r.name,
				"broadcast_id": r.name,
				"title": r.title,
				"body": r.body,
				"href": r.href,
				"source": r.source,
				**{level: r.get(level) for level in geo.LEVEL_DOCTYPE},
				"recipient_group": r.recipient_group,
				"channels": [channel for channel in BROADCAST_CHANNELS if r.get(channel)],
				"recipients": int(r.recipients or 0),
				"approval_status": approval_status,
				"delivery_status": delivery_status,
				"can_send": _can_send_broadcast(r),
				"sent_by_me": r.owner == frappe.session.user,
				"at": r.creation.isoformat(),
				"evidence": evidence.get(r.name, []),
			}
		)
	return broadcasts, {"total": total, "limit": limit, "start": start}


def _validate_href(href: str | None) -> str | None:
	"""A broadcast link is a portal path ("/notifications"), never an external URL."""
	href = (href or "").strip()
	if not href:
		return None
	if not href.startswith("/") or href.startswith("//") or any(c.isspace() for c in href) or len(href) > 500:
		frappe.throw(
			_("href must be a portal path starting with '/', for example /notifications."),
			frappe.ValidationError,
		)
	return href
