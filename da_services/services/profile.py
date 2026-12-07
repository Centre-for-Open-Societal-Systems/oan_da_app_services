"""DA profile changes: a request approved on the Desk Workflow (FSD 3.7).

The DA Registry owns the DA record. Nobody edits it from DA Services directly: each edit
is a `DA Profile Change Request`. The parent row names the DA (``user``, with ``da_id``
fetched from ``user.username``); its child ``change_items`` carry the edit, one row per
property (``section``, ``property``, ``original_value``, ``new_value``).

A request starts ``Pending`` and moves to ``Approved``, ``Rejected`` or ``Cancelled``.
The status machine is the controller's (TRANSITIONS); a decision only moves the status
through ``doc.save``. Nobody decides a request they sent.

Syncing an ``Approved`` change to the DA Registry is owned by a separate layer and is not
done here: this module makes no registry write on a decision. The registry's answer to a
change another layer has already sent (``registry_sync_state = Accepted``) is read back
when the request is opened and, at most once a minute per request, when the profile is
viewed.

Who may do what:
- Supervisor / Development Agent: send a request (a Supervisor, for a DA of their Woreda).
- OAN Administrator: approve or reject a request someone else sent.
- Executive: read requests and DA profiles in their Region.
"""

from __future__ import annotations

import functools

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime, time_diff_in_seconds, today

from da_services.da_services.doctype.da_profile_change_request.da_profile_change_request import (
	APPROVED,
	CANCELLED,
	OPEN_STATES,
	PENDING,
	PENDING_STATES,
	REJECTED,
)
from da_services.integrations.da_registry.client import (
	DANotFound,
	DARegistryError,
	DARegistryUnavailable,
	get_client,
)
from da_services.integrations.da_registry.schemas import DAReference
from da_services.services import constants as C
from da_services.services import profile_fields, profile_lists
from da_services.services.da_lookup import get_da_reference
from da_services.services.notifications import notify, notify_da
from da_services.services.profile_lists import diff_from_doc, request_section
from da_services.utils import audit

DOCTYPE = "DA Profile Change Request"
DECISIONS = {"Approve": APPROVED, "Reject": REJECTED}
NOTE_MIN_LENGTH = 5
# A profile view asks the registry about a sent change at most this often (per request).
REGISTRY_CHECK_INTERVAL_SECONDS = 60


class AlreadyDecided(frappe.ValidationError):
	"""The request is no longer in the state this action needs: somebody acted on it first.

	The screen reloads the request instead of showing an input error.
	"""

	api_code = "ALREADY_DECIDED"


class OpenRequestExists(frappe.ValidationError):
	"""The DA already has an open change request for one of the fields."""

	api_code = "OPEN_REQUEST_EXISTS"


# What the DA (and the portal) is shown for each state
STATUS_LABELS = {
	PENDING: "Waiting for a decision",
	APPROVED: "Approved",
	REJECTED: "Rejected",
	CANCELLED: "Cancelled",
}

FIELDS = [
	"name",
	"user",
	"da_id",
	"status",
	"reason",
	"registry_sync_state",
	"registry_reference",
	"uploaded_document_id",
	"registry_approval",
	"registry_error_code",
	"registry_error",
	"staging_file_url",
	"staging_file_name",
	"push_attempts",
	"last_push_at",
	"last_checked_at",
	"applied_at",
	"local_sync_state",
	"local_sync_error",
	"client_op_id",
	"owner",
	"creation",
	"modified",
]
_DATETIMES = (
	"last_push_at",
	"last_checked_at",
	"applied_at",
	"creation",
	"modified",
)


def _owner_names(rows) -> dict[str, str]:
	"""{user id: full name} of the owners of these requests (one query)."""
	users = {row.get("owner") for row in rows if row.get("owner")}
	if not users:
		return {}
	found = frappe.get_all("User", filters={"name": ("in", sorted(users))}, fields=["name", "full_name"])
	return {u.name: u.full_name for u in found if u.full_name}


def _change_items(names) -> dict[str, list]:
	"""All change-item rows of the named requests, keyed by request (one query)."""
	if not names:
		return {}
	rows = frappe.get_all(
		"DA Profile Change Item",
		filters={"parenttype": DOCTYPE, "parent": ("in", list(names))},
		fields=["parent", "section", "property", "original_value", "new_value"],
		order_by="parent, idx",
	)
	out: dict[str, list] = {}
	for row in rows:
		out.setdefault(row.parent, []).append(row)
	return out


def change_items_from_diff(section: str, diff: dict) -> list[dict]:
	"""One ``DA Profile Change Item`` row per changed property (the inverse of
	``profile_lists.diff_from_doc``).

	``original_value`` holds the entry's ``from`` and ``new_value`` the rest of the entry (its
	``to`` and any action or labels); a value that is not a string is stored as JSON.
	"""
	rows = []
	for prop, entry in diff.items():
		original = entry.get("from")
		if original is None or isinstance(original, str):
			original_cell = original
		else:
			original_cell = frappe.as_json(original)
		rows.append(
			{
				"section": section,
				"property": prop,
				"original_value": original_cell,
				"new_value": frappe.as_json({k: v for k, v in entry.items() if k != "from"}),
			}
		)
	return rows


def serialize(row, names: dict[str, str] | None = None, items=None) -> dict:
	"""One change request as the API answers it, for the session user.

	``names`` is ``_owner_names`` of a whole list and ``items`` its change-item rows, so a
	list costs one query each; both are read for ``row`` alone when they are not given.
	"""
	out = {f: row.get(f) for f in FIELDS}
	for f in _DATETIMES:
		if out.get(f):
			# One format whether the row was just saved (text) or read back (datetime):
			# ISO 8601 in the site's time zone, without an offset.
			out[f] = get_datetime(out[f]).isoformat()
	out["status_label"] = STATUS_LABELS.get(out.get("status"), out.get("status"))
	names = _owner_names([row]) if names is None else names
	# The owner is the staff user who sent the request (an opaque IAM id): show the name.
	out["owner_name"] = names.get(out.get("owner")) if out.get("owner") else None
	if items is None:
		items = row.get("change_items") or []
	out["change_items"] = [
		{
			"section": it.get("section"),
			"property": it.get("property"),
			"original_value": it.get("original_value"),
			"new_value": it.get("new_value"),
		}
		for it in items
	]
	# Convenience for the front end, derived from the children:
	out["section"] = out["change_items"][0]["section"] if out["change_items"] else None
	out["sections"] = sorted({c["section"] for c in out["change_items"] if c["section"]})
	out["changes"] = diff_from_doc(frappe._dict(change_items=items))
	out.update(_actions(out))
	return out


