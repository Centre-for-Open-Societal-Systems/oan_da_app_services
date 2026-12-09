"""DA profile changes: a request approved on the Desk Workflow (FSD 3.7).

The DA Registry owns the DA record. Nobody edits it from DA Services directly: each edit
is a `DA Profile Change Request`. The parent row names the DA (``user``, with ``da_id``
fetched from ``user.username``); its child ``change_items`` carry the edit, one row per
property (``section``, ``property``, ``original_value``, ``new_value``).

A request starts ``Pending`` and moves to ``Approved``, ``Rejected`` or ``Cancelled``
via the site Workflow / Approvals. Nobody decides a request they sent.

Syncing an ``Approved`` change to the DA Registry is deferred and is not done here: this
module makes no registry write on a decision. When a separate layer has already sent a
change (``registry_sync_state = Accepted``), the registry's answer is read back at most
once a minute per request when an officer views the DA's profile.

Who may do what:
- Supervisor / Development Agent: send a request (a Supervisor, for a DA of their Woreda).
- OAN Administrator: approve or reject a request someone else sent.
- Executive: read requests and DA profiles in their Region.
"""

from __future__ import annotations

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
# A profile view asks the registry about a sent change at most this often (per request).
REGISTRY_CHECK_INTERVAL_SECONDS = 60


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
	"section",
	"action",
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

# Parent ``action`` values (FE-owned submit). Photo uses ``set`` instead of ``add``.
ACTIONS = ("add", "update", "delete", "set")
ALL_SECTIONS = profile_fields.SECTIONS + profile_lists.SECTIONS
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


def _cell(value) -> str:
	"""Store a change-item cell: plain string, else JSON.

	``None`` is stored as JSON ``null`` so required ``new_value`` stays set on
	delete actions (FE sends ``new: null``).
	"""
	if isinstance(value, str):
		return value
	return frappe.as_json(value)


def change_items_from_fe(section: str, changes: list[dict]) -> list[dict]:
	"""Child rows from FE ``[{property, old, new}, …]`` (old → original_value, new → new_value)."""
	rows = []
	for item in changes:
		prop = (item.get("property") or "").strip()
		rows.append(
			{
				"section": section,
				"property": prop,
				"original_value": _cell(item.get("old")),
				"new_value": _cell(item.get("new")),
			}
		)
	return rows


def _fe_changes(items) -> list[dict]:
	"""API ``changes`` array from child rows."""
	from da_services.services.profile_lists import _read_cell

	return [
		{
			"property": it.get("property"),
			"old": _read_cell(it.get("original_value")),
			"new": _read_cell(it.get("new_value")),
		}
		for it in items
	]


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
	out["changes"] = _fe_changes(items)
	if not out.get("section") and items:
		out["section"] = items[0].get("section")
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


def _user_for_da_id(da_id: str | None) -> str | None:
	"""User.name linked to a DA-ID. IAM often stores ``username`` lower-cased."""
	if not da_id:
		return None
	return frappe.db.get_value("User", {"username": da_id}, "name") or frappe.db.get_value(
		"User", {"username": da_id.lower()}, "name"
	)


def _reports_to_person(da_id: str | None) -> tuple[str | None, str | None]:
	"""(name, position) of the person a DA reports to, from the local DA Hierarchy.

	The DA-ID is the one on the DA's registry record; the person is the User who holds it
	(User.username) and their DA Hierarchy node gives the name and the designation
	(a DA Position). No registry call is made. None, None when there is no such user or
	node: the DA-ID is still shown.
	"""
	user = _user_for_da_id(da_id)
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

	Who the caller is comes from their User alone: ``username`` holds the DA-ID
	(IAM may send it lower-cased, so it is upper-cased here). Nothing the caller
	sends is used, so a DA can only reach their own record. 404 for a user with no
	username and for an id the registry does not know.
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


# -- upload (registry document store) -------------------------------------------------


def upload_profile_document(*, filename: str | None, content: bytes | None) -> dict:
	"""Upload a certificate/photo file to the DA Registry document store.

	Returns ``{document_id, file_name, url?}``. FE puts ``document_id`` into a later
	``POST /profile/change-requests`` ``changes[].new``. Does not attach to the DA record.
	"""
	file_name, mime = profile_lists.check_file(filename, content, photo=False)
	client = get_client()
	try:
		document_id = client.upload_document(file_name, content, mime)
	except DARegistryUnavailable:
		frappe.throw(_("The DA Registry is unavailable. Try again shortly."), frappe.ValidationError)
	except DARegistryError as exc:
		frappe.throw(
			_("The DA Registry rejected the file: {0}").format(exc),
			frappe.ValidationError,
		)
	url = None
	try:
		url = client.document_links([document_id]).get(document_id)
	except DARegistryUnavailable, DARegistryError:
		url = None
	return {"document_id": document_id, "file_name": file_name, "url": url}


