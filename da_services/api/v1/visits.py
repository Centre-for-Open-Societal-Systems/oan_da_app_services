"""v1 visits: plan, list, detail, reschedule, cancel (docs/api-da-screens.md 2.7, 2.8; DA-43).

POST /api/v1/da-services/visits                      plan a visit (201)
GET  /api/v1/da-services/visits?date|from&to&status&farmer_id&da_id&limit&start
GET  /api/v1/da-services/visits/summary?date|from_date&to_date&status&farmer_id&da_id&…
GET  /api/v1/da-services/visits/<visit_id>           one visit + status timeline
POST /api/v1/da-services/visits/<visit_id>/reschedule {scheduled_date, scheduled_time, reason}
POST /api/v1/da-services/visits/<visit_id>/cancel     {reason}

DA-44 (outcome and activity report):

POST /api/v1/da-services/visits/<visit_id>/start       {arrived_at, gps {lat, lng, accuracy_m}, farmer_present, client_op_id}
POST /api/v1/da-services/visits/<visit_id>/submit      {purpose, farmer_response, observed, advice_given,
                                                        inputs_actions, next_action {type, note, date, time},
                                                        advisory_qa[], client_op_id}
                                                        -> visit + follow_up_skipped (open-visit conflict or null)
POST /api/v1/da-services/visits/<visit_id>/attachments multipart: file + kind, lat, lng, captured_at, content_hash
GET  /api/v1/da-services/visits/<visit_id>/attachments list evidence (id, name, file s3://, view_url)
GET  /api/v1/da-services/visits/<visit_id>/attachments/<attachment_name>/view[?download=1]
GET  /api/v1/da-services/reports/activity?week=2026-W42[&da_id=]

The plan body accepts either a single visit object, or a list under `visits`
(1-5 items) for batch plan on the same route. Each item requires `scheduled_date` +
`scheduled_time`, `visit_type`, `duration_min` and the four geo codes
(`region_code`, `zone_code`, `woreda_code`, `kebele_code`); `plot_ref` is optional.
An open visit covering the same specialization is a 409 conflict, checked on the
farmer first, then the plot: without `plot_ref` any open visit of the farmer conflicts;
with `plot_ref`, an open visit on the same plot or one with no plot conflicts. `user` is the DA User Link
(required from the frontend on each item, or once on the envelope). `notify_farmer_sms`
is required (true/false). When true, `farmer_mobile` is required; SMS is queued after
commit via ``oan_messaging_service`` and never blocks this request. `location` comes
from the client (the farmer's parcel, once the Farmer Registry API exists) and is
stored as given.

List mode returns `{ created[], failed[], summary }` with partial success: failures
echo the exact item payload plus the error so the DA can correct and resubmit.

Datetimes: every `*_at` value is site-local time (System Settings time zone, Africa/Addis_Ababa
in production) serialised as ISO 8601 without an offset, the Frappe convention;
`scheduled_date` (YYYY-MM-DD) and `scheduled_time` (HH:MM:SS) are read the same way.
Clients must not apply a UTC offset.

Access and row visibility come from DA Visit DocType permissions, User Permissions,
via Frappe DocType Role permissions + User Permissions (``frappe.get_list`` /
DocType ``insert``). Handlers do not use ``require_roles``, ``ScopeContext``,
custom Visit permission hooks, or service-side permission helpers.
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.utils import cint
from oan_auth_service.api.utils import handle_api_errors, success_response
from werkzeug.wrappers import Response

from da_services.api.router import route
from da_services.services import visits as svc
from da_services.utils.parsers import require_bool
from da_services.utils.ratelimit import rate_limited

_INLINE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "application/pdf"})

PLAN_FIELDS = (
	"farmer_id",
	"farmer_name",
	"scheduled_date",
	"scheduled_time",
	"visit_type",
	"purpose",
	"duration_min",
	"priority",
	"priority_reason",
	"plot_ref",
	"plot_name",
	"region_code",
	"zone_code",
	"woreda_code",
	"kebele_code",
	"location",
	"notify_farmer_sms",
	"farmer_mobile",
	"advisory_qa",
	"user",
	"da_id",
	"client_op_id",
)


def _request_payload(kwargs: dict | None = None) -> dict:
	"""JSON/form body from form_dict (Frappe already parsed it); kwargs for unit tests."""
	data = dict(frappe.form_dict or {})
	if data:
		return data
	request = getattr(frappe.local, "request", None)
	data = dict((request.get_json(silent=True) if request is not None else None) or {})
	if data:
		return data
	return dict(kwargs or {})


def _body(kwargs: dict, *names: str) -> dict:
	"""Request fields by name from the parsed body, else the call's kwargs."""
	data = _request_payload(kwargs)
	out = {n: data.get(n, kwargs.get(n)) for n in names}
	for key in ("location", "advisory_qa", "gps", "next_action"):
		if isinstance(out.get(key), str):
			try:
				out[key] = json.loads(out[key])
			except ValueError:
				frappe.throw(_("{0} must be JSON.").format(key), frappe.ValidationError)
	return out