def serialize_many(rows) -> list[dict]:
	names = _owner_names(rows)
	items = _change_items([row.get("name") for row in rows])
	return [serialize(row, names, items.get(row.get("name"), [])) for row in rows]


def _actions(row: dict) -> dict:
	"""What this caller may do with the request now (hints for the screen; DocPerm still owns the act)."""
	can_write = frappe.has_permission(DOCTYPE, "write", user=frappe.session.user)
	pending = row.get("status") in PENDING_STATES
	own = row.get("owner") == frappe.session.user
	can_decide = pending and can_write and not own
	return {
		"can_decide": can_decide,
		"allowed_decisions": list(DECISIONS) if can_decide else [],
		"can_cancel": own and pending,
		"can_retry": False,
		"can_close": False,
		"can_sync_local": can_write
		and _local_update_failed(row.get("status"), row.get("section"), row.get("local_sync_state")),
	}


def _local_update_failed(status, section, local_sync_state) -> bool:
	"""An approved location change whose DA Services follow-up (the grant move) failed."""
	return status == APPROVED and section == "Location" and local_sync_state == "Failed"


def _named_da(target: str) -> DAReference:
	"""The DA named; a DA-ID is required."""
	if not target:
		frappe.throw(_("da_id is required."), frappe.ValidationError)
	return get_da_reference(target)


# -- view ----------------------------------------------------------------------------


def _profile(ref: DAReference) -> dict:
	return {
		"da_id": ref.da_id,
		"full_name": ref.full_name,
		"mobile": ref.phone,
		"email": ref.email,
		"language": ref.language,
		"photo": ref.photo_url,
		# DA Registry #66: view only here; changes to these lists come later.
		"qualifications": ref.qualifications,
		"family_members": ref.dependents,
		# The earlier name of family_members, kept until the portal reads the new one.
		"dependents": ref.dependents,
		# The main education record's level and passout year, as the registry copies them
		# onto the DA record: read only, changed through the education records.
		# Coded fields (education_tier, specialisation, salutation, gender, marital_status,
		# position; education_level and relationship in the lists) are Master Data codes.
		"education_tier": ref.education_tier,
		"passout_year": ref.passout_year,
		"specialisation": ref.specialisation,
		"region": ref.region,
		"zone": ref.zone,
		"woreda": ref.woreda,
		"kebele": ref.kebele,
		"active_status": ref.active_status,
		"joined_at": ref.joined_at,
		"fayda_status": ref.fayda_status,
		# Demographics & personal details, as the DA Registry holds them
		"salutation": ref.salutation,
		"first_name": ref.first_name,
		"father_name": ref.father_name,
		"grandfather_name": ref.grandfather_name,
		"fayda_id": ref.fayda_id,
		"gender": ref.gender,
		"marital_status": ref.marital_status,
		"birth_month_ec": ref.birth_month_ec,
		"birth_month_name": ref.birth_month_name,
		"birth_year_ec": ref.birth_year_ec,
		"telegram_number": ref.telegram_number,
		"alternate_number": ref.alternate_number,
		"home_address": ref.home_address,
		"position": ref.position,
		"position_code": ref.position_code,
		"reports_to": ref.reports_to,
		"country": ref.country,
		"region_name": ref.region_name,
		"zone_name": ref.zone_name,
		"woreda_name": ref.woreda_name,
		"kebele_name": ref.kebele_name,
		# The record itself: the registry's id and status, its last approval and its origin
		"internal_record_id": ref.record_id,
		"record_status": ref.record_status,
		"last_approved_at": ref.last_approved_at,
		"last_approved_by": ref.last_approved_by,
		"source": ref.source,
	}


def _reports_to_person(da_id: str | None) -> tuple[str | None, str | None]:
	"""(name, position) of the person a DA reports to, from the local DA Hierarchy.

	The DA-ID is the one on the DA's registry record; the person is the User who holds it
	(User.username) and their DA Hierarchy node gives the name and the designation
	(a DA Position). No registry call is made. None, None when there is no such user or
	node: the DA-ID is still shown.
	"""
	if not da_id:
		return None, None
	user = frappe.db.get_value("User", {"username": da_id}, "name")
	node = (
		frappe.db.get_value("DA Hierarchy", {"user": user}, ["full_name", "designation"], as_dict=True)
		if user
		else None
	)
	if not node:
		return None, None
	return node.full_name or None, node.designation or None


def _open_requests(da_id: str) -> list[dict]:
	"""The DA's change requests that are still open, newest first."""
	rows = frappe.get_all(
		DOCTYPE,
		filters={"da_id": da_id, "status": ("in", list(OPEN_STATES))},
		fields=FIELDS,
		order_by="creation desc",
	)
	return serialize_many(rows)


def _profile_view(ref: DAReference) -> dict:
	profile = _profile(ref)
	if not profile["photo"] and ref.photo_document_id:
		profile["photo"] = _document_url(ref.photo_document_id)
	profile["reports_to_name"], profile["reports_to_position"] = _reports_to_person(ref.reports_to)
	fields = profile_fields.catalog(ref)
	fields["reports_to"]["current_label"] = profile["reports_to_name"]
	return {
		"profile": profile,
		"editable_fields": sorted(profile_fields.FIELDS),
		"fields": fields,
		"note_min_length": profile_fields.NOTE_MIN_LENGTH,
		"list_options": profile_lists.form_options(),
		"locked_fields": [],
		"pending_requests": _open_requests(ref.da_id),
	}


