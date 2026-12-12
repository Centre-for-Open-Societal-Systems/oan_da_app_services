"""DA profile changes: a request approved on the Desk Workflow (FSD 3.7).

The DA Registry owns the DA record. Nobody edits it from DA Services directly: each edit
is a `DA Profile Change Request`. The parent row names the DA (``user``, with ``da_id``
fetched from ``user.username``); its child ``change_items`` carry the edit, one row per
property (``section``, ``property``, ``original_value``, ``new_value``).

A request starts ``Pending`` and moves to ``Approved``, ``Rejected`` or ``Cancelled``
via the site Workflow / Approvals. Nobody decides a request they sent.

On Pending→Approved (Desk Workflow / Approvals), ``sync_approved_change`` pushes the
change to the DA Registry **before** the Approved save commits (reuse ``document_id``;
no re-upload). Failure blocks Approved. When ``registry_sync_state = Accepted``, the
registry's answer is read back at most once a minute per request when an officer views
the DA's profile.

Who may do what:
- Supervisor / Development Agent: send a request (a Supervisor, for a DA of their Woreda).
- OAN Administrator: approve or reject a request someone else sent.
- Executive: read requests and DA profiles in their Region.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime, time_diff_in_seconds

from da_services.da_services.doctype.da_profile_change_request.da_profile_change_request import (
	APPROVED,
	CANCELLED,
	OPEN_STATES,
	PENDING,
	REJECTED,
)
from da_services.integrations.da_registry.client import (
	DANotFound,
	DARegistryError,
	DARegistryUnavailable,
	get_client,
)
from da_services.integrations.da_registry.schemas import DAReference, ProfileUpdate
from da_services.services import constants as C
from da_services.services import profile_fields, profile_lists, registry_documents
from da_services.services.da_lookup import get_da_reference
from da_services.services.notifications import notify, notify_da
from da_services.services.profile_lists import diff_from_doc, request_section
from da_services.utils import audit

REGISTRY_SYNC_UNABLE = _("Unable to save. Please try again.")

DOCTYPE = "DA Profile Change Request"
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
	return [
		{
			"property": it.get("property"),
			"old": profile_lists._read_cell(it.get("original_value")),
			"new": profile_lists._read_cell(it.get("new_value")),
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
	"""Owner-cancel hint only. Approve / Reject / Cancel transitions belong to Desk Workflow."""
	own = row.get("owner") == frappe.session.user
	pending = row.get("status") == PENDING
	return {"can_cancel": own and pending}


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
	return {
		"profile": profile,
		"editable_fields": sorted(profile_fields.FIELDS),
		"fields": fields,
		"list_options": profile_lists.form_options(),
		"locked_fields": list(profile_fields.LOCKED_FIELDS),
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
	linked = registry_documents.document_link(document_id=document_id, registry="da")
	return {
		"da_id": ref.da_id,
		"document_id": document_id,
		"name": names[document_id],
		"url": linked["url"],
	}


def _supervises(woreda: str | None) -> bool:
	"""Whether the caller has a User Permission on exactly this DA Woreda (submit scope).

	Explicit, not "no User Permission at all": a user with none (an Administrator) would
	otherwise cover every Woreda. Desk Workflow / Approvals own Approve and Reject.
	"""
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

	Does not call the registry (no ``get_da``). FE supplies ``old`` / ``new`` and required
	``user_id`` (the DA's User.name — never inferred from the session, so a Supervisor
	cannot stamp themselves). ``da_id`` comes from DocType ``fetch_from: user.username``.
	Create/list scope stay on DocPerm, User Permissions, and Desk Workflow.
	"""
	client_op_id, done = _reuse_client_op(client_op_id)
	if done:
		return done

	user = (user_id or "").strip()
	if not user:
		frappe.throw(_("user_id is required."), frappe.ValidationError)

	section = (section or "").strip()
	action = (action or "").strip().lower()
	if section == "Location":
		frappe.throw(
			_("Location is not editable via profile change requests; use assignments."),
			frappe.ValidationError,
		)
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

	normalized = _validate_fe_changes(
		section=section,
		action=action,
		changes=changes,
	)
	return _submit(user, section, action, normalized, reason, client_op_id)


