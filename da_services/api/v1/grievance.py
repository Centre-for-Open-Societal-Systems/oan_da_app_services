"""v1 Grievance API: thin proxy to OAN Grievance Service.

Auth is the caller's FE bearer, forwarded upstream. Role, permission, and row
scope are owned by the Grievance Service (and Frappe session for being logged
in). This module does not hard-code roles or geography filters.

If the upstream is down the caller gets a 503. Offline queue / retry is not
finalized yet (see ``integrations.grievance.queue``).

Create may include evidence in the same request (multipart ``files`` / ``file``), matching
the Grievance Service portal. After filing:

POST /api/v1/da-services/grievances/<ticket_id>/attachments                       upload
GET  /api/v1/da-services/grievances/<ticket_id>/attachments                       list
GET  /api/v1/da-services/grievances/<ticket_id>/attachments/<attachment_id>/view  open / download
"""

from __future__ import annotations

import uuid

import frappe
from frappe import _
from frappe.utils import cint
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response
from werkzeug.wrappers import Response

from da_services.integrations.grievance.client import (
	GrievanceNotFound,
	GrievanceRejected,
	GrievanceServiceError,
	GrievanceServiceUnavailable,
	get_client,
)
from da_services.integrations.grievance.queue import retry_failed
from da_services.integrations.grievance.schemas import EvidenceFile, GrievanceSubmission
from da_services.services import grievance_evidence

grievance_route = prefixed("/api/v1/da-services")

_UNAVAILABLE_MSG = _("Grievance Service is currently unavailable. Try again shortly.")
_UPSTREAM_MSG = _("Grievance Service could not complete the request. Try again shortly.")

# Filters for fields the list itself returns: status, category, location,
# and the created_at window. search matches subject, ticket, and complainant name.
_LIST_FILTERS = (
	"status",
	"category",
	"location",
	"from_date",
	"to_date",
	"search",
)


def _upstream_error() -> dict:
	"""Log an upstream fault and return a stable envelope. The client never sees the cause."""
	frappe.log_error(title="Grievance Service request failed", message=frappe.get_traceback())
	frappe.response["http_status_code"] = 502
	return error_response(str(_UPSTREAM_MSG), "BAD_GATEWAY")


@grievance_route("/grievances", methods=("GET",), summary="List grievances")
@frappe.whitelist()
@handle_api_errors
def list_grievances():
	page = int(frappe.form_dict.get("page", 1) or 1)
	page_size = int(frappe.form_dict.get("page_size", 10) or 10)

	kwargs: dict = {"page": page, "page_size": page_size}
	for name in _LIST_FILTERS:
		value = frappe.form_dict.get(name)
		if value is None or value == "":
			continue
		kwargs[name] = value

	try:
		client = get_client()
		items, total = client.list_grievances(**kwargs)
		return success_response(
			data=[g.to_dict() for g in items],
			meta={"page": page, "page_size": page_size, "total": total},
		)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route("/grievances", methods=("POST",), summary="Submit a new grievance")
