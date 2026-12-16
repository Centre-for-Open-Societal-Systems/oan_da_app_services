"""In-app notifications (data-model 5.10): the bell on the portal and mobile app.

Other services call ``notify(...)`` (or ``notify_da(...)`` when they only know the DA-ID);
the API reads a user's own rows. SMS / Telegram delivery is a later concern recorded on
the same row (channel, delivery_status) so one event can go out on several channels.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_days, now_datetime, today
from oan_messaging_service.api import queue_sms
from oan_messaging_service.outbox import enabled as sms_enabled
from oan_messaging_service.sms import fits_one_sms

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT
from da_services.services import broadcast_farmers, da_service, geo
from da_services.services import constants as C
from da_services.utils import audit as audit_log
from da_services.utils.permissions import require_permission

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


def serialize(row) -> dict:
	out = {f: row.get(f) for f in FIELDS}
	out["id"] = out.pop("name")
	out["read"] = bool(out["read"])
	out["at"] = out.pop("creation")
	for f in ("at", "read_at"):
		if out.get(f) is not None and hasattr(out[f], "isoformat"):
			out[f] = out[f].isoformat()
	return out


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
	return [serialize(r) for r in rows], {"unread_count": unread_count, "limit": limit, "start": start}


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
BROADCAST_AREA_LEVELS = ("region", "zone", "woreda", "kebele")
BROADCAST_SENT = "notification.broadcast.sent"
BROADCAST_FIELDS = [
	"name",
	"client_op_id",
	"owner",
	"title",
	"body",
	"href",
	"source",
	*BROADCAST_AREA_LEVELS,
	"recipient_group",
	*BROADCAST_CHANNELS,
	"recipients",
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
	"""Users holding an active Development Agent grant inside the scope, de-duplicated.

	Surveys notify by grant with this. A broadcast goes to the sender's team list instead:
	see _team_agents.
	"""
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

	The level picked and the levels above it, read from the geo masters. A code the masters
	do not hold fills nothing: the recipient check refuses a scope nobody is in.
	"""
	area = dict.fromkeys(BROADCAST_AREA_LEVELS)
	if scope == "all" or not frappe.db.exists(AREA_DOCTYPES[scope], scope_value):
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


def _requested_area(**codes) -> tuple[str, str | None, dict]:
	"""(level, code, area) of the area codes a sender named: the lowest level named, its code, and
	the Region / Zone / Woreda / Kebele to record. ("all", None, ...) when none is named.

	A code the geo masters do not hold is refused: recorded, its area would be empty, which means
	every area.
	A level above it may be named too, as the form does, and must be its parent in the geo masters.
	"""
	for level, code in codes.items():
		if code is not None and not isinstance(code, str):
			frappe.throw(_("{0} must be an area code.").format(level), frappe.ValidationError)
	named = {level: code.strip() for level, code in codes.items() if code and code.strip()}
	scope = next((level for level in reversed(BROADCAST_AREA_LEVELS) if level in named), "all")
	code = named.get(scope)
	if scope != "all" and not frappe.db.exists(AREA_DOCTYPES[scope], code):
		frappe.throw(_("{0} {1} was not found.").format(scope.capitalize(), code), frappe.ValidationError)
	area = broadcast_area(scope, code)
	for level, parent in named.items():
		if level != scope and area[level] != parent:
			frappe.throw(
				_("{0} {1} is not in {2} {3}.").format(scope.capitalize(), code, level.capitalize(), parent),
				frappe.ValidationError,
			)
	return scope, code, area