def _validate_fe_changes(
	*,
	section: str,
	action: str,
	changes: list,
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
			old, new = _validate_scalar_change(section, prop, old, new, client=client)
		elif section == profile_lists.SECTION_RECORDS:
			_validate_record_change(action, prop, old, new)
		elif section == profile_lists.SECTION_FAMILY:
			_validate_family_change(action, prop, old, new)
		elif section == profile_lists.SECTION_CERTIFICATES:
			_validate_certificate_change(action, prop, old, new)
		else:
			_validate_photo_change(action, prop, old, new)
		out.append({"property": prop, "old": old, "new": new})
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


def _validate_scalar_change(section: str, prop: str, old, new, *, client):
	spec = profile_fields.FIELDS.get(prop)
	if not spec or spec.section != section:
		frappe.throw(
			_("{0} is not a field of section {1}.").format(prop, section),
			frappe.ValidationError,
		)
	if new is None or (isinstance(new, str) and not new.strip()):
		frappe.throw(_("{0} cannot be empty.").format(prop), frappe.ValidationError)
	try:
		new, _label = profile_fields._check_value(prop, spec, new, client)
	except profile_fields.InvalidProfileChange as exc:
		exc.field = exc.field or prop
		raise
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
	title = profile_fields._text(new.get("title"))
	if action == "add" and not title:
		frappe.throw(_("title is required."), frappe.ValidationError)
	if title and len(title) > 100:
		frappe.throw(_("title must be at most 100 characters."), frappe.ValidationError)


def _validate_photo_change(action: str, prop: str, old, new) -> None:
	if prop != "photo":
		frappe.throw(_("Photo property must be photo."), frappe.ValidationError)
	if action == "delete":
		if new is not None:
			frappe.throw(_("Photo delete must send new as null."), frappe.ValidationError)
		return
	if not isinstance(new, dict) or not profile_fields._text(new.get("document_id")):
		frappe.throw(_("Photo set needs new.document_id (upload the file first)."), frappe.ValidationError)


def _submit(
	user: str,
	section: str,
	action: str,
	changes: list[dict],
	reason: str | None,
	client_op_id: str | None,
) -> dict:
	"""Store a checked FE-owned request for ``user`` (``da_id`` via DocType fetch_from)."""
	# A transaction reads the database as it was when it began: start a new one, so the
	# check below sees a request another call has just committed.
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	if client_op_id:
		existing = frappe.db.get_value(DOCTYPE, {"client_op_id": client_op_id}, "name")
		if existing:
			return serialize_submit(frappe.get_doc(DOCTYPE, existing))
	out = _create_request(user, section, action, changes, reason, client_op_id)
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
	user: str,
	section: str,
	action: str,
	changes: list[dict],
	reason: str | None,
	client_op_id: str | None,
) -> dict:
	# One open request per property (or family member): a new request may change other
	# properties, never one that is already in an open request (Pending, or Approved until
	# the registry applies it — ``applied_at`` set releases the lock).
	props = _lock_keys(section, changes)
	for name in frappe.get_all(
		DOCTYPE,
		filters={
			"user": user,
			"status": ("in", list(OPEN_STATES)),
			"applied_at": ["is", "not set"],
		},
		pluck="name",
		order_by="creation asc",
	):
		open_request = frappe.get_doc(DOCTYPE, name)
		taken = sorted(props & _lock_keys_from_doc(open_request))
		if taken:
			label = STATUS_LABELS.get(open_request.status, open_request.status)
			raise OpenRequestExists(
				_(
					"User {0} already has an open change request for {1} ({2}: {3}). It must be finished first."
				).format(user, ", ".join(taken), open_request.name, label)
			)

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


# -- registry sync on Approve ----------------------------------------------------------