@frappe.whitelist()
@handle_api_errors
def submit_grievance():
	"""File a grievance. JSON when there are no files; multipart when evidence is included.

	multipart/form-data uses the same field names as the JSON body, plus one or more
	files under ``files`` (``file`` is accepted too). Upstream owns MIME/size/count rules
	(JPG, PNG, PDF, MP3). A refused file aborts the whole create.
	"""
	uploads = [u for key in ("files", "file") for u in frappe.request.files.getlist(key)]
	files = [EvidenceFile(u.filename, u.read(), u.mimetype) for u in uploads]
	body = dict(frappe.form_dict) if files else (frappe.request.get_json(silent=True) or {})

	subject = (body.get("subject") or "").strip()
	description = (body.get("description") or "").strip()
	category = (body.get("category") or "").strip()
	subcategory = (body.get("subcategory") or "").strip()
	raised_for = (body.get("raised_for") or "Self").strip() or "Self"
	farmer_id = (body.get("farmer_id") or "").strip() or None
	client_op_id = (body.get("client_op_id") or "").strip() or None
	submitter_name = (body.get("submitter_name") or "").strip() or None
	contact_mobile = (body.get("contact_mobile") or "").strip() or None
	administrative_area = (body.get("administrative_area") or "").strip() or None
	administrative_unit = (body.get("administrative_unit") or "").strip() or None
	service_category = (body.get("service_category") or "").strip() or None
	grievance_type = (body.get("grievance_type") or "").strip() or None
	desired_outcome = (body.get("desired_outcome") or "").strip() or None
	submitter_type = (body.get("submitter_type") or "").strip() or "Individual Farmer"
	consent_given = body.get("consent_given", 1) not in (0, "0", False, "false")
	is_anonymous = body.get("is_anonymous") in (1, "1", True, "true")

	if not subject:
		frappe.throw(_("Subject is required."), frappe.ValidationError)

	if raised_for == "Farmer" and not farmer_id:
		frappe.throw(_("farmer_id is required when raised_for is Farmer."), frappe.ValidationError)

	# Local display / submitter_name fallback only — not sent as complainant_id upstream.
	# Identity and authorization are the FE bearer on the Grievance Service.
	user = frappe.session.user
	session_name = frappe.get_value("User", user, "full_name") or user

	submission = GrievanceSubmission(
		complainant_id=user,
		complainant_name=session_name,
		complainant_role="",
		category=category,
		subcategory=subcategory,
		subject=subject,
		description=description,
		raised_for=raised_for,
		farmer_id=farmer_id,
		files=files,
		client_submission_uuid=client_op_id or str(uuid.uuid4()),
		submitter_type=submitter_type,
		submitter_name=submitter_name or session_name,
		contact_mobile=contact_mobile,
		administrative_area=administrative_area,
		administrative_unit=administrative_unit,
		service_category=service_category,
		grievance_type=grievance_type,
		desired_outcome=desired_outcome,
		is_anonymous=is_anonymous,
		consent_given=consent_given,
	)

	try:
		client = get_client()
		result = client.submit_grievance(submission)
		frappe.response["http_status_code"] = 201
		return success_response(
			data={
				"ticket_id": result.ticket_id,
				"ticket_number": result.ticket_number or result.ticket_id,
				"sync_state": "synced",
				"message": result.message,
				"attachments": result.attachments,
			},
		)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route("/grievances/summary", methods=("GET",), summary="Grievance status summary")
@frappe.whitelist()
@handle_api_errors
def get_grievance_summary():
	"""KPI cards from the Grievance Service, passed through on success."""
	try:
		client = get_client()
		return success_response(data=client.get_summary())
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route("/grievances/<ticket_id>", methods=("GET",), summary="Get grievance detail")
@frappe.whitelist()
@handle_api_errors
def get_grievance(ticket_id: str):
	try:
		client = get_client()
		detail = client.get_grievance(ticket_id)
		return success_response(data=detail.to_dict())
	except GrievanceNotFound:
		frappe.throw(_("Grievance {0} not found.").format(ticket_id), frappe.DoesNotExistError)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route("/grievances/<ticket_id>/timeline", methods=("GET",), summary="Get grievance timeline")
@frappe.whitelist()
@handle_api_errors
def get_timeline(ticket_id: str):
	try:
		client = get_client()
		entries = client.get_timeline(ticket_id)
		return success_response(data=entries)
	except GrievanceNotFound:
		frappe.throw(_("Grievance {0} not found.").format(ticket_id), frappe.DoesNotExistError)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route(
	"/grievances/options", methods=("GET",), allow_guest=False, summary="Get grievance form options"
)
@frappe.whitelist()
@handle_api_errors
def get_options():
	params = {}
	for name in (
		"service_category",
		"category",
		"department",
		"administrative_area",
		"search_country",
		"country",
		"include_phone_extensions",
	):
		value = frappe.form_dict.get(name)
		if value is None or value == "":
			continue
		params[name] = value

	try:
		client = get_client()
		options = client.get_options(**params)
		return success_response(data=options)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route("/grievances/sync/retry", methods=("POST",), summary="Retry failed integration events")