def _truthy(v) -> bool:
	return str(v).lower() in ("1", "true", "yes", "on")


_TERMINAL = ("Cancelled", "Missed", "Superseded")


def _timeline(visit: dict, meta: dict) -> list[dict]:
	"""Status history for the details modal, from the visit's own timestamps.

	Built from the record rather than Frappe's Version log so it is the same on every
	site (Version rows are skipped in tests and can be pruned).
	"""
	by = svc.assigned_by_from_owner(meta.get("owner"))
	entries = [{"label": "Planned", "by": by, "when": meta.get("creation"), "done": True}]
	if visit.get("farmer_confirmation") == "Confirmed":
		entries.append({"label": "Confirmed", "by": None, "when": None, "done": True})
	if visit.get("started_at"):
		entries.append({"label": "In progress", "by": None, "when": visit["started_at"], "done": True})
	if visit.get("completed_at"):
		entries.append(
			{"label": "Physical Visit Complete", "by": None, "when": visit["completed_at"], "done": True}
		)
	status = visit.get("physical_status")
	if status in _TERMINAL:
		entries.append(
			{"label": status, "by": meta.get("modified_by"), "when": meta.get("modified"), "done": True}
		)
	for e in entries:
		if e["when"] is not None and hasattr(e["when"], "isoformat"):
			e["when"] = e["when"].isoformat()
	return entries


@route("/visits", methods=("POST",), status=201, summary="Plan a visit")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def plan(**kwargs):
	payload = _request_payload(kwargs)
	visits = payload.get("visits")

	if visits is not None:
		if not isinstance(visits, list):
			frappe.throw(_("visits must be a list."), frappe.ValidationError)
		out = svc.plan_visits_batch(
			visits=visits,
			user=(payload.get("user") or "").strip() or None,
			da_id=payload.get("da_id"),
		)
		if not out["created"]:
			frappe.response["http_status_code"] = 400
			return success_response(data=out, message="No visits planned")
		if out["failed"]:
			return success_response(data=out, message="Visits planned with errors")
		return success_response(data=out, message="Visits planned")

	b = _body(kwargs, *PLAN_FIELDS)
	out = svc.plan_visit(
		farmer_id=(b.get("farmer_id") or "").strip(),
		farmer_name=(b.get("farmer_name") or "").strip(),
		scheduled_date=b.get("scheduled_date"),
		scheduled_time=b.get("scheduled_time"),
		visit_type=b.get("visit_type"),
		purpose=b.get("purpose"),
		duration_min=b.get("duration_min"),
		priority=b.get("priority"),
		priority_reason=b.get("priority_reason"),
		plot_ref=b.get("plot_ref"),
		plot_name=b.get("plot_name"),
		region_code=b.get("region_code"),
		zone_code=b.get("zone_code"),
		woreda_code=b.get("woreda_code"),
		kebele_code=b.get("kebele_code"),
		location=b.get("location") or None,
		notify_farmer_sms=require_bool(b.get("notify_farmer_sms"), "notify_farmer_sms"),
		farmer_mobile=(b.get("farmer_mobile") or "").strip() or None,
		advisory_qa=b.get("advisory_qa") or None,
		user=(b.get("user") or "").strip(),
		da_id=b.get("da_id"),
		client_op_id=b.get("client_op_id") or None,
	)
	return success_response(data=out, message="Visit planned")