def _document_id_from_doc(doc) -> str | None:
	"""Reuse an existing registry document_id from the PCR (no re-upload on approve)."""
	uploaded = (doc.get("uploaded_document_id") or "").strip()
	if uploaded:
		return uploaded
	for entry in diff_from_doc(doc).values():
		to = entry.get("to")
		if isinstance(to, dict):
			doc_id = profile_fields._text(to.get("document_id"))
			if doc_id:
				return doc_id
	return None


def _mark_sync_accepted(
	doc,
	reference: str | None = None,
	document_id: str | None = None,
	*,
	already_applied: bool = False,
) -> None:
	"""Mark registry sync Accepted. Empty ``reference`` leaves ``registry_reference`` unchanged.

	``already_applied`` means the live registry already reflects this edit: no change-request
	id to poll, so set ``applied_at`` and skip inventing a fake reference.
	"""
	doc.registry_sync_state = "Accepted"
	if reference is not None:
		doc.registry_reference = reference
	doc.registry_error = None
	doc.registry_error_code = None
	if document_id and not doc.get("uploaded_document_id"):
		doc.uploaded_document_id = document_id
	if already_applied and not doc.get("applied_at"):
		doc.applied_at = now_datetime()
	audit.record(
		"profile_change_registry_result",
		entity_type=doc.doctype,
		entity_name=doc.name,
		details={
			"outcome": "accepted",
			"change_request_id": doc.get("registry_reference"),
			"already_applied": already_applied,
		},
	)


def _persist_sync_fields(doc) -> None:
	"""Write approve-sync fields without changing modified (bulk pre-sync before workflow)."""
	doc.db_set(
		{
			"registry_sync_state": doc.registry_sync_state,
			"registry_reference": doc.registry_reference,
			"registry_error": doc.registry_error,
			"registry_error_code": doc.registry_error_code,
			"push_attempts": doc.push_attempts,
			"last_push_at": doc.last_push_at,
			"uploaded_document_id": doc.uploaded_document_id,
			"applied_at": doc.applied_at,
		},
		update_modified=False,
	)


def sync_approved_change(doc, *, client=None) -> None:
	"""Push this PCR to the DA Registry. Call only on Pending→Approved before save.

	Uses the approving admin's FE Bearer + CSRF from the request (via ``get_client``).
	Reuses ``document_id`` already on the request. On failure logs and raises ValidationError
	with a stable unable-to-save message so Approved is not persisted.
	"""
	if (doc.get("registry_sync_state") or "") == "Accepted":
		return

	client = client or get_client()
	try:
		_run_approve_sync(doc, client)
	except Exception as exc:
		_block_approve_on_sync_error(doc, exc)


def presync_pcr_approves(names: list[str], *, client=None) -> dict[str, Exception]:
	"""Parallel registry HTTP push for bulk PCR Approve; persist Accepted before workflow.

	Builds payloads on this thread (DB / session), pushes over HTTP in a pool (credentials
	resolved here first), then persists Accepted + reference on success. Failures are not
	written; the PCR stays Pending for ``apply_bulk_action`` to list in ``failed``.

	Returns ``{name: exception}`` for rows that did not sync. Already-Accepted names are skipped.
	"""
	from concurrent.futures import ThreadPoolExecutor

	names = [n for n in names if n]
	if not names:
		return {}

	client = client or get_client()
	# Resolve FE Bearer + CSRF on this request thread; workers reuse the cached pair.
	creds = getattr(client, "_credentials", None)
	if callable(creds):
		creds()

	pending: list[tuple[str, object]] = []
	failed: dict[str, Exception] = {}
	for name in names:
		doc = frappe.get_doc(DOCTYPE, name)
		if (doc.get("registry_sync_state") or "") == "Accepted":
			continue
		try:
			job = _prepare_approve_push(doc, client)
		except Exception as exc:
			failed[name] = exc
			continue
		if job is None:
			_persist_sync_fields(doc)
			continue
		pending.append((name, job))

	if not pending:
		return failed

	workers = min(8, len(pending))

	def _push(item: tuple[str, object]):
		name, job = item
		kind, payload = job
		try:
			if kind == "profile":
				return name, client.push_profile_update(payload), None
			return name, client.push_section_change(payload), None
		except Exception as exc:
			return name, None, exc

	with ThreadPoolExecutor(max_workers=workers) as pool:
		outcomes = list(pool.map(_push, pending))

	for name, result, exc in outcomes:
		if exc is not None:
			failed[name] = exc
			continue
		doc = frappe.get_doc(DOCTYPE, name)
		document_id = _document_id_from_doc(doc)
		if not result.accepted:
			failed[name] = DARegistryError(
				result.message or str(REGISTRY_SYNC_UNABLE), code=result.error_code
			)
			continue
		doc.push_attempts = int(doc.push_attempts or 0) + 1
		doc.last_push_at = now_datetime()
		_mark_sync_accepted(doc, result.external_reference or "", document_id)
		_persist_sync_fields(doc)
	return failed