@frappe.whitelist()
@handle_api_errors
def retry_sync():
	body = frappe.request.get_json(silent=True) or {}
	event_name = body.get("event_name")

	retried = retry_failed(event_name)
	return success_response(
		data={"retried": retried, "count": len(retried)},
	)


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------


@grievance_route(
	"/grievances/<ticket_id>/attachments",
	methods=("POST",),
	summary="Upload evidence documents for a grievance",
)
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def upload_attachments(ticket_id: str):
	"""Attach evidence to a filed grievance.

	multipart/form-data:
	    files          one or more files (the key ``file`` is accepted too)
	    document_type  optional label, for example "Receipt" or "Photo"

	The Grievance Service owns the rules and its refusal comes back as a 400 with its
	message: JPG, PNG, PDF or MP3, 10 MB a file, 10 files a grievance in total. One
	request is all or nothing. Each stored file is scan_status "Pending" until the
	service's virus scan finishes.

	Returns 201: {"data": [{"attachment_id", "file_name", "mime_type", "size_bytes",
	"document_type", "scan_status", "scanned_at", "uploaded_at", "timeline_entry"}]}
	"""
	uploads = [u for key in ("files", "file") for u in frappe.request.files.getlist(key)]
	if not uploads:
		frappe.throw(_("files is required (multipart/form-data)."), frappe.ValidationError)
	files = [EvidenceFile(u.filename, u.read(), u.mimetype) for u in uploads]

	try:
		rows = get_client().upload_attachments(
			ticket_id, files, document_type=frappe.form_dict.get("document_type") or None
		)
	except GrievanceNotFound:
		frappe.throw(_("Grievance {0} not found.").format(ticket_id), frappe.DoesNotExistError)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()

	frappe.response["http_status_code"] = 201
	return success_response(data=rows)


@grievance_route(
	"/grievances/<ticket_id>/attachments",
	methods=("GET",),
	summary="List the evidence documents of a grievance",
)
@frappe.whitelist()
@handle_api_errors
def list_attachments(ticket_id: str):
	"""Evidence on a grievance, oldest first, each with its scan_status (Pending, Clean, Infected)."""
	try:
		return success_response(data=get_client().list_attachments(ticket_id))
	except GrievanceNotFound:
		frappe.throw(_("Grievance {0} not found.").format(ticket_id), frappe.DoesNotExistError)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route(
	"/grievances/<ticket_id>/attachments/<attachment_id>/view",
	methods=("GET",),
	summary="Open or download one evidence document",
)
@frappe.whitelist()
@handle_api_errors
def view_attachment(ticket_id: str, attachment_id: str):
	"""The file itself, not JSON. Inline by default; ``?download=1`` for Save As.

	404 when the attachment is not on this ticket. The Grievance Service refuses a file
	whose virus scan is not Clean; that comes back as a 400 with its message.
	"""
	try:
		row, content = grievance_evidence.read_attachment(ticket_id, attachment_id)
	except GrievanceNotFound:
		frappe.throw(_("Grievance {0} not found.").format(ticket_id), frappe.DoesNotExistError)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()

	response = Response(content, mimetype=row["mime_type"])
	disposition = "attachment" if cint(frappe.form_dict.get("download")) else "inline"
	response.headers.add("Content-Disposition", disposition, filename=row["file_name"])
	response.headers["Cache-Control"] = "private, no-store"
	response.headers["X-Content-Type-Options"] = "nosniff"
	# Tells handle_api_errors to hand the Response back as it is, not inside the JSON envelope.
	frappe.response["type"] = "download"
	return response