@route("/visits", methods=("GET",), summary="Visits the caller may see")
@frappe.whitelist()
@handle_api_errors
def list_visits(**kwargs):
	q = _body(
		kwargs,
		"date",
		"from",
		"to",
		"status",
		"farmer_id",
		"da_id",
		"region",
		"zone",
		"woreda",
		"kebele",
		"limit",
		"start",
	)
	limit = int(q.get("limit") or 50)
	start = int(q.get("start") or 0)
	rows, total = svc.list_visits(
		date=q.get("date"),
		from_date=q.get("from"),
		to_date=q.get("to"),
		status=q.get("status"),
		farmer_id=q.get("farmer_id"),
		da_id=q.get("da_id"),
		region=q.get("region"),
		zone=q.get("zone"),
		woreda=q.get("woreda"),
		kebele=q.get("kebele"),
		limit=limit,
		start=start,
	)
	return success_response(data=rows, meta={"total": total, "limit": limit, "start": start})


@route("/visits/summary", methods=("GET",), summary="Visit status counts for the caller's scope")
@frappe.whitelist()
@handle_api_errors
def visit_summary(**kwargs):
	q = _body(
		kwargs,
		"date",
		"from_date",
		"to_date",
		"status",
		"farmer_id",
		"da_id",
		"region",
		"zone",
		"woreda",
		"kebele",
	)
	out = svc.summarize_visits(
		date=q.get("date"),
		from_date=q.get("from_date"),
		to_date=q.get("to_date"),
		status=q.get("status"),
		farmer_id=q.get("farmer_id"),
		da_id=q.get("da_id"),
		region=q.get("region"),
		zone=q.get("zone"),
		woreda=q.get("woreda"),
		kebele=q.get("kebele"),
	)
	return success_response(data=out)


@route("/visits/<visit_id>", methods=("GET",), summary="One visit with its status timeline")
@frappe.whitelist()
@handle_api_errors
def get_visit(visit_id: str):
	out = svc.get_visit(visit_id)
	out["timeline"] = _timeline(
		out,
		{
			"creation": out.get("creation"),
			"owner": frappe.db.get_value("DA Visit", visit_id, "owner"),
			"modified": out.get("modified"),
			"modified_by": out.get("modified_by"),
		},
	)
	return success_response(data=out)


@route("/visits/<visit_id>/reschedule", methods=("POST",), summary="Move a visit to a new time")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def reschedule(visit_id: str, **kwargs):
	b = _body(kwargs, "scheduled_date", "scheduled_time", "reason")
	out = svc.reschedule_visit(
		visit_id,
		scheduled_date=b.get("scheduled_date"),
		scheduled_time=b.get("scheduled_time"),
		reason=b.get("reason"),
	)
	return success_response(data=out, message="Visit rescheduled")


@route("/visits/<visit_id>/cancel", methods=("POST",), summary="Cancel a planned visit")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def cancel(visit_id: str, **kwargs):
	b = _body(kwargs, "reason")
	out = svc.cancel_visit(visit_id, reason=b.get("reason"))
	return success_response(data=out, message="Visit cancelled")


# -- DA-44: check-in, outcome, evidence, weekly report ---------------------------------


@route("/visits/<visit_id>/start", methods=("POST",), summary="Check in at the farm")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def start(visit_id: str, **kwargs):
	b = _body(kwargs, "arrived_at", "gps", "farmer_present", "client_op_id")
	present = True if b.get("farmer_present") is None else _truthy(b.get("farmer_present"))
	out = svc.start_visit(
		visit_id,
		arrived_at=b.get("arrived_at"),
		gps=b.get("gps") or None,
		farmer_present=present,
		client_op_id=b.get("client_op_id") or None,
	)
	return success_response(data=out, message="Visit started")


