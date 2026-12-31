"""v1: Beneficiary Segment list / create / update and Farmer Beneficiary get / create.

GET   /api/v1/da-services/beneficiary-segments?search=&limit=100&start=0&get_count=&include_inactive=
POST  /api/v1/da-services/beneficiary-segments        {"title", "eligibility_criteria", "short_desc"?, "long_desc"?,
                                                       "is_active"?}
PATCH /api/v1/da-services/beneficiary-segments/{id}   any of the fields of POST, "remove_document"?

A segment gives its criteria as text (``eligibility_criteria``) or as one document, not both. The document is
the ``file`` part of a multipart POST or PATCH (PDF, JPG or PNG) and is opened with
``GET /documents/{segment id}?registry=da-services``.

The list returns the active (``is_active = 1``) Beneficiary Segment rows, newest first. ``search`` matches title or
short description. ``get_count=true`` adds each segment's Farmer Beneficiary count. ``include_inactive=true`` adds the
switched-off segments and ``is_active`` to each row, for a caller with write permission on the DocType.

Who may create and change a segment is the DocType's role permission; Frappe validates the fields.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import request_fields, truthy
from da_services.services import storage
from da_services.services.visits import EVIDENCE_MIME, validate_evidence
from da_services.utils.permissions import require_permission

DOCTYPE = "Beneficiary Segment"
FIELDS = ["name", "title", "short_desc", "long_desc", "eligibility_criteria", "criteria_document_name"]
# What a create / update body may carry.
SEGMENT_INPUT = ("title", "short_desc", "long_desc", "eligibility_criteria", "is_active")
# The criteria document: one file per segment, kept in Garage as broadcast evidence is.
DOCUMENT_TYPES = ("pdf", "jpg", "jpeg", "png")
DEFAULT_LIMIT = 100
MAX_LIMIT = 500


def _int_param(name: str, value, default: int) -> int:
	"""Query-string integer: '' / None -> default; anything non-numeric is a 400."""
	if value is None or value == "":
		return default
	text = str(value).strip()
	if not text.lstrip("-").isdigit():
		frappe.throw(_("{0} must be an integer.").format(name), frappe.ValidationError)
	return cint(text)


@route("/beneficiary-segments", methods=("GET",), summary="List beneficiary segments")
@frappe.whitelist()
@handle_api_errors
def list_beneficiary_segments(search=None, limit=None, start=None, get_count=None, include_inactive=None):
	"""Query: optional ``search`` (search in title / short description), ``limit`` (1-500,
	default 100), ``start`` (offset, default 0), ``get_count`` (true / 1 adds
	``farmer_beneficiary_count`` to each row: the Farmer Beneficiaries the caller may read,
	or null when the caller has no read permission on Farmer Beneficiary) and
	``include_inactive`` (true / 1: a caller with write permission on the DocType also gets the
	inactive segments, and ``is_active`` on each row; ignored for everyone else).

	Returns:
	    {
	        "success": true,
	        "data": [{"name", "title", "short_desc", "long_desc", "eligibility_criteria",
	                  "criteria_document_name", "is_active"?, "farmer_beneficiary_count"?}],
	        "meta": {"total", "limit", "start", "search", "get_count", "include_inactive"}
	    }
	"""

	search = (search or frappe.form_dict.get("search") or "").strip()[:80]
	get_count = truthy(get_count if get_count is not None else frappe.form_dict.get("get_count"))
	# Inactive segments are for the roles that manage them (write on the DocType); nobody else can use them.
	if include_inactive is None:
		include_inactive = frappe.form_dict.get("include_inactive")
	include_inactive = truthy(include_inactive) and frappe.has_permission(DOCTYPE, "write")
	limit = _int_param("limit", limit if limit is not None else frappe.form_dict.get("limit"), DEFAULT_LIMIT)
	start = _int_param("start", start if start is not None else frappe.form_dict.get("start"), 0)
	if limit < 1 or limit > MAX_LIMIT:
		frappe.throw(_("Limit must be between 1 and {0}.").format(MAX_LIMIT), frappe.ValidationError)
	if start < 0:
		frappe.throw(_("Start must be >= 0."), frappe.ValidationError)

	or_filters = None
	if search:
		like = f"%{search}%"
		or_filters = [["title", "like", like], ["short_desc", "like", like]]

	filters = {} if include_inactive else {"is_active": 1}
	rows = frappe.get_all(
		DOCTYPE,
		fields=[*FIELDS, "is_active"] if include_inactive else FIELDS,
		filters=filters,
		or_filters=or_filters,
		order_by="creation desc",
		offset=start,
		limit=limit,
	)
	total = (
		len(frappe.get_all(DOCTYPE, filters=filters, or_filters=or_filters, pluck="name"))
		if search
		else frappe.db.count(DOCTYPE, filters)
	)

	data = [dict(r) for r in rows]
	if get_count:
		# A role without read on Farmer Beneficiary still gets the segments, with null counts.
		can_count = frappe.has_permission(FB_DOCTYPE, "read")
		counts = _farmer_beneficiary_counts([r["name"] for r in data]) if can_count else {}
		for r in data:
			r["farmer_beneficiary_count"] = counts.get(r["name"], 0) if can_count else None

	return success_response(
		data=data,
		meta={
			"total": total,
			"limit": limit,
			"start": start,
			"search": search,
			"get_count": get_count,
			"include_inactive": include_inactive,
		},
	)


def _segment_values(body: dict) -> dict:
	"""The segment fields that were sent. Frappe validates them on insert / save."""
	values = {
		key: body[key].strip() if isinstance(body[key], str) else body[key]
		for key in SEGMENT_INPUT
		if body.get(key) is not None
	}
	if "is_active" in values:
		values["is_active"] = cint(truthy(values["is_active"]))
	return values


def _segment_row(doc) -> dict:
	return {**{f: doc.get(f) for f in FIELDS}, "is_active": cint(doc.get("is_active"))}


def _read_document() -> tuple[str, bytes] | None:
	"""The multipart ``file`` part, checked: a readable PDF, JPG or PNG within the evidence size limit."""
	files = getattr(getattr(frappe.local, "request", None), "files", None)
	upload = files.get("file") if files else None
	if not upload or not upload.filename:
		return None
	file_name, content = upload.filename, upload.read()
	if "." not in file_name or file_name.rsplit(".", 1)[-1].lower() not in DOCUMENT_TYPES:
		frappe.throw(_("The criteria document must be a PDF, JPG or PNG file."), frappe.ValidationError)
	if len(file_name) > 140:
		frappe.throw(_("The file name can be at most 140 characters."), frappe.ValidationError)
	validate_evidence(content, file_name)
	return file_name, content


def _save_with_document(doc, document: tuple[str, bytes] | None, *, remove: bool = False) -> None:
	"""Insert or save ``doc``, with its criteria document replaced by ``document`` or taken off.

	Garage is outside the DB transaction: a file stored for a save that fails is deleted again, and
	the file it replaces is deleted only after the save."""
	previous = doc.criteria_document
	stored = None
	if document:
		file_name, content = document
		mime = EVIDENCE_MIME.get(file_name.rsplit(".", 1)[-1].lower(), "application/octet-stream")
		# Stored before the insert, so not under the id: that is set by the insert.
		stored = storage.store_bytes("beneficiary-segments", file_name, content, mime)
		doc.criteria_document, doc.criteria_document_name = stored.file_url, file_name
	elif remove:
		doc.criteria_document = doc.criteria_document_name = None
	try:
		doc.insert() if doc.is_new() else doc.save()
	except Exception:
		if stored:
			storage.delete_object(file_url=stored.file_url)
		raise
	if previous and previous != doc.criteria_document:
		storage.delete_object(file_url=previous)


@route("/beneficiary-segments", methods=("POST",), status=201, summary="Create a beneficiary segment")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def create_beneficiary_segment(**kwargs):
	"""Body: {"title" (required, unique), "eligibility_criteria" (one criterion per line), "short_desc",
	"long_desc", "is_active" (default true)}, as JSON or as multipart form fields with a ``file`` part
	(the criteria document: PDF, JPG or PNG). Either ``eligibility_criteria`` or ``file`` is required, not both.
	The id ("BS-00001") is set here. Who may create is the DocType's role permission.

	Returns:
	    {"success": true, "data": {"name", "title", "short_desc", "long_desc", "eligibility_criteria",
	                               "criteria_document_name", "is_active"}}
	"""
	require_permission(DOCTYPE, "create")
	doc = frappe.new_doc(DOCTYPE)
	doc.update(_segment_values(request_fields(kwargs, *SEGMENT_INPUT)))
	_save_with_document(doc, _read_document())
	return success_response(data=_segment_row(doc), message=_("Beneficiary Segment created"))


@route("/beneficiary-segments/<segment_id>", methods=("PATCH",), summary="Update a beneficiary segment")
@frappe.whitelist(methods=["PATCH", "POST"])
@handle_api_errors
def update_beneficiary_segment(segment_id: str, **kwargs):
	"""Body: any of {"title", "short_desc", "long_desc", "eligibility_criteria", "is_active"}; only what
	is sent changes, and a description sent as "" is cleared.
	``{"is_active": false}`` switches the segment off: it leaves the active list, its Farmer
	Beneficiaries stay as they are. Who may update is the DocType's role permission.

	A multipart ``file`` part replaces the criteria document; ``"remove_document": true`` takes it off.
	The segment keeps its criteria one way: send ``eligibility_criteria`` as "" with a ``file`` to change
	to a document, and ``remove_document`` with the text to change to written criteria.

	Returns:
	    {"success": true, "data": {"name", "title", "short_desc", "long_desc", "eligibility_criteria",
	                               "criteria_document_name", "is_active"}}
	"""
	require_permission(DOCTYPE, "write")
	doc = frappe.get_doc(DOCTYPE, segment_id)
	body = request_fields(kwargs, *SEGMENT_INPUT, "remove_document")
	doc.update(_segment_values(body))
	_save_with_document(doc, _read_document(), remove=truthy(body.get("remove_document")))
	return success_response(data=_segment_row(doc), message=_("Beneficiary Segment updated"))


def _farmer_beneficiary_counts(segments: list[str]) -> dict[str, int]:
	"""Farmer Beneficiary rows per segment that the caller may read.

	frappe.get_list applies role permissions and User Permissions (Region / Zone / Woreda /
	Kebele), so each user counts only the beneficiaries in their own area.
	"""
	if not segments:
		return {}
	rows = frappe.get_list(
		FB_DOCTYPE,
		fields=["beneficiary_segment", {"COUNT": "*", "as": "count"}],
		filters={"beneficiary_segment": ["in", segments]},
		group_by="beneficiary_segment",
	)
	return {r.beneficiary_segment: r.count for r in rows}


# ---------------------------------------------------------------------------
# Farmer Beneficiary: which farmer belongs to which Beneficiary Segment
#
# GET  /api/v1/da-services/farmer-beneficiaries?farmer_id=&beneficiary_segment=&region=&zone=&woreda=&kebele=&limit=&start=
# POST /api/v1/da-services/farmer-beneficiaries
#      {"farmers": [{"farmer_id", "farmer_name", "confirmed_criteria"}, ...], "region", "zone",
#       "woreda", "kebele", "beneficiary_segment"}
#
# Frappe's DocType permissions decide who may read and create.
# ---------------------------------------------------------------------------

FB_DOCTYPE = "Farmer Beneficiary"
FB_FIELDS = [
	"name",
	"user",
	"farmer_id",
	"farmer_name",
	"region",
	"zone",
	"woreda",
	"kebele",
	"beneficiary_segment",
	"confirmed_criteria",
	"creation",
	"modified",
]
FB_FILTERS = ("farmer_id", "beneficiary_segment", "region", "zone", "woreda", "kebele", "user")
# Shared by every row of a bulk create.
FB_SHARED = ("region", "zone", "woreda", "kebele", "beneficiary_segment")
MAX_BULK = 500


@route("/farmer-beneficiaries", methods=("GET",), summary="List farmer beneficiaries")
@frappe.whitelist()
@handle_api_errors
def list_farmer_beneficiaries(**kwargs):
	"""Query: optional exact-match filters ``farmer_id``, ``beneficiary_segment``, ``region``,
	``zone``, ``woreda``, ``kebele``, ``user``; ``limit`` (1-500, default 100) and ``start``.

	Returns:
	    {
	        "success": true,
	        "data": [{"name", "user", "farmer_id", "farmer_name", "region", "zone", "woreda", "kebele",
	                  "beneficiary_segment", "confirmed_criteria", "creation", "modified"}],
	        "meta": {"total", "limit", "start", "filters"}
	    }
	"""
	q = request_fields(kwargs, *FB_FILTERS, "limit", "start")
	limit = _int_param("limit", q.get("limit"), DEFAULT_LIMIT)
	start = _int_param("start", q.get("start"), 0)
	if limit < 1 or limit > MAX_LIMIT:
		frappe.throw(_("Limit must be between 1 and {0}.").format(MAX_LIMIT), frappe.ValidationError)
	if start < 0:
		frappe.throw(_("Start must be >= 0."), frappe.ValidationError)

	filters = {k: str(q[k]).strip() for k in FB_FILTERS if q.get(k) not in (None, "")}

	rows = frappe.get_list(
		FB_DOCTYPE,
		fields=FB_FIELDS,
		filters=filters,
		order_by="creation desc",
		offset=start,
		limit=limit,
	)
	total = len(frappe.get_list(FB_DOCTYPE, filters=filters, pluck="name"))

	return success_response(
		data=[dict(r) for r in rows],
		meta={"total": total, "limit": limit, "start": start, "filters": filters},
	)


@route("/farmer-beneficiaries", methods=("POST",), status=201, summary="Create farmer beneficiaries in bulk")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def create_farmer_beneficiary(**kwargs):
	"""Body: {"farmers": [{"farmer_id": "FR-1", "farmer_name": "Abebe Kebede", "confirmed_criteria":
	"..."}, ...], "region", "zone", "woreda", "kebele", "beneficiary_segment"}, all required. One Farmer
	Beneficiary is created per farmer, all with the same segment and location; ``user`` is the caller.

	- ``farmers`` is a list (or a JSON list string) of 1-500 objects, each with a non-blank
	  ``farmer_id`` and ``farmer_name``; a repeated ``farmer_id`` keeps its first entry.
	- ``confirmed_criteria`` is the segment's ``eligibility_criteria`` as it was shown and confirmed for
	  that farmer; for a segment with a criteria document it is ``"Document: <criteria_document_name>"``.
	  The DocType refuses a row where it is missing or no longer current.
	- The former ``farmer_ids`` (ids without names) is refused: every row needs a Farmer Name.
	- The segment must be active.
	- A farmer already in the segment is skipped and listed in ``skipped``.
	- Any other failure (validation, permission, bad link) creates nothing.

	Returns:
	    {
	        "success": true,
	        "data": {"created": [{"name", "user", "farmer_id", "farmer_name", ...}], "skipped": ["FR-1", ...]},
	        "meta": {"requested", "created", "skipped"}
	    }
	"""
	b = request_fields(kwargs, "farmers", "farmer_ids", *FB_SHARED, json_keys=("farmers",))
	if b.get("farmer_ids") not in (None, "", []):
		frappe.throw(
			_("farmer_ids is no longer accepted: send farmers as [{farmer_id, farmer_name}, ...]."),
			frappe.ValidationError,
		)
	values = {k: str(b.get(k) or "").strip() for k in FB_SHARED}
	farmers = _farmers(b.get("farmers"))
	missing = (["farmers"] if not farmers else []) + [k for k, v in values.items() if not v]
	if missing:
		frappe.throw(_("Missing required fields: {0}.").format(", ".join(missing)), frappe.ValidationError)
	if len(farmers) > MAX_BULK:
		frappe.throw(_("At most {0} farmers can be sent at once.").format(MAX_BULK), frappe.ValidationError)
	farmer_ids = list(farmers)

	segment = values["beneficiary_segment"]
	if not frappe.db.get_value(DOCTYPE, {"name": segment, "is_active": 1}):
		frappe.throw(
			_("Beneficiary Segment {0} does not exist or is not active.").format(segment),
			frappe.ValidationError,
		)

	existing = set(
		frappe.get_all(
			FB_DOCTYPE,
			filters={"beneficiary_segment": segment, "farmer_id": ["in", farmer_ids]},
			pluck="farmer_id",
		)
	)
	created = []
	for farmer_id in farmer_ids:
		if farmer_id in existing:
			continue
		doc = frappe.get_doc(
			{
				"doctype": FB_DOCTYPE,
				"user": frappe.session.user,
				"farmer_id": farmer_id,
				**farmers[farmer_id],
				**values,
			}
		)
		doc.insert()  # DocType permissions and link validation apply
		created.append({f: doc.get(f) for f in FB_FIELDS})

	skipped = [f for f in farmer_ids if f in existing]
	return success_response(
		data={"created": created, "skipped": skipped},
		message=_("{0} farmer beneficiaries created, {1} already in the segment.").format(
			len(created), len(skipped)
		),
		meta={"requested": len(farmer_ids), "created": len(created), "skipped": len(skipped)},
	)


def _farmers(raw) -> dict[str, dict]:
	"""``farmers`` as {farmer_id: its other fields}, in the order sent; a repeated id keeps its first
	entry. Every item must be an object with a non-blank ``farmer_id`` and ``farmer_name``."""
	if raw in (None, ""):
		return {}
	if not isinstance(raw, list | tuple):
		frappe.throw(_("farmers must be a list of {farmer_id, farmer_name} objects."), frappe.ValidationError)
	farmers: dict[str, dict] = {}
	for i, item in enumerate(raw):
		farmer_id = item.get("farmer_id") if isinstance(item, dict) else None
		farmer_name = item.get("farmer_name") if isinstance(item, dict) else None
		if not isinstance(item, dict) or not isinstance(farmer_id, str | int):
			frappe.throw(_("farmers[{0}] needs a farmer_id.").format(i), frappe.ValidationError)
		farmer_id = str(farmer_id).strip()
		if not farmer_id:
			frappe.throw(_("farmers[{0}] needs a farmer_id.").format(i), frappe.ValidationError)
		if not isinstance(farmer_name, str) or not farmer_name.strip():
			frappe.throw(
				_("farmers[{0}] ({1}) needs a farmer_name.").format(i, farmer_id), frappe.ValidationError
			)
		confirmed = item.get("confirmed_criteria")
		if confirmed is not None and not isinstance(confirmed, str):
			frappe.throw(
				_("farmers[{0}] ({1}): confirmed_criteria must be text.").format(i, farmer_id),
				frappe.ValidationError,
			)
		farmers.setdefault(farmer_id, {"farmer_name": farmer_name.strip(), "confirmed_criteria": confirmed})
	return farmers