def _own_da() -> DAReference:
	"""The signed-in user's own DA record, read from the registry.

	Who the caller is comes from their User alone: ``username``, which IAM fills at
	sign-in. Nothing the caller sends is used, so a DA can only reach their own record.
	A DA-ID (``DA-...``; IAM sends it lower-cased, so it is upper-cased here) is looked up
	by DA-ID; anything else is taken as the registry's own id of the record (read
	directly, one call). 404 for a user with no username and for an id the registry does
	not know.
	"""
	own_id = (frappe.db.get_value("User", frappe.session.user, "username") or "").strip()
	if not own_id:
		raise frappe.DoesNotExistError(_("Your account is not linked to a DA Registry record."))
	client = get_client()
	try:
		if own_id.upper().startswith("DA-"):
			return client.get_da(own_id.upper())
		return client.get_da_by_record_id(own_id)
	except DANotFound:
		raise frappe.DoesNotExistError(_("Your record was not found in the DA Registry.")) from None
	except DARegistryUnavailable:
		frappe.throw(_("The DA Registry is unavailable. Try again shortly."), frappe.ValidationError)


def my_profile() -> dict:
	"""The signed-in DA's own profile, as the DA Registry holds it now, with open requests.

	One registry call (``get_tab_records`` by the id in the User's ``username``): the DA's record
	with its education records and family members. Nothing else is asked of the registry
	here, so the person the DA reports to is their DA-ID only, and a certificate carries its
	name and ``document_id``; GET /profile/documents/<document_id> gives the link when the
	DA opens one. The photo's link comes with the record.

	``validation`` says what the registry answered for the caller's record: it was found
	(or this call is a 404), its status, and whether it is in service. What a DA may ask
	to change is not answered here.
	"""
	ref = _own_da()
	return {
		"profile": _profile(ref),
		"pending_requests": _open_requests(ref.da_id),
		"validation": {
			"record_found": True,
			"record_status": ref.record_status,
			"is_active": ref.record_status == "ACTIVE",
		},
	}


def agent_profile(da_id: str) -> dict:
	"""A DA's profile for a Supervisor, Executive or Administrator in scope, with open requests.

	``can_request`` says whether this caller may send a change request for the DA: only
	a Supervisor of the DA's Woreda may.
	"""
	ref = get_da_reference(da_id)  # scope: the registry's own posting of the DA
	if _refresh_registry_results(ref.da_id):
		ref = get_da_reference(da_id)
	out = _profile_view(ref)
	out["can_request"] = _supervises(ref.woreda)
	return out


def _documents_of(ref: DAReference) -> dict[str, str | None]:
	"""The registry documents on a DA's record, {document_id: file name}."""
	docs: dict[str, str | None] = {}
	if ref.photo_document_id:
		docs[ref.photo_document_id] = "photo"
	for record in ref.qualifications:
		for f in record.get("certificates") or []:
			docs[f["document_id"]] = f.get("name")
	return docs


def _document_url(document_id: str) -> str | None:
	"""A short-lived link, or None while the registry cannot give one (the profile still shows)."""
	try:
		return get_client().document_links([document_id]).get(document_id)
	except DARegistryError:
		return None


def document_link(document_id: str, *, da_id: str | None = None) -> dict:
	"""A short-lived link to one of a DA's registry documents: a certificate or the photo.

	The caller names the DA (``da_id``), or names none for their own record. Registry
	documents are not scoped. Only a document on that DA's record opens, so a guessed id
	leads nowhere.
	"""
	target = (da_id or "").strip()
	ref = _named_da(target) if target else _own_da()
	names = _documents_of(ref)
	if document_id not in names:
		raise frappe.DoesNotExistError(_("DA {0} has no document {1}.").format(ref.da_id, document_id))
	try:
		url = get_client().document_links([document_id]).get(document_id)
	except DARegistryUnavailable:
		frappe.throw(_("The DA Registry is unavailable. Try again shortly."), frappe.ValidationError)
	if not url:
		frappe.throw(_("The document cannot be opened right now. Try again shortly."), frappe.ValidationError)
	return {"da_id": ref.da_id, "document_id": document_id, "name": names[document_id], "url": url}


def _supervises(woreda: str | None) -> bool:
	"""Level-1 decider for this Woreda: a User Permission on exactly this DA Woreda.
	Explicit, not "no User Permission at all": a user with none (an Administrator) would
	otherwise cover every Woreda and could give level 1 in place of the Supervisor."""
	if not woreda:
		return False
	allowed = frappe.permissions.get_user_permissions(frappe.session.user).get("DA Woreda", [])
	return any(row.get("doc") == woreda for row in allowed)


# -- submit / cancel -----------------------------------------------------------------


def submit_change_request(
	*,
	changes: dict,
	reason: str | None = None,
	client_op_id: str | None = None,
	da_id: str | None = None,
) -> dict:
	"""A Supervisor asks for a change on a DA of their Woreda (``da_id``)."""
	client_op_id = (client_op_id or "").strip() or None
	if client_op_id:
		existing = frappe.db.get_value(DOCTYPE, {"client_op_id": client_op_id}, "name")
		if existing:
			return serialize(frappe.get_doc(DOCTYPE, existing))

	ref = _target(da_id)
	section, diff = profile_fields.validate_changes(
		changes, ref=ref, reason=reason, client=get_client(), as_supervisor=True
	)
	return _submit(ref, section, diff, reason, client_op_id)


def _target(da_id: str | None) -> DAReference:
	"""The DA a request is about, checked for scope.

	The caller names the DA and must supervise their Woreda (``_supervises``).
	"""
	ref = _named_da((da_id or "").strip())
	if not _supervises(ref.woreda):
		frappe.throw(_("DA {0} is not posted in your Woreda.").format(ref.da_id), frappe.PermissionError)
	if _refresh_registry_results(ref.da_id):
		ref = get_da_reference(ref.da_id)  # an earlier change just landed: diff against it
	return ref


