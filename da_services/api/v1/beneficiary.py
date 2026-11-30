"""v1: Beneficiary Segment list / create / update and Farmer Beneficiary get / create.

GET   /api/v1/da-services/beneficiary-segments?search=&limit=100&start=0&get_count=&include_inactive=
POST  /api/v1/da-services/beneficiary-segments        {"title", "short_desc"?, "long_desc"?, "is_active"?}
PATCH /api/v1/da-services/beneficiary-segments/{id}   any of {"title", "short_desc", "long_desc", "is_active"}

The list returns the active (``is_active = 1``) Beneficiary Segment rows, newest first. ``search`` matches title or
short description. ``get_count=true`` adds each segment's Farmer Beneficiary count. ``include_inactive=true`` adds the
switched-off segments and ``is_active`` to each row, for an administrator only.

Creating and changing a segment is for an administrator (OAN Administrator / System Manager).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import request_fields, truthy
from da_services.services.da_service import ADMIN_ROLES
from da_services.utils.permissions import require_permission

DOCTYPE = "Beneficiary Segment"
FIELDS = ["name", "title", "short_desc", "long_desc"]
# What a create / update body may carry.
SEGMENT_INPUT = ("title", "short_desc", "long_desc", "is_active")
# Title and Short Description are Frappe "Data" fields.
SEGMENT_TEXT_MAX = 140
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
	``include_inactive`` (true / 1: an administrator also gets the inactive segments, and
	``is_active`` on each row; ignored for everyone else).

	Returns:
	    {
	        "success": true,
	        "data": [{"name", "title", "short_desc", "long_desc", "is_active"?, "farmer_beneficiary_count"?}],
	        "meta": {"total", "limit", "start", "search", "get_count", "include_inactive"}
	    }
	"""

	search = (search or frappe.form_dict.get("search") or "").strip()[:80]
	get_count = truthy(get_count if get_count is not None else frappe.form_dict.get("get_count"))
	# Inactive segments are shown to an administrator only: they manage them, nobody else can use them.
	if include_inactive is None:
		include_inactive = frappe.form_dict.get("include_inactive")
	include_inactive = truthy(include_inactive) and _is_segment_admin()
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


def _is_segment_admin(user: str | None = None) -> bool:
	"""Whether the user manages Beneficiary Segments: Administrator, OAN Administrator or System Manager."""
	user = user or frappe.session.user
	return user == "Administrator" or bool(set(frappe.get_roles(user)) & ADMIN_ROLES)


def _require_segment_admin(ptype: str) -> None:
	"""DocType permission first (audited when denied), then the administrator role: the DocType also
	lets a Supervisor write, and segments are managed centrally."""
	require_permission(DOCTYPE, ptype)
	if not _is_segment_admin():
		frappe.throw(
			_("Only an administrator can create or change Beneficiary Segments."), frappe.PermissionError
		)


def _segment_text(body: dict, key: str, max_len: int | None = None) -> str | None:
	"""A text field of the body, stripped; None when it was not sent."""
	value = body.get(key)
	if value is None:
		return None
	if isinstance(value, bool) or not isinstance(value, str | int | float):
		frappe.throw(_("{0} must be text.").format(key), frappe.ValidationError)
	text = str(value).strip()
	if max_len and len(text) > max_len:
		frappe.throw(_("{0} can be at most {1} characters.").format(key, max_len), frappe.ValidationError)
	return text


def _segment_flag(value) -> int:
	"""``is_active`` as 1 / 0 from a JSON boolean, a number or a form string."""
	if isinstance(value, bool):
		return int(value)
	text = str(value).strip().lower()
	if text in ("1", "true", "yes", "on"):
		return 1
	if text in ("0", "false", "no", "off"):
		return 0
	frappe.throw(_("is_active must be true or false."), frappe.ValidationError)


def _require_unique_title(title: str, *, other_than: str | None = None) -> None:
	"""Title is unique on the DocType; say so in words before the database refuses the row."""
	filters = {"title": title}
	if other_than:
		filters["name"] = ["!=", other_than]
	if frappe.db.exists(DOCTYPE, filters):
		frappe.throw(
			_("A Beneficiary Segment titled {0} already exists.").format(title), frappe.ValidationError
		)


def _segment_row(doc) -> dict:
	return {**{f: doc.get(f) for f in FIELDS}, "is_active": cint(doc.get("is_active"))}


@route("/beneficiary-segments", methods=("POST",), status=201, summary="Create a beneficiary segment")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def create_beneficiary_segment(**kwargs):
	"""Body: {"title" (required, unique, at most 140 characters), "short_desc" (at most 140),
	"long_desc", "is_active" (default true)}. Administrator only. The id ("BS-00001") is set here.

	Returns:
	    {"success": true, "data": {"name", "title", "short_desc", "long_desc", "is_active"}}
	"""
	_require_segment_admin("create")
	b = request_fields(kwargs, *SEGMENT_INPUT)
	title = _segment_text(b, "title", SEGMENT_TEXT_MAX)
	if not title:
		frappe.throw(_("title is required."), frappe.ValidationError)
	_require_unique_title(title)
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"title": title,
			"short_desc": _segment_text(b, "short_desc", SEGMENT_TEXT_MAX) or "",
			"long_desc": _segment_text(b, "long_desc") or "",
			"is_active": 1 if b.get("is_active") is None else _segment_flag(b.get("is_active")),
		}
	)
	doc.insert()  # DocType permissions apply
	return success_response(data=_segment_row(doc), message=_("Beneficiary Segment created"))