# -- submit -----------------------------------------------------------------


def _reuse_client_op(client_op_id: str | None) -> tuple[str | None, dict | None]:
	"""Normalised ``client_op_id`` and the existing request for that id, if any."""
	client_op_id = (client_op_id or "").strip() or None
	if client_op_id:
		existing = frappe.db.get_value(DOCTYPE, {"client_op_id": client_op_id}, "name")
		if existing:
			return client_op_id, serialize_submit(frappe.get_doc(DOCTYPE, existing))
	return client_op_id, None


def serialize_submit(doc) -> dict:
	"""Success body for ``POST /profile/change-requests`` (FE echo shape)."""
	items = doc.get("change_items") or []
	out = {
		"name": doc.name,
		"da_id": doc.da_id,
		"section": doc.get("section") or (items[0].get("section") if items else None),
		"action": doc.get("action"),
		"status": doc.status,
		"reason": doc.reason,
		"changes": _fe_changes(items),
	}
	if doc.get("client_op_id"):
		out["client_op_id"] = doc.client_op_id
	return out


def submit_change_request(
	*,
	section: str | None = None,
	action: str | None = None,
	changes: list | None = None,
	reason: str | None = None,
	client_op_id: str | None = None,
	user_id: str | None = None,
) -> dict:
	"""Create one Pending PCR from FE-owned ``section`` + ``action`` + ``changes[{property,old,new}]``.

	Does not call the registry to derive current values. With ``user_id``: Supervisor of that
	User's Woreda (``da_id`` from ``User.username``). Without: the signed-in DA's own record.
	"""
	client_op_id, done = _reuse_client_op(client_op_id)
	if done:
		return done

	section = (section or "").strip()
	action = (action or "").strip().lower()
	if section not in ALL_SECTIONS:
		frappe.throw(
			_("Unknown section: {0}. Use one of {1}.").format(section, ", ".join(ALL_SECTIONS)),
			frappe.ValidationError,
		)
	if action not in ACTIONS:
		frappe.throw(
			_("action must be one of {0}.").format(", ".join(ACTIONS)),
			frappe.ValidationError,
		)
	if not isinstance(changes, list) or not changes:
		frappe.throw(_("changes must be a non-empty array."), frappe.ValidationError)

	target_user = (user_id or "").strip()
	da_id = None
	if target_user:
		da_id = (frappe.db.get_value("User", target_user, "username") or "").strip()
		if not da_id:
			raise frappe.DoesNotExistError(
				_("User {0} is not linked to a DA Registry record.").format(target_user)
			)
	ref = _target(da_id)
	normalized = _validate_fe_changes(
		section=section,
		action=action,
		changes=changes,
		reason=reason,
		ref=ref,
		as_supervisor=bool(target_user),
	)
	return _submit(ref, section, action, normalized, reason, client_op_id)


def _validate_fe_changes(
	*,
	section: str,
	action: str,
	changes: list,
	reason: str | None,
	ref: DAReference,
	as_supervisor: bool,
) -> list[dict]:
	"""Structural / format checks on FE ``changes``; returns normalised ``[{property, old, new}]``."""
	_check_section_action(section, action)
	out: list[dict] = []
	seen: set[str] = set()
	client = get_client() if section in profile_fields.SECTIONS else None
	for raw in changes:
		if not isinstance(raw, dict):
			frappe.throw(
				_("Each change must be an object with property, old, and new."), frappe.ValidationError
			)
		prop = (raw.get("property") or "").strip()
		if not prop:
			frappe.throw(_("Each change needs a property."), frappe.ValidationError)
		if prop in seen:
			frappe.throw(_("Duplicate property in changes: {0}.").format(prop), frappe.ValidationError)
		seen.add(prop)
		old, new = raw.get("old"), raw.get("new")
		if section in profile_fields.SECTIONS:
			old, new = _validate_scalar_change(
				section, prop, old, new, reason=reason, client=client, ref=ref, as_supervisor=as_supervisor
			)
		elif section == profile_lists.SECTION_RECORDS:
			_validate_record_change(action, prop, old, new)
		elif section == profile_lists.SECTION_FAMILY:
			_validate_family_change(action, prop, old, new)
		elif section == profile_lists.SECTION_CERTIFICATES:
			_validate_certificate_change(action, prop, old, new)
		else:
			_validate_photo_change(action, prop, old, new)
		out.append({"property": prop, "old": old, "new": new})
	if section == "Location":
		missing = [level for level in profile_fields.GEO_LEVELS if level not in seen]
		if missing:
			frappe.throw(
				_("A location change needs region, zone, woreda and kebele; missing: {0}.").format(
					", ".join(missing)
				),
				frappe.ValidationError,
			)
	return out