@route("/visits/<visit_id>/submit", methods=("POST",), summary="Submit the visit outcome")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def submit(visit_id: str, **kwargs):
	b = _body(
		kwargs,
		"purpose",
		"farmer_response",
		"observed",
		"advice_given",
		"inputs_actions",
		"next_action",
		"advisory_qa",
		"client_op_id",
	)
	out = svc.submit_outcome(
		visit_id,
		purpose=b.get("purpose"),
		farmer_response=b.get("farmer_response"),
		observed=b.get("observed"),
		advice_given=b.get("advice_given"),
		inputs_actions=b.get("inputs_actions"),
		next_action=b.get("next_action") or None,
		advisory_qa=b.get("advisory_qa"),
		client_op_id=b.get("client_op_id") or None,
	)
	return success_response(data=out, message="Visit outcome submitted")


@route("/visits/<visit_id>/attachments", methods=("POST",), status=201, summary="Upload geo-tagged evidence")
@frappe.whitelist(methods=["POST"])
@rate_limited(limit=60, seconds=60)  # per user; a DA uploads a handful per visit
@handle_api_errors
def add_attachment(visit_id: str, **kwargs):
	request = getattr(frappe.local, "request", None)
	upload = request.files.get("file") if request is not None and request.files else None
	if upload is None:
		frappe.throw(_("file is required (multipart/form-data)."), frappe.ValidationError)
	form = request.form or {}
	f = {n: form.get(n, kwargs.get(n)) for n in ("kind", "lat", "lng", "captured_at", "content_hash")}
	gps = None
	if f.get("lat") not in (None, "") and f.get("lng") not in (None, ""):
		gps = {"lat": float(f["lat"]), "lng": float(f["lng"])}
	out = svc.add_attachment(
		visit_id,
		content=upload.read(),
		filename=upload.filename,
		kind=f.get("kind") or "Crop",
		gps=gps,
		captured_at=f.get("captured_at"),
		content_hash=f.get("content_hash"),
	)
	return success_response(data=out, message="Evidence stored")


@route("/visits/<visit_id>/attachments", methods=("GET",), summary="List visit evidence")
@frappe.whitelist()
@handle_api_errors
def list_attachments(visit_id: str):
	"""Evidence on a visit, each with id (view path) and name (file name for display)."""
	return success_response(data=svc.list_attachments(visit_id))


@route(
	"/visits/<visit_id>/attachments/<attachment_name>/view",
	methods=("GET",),
	summary="Open or download one visit evidence file",
)
@frappe.whitelist()
def view_attachment(visit_id: str, attachment_name: str):
	"""Stream evidence bytes after Visit DocPerm. Use ?download=1 to force attachment disposition."""
	try:
		return _stream_attachment(visit_id, attachment_name)
	finally:
		# handle_api_errors skips JSON wrapping while type == "download"; clear so later
		# calls in the same process (tests / reused workers) still get the success envelope.
		response = getattr(frappe.local, "response", None)
		if response is not None:
			response.pop("type", None)


@handle_api_errors
def _stream_attachment(visit_id: str, attachment_name: str):
	row, content = svc.read_attachment(visit_id, attachment_name)
	mime_type = svc.evidence_content_type(row.get("file"))
	response = Response(content, mimetype=mime_type)
	disposition = (
		"inline"
		if mime_type in _INLINE_MIME_TYPES and not cint(frappe.form_dict.get("download"))
		else "attachment"
	)
	response.headers.add("Content-Disposition", disposition, filename=svc.evidence_file_name(row.get("file")))
	response.headers["Cache-Control"] = "private, no-store"
	response.headers["X-Content-Type-Options"] = "nosniff"
	frappe.response["type"] = "download"
	return response


@route("/reports/activity", methods=("GET",), summary="Weekly activity report")
@frappe.whitelist()
@rate_limited(limit=120, seconds=60)
@handle_api_errors
def activity_report(**kwargs):
	q = _body(kwargs, "week", "da_id")
	return success_response(data=svc.activity_report(week=q.get("week"), da_id=q.get("da_id")))