@route("/beneficiary-segments/<segment_id>", methods=("PATCH",), summary="Update a beneficiary segment")
@frappe.whitelist(methods=["PATCH", "POST"])
@handle_api_errors
def update_beneficiary_segment(segment_id: str, **kwargs):
	"""Body: any of {"title", "short_desc", "long_desc", "is_active"}; only what is sent changes, and
	a description sent as "" is cleared. Administrator only. ``{"is_active": false}`` switches the
	segment off: it leaves the active list, its Farmer Beneficiaries stay as they are.

	Returns:
	    {"success": true, "data": {"name", "title", "short_desc", "long_desc", "is_active"}}
	"""
	_require_segment_admin("write")
	segment_id = (segment_id or "").strip()
	if not segment_id or not frappe.db.exists(DOCTYPE, segment_id):
		frappe.throw(
			_("Beneficiary Segment {0} does not exist.").format(segment_id), frappe.DoesNotExistError
		)
	b = request_fields(kwargs, *SEGMENT_INPUT)
	changes = {}
	title = _segment_text(b, "title", SEGMENT_TEXT_MAX)
	if title is not None:
		if not title:
			frappe.throw(_("title cannot be empty."), frappe.ValidationError)
		_require_unique_title(title, other_than=segment_id)
		changes["title"] = title
	short_desc = _segment_text(b, "short_desc", SEGMENT_TEXT_MAX)
	if short_desc is not None:
		changes["short_desc"] = short_desc
	long_desc = _segment_text(b, "long_desc")
	if long_desc is not None:
		changes["long_desc"] = long_desc
	if b.get("is_active") is not None:
		changes["is_active"] = _segment_flag(b.get("is_active"))
	if not changes:
		frappe.throw(_("Send at least one of: {0}.").format(", ".join(SEGMENT_INPUT)), frappe.ValidationError)
	doc = frappe.get_doc(DOCTYPE, segment_id)
	doc.update(changes)
	doc.save()  # DocType permissions apply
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
#      {"farmer_ids": [...], "region", "zone", "woreda", "kebele", "beneficiary_segment"}
#
# Frappe's DocType permissions decide who may read and create.
# ---------------------------------------------------------------------------

FB_DOCTYPE = "Farmer Beneficiary"
FB_FIELDS = [
	"name",
	"user",
	"farmer_id",
	"region",
	"zone",
	"woreda",
	"kebele",
	"beneficiary_segment",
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
	        "data": [{"name", "user", "farmer_id", "region", "zone", "woreda", "kebele",
	                  "beneficiary_segment", "creation", "modified"}],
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
	"""Body: {"farmer_ids": ["FR-1", "FR-2", ...], "region", "zone", "woreda", "kebele",
	"beneficiary_segment"}, all required. One Farmer Beneficiary is created per farmer id, all
	with the same segment and location; ``user`` is the caller.

	- ``farmer_ids`` is a list (or a JSON list string) of 1-500 ids; blanks and repeats are dropped.
	- The segment must be active.
	- A farmer already in the segment is skipped and listed in ``skipped``.
	- Any other failure (validation, permission, bad link) creates nothing.

	Returns:
	    {
	        "success": true,
	        "data": {"created": [{"name", "user", "farmer_id", ...}], "skipped": ["FR-1", ...]},
	        "meta": {"requested", "created", "skipped"}
	    }
	"""
	b = request_fields(kwargs, "farmer_ids", *FB_SHARED, json_keys=("farmer_ids",))
	values = {k: str(b.get(k) or "").strip() for k in FB_SHARED}
	farmer_ids = _farmer_ids(b.get("farmer_ids"))
	missing = (["farmer_ids"] if not farmer_ids else []) + [k for k, v in values.items() if not v]
	if missing:
		frappe.throw(_("Missing required fields: {0}.").format(", ".join(missing)), frappe.ValidationError)
	if len(farmer_ids) > MAX_BULK:
		frappe.throw(
			_("At most {0} farmer_ids can be sent at once.").format(MAX_BULK), frappe.ValidationError
		)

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
			{"doctype": FB_DOCTYPE, "user": frappe.session.user, "farmer_id": farmer_id, **values}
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


def _farmer_ids(raw) -> list[str]:
	"""``farmer_ids`` as a list of unique, non-blank ids in the order sent."""
	if raw in (None, ""):
		return []
	if not isinstance(raw, list | tuple):
		frappe.throw(_("farmer_ids must be a list of farmer ids."), frappe.ValidationError)
	ids = []
	for item in raw:
		if not isinstance(item, str | int):
			frappe.throw(_("farmer_ids must be a list of farmer ids."), frappe.ValidationError)
		farmer_id = str(item).strip()
		if farmer_id and farmer_id not in ids:
			ids.append(farmer_id)
	return ids