def _check_section_action(section: str, action: str) -> None:
	if section in profile_fields.SECTIONS and action != "update":
		frappe.throw(
			_("Profile section {0} only accepts action update.").format(section),
			frappe.ValidationError,
		)
	if section == profile_lists.SECTION_PHOTO and action not in ("set", "delete"):
		frappe.throw(_("Photo action must be set or delete."), frappe.ValidationError)
	if section in (
		profile_lists.SECTION_RECORDS,
		profile_lists.SECTION_FAMILY,
		profile_lists.SECTION_CERTIFICATES,
	) and action not in ("add", "update", "delete"):
		frappe.throw(
			_("action must be add, update, or delete for {0}.").format(section),
			frappe.ValidationError,
		)
	if section != profile_lists.SECTION_PHOTO and action == "set":
		frappe.throw(_("action set is only valid for Photo."), frappe.ValidationError)


def _validate_scalar_change(
	section: str,
	prop: str,
	old,
	new,
	*,
	reason: str | None,
	client,
	ref: DAReference,
	as_supervisor: bool,
):
	spec = profile_fields.FIELDS.get(prop)
	if not spec or spec.section != section:
		frappe.throw(
			_("{0} is not a field of section {1}.").format(prop, section),
			frappe.ValidationError,
		)
	if new is None or (isinstance(new, str) and not new.strip()):
		frappe.throw(_("{0} cannot be empty.").format(prop), frappe.ValidationError)
	if prop == "reports_to" and not as_supervisor:
		frappe.throw(
			_("Only the DA's Supervisor can ask to change whom the DA reports to."),
			frappe.ValidationError,
		)
	if section == "Location":
		text = profile_fields._text(new)
		if not text:
			frappe.throw(_("{0} cannot be empty.").format(prop), frappe.ValidationError)
		new = text
	elif prop == "reports_to":
		da_id = profile_fields._text(new).upper()
		if not profile_fields._DA_ID_RE.match(da_id):
			frappe.throw(_("reports_to must be a DA-ID such as DA-1234567890."), frappe.ValidationError)
		if da_id == ref.da_id.upper():
			frappe.throw(_("A DA cannot report to themselves."), frappe.ValidationError)
		new = da_id
	else:
		try:
			new, _label = profile_fields._check_value(prop, spec, new, client)
		except profile_fields.InvalidProfileChange as exc:
			exc.field = exc.field or prop
			raise
	if spec.note_required and len(profile_fields._text(reason)) < profile_fields.NOTE_MIN_LENGTH:
		frappe.throw(
			_("A change of {0} needs a reason of at least {1} characters.").format(
				prop, profile_fields.NOTE_MIN_LENGTH
			),
			frappe.ValidationError,
		)
	return old, new


def _validate_record_change(action: str, prop: str, old, new) -> None:
	if action == "add":
		if prop != "record:new":
			frappe.throw(_("Education add must use property record:new."), frappe.ValidationError)
		if not isinstance(new, dict):
			frappe.throw(_("Education add needs a new object."), frappe.ValidationError)
		if not profile_fields._text(new.get("education_level")):
			frappe.throw(_("education_level is required."), frappe.ValidationError)
		year = new.get("passout_year")
		if year is None or (isinstance(year, str) and not str(year).strip()):
			frappe.throw(_("passout_year is required."), frappe.ValidationError)
		return
	if not prop.startswith("record:") or prop == "record:new":
		frappe.throw(_("Education update/delete needs property record:<id>."), frappe.ValidationError)
	if action == "delete":
		if new is not None:
			frappe.throw(_("Education delete must send new as null."), frappe.ValidationError)
		return
	if not isinstance(new, dict) or not new:
		frappe.throw(_("Education update needs a non-empty new object."), frappe.ValidationError)


def _family_record_id(old, new) -> str | None:
	"""Member registry id from FE ``old`` / ``new.record_id``."""
	for side in (new, old):
		if isinstance(side, dict):
			text = profile_fields._text(side.get("record_id"))
			if text:
				return text
	return None