def _submit(
	ref: DAReference,
	section: str,
	diff: dict,
	reason: str | None,
	client_op_id: str | None,
	on_created=None,
) -> dict:
	"""Store a checked request. ``on_created(doc)`` adds what belongs to it (a file)."""
	# A transaction reads the database as it was when it began: start a new one, so the
	# check below sees a request another call has just committed.
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	if client_op_id:
		existing = frappe.db.get_value(DOCTYPE, {"client_op_id": client_op_id}, "name")
		if existing:
			return serialize(frappe.get_doc(DOCTYPE, existing))  # the same operation, sent twice
	out = _create_request(ref, section, diff, reason, client_op_id, on_created)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return out


def _submitter(client_op_id: str | None) -> tuple[str | None, dict | None]:
	"""(client_op_id, the request it already made with that id or None)."""
	client_op_id = (client_op_id or "").strip() or None
	if client_op_id:
		existing = frappe.db.get_value(DOCTYPE, {"client_op_id": client_op_id}, "name")
		if existing:
			return client_op_id, serialize(frappe.get_doc(DOCTYPE, existing))
	return client_op_id, None


# -- lists, certificates, photo (DA Registry #66; services/profile_lists.py) ---------------


def submit_record_change(
	*,
	action: str,
	record_id: str | None = None,
	values: dict | None = None,
	reason: str | None = None,
	client_op_id: str | None = None,
	da_id: str | None = None,
) -> dict:
	"""Add, change or remove one of a DA's Education & Professional records."""
	client_op_id, done = _submitter(client_op_id)
	if done:
		return done
	ref = _target(da_id)
	section, diff = profile_lists.record_change(
		ref, get_client(), action=action, record_id=record_id, values=values or {}
	)
	return _submit(ref, section, diff, reason, client_op_id)


def submit_family_change(
	*,
	action: str,
	member_id: str | None = None,
	values: dict | None = None,
	reason: str | None = None,
	client_op_id: str | None = None,
	da_id: str | None = None,
) -> dict:
	"""Add, change or remove one of a DA's family members."""
	client_op_id, done = _submitter(client_op_id)
	if done:
		return done
	ref = _target(da_id)
	section, diff = profile_lists.member_change(
		ref, get_client(), action=action, member_id=member_id, values=values or {}
	)
	return _submit(ref, section, diff, reason, client_op_id)


def submit_certificate(
	*,
	record_id: str | None,
	filename: str | None,
	content: bytes | None,
	title: str | None = None,
	issuer: str | None = None,
	issued_on: str | None = None,
	expires_on: str | None = None,
	replaces: str | None = None,
	reason: str | None = None,
	client_op_id: str | None = None,
	da_id: str | None = None,
) -> dict:
	"""Add a certificate to an Education & Professional record, or a new file in place of one.

	The file stays in DA Services, private, until the request is approved at both levels;
	the certificate counts as verified once the registry holds it.
	"""
	client_op_id, done = _submitter(client_op_id)
	if done:
		return done
	file_name, _type = profile_lists.check_file(filename, content, photo=False)
	ref = _target(da_id)
	section, diff = profile_lists.certificate_change(
		ref,
		record_id=record_id,
		file_name=file_name,
		title=title,
		issuer=issuer,
		issued_on=issued_on,
		expires_on=expires_on,
		replaces=replaces,
	)
	entry = next(iter(diff.values()))

	def keep(doc):
		profile_lists.attach_file(doc, file_name, content)
		profile_lists.save_certificate(doc, entry)

	return _submit(ref, section, diff, reason, client_op_id, keep)


def submit_certificate_removal(
	*,
	record_id: str | None,
	document_id: str | None,
	reason: str | None = None,
	client_op_id: str | None = None,
	da_id: str | None = None,
) -> dict:
	"""Take a certificate off an Education & Professional record (the registry keeps the file)."""
	client_op_id, done = _submitter(client_op_id)
	if done:
		return done
	ref = _target(da_id)
	section, diff = profile_lists.certificate_removal(ref, record_id=record_id, document_id=document_id)
	return _submit(ref, section, diff, reason, client_op_id)


def submit_photo(
	*,
	filename: str | None = None,
	content: bytes | None = None,
	remove: bool = False,
	reason: str | None = None,
	client_op_id: str | None = None,
	da_id: str | None = None,
) -> dict:
	"""Set the DA's photo (a new file) or, with ``remove``, take it off."""
	client_op_id, done = _submitter(client_op_id)
	if done:
		return done
	file_name = None
	if not remove:
		file_name, _type = profile_lists.check_file(filename, content, photo=True)
	ref = _target(da_id)
	section, diff = profile_lists.photo_change(ref, file_name=file_name)

	def keep(doc):
		if file_name:
			profile_lists.attach_file(doc, file_name, content)

	return _submit(ref, section, diff, reason, client_op_id, keep)


CERTIFICATE_STATUS = {
	# An Approved certificate becomes one of the verified certificates read from the registry.
	PENDING: "Pending verification",
	REJECTED: "Rejected",
}


def list_certificates(da_id: str | None = None) -> list[dict]:
	"""A DA's certificates: the ones the registry holds (verified), each with the details DA
	Services keeps, then the ones still waiting for verification or rejected."""
	target = (da_id or "").strip()
	ref = _named_da(target)
	ours = frappe.get_all(
		profile_lists.CERTIFICATE,
		filters={"da_id": ref.da_id},
		fields=[
			"name",
			"record_id",
			"title",
			"issuer",
			"issued_on",
			"expires_on",
			"file_name",
			"change_request",
			"registry_document_id",
			"replaces_document_id",
		],
		order_by="creation desc",
	)
	by_document = {c.registry_document_id: c for c in ours if c.registry_document_id}
	statuses = dict(
		frappe.get_all(
			DOCTYPE,
			filters={"name": ("in", [c.change_request for c in ours] or [""])},
			fields=["name", "status"],
			as_list=True,
		)
	)

	def details(c) -> dict:
		if not c:
			return {"title": None, "issuer": None, "issued_on": None, "expires_on": None}
		return {
			"title": c.title,
			"issuer": c.issuer,
			"issued_on": str(c.issued_on) if c.issued_on else None,
			"expires_on": str(c.expires_on) if c.expires_on else None,
		}

	out = []
	for record in ref.qualifications:
		for f in record.get("certificates") or []:
			c = by_document.get(f["document_id"])
			out.append(
				{
					"document_id": f["document_id"],
					"file_name": f.get("name"),
					"record_id": record.get("id"),
					"status": "Verified",
					"change_request": c.change_request if c else None,
					**details(c),
				}
			)
	for c in ours:
		status = CERTIFICATE_STATUS.get(statuses.get(c.change_request))
		if not status:
			continue  # verified (listed above), withdrawn or closed
		out.append(
			{
				"document_id": None,
				"file_name": c.file_name,
				"record_id": c.record_id,
				"status": status,
				"change_request": c.change_request,
				"replaces_document_id": c.replaces_document_id,
				**details(c),
			}
		)
	return out