def _prepare_approve_push(doc, client):
	"""Build the registry push for one PCR, or mark already-applied and return None.

	Returns ``(\"profile\"|\"section\", payload)`` when an HTTP push is needed.
	"""
	section = request_section(doc) or ""
	approver = frappe.session.user
	document_id = _document_id_from_doc(doc)
	ref = get_da_reference(doc.da_id)
	diff = diff_from_doc(doc)
	if section in profile_fields.SECTIONS or section == "Location":
		if profile_fields.already_applied(section, diff, ref):
			_mark_sync_accepted(doc, document_id=document_id, already_applied=True)
			return None
		changes = profile_fields.registry_changes(section, diff, client)
		return (
			"profile",
			ProfileUpdate(da_id=doc.da_id, changes=changes, approver=approver, reference=doc.name),
		)
	if profile_lists.already_applied(doc, ref):
		_mark_sync_accepted(doc, document_id=document_id, already_applied=True)
		return None
	change = profile_lists.registry_change(doc, ref, document_id=document_id, approver=approver)
	return ("section", change)


def _run_approve_sync(doc, client) -> None:
	"""Build payload and push; mark Accepted or raise. No exception mapping here."""
	job = _prepare_approve_push(doc, client)
	if job is None:
		return
	kind, payload = job
	result = client.push_profile_update(payload) if kind == "profile" else client.push_section_change(payload)
	if not result.accepted:
		_fail_approve_sync(doc, result.error_code, result.message or str(REGISTRY_SYNC_UNABLE))

	doc.push_attempts = int(doc.push_attempts or 0) + 1
	doc.last_push_at = now_datetime()
	_mark_sync_accepted(doc, result.external_reference or "", _document_id_from_doc(doc))


def _block_approve_on_sync_error(doc, exc: Exception) -> None:
	"""One path: any sync failure blocks Approve with the stable unable-to-save message."""
	if isinstance(exc, frappe.ValidationError) and REGISTRY_SYNC_UNABLE in str(exc):
		raise
	code = getattr(exc, "code", None) if isinstance(exc, DARegistryError) else None
	message = frappe.utils.strip_html(str(exc)) or str(exc)
	_fail_approve_sync(doc, code, message)


def _fail_approve_sync(doc, code: str | None, message: str) -> None:
	"""Log, stash error fields on the in-memory doc, and block Approved."""
	message = (message or "").strip() or "no reason given"
	doc.registry_sync_state = "Refused" if code else "Unavailable"
	doc.registry_error_code = code
	doc.registry_error = message[:500]
	frappe.log_error(
		title=f"{DOCTYPE} {doc.name}: unable to sync to DA Registry",
		message=f"{code or 'no code'}: {message}",
	)
	audit.record(
		"profile_change_registry_result",
		entity_type=doc.doctype,
		entity_name=doc.name,
		details={"outcome": "blocked", "error_code": code, "error": message[:200]},
	)
	frappe.throw(REGISTRY_SYNC_UNABLE, frappe.ValidationError)


def _push_failed(doc, state: str, code: str | None, message: str) -> None:
	"""Record that the DA Registry did not take an already-Approved change."""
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


# -- who is told -------------------------------------------------------------------------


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