def _validate_family_change(action: str, prop: str, old, new) -> None:
	if action == "add":
		if prop != "family:new":
			frappe.throw(_("Family add must use property family:new."), frappe.ValidationError)
		if not isinstance(new, dict):
			frappe.throw(_("Family add needs a new object."), frappe.ValidationError)
		if not profile_fields._text(new.get("name")):
			frappe.throw(_("name is required."), frappe.ValidationError)
		if not profile_fields._text(new.get("relationship")):
			frappe.throw(_("relationship is required."), frappe.ValidationError)
		return
	if prop != "family":
		frappe.throw(
			_("Family update/delete must use property family with record_id in old/new."),
			frappe.ValidationError,
		)
	if action == "delete":
		if new is not None:
			frappe.throw(_("Family delete must send new as null."), frappe.ValidationError)
		if not isinstance(old, dict) or not profile_fields._text(old.get("record_id")):
			frappe.throw(_("Family delete needs old.record_id."), frappe.ValidationError)
		return
	if not isinstance(new, dict) or not new:
		frappe.throw(_("Family update needs a non-empty new object."), frappe.ValidationError)
	new_id = profile_fields._text(new.get("record_id"))
	if not new_id:
		frappe.throw(_("Family update needs new.record_id."), frappe.ValidationError)
	if isinstance(old, dict):
		old_id = profile_fields._text(old.get("record_id"))
		if not old_id:
			frappe.throw(_("Family update needs old.record_id."), frappe.ValidationError)
		if old_id != new_id:
			frappe.throw(_("old.record_id and new.record_id must match."), frappe.ValidationError)


def _validate_certificate_change(action: str, prop: str, old, new) -> None:
	if not prop.startswith("certificates:"):
		frappe.throw(
			_("Certificate property must be certificates:<record_id>."),
			frappe.ValidationError,
		)
	if action == "delete":
		if new is not None:
			frappe.throw(_("Certificate delete must send new as null."), frappe.ValidationError)
		return
	if not isinstance(new, dict):
		frappe.throw(_("Certificate add/update needs a new object."), frappe.ValidationError)
	if not profile_fields._text(new.get("document_id")):
		frappe.throw(_("document_id is required (upload the file first)."), frappe.ValidationError)
	if action == "add" and not profile_fields._text(new.get("title")):
		frappe.throw(_("title is required."), frappe.ValidationError)


def _validate_photo_change(action: str, prop: str, old, new) -> None:
	if prop != "photo":
		frappe.throw(_("Photo property must be photo."), frappe.ValidationError)
	if action == "delete":
		if new is not None:
			frappe.throw(_("Photo delete must send new as null."), frappe.ValidationError)
		return
	if not isinstance(new, dict) or not profile_fields._text(new.get("document_id")):
		frappe.throw(_("Photo set needs new.document_id (upload the file first)."), frappe.ValidationError)


def _target(da_id: str | None) -> DAReference:
	"""The DA a request is about, checked for scope.

	Named ``da_id``: the caller must supervise that DA's Woreda. Omitted: the signed-in
	user's own DA record (self-service).
	"""
	target = (da_id or "").strip()
	if not target:
		return _own_da()
	ref = _named_da(target)
	if not _supervises(ref.woreda):
		frappe.throw(_("DA {0} is not posted in your Woreda.").format(ref.da_id), frappe.PermissionError)
	return ref


def _submit(
	ref: DAReference,
	section: str,
	action: str,
	changes: list[dict],
	reason: str | None,
	client_op_id: str | None,
) -> dict:
	"""Store a checked FE-owned request."""
	# A transaction reads the database as it was when it began: start a new one, so the
	# check below sees a request another call has just committed.
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	if client_op_id:
		existing = frappe.db.get_value(DOCTYPE, {"client_op_id": client_op_id}, "name")
		if existing:
			return serialize_submit(frappe.get_doc(DOCTYPE, existing))
	out = _create_request(ref, section, action, changes, reason, client_op_id)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return out


# -- certificates list (DA Registry #66) -----------------------------------------------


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


def _family_lock_key(old, new, *, property_name: str | None = None) -> str | None:
	"""Open-lock key for one family change: ``family:new`` or ``family:<record_id>``."""
	if property_name == "family:new":
		return "family:new"
	record_id = _family_record_id(old, new)
	if record_id:
		return f"family:{record_id}"
	if property_name and property_name.startswith("family:") and property_name != "family:new":
		return property_name  # legacy stored rows
	return None


def _lock_keys(section: str, changes: list[dict]) -> set[str]:
	"""Keys that block a second open PCR for the same field / family member."""
	if section != profile_lists.SECTION_FAMILY:
		return {c["property"] for c in changes}
	keys: set[str] = set()
	for change in changes:
		key = _family_lock_key(change.get("old"), change.get("new"), property_name=change.get("property"))
		if key:
			keys.add(key)
	return keys