def request_file(name: str) -> tuple[str, bytes, str]:
	"""(file name, bytes, content type) of the file a certificate or photo request carries,
	for whoever may read the request (to look at it before deciding)."""
	doc = frappe.get_doc(DOCTYPE, name)
	staged = (
		profile_lists.request_file_bytes(doc) if request_section(doc) in profile_lists.FILE_SECTIONS else None
	)
	if not staged:
		raise frappe.DoesNotExistError(_("Change request {0} carries no file.").format(name))
	file_name, content = staged
	return file_name, content, _content_type(file_name)


def _content_type(file_name: str) -> str:
	extension = file_name[file_name.rfind(".") :].lower() if "." in file_name else ""
	return {**profile_lists.CERTIFICATE_TYPES, **profile_lists.PHOTO_TYPES}.get(
		extension, "application/octet-stream"
	)


def _push_list_change(doc, client):
	"""Upload the request's file (once: a retry reuses the id), then the change request."""
	ref = client.get_da(doc.da_id)
	section = request_section(doc)
	entry = next(iter(diff_from_doc(doc).values()))
	document_id = doc.get("uploaded_document_id")
	if (
		section in profile_lists.FILE_SECTIONS
		and entry.get("action") in ("add", "replace", "set")
		and not document_id
	):
		staged = profile_lists.request_file_bytes(doc)
		if not staged:
			raise profile_fields.InvalidProfileChange(_("The file of this request is missing."))
		file_name, content = staged
		document_id = client.upload_document(file_name, content, _content_type(file_name))
		doc.db_set("uploaded_document_id", document_id, update_modified=False)
	change = profile_lists.registry_change(doc, ref, document_id=document_id, approver=frappe.session.user)
	return client.push_section_change(change)


def _in_own_transaction(action):
	"""Run an action on one change request (decide, cancel, retry, close ...) in its own
	transaction: it starts a new one, so it reads what an earlier call committed, and
	commits what it did before returning.
	"""

	@functools.wraps(action)
	def wrapper(name: str, *args, **kwargs):
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		out = action(name, *args, **kwargs)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		return out

	return wrapper


def _create_request(
	ref: DAReference,
	section: str,
	diff: dict,
	reason: str | None,
	client_op_id: str | None,
	on_created=None,
) -> dict:
	# One open request per property: a new request may change other properties, never one
	# that is already in an open request (Pending, or Approved until the registry applies
	# it). The four location levels travel together, so Location is one property set.
	for name in frappe.get_all(
		DOCTYPE,
		filters={"da_id": ref.da_id, "status": ("in", list(OPEN_STATES))},
		pluck="name",
		order_by="creation asc",
	):
		open_request = frappe.get_doc(DOCTYPE, name)
		taken = sorted(set(diff) & set(diff_from_doc(open_request)))
		if taken:
			label = STATUS_LABELS.get(open_request.status, open_request.status)
			raise OpenRequestExists(
				_(
					"DA {0} already has an open change request for {1} ({2}: {3}). It must be finished first."
				).format(ref.da_id, ", ".join(taken), open_request.name, label)
			)

	user = frappe.db.get_value("User", {"username": ref.da_id}, "name")
	if not user:
		frappe.throw(_("No User is linked to DA-ID {0}.").format(ref.da_id), frappe.ValidationError)
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			# da_id is read-only, fetched from user.username.
			"user": user,
			"status": PENDING,
			"reason": (reason or "").strip() or None,
			"client_op_id": client_op_id,
			"change_items": change_items_from_diff(section, diff),
		}
	)
	doc.insert()
	if on_created:
		on_created(doc)
	audit.record(
		"profile_change_requested",
		entity_type=doc.doctype,
		entity_name=doc.name,
		details={"section": section, "changes": diff},
	)
	_tell_da(doc, _("A change to your {0} was requested").format((section or "profile").lower()))
	_tell_administrators(doc)
	return serialize(doc)


@_in_own_transaction
def cancel_change_request(name: str) -> dict:
	"""Whoever sent a request withdraws it while it waits for a decision."""
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if doc.owner != frappe.session.user:
		frappe.throw(_("You can only cancel a change request you sent."), frappe.PermissionError)
	if doc.status not in PENDING_STATES:
		raise AlreadyDecided(_("Only a request waiting for a decision can be cancelled."))
	doc.status = CANCELLED
	doc.save()
	if request_section(doc) in profile_lists.FILE_SECTIONS:
		profile_lists.clear_staging_file(doc)
	audit.record("profile_change_cancelled", entity_type=doc.doctype, entity_name=doc.name, details={})
	return serialize(doc)


# -- list / get ----------------------------------------------------------------------


def _many(value) -> list[str]:
	"""A filter given as a list or as comma-separated text: "Approved,Rejected"."""
	if not value:
		return []
	items = value if isinstance(value, list | tuple) else str(value).split(",")
	return [str(v).strip() for v in items if str(v).strip()]