def _validate_channels(channels: list[str] | None) -> list[str]:
	"""The channels a broadcast goes out on, in the order of BROADCAST_CHANNELS: In-App when
	none is named.

	In-App (the notification bell) and SMS (OAN Messaging) deliver. Telegram is refused: OAN
	Messaging sends to a Telegram chat id, and no record here holds one for a Development
	Agent, so a record never names a channel nothing was sent on.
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
	if "telegram" in channels:
		frappe.throw(_("Telegram delivery is not available yet; use In-App or SMS."), frappe.ValidationError)
	return [c for c in BROADCAST_CHANNELS if c in channels]


def _sms_text(title: str, body: str | None) -> str:
	"""The text of a broadcast's SMS: its message, or its title when it has none.

	Refused before anything is recorded when this site cannot send SMS, or when the text does
	not fit one SMS part: OAN Messaging queues nothing longer.
	"""
	if not sms_enabled("SMS"):
		frappe.throw(_("SMS is not set up on this site; send In-App instead."), frappe.ValidationError)
	text = (body or "").strip() or title
	if not fits_one_sms(text):
		frappe.throw(
			_("The message is too long for one SMS: 160 characters, or 70 when it has Amharic text."),
			frappe.ValidationError,
		)
	return text


def _team_agents(scope: str, scope_value: str | None) -> dict[str, dict]:
	"""{user: node} (DA-ID, mobile number) of the Development Agents the sender sees in the scope: the rows
	of the My Team list.

	The same read as POST /da-agents for that area: the DA Hierarchy nodes the sender may read
	(``frappe.get_list``: DocPerm and User Permissions), without the root, whose designation is
	an active Development Agent position. So the number a broadcast reports is the number of
	agents the sender's own list shows for that area, not a count taken from the role grants.
	"""
	positions = da_service.development_agent_positions()
	if not positions:
		return {}
	filters: dict = {"name": ("!=", ROOT), "designation": ("in", positions)}
	if scope != "all":
		filters[scope] = scope_value  # region / zone / woreda / kebele are the node's own fields
	rows = frappe.get_list(
		da_service.HIERARCHY, filters=filters, fields=["user", "da_id", "mobile_number"], limit_page_length=0
	)
	return {r.user: r for r in rows if r.user}


def _queue_broadcast_sms(broadcast_name: str, text: str, agents: dict[str, dict]) -> set[str]:
	"""Queue the broadcast's SMS for every agent with a mobile number; returns the users it was queued for.

	One ``queue_sms`` call for each agent (OAN Messaging takes one recipient a call). It never
	raises: an agent with no number, or a number it does not accept, is not counted. Each
	OAN Message refers to the DA Broadcast, and its source_reference ends in the agent's row
	number in the delivery log: sync_broadcast_sms_status reads the delivery state by it.
	"""
	queued = set()
	for index, user in enumerate(sorted(agents), start=1):
		mobile = agents[user].mobile_number
		if not mobile:
			continue
		message = queue_sms(
			recipient=mobile,
			text=text,
			purpose="broadcast",
			source_reference=f"{broadcast_name}:{index}",
			reference_doctype="DA Broadcast",
			reference_name=broadcast_name,
			event=BROADCAST_SENT,
		)
		if message:
			queued.add(user)
	return queued


def _delivery_rows(agents: dict[str, dict], *, in_app: bool, sms_users: set[str]) -> list[dict]:
	"""The delivery log of a broadcast just sent, one row for each agent, in the order of
	_queue_broadcast_sms.

	In-App is Sent at once. SMS alone starts as Queued, and an agent it could not be queued for
	(no valid mobile number) is Not sent, with no date.
	"""
	now = now_datetime()
	rows = []
	for user in sorted(agents):
		status = "Sent" if in_app else "Queued" if user in sms_users else "Not sent"
		sent = status != "Not sent"
		rows.append(
			{
				"user": user,
				"da_id": agents[user].da_id,
				"status": status,
				"sent_date": now.date() if sent else None,
				"sent_time": now.time() if sent else None,
			}
		)
	return rows


def sync_broadcast_sms_status() -> None:
	"""Scheduled: copy the SMS states OAN Messaging recorded in the last day to the delivery logs.

	OAN Messaging updates its rows without document events, so they are read. A broadcast that
	also went In-App has reached the agent already: only Delivered changes its row.
	"""
	messages = frappe.get_all(
		"OAN Message",
		filters={
			"reference_doctype": "DA Broadcast",
			"event": BROADCAST_SENT,
			"channel": "SMS",
			"status": ("!=", "Queued"),
			"modified": (">=", add_days(now_datetime(), -1)),
		},
		fields=["reference_name", "source_reference", "status"],
	)
	if not messages:
		return
	broadcasts = list({m.reference_name for m in messages})
	in_app = set(
		frappe.get_all("DA Broadcast", filters={"name": ("in", broadcasts), "in_app": 1}, pluck="name")
	)
	log = {
		(r.parent, r.idx): r
		for r in frappe.get_all(
			"DA Broadcast Delivery Log",
			filters={"parenttype": "DA Broadcast", "parent": ("in", broadcasts)},
			fields=["name", "parent", "idx", "status"],
		)
	}
	for m in messages:
		row = log.get((m.reference_name, int(m.source_reference.rpartition(":")[2])))
		if not row or row.status == m.status or (m.reference_name in in_app and m.status != "Delivered"):
			continue
		frappe.db.set_value("DA Broadcast Delivery Log", row.name, "status", m.status)


AREA_DOCTYPES = {"region": "DA Region", "zone": "DA Zone", "woreda": "DA Woreda", "kebele": "DA Kebele"}


def _assert_broadcast_scope_allowed(scope: str, scope_value: str | None) -> None:
	"""A sender may only target an area their User Permissions let them read.

	Who may broadcast at all is DA Broadcast `create` (Role Permission Manager). "all" is
	for a sender with no User Permission on any area doctype; a named area must be one the
	sender may read (read on that DA Region / Zone / Woreda / Kebele).
	"""
	user = frappe.session.user
	if scope == "all":
		restricted = set(frappe.permissions.get_user_permissions(user)) & set(AREA_DOCTYPES.values())
		if restricted:
			frappe.throw(
				_("Your User Permissions limit you to some areas; choose an area you cover."),
				frappe.PermissionError,
			)
		return
	doctype = AREA_DOCTYPES.get(scope)
	# An unknown area is left to the recipient check, which refuses a scope with no DA.
	if (
		doctype
		and scope_value
		and frappe.db.exists(doctype, scope_value)
		and not frappe.has_permission(doctype, "read", doc=scope_value, user=user)
	):
		frappe.throw(
			_("{0} {1} is not in your scope.").format(scope.capitalize(), scope_value), frappe.PermissionError
		)


def broadcast(
	*,
	title: str | None,
	body: str | None = None,
	href: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
	client_op_id: str | None = None,
	source: str | None = None,
	recipient_group: str | None = None,
	channels: list[str] | None = None,
) -> dict:
	"""Send one Broadcast notification to every DA in the area: the lowest of region / zone /
	woreda / kebele named, or every area when none is.

	The record keeps what the form held: the area (Region / Zone / Woreda / Kebele), the
	recipient group and the channels; the sender and the time are its ``owner`` and ``creation``.
	Farmers, the ones the sender's My Farmers list shows for the area, are reached by SMS
	only, by a background job (``broadcast_farmers``): the answer comes back with ``delivery_status`` Queued and no
	recipients yet. For Development Agents, In-App goes to each agent's bell, SMS to
	each agent's mobile number through OAN Messaging (``queue_sms``); Telegram is refused.

	``delivery_log`` has one row for each agent: User, DA-ID, status, sent date and time.

	Returns {broadcast_id, region, zone, woreda, kebele, recipients, sms_queued, delivery_status,
	duplicate}:
	``recipients`` is the agents in the area, ``sms_queued`` the SMS handed to OAN Messaging
	(an agent with no valid mobile number gets none). With a
	client_op_id, resending the same request returns the original broadcast
	instead of notifying everyone twice. The send is recorded as a DA Audit
	Event (who, what, which area, how many).
	"""
	scope, scope_value, area = _requested_area(region=region, zone=zone, woreda=woreda, kebele=kebele)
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
	to_farmers = recipient_group == "Farmers"
	if to_farmers and channels != ["sms"]:
		frappe.throw(_("Farmers are reached by SMS only; choose the SMS channel."), frappe.ValidationError)
	sms_text = _sms_text(title, body) if "sms" in channels else None

	href = _validate_href(href)
	_assert_broadcast_scope_allowed(scope, scope_value)

	# Idempotency at the database: the DA Broadcast row goes in first and its
	# client_op_id is unique, so two replays racing each other cannot both pass a
	# "does it exist yet" check; the second insert blocks on the first and then
	# fails as a duplicate. Everything after the insert sits behind a savepoint so
	# a failure half-way through the recipient loop leaves neither the record nor
	# a partial set of notifications behind (atomic broadcast).
	frappe.db.savepoint("broadcast")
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
			"client_op_id": client_op_id,
			"delivery_status": "Queued" if to_farmers else "Completed",
		}
	)
	record.flags.ignore_permissions = True
	try:
		record.insert()
	except frappe.UniqueValidationError, frappe.DuplicateEntryError:
		frappe.db.rollback(save_point="broadcast")
		return _duplicate_broadcast(client_op_id)

	broadcast_id = client_op_id or record.name
	event_key = f"broadcast:{broadcast_id}"
	if to_farmers:
		return _queue_farmer_broadcast(record, broadcast_id, area)
	try:
		agents = _team_agents(scope, scope_value)
		recipients = sorted(agents)
		if not recipients:
			frappe.throw(
				_("No Development Agent of your team list is in {0} {1}; check the area.")
				.format(scope, scope_value or "")
				.strip(),
				frappe.ValidationError,
			)
		if "in_app" in channels:
			for user in recipients:
				notify(
					user, kind="Broadcast", title=title, body=body, href=href, event=event_key, source=source
				)
		sms_users = _queue_broadcast_sms(record.name, sms_text, agents) if sms_text else set()
		sms_queued = len(sms_users)
		record.recipients = len(recipients)
		record.set("delivery_log", _delivery_rows(agents, in_app="in_app" in channels, sms_users=sms_users))
		record.flags.ignore_version = True  # the rest of the same send, not an edit
		record.save()
		audit_log.record(
			BROADCAST_SENT,
			entity_type="DA Broadcast",
			entity_name=broadcast_id,
			details={
				**area,
				"title": title,
				"recipients": len(recipients),
				"channels": channels,
				"sms_queued": sms_queued,
			},
			user=frappe.session.user,
		)
	except Exception:
		frappe.db.rollback(save_point="broadcast")
		raise

	return {
		"broadcast_id": broadcast_id,
		**area,
		"recipients": len(recipients),
		"sms_queued": sms_queued,
		"delivery_status": record.delivery_status,
		"duplicate": False,
	}


def _queue_farmer_broadcast(record, broadcast_id: str, area: dict) -> dict:
	"""Audit a farmer broadcast, hand it to the background job and answer at once."""
	audit_log.record(
		BROADCAST_SENT,
		entity_type="DA Broadcast",
		entity_name=broadcast_id,
		details={**area, "title": record.title, "recipient_group": "Farmers", "channels": ["sms"]},
		user=frappe.session.user,
	)
	broadcast_farmers.enqueue_send(record.name)
	return {
		"broadcast_id": broadcast_id,
		**area,
		"recipients": 0,
		"sms_queued": 0,
		"delivery_status": record.delivery_status,
		"duplicate": False,
	}


def _duplicate_broadcast(client_op_id: str | None) -> dict:
	"""The response for a replayed client_op_id: what the original send did."""
	row = frappe.db.get_value(
		"DA Broadcast",
		{"client_op_id": client_op_id},
		["name", *BROADCAST_AREA_LEVELS, "recipients", "delivery_status"],
		as_dict=True,
	)
	if not row:  # the unique index fired on something else; nothing sensible to replay
		frappe.throw(
			_("Broadcast {0} could not be recorded; retry.").format(client_op_id), frappe.ValidationError
		)
	return {
		"broadcast_id": client_op_id or row.name,
		**{level: row.get(level) for level in BROADCAST_AREA_LEVELS},
		"recipients": int(row.recipients or 0),
		"sms_queued": frappe.db.count(
			"OAN Message", {"reference_doctype": "DA Broadcast", "reference_name": row.name, "channel": "SMS"}
		),
		"delivery_status": row.delivery_status,
		"duplicate": True,
	}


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
	broadcasts = [
		{
			"id": r.name,
			"broadcast_id": r.client_op_id or r.name,
			"title": r.title,
			"body": r.body,
			"href": r.href,
			"source": r.source,
			**{level: r.get(level) for level in BROADCAST_AREA_LEVELS},
			"recipient_group": r.recipient_group,
			"channels": [channel for channel in BROADCAST_CHANNELS if r.get(channel)],
			"recipients": int(r.recipients or 0),
			"delivery_status": r.delivery_status,
			"sent_by_me": r.owner == frappe.session.user,
			"at": r.creation.isoformat(),
		}
		for r in rows
	]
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