def _lock_keys_from_doc(doc) -> set[str]:
	"""Same lock keys as ``_lock_keys``, rebuilt from a stored PCR."""
	section = request_section(doc)
	diff = diff_from_doc(doc)
	if section != profile_lists.SECTION_FAMILY:
		return set(diff)
	keys: set[str] = set()
	for prop, entry in diff.items():
		member_id = entry.get("member_id")
		if member_id:
			keys.add(f"family:{member_id}")
			continue
		key = _family_lock_key(entry.get("from"), entry.get("to"), property_name=prop)
		if key:
			keys.add(key)
	return keys


def _create_request(
	ref: DAReference,
	section: str,
	action: str,
	changes: list[dict],
	reason: str | None,
	client_op_id: str | None,
) -> dict:
	# One open request per property (or family member): a new request may change other
	# properties, never one that is already in an open request (Pending, or Approved until
	# the registry applies it). The four location levels travel together, so Location is one
	# property set.
	props = _lock_keys(section, changes)
	for name in frappe.get_all(
		DOCTYPE,
		filters={"da_id": ref.da_id, "status": ("in", list(OPEN_STATES))},
		pluck="name",
		order_by="creation asc",
	):
		open_request = frappe.get_doc(DOCTYPE, name)
		taken = sorted(props & _lock_keys_from_doc(open_request))
		if taken:
			label = STATUS_LABELS.get(open_request.status, open_request.status)
			raise OpenRequestExists(
				_(
					"DA {0} already has an open change request for {1} ({2}: {3}). It must be finished first."
				).format(ref.da_id, ", ".join(taken), open_request.name, label)
			)

	user = _user_for_da_id(ref.da_id)
	if not user:
		frappe.throw(_("No User is linked to DA-ID {0}.").format(ref.da_id), frappe.ValidationError)
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			# da_id is read-only, fetched from user.username.
			"user": user,
			"status": PENDING,
			"section": section,
			"action": action,
			"reason": (reason or "").strip() or None,
			"client_op_id": client_op_id,
			"change_items": change_items_from_fe(section, changes),
		}
	)
	doc.insert()
	_after_create_certificate(doc, section, action, changes)
	audit.record(
		"profile_change_requested",
		entity_type=doc.doctype,
		entity_name=doc.name,
		details={"section": section, "action": action, "changes": changes},
	)
	_tell_da(doc, _("A change to your {0} was requested").format((section or "profile").lower()))
	_tell_administrators(doc)
	return serialize_submit(doc)


def _after_create_certificate(doc, section: str, action: str, changes: list[dict]) -> None:
	"""Keep a local DA Certificate row for pending list (document already in registry)."""
	if section != profile_lists.SECTION_CERTIFICATES or action not in ("add", "update"):
		return
	for item in changes:
		new = item.get("new") if isinstance(item.get("new"), dict) else None
		if not new or not new.get("document_id"):
			continue
		record_id = new.get("record_id") or item["property"].split(":", 1)[1]
		profile_lists.save_certificate(
			doc,
			{
				"record_id": record_id,
				"from": item.get("old") if isinstance(item.get("old"), dict) else None,
				"to": {
					"title": new.get("title"),
					"issuer": new.get("issuer"),
					"issued_on": new.get("issued_on"),
					"expires_on": new.get("expires_on"),
					"name": new.get("file_name") or new.get("name"),
				},
			},
			document_id=new.get("document_id"),
		)


# -- list ----------------------------------------------------------------------


def _many(value) -> list[str]:
	"""A filter given as a list or as comma-separated text: "Approved,Rejected"."""
	if not value:
		return []
	items = value if isinstance(value, list | tuple) else str(value).split(",")
	return [str(v).strip() for v in items if str(v).strip()]


def list_change_requests(
	*,
	status: str | list | None = None,
	user_id: str | None = None,
	mine: bool = False,
	limit: int = 50,
	start: int = 0,
) -> tuple[list[dict], int]:
	"""DA: own. Supervisor / Executive / Administrator: their scope (from their User Permissions).

	``status`` takes one value or several (comma-separated); the scope rule still applies on
	top. ``mine`` keeps the requests the caller sent. ``user_id`` filters by the DA's User.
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
	named_user = (user_id or "").strip()
	if named_user:
		filters["user"] = named_user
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


# -- registry sync answer --------------------------------------------------------------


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
	the Administrators are told.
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