def list_change_requests(
	*,
	status: str | list | None = None,
	da_id: str | None = None,
	mine: bool = False,
	limit: int = 50,
	start: int = 0,
) -> tuple[list[dict], int]:
	"""DA: own. Supervisor / Executive / Administrator: their scope (from their User Permissions).

	``status`` takes one value or several (comma-separated); the scope rule still applies on
	top. ``mine`` keeps the requests the caller sent.
	"""
	filters: dict = {}
	statuses = _many(status)
	unknown = sorted(set(statuses) - set(STATUS_LABELS))
	if unknown:
		frappe.throw(
			_("Unknown status: {0}. Use one of {1}.").format(", ".join(unknown), ", ".join(STATUS_LABELS)),
			frappe.ValidationError,
		)
	if statuses:
		filters["status"] = ("in", statuses)
	if da_id:
		filters["da_id"] = da_id
	if mine:
		filters["owner"] = frappe.session.user
	limit = max(1, min(int(limit), 500))
	start = max(0, int(start))
	rows = frappe.get_list(
		DOCTYPE,
		filters=filters,
		fields=FIELDS,
		order_by="creation desc",
		limit_page_length=limit,
		limit_start=start,
	)
	total = len(frappe.get_list(DOCTYPE, filters=filters, pluck="name", limit_page_length=0))
	return serialize_many(rows), total


def get_change_request(name: str) -> dict:
	doc = frappe.get_doc(DOCTYPE, name)
	synced_pending = (
		doc.status == APPROVED
		and doc.registry_sync_state == "Accepted"
		and doc.registry_reference
		and not doc.applied_at
	)
	if synced_pending and any(
		frappe.has_permission(DOCTYPE, ptype, user=frappe.session.user) for ptype in ("create", "write")
	):
		# Ask the registry with the caller's own token whether it has applied the change.
		_read_back(doc, get_client(), notify_outcome=True)
		doc.reload()
	return serialize(doc)


# -- decide --------------------------------------------------------------------------


@_in_own_transaction
def decide(
	name: str,
	*,
	decision: str,
	note: str | None = None,
) -> dict:
	"""Approve or reject a Pending request; the decider may not be the one who sent it.

	The status moves through ``doc.save``, so the controller's transition rules run. Syncing
	an Approved change to the DA Registry is owned elsewhere and is not done here.
	"""
	if decision not in DECISIONS:
		frappe.throw(_("decision must be one of {0}.").format(", ".join(DECISIONS)), frappe.ValidationError)
	note = (note or "").strip()
	if decision == "Reject" and len(note) < NOTE_MIN_LENGTH:
		frappe.throw(
			_("A note of at least {0} characters is required to reject a change request.").format(
				NOTE_MIN_LENGTH
			),
			frappe.ValidationError,
		)

	# Locked: two Administrators cannot both decide the same request.
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if doc.status not in PENDING_STATES:
		raise AlreadyDecided(
			_("Change request {0} is already decided: {1}.").format(
				name, STATUS_LABELS.get(doc.status, doc.status)
			)
		)
	if doc.owner == frappe.session.user:
		raise frappe.PermissionError(_("You cannot decide your own change request."))

	doc.status = DECISIONS[decision]
	doc.save()
	if decision == "Reject" and request_section(doc) in profile_lists.FILE_SECTIONS:
		profile_lists.clear_staging_file(doc)
	audit.record(
		"profile_change_decided",
		entity_type=doc.doctype,
		entity_name=doc.name,
		details={"decision": decision, "note": note},
	)
	_tell_da_outcome(doc, note=note)
	doc.reload()
	return serialize(doc)


# Several decisions in one request: keep it well under the gateway timeout.
BULK_LIMIT = 20


def decide_many(names: list[str], *, decision: str, note: str | None = None) -> dict:
	"""The same decision on several requests (the Approvals screen's bulk Approve / Reject).

	Each request is decided on its own, with every rule of ``decide``; one that cannot be
	decided is reported and the others go on.
	"""
	names = list(dict.fromkeys(_many(names)))
	if not names:
		frappe.throw(_("ids must name at least one change request."), frappe.ValidationError)
	if len(names) > BULK_LIMIT:
		frappe.throw(
			_("Decide at most {0} change requests at once.").format(BULK_LIMIT), frappe.ValidationError
		)
	results = []
	for name in names:
		try:
			row = decide(name, decision=decision, note=note)
		except (frappe.ValidationError, frappe.PermissionError, frappe.DoesNotExistError) as exc:
			frappe.db.rollback()  # only this request: the ones before it are committed
			frappe.clear_messages()  # frappe.throw queued the message for the response; it goes in results
			results.append(
				{
					"name": name,
					"ok": False,
					"status": None,
					"status_label": None,
					"code": error_code(exc),
					"message": str(exc),
				}
			)
			continue
		results.append(
			{
				"name": name,
				"ok": True,
				"status": row["status"],
				"status_label": row["status_label"],
				"code": None,
				"message": decision_message(row),
			}
		)
	done = sum(1 for r in results if r["ok"])
	return {"results": results, "decided": done, "failed": len(results) - done}


def error_code(exc: Exception) -> str:
	"""The API error code of a refusal: its own where it has one, else by its kind."""
	own = getattr(exc, "api_code", None)
	if own:
		return own
	if isinstance(exc, frappe.DoesNotExistError):
		return "NOT_FOUND"
	if isinstance(exc, frappe.PermissionError):
		return "PERMISSION_DENIED"
	return "VALIDATION_ERROR"


def decision_message(row: dict) -> str:
	"""The answer shown to the person who just acted on a request."""
	return {
		PENDING: _("Change request submitted; waiting for a decision."),
		APPROVED: _("Change request approved."),
		REJECTED: _("Change request rejected."),
		CANCELLED: _("Change request cancelled."),
	}.get(row.get("status"), _("Change request {0}.").format(str(row.get("status")).lower()))


# -- registry sync answer and retry --------------------------------------------------


def _push_failed(doc, state: str, code: str | None, message: str) -> None:
	"""Record that the DA Registry did not take an Approved change; the status stays Approved."""
	message = (message or "").strip() or "no reason given"
	doc.db_set(
		{
			"registry_sync_state": state,
			"registry_error_code": code,
			"registry_error": message[:500],
		}
	)
	audit.record(
		"profile_change_registry_result",
		entity_type=doc.doctype,
		entity_name=doc.name,
		details={"outcome": state.lower(), "error_code": code, "error": message[:200]},
	)
	frappe.logger("da_services").warning(
		"%s %s: DA Registry %s (%s): %s", DOCTYPE, doc.name, state.lower(), code or "no code", message
	)


@_in_own_transaction
def retry_registry_push(name: str) -> dict:
	"""Resend an Approved change the DA Registry did not take.

	Pushing to the DA Registry is owned by the registry-sync layer, which is not wired up
	yet, so there is nothing to retry; the endpoint refuses rather than pretend to act.
	"""
	frappe.get_doc(DOCTYPE, name).check_permission("write")
	frappe.throw(_("Retrying the DA Registry sync is not available yet."), frappe.ValidationError)


@_in_own_transaction
def sync_local_after_transfer(name: str) -> dict:
	"""An Administrator repeats the DA Services follow-up of an applied location change
	(the move of the DA's DA RBAC grant) after it failed."""
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	doc.check_permission("write")
	if not _local_update_failed(doc.status, request_section(doc), doc.local_sync_state):
		raise AlreadyDecided(_("Change request {0} has no failed local update to repeat.").format(name))
	_follow_transfer(doc)
	doc.reload()
	return serialize(doc)


@_in_own_transaction
def close_change_request(name: str, *, note: str | None = None) -> dict:
	"""Closing was only for registry failures; a request now ends Approved, Rejected or Cancelled."""
	frappe.get_doc(DOCTYPE, name).check_permission("write")
	raise AlreadyDecided(
		_(
			"Closing change requests is no longer supported; request {0} ends Approved, Rejected or Cancelled."
		).format(name)
	)


# -- registry read-back ----------------------------------------------------------------


def _refresh_registry_results(da_id: str) -> bool:
	"""Read the registry's answer on this DA's Approved, synced-but-unapplied changes.

	The push to the registry is recorded elsewhere (``registry_sync_state`` Accepted with a
	reference); here we only read whether it has been applied. Each request is asked about at
	most once in ``REGISTRY_CHECK_INTERVAL_SECONDS`` (``last_checked_at``); opening the request
	itself always asks. Returns True when a change was applied, so the caller can read the
	profile again.
	"""
	rows = frappe.get_all(
		DOCTYPE,
		filters={
			"da_id": da_id,
			"status": APPROVED,
			"registry_sync_state": "Accepted",
			"applied_at": ["is", "not set"],
		},
		fields=["name", "last_checked_at"],
	)
	now = now_datetime()
	due = [
		row.name
		for row in rows
		if not row.last_checked_at
		or time_diff_in_seconds(now, row.last_checked_at) >= REGISTRY_CHECK_INTERVAL_SECONDS
	]
	if not due:
		return False
	client = get_client()
	outcomes = [_read_back(frappe.get_doc(DOCTYPE, name), client, notify_outcome=True) for name in due]
	return "Approved" in outcomes


def _read_back(doc, client, *, notify_outcome: bool) -> str | None:
	"""Record the registry's answer (approval_status) on one synced change, once.

	Returns "Approved" once the registry has applied the change, or None while it is still
	Pending, was rejected, or cannot be asked right now. The local status stays Approved;
	what the registry did is kept in ``applied_at`` / ``registry_*``.

	What is recorded is committed here, because the read-back mostly runs inside GET
	requests, whose writes Frappe discards. A request another call has already recorded
	is not recorded again.
	"""
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	doc.reload()
	if doc.applied_at:
		return "Approved"  # recorded a moment ago
	if doc.registry_sync_state != "Accepted":
		return None  # not synced yet, or already refused / rejected
	doc.db_set("last_checked_at", now_datetime(), update_modified=False)
	outcome = _record_registry_answer(doc, client, notify_outcome=notify_outcome)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return outcome


def _record_registry_answer(doc, client, *, notify_outcome: bool) -> str | None:
	if not doc.registry_reference:
		_push_failed(doc, "Refused", None, "The DA Registry gave no change request id")
		outcome = "Rejected"
	else:
		try:
			outcome = client.change_request_status(doc.registry_reference)
		except DANotFound:
			_push_failed(doc, "Refused", None, "The DA Registry no longer has this change request")
			outcome = "Rejected"
		except DARegistryError:
			# Down, or this caller may not read it: try again on the next call.
			frappe.log_error(title=f"{DOCTYPE} {doc.name}: registry status check failed")
			return None
		if outcome == "Pending":
			return None
		if outcome == "Approved":
			_mark_applied(doc)
		else:
			doc.db_set("registry_approval", "Rejected", update_modified=False)
			_push_failed(doc, "Refused", None, "The DA Registry rejected the change request")
	doc.reload()
	if notify_outcome:
		_tell_da_outcome(doc, event="profile_change_registry_decided")
	return outcome


def _mark_applied(doc) -> None:
	"""The registry applied an Approved change: record it and run the local follow-up."""
	doc.db_set(
		{
			"registry_approval": "Approved",
			"applied_at": now_datetime(),
			"registry_error_code": None,
			"registry_error": None,
		}
	)
	audit.record(
		"profile_change_registry_result",
		entity_type=doc.doctype,
		entity_name=doc.name,
		details={"outcome": "applied", "change_request_id": doc.registry_reference},
	)
	profile_lists.after_applied(doc)
	if request_section(doc) == "Location":
		_follow_transfer(doc)


def _follow_transfer(doc) -> bool:
	"""The registry moved the DA: move their DA RBAC grant, then tell the people concerned.

	The move is all or nothing. If it fails the registry change still stands (the row
	stays Approved): the failure is recorded on the row (``local_sync_state = Failed``),
	the Administrators are told, and it can be repeated (``sync_local_after_transfer``).
	Kebele Assignments are left to an Administrator.
	"""
	diff = diff_from_doc(doc)
	new = {level: (diff.get(level) or {}).get("to") for level in ("region", "zone", "woreda", "kebele")}
	if not new["woreda"]:
		return True
	savepoint = "profile_transfer_followup"
	frappe.db.savepoint(savepoint)
	try:
		_move_da_grant(doc, new)
	except Exception as exc:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		frappe.log_error(title=f"{DOCTYPE} {doc.name}: local update after the location change failed")
		doc.db_set(
			{"local_sync_state": "Failed", "local_sync_error": f"{exc.__class__.__name__}: {exc}"[:500]},
			update_modified=False,
		)
		for user in _administrators():
			_send(
				user,
				doc,
				_("DA {0} moved in the registry, but their DA Services scope was not updated").format(
					doc.da_id
				),
				body=str(exc)[:300],
				event="profile_change_transfer",
			)
		return False
	doc.db_set({"local_sync_state": "Done", "local_sync_error": None}, update_modified=False)

	title = _("DA {0} has moved into your Woreda").format(doc.da_id)
	for user in _woreda_supervisors(new["woreda"]):
		_send(user, doc, title, event="profile_change_transfer")
	old_kebele = (diff.get("kebele") or {}).get("from")
	# An Administrator reviews the DA's Kebele Assignment after the move.
	for user in _administrators():
		_send(
			user,
			doc,
			_("DA {0} moved to Kebele {1}: check their Kebele Assignment").format(doc.da_id, new["kebele"]),
			body=_("Previous Kebele: {0}").format(old_kebele or "-"),
			event="profile_change_transfer",
		)
	return True


def _move_da_grant(doc, new: dict) -> None:
	"""End the DA's grant (kept as history) and start one with the new Region / Zone /
	Woreda codes today, so the new Woreda's Supervisor sees the DA from now on.
	Safe to repeat: a grant already on the new codes is left alone.

	A grant takes its DA-ID from the User's ``username`` and its scope must name
	DA Region / Zone / Woreda master rows: when either is missing the move fails, the
	request is flagged and the Administrator repeats it once the data is in place.
	"""
	for name in frappe.get_all(
		"DA RBAC Assignment", filters={"role": C.ROLE_DA, "da_id": doc.da_id, "active": 1}, pluck="name"
	):
		old = frappe.get_doc("DA RBAC Assignment", name)
		if (old.region_scope, old.zone_scope, old.woreda_scope) == (
			new["region"],
			new["zone"],
			new["woreda"],
		):
			continue
		if frappe.db.get_value("User", old.user, "username") != doc.da_id:
			frappe.throw(
				_(
					"User {0} is not bound to DA-ID {1} (User.username), so their new assignment "
					"cannot be created. Set it, then repeat the local update."
				).format(old.user, doc.da_id),
				frappe.ValidationError,
			)
		moved = frappe.copy_doc(old)
		moved.update(
			{
				"region_scope": new["region"],
				"zone_scope": new["zone"],
				"woreda_scope": new["woreda"],
				"effective_from": today(),
				"effective_to": None,
				"active": 1,
				"notes": f"Moved by profile change {doc.name}",
			}
		)
		moved.insert(ignore_permissions=True)
		moved.db_set("assigned_by", doc.owner, update_modified=False)
		old.active = 0
		old.effective_to = max(str(old.effective_from or today()), today())
		old.notes = ((old.notes or "") + f"\nEnded by profile change {doc.name}").strip()
		old.flags.ignore_permissions = True
		old.save()


# -- who is told -------------------------------------------------------------------------


def _woreda_supervisors(woreda: str | None) -> list[str]:
	"""Users with a live Supervisor grant on this Woreda."""
	if not woreda:
		return []
	rows = frappe.get_all(
		"DA RBAC Assignment",
		filters={
			"role": C.ROLE_SUPERVISOR,
			"woreda_scope": woreda,
			"active": 1,
			"effective_from": ("<=", today()),
		},
		or_filters=[["effective_to", "is", "not set"], ["effective_to", ">=", today()]],
		pluck="user",
	)
	return sorted({u for u in rows if u})


def _administrators() -> list[str]:
	users = frappe.get_all(
		"Has Role", filters={"role": C.ROLE_ADMIN, "parenttype": "User"}, pluck="parent", distinct=True
	)
	enabled = (
		set(frappe.get_all("User", filters={"name": ("in", users), "enabled": 1}, pluck="name"))
		if users
		else set()
	)
	return sorted(enabled - {"Administrator", "Guest"})


def _send(user: str, doc, title: str, *, body: str | None = None, event: str) -> None:
	try:
		notify(
			user,
			kind="Approval",
			title=title[:140],
			body=body,
			href=f"/profile/change-requests/{doc.name}",
			event=event,
			reference_doctype=doc.doctype,
			reference_name=doc.name,
			da_id=doc.da_id,
		)
	except Exception:
		frappe.log_error(title=f"{DOCTYPE} {doc.name}: notification failed")


def _tell_administrators(doc) -> None:
	title = _("Profile change of DA {0} ({1}) waits for your approval").format(
		doc.da_id, request_section(doc)
	)
	for user in _administrators():
		if user != doc.owner:
			_send(user, doc, title, event="profile_change_waiting")


def _tell_da(doc, title: str, *, body: str | None = None, event: str = "profile_change_decided") -> None:
	"""Tell the DA; a notification problem never undoes the decision."""
	try:
		notify_da(
			doc.da_id,
			kind="Approval",
			title=title[:140],
			body=body,
			href="/profile",
			event=event,
			reference_doctype=doc.doctype,
			reference_name=doc.name,
		)
	except Exception:
		frappe.log_error(title=f"{DOCTYPE} {doc.name}: notification failed")


def _tell_da_outcome(doc, *, event: str = "profile_change_decided", note: str | None = None) -> None:
	"""Tell the DA what happened to their request, in one notification."""
	section = (request_section(doc) or "").lower()
	title = {
		APPROVED: _("Your {0} change was approved").format(section),
		REJECTED: _("Your {0} change was rejected").format(section),
		CANCELLED: _("Your {0} change was cancelled").format(section),
	}.get(doc.status)
	if not title:
		return
	_tell_da(doc, title, body=note, event=event)
