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

Farmer documents (Farmer Profile Documents tab, across all of a farmer's grievances):

GET  /api/v1/da-services/farmers/<farmer_id>/documents                            list
GET  /api/v1/da-services/farmers/<farmer_id>/documents/<attachment_id>/view       open / download

Success responses are the Grievance Service's ``data`` payload as it arrives,
inside the DA success envelope: no field is renamed, dropped, or synthesized.
"""

from __future__ import annotations

import uuid

import frappe
from frappe import _, _lt
from frappe.utils import cint, get_fullname
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response
from werkzeug.wrappers import Response

from da_services.api.v1.common import truthy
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
from da_services.services.utils import SETTINGS_DOCTYPE

grievance_route = prefixed("/api/v1/da-services")

_UNAVAILABLE_MSG = _lt("Grievance Service is currently unavailable. Try again shortly.")
_UPSTREAM_MSG = _lt("Grievance Service could not complete the request. Try again shortly.")

# Filters for fields the list itself returns: status, category, location,
# and the created_at window. search matches subject, ticket, and complainant name.
# sort_by / sort_order go to the Grievance Service as sent; it owns the allowed values and the ordering.
_LIST_FILTERS = (
	"status",
	"category",
	"location",
	"from_date",
	"to_date",
	"search",
	"farmer_id",
	"sort_by",
	"sort_order",
)

# The only filters the farmer documents endpoint accepts upstream.
_FARMER_DOCUMENT_FILTERS = (
	"document_type",
	"scan_status",
	"from_date",
	"to_date",
)


def _upstream_error() -> dict:
	"""Log an upstream fault and return a stable envelope. The client never sees the cause."""
	frappe.log_error(title="Grievance Service request failed", message=frappe.get_traceback())
	frappe.response["http_status_code"] = 502
	return error_response(str(_UPSTREAM_MSG), "BAD_GATEWAY")


_UPLOAD_KEYS = ("files", "file")
_DEFAULT_MAX_FILES = 10
_DEFAULT_MAX_FILE_SIZE_MB = 10


def _read_uploads() -> list[EvidenceFile]:
	"""Evidence parts of the current multipart request, checked against the Settings limits.

	An empty browser file input still sends a part with no filename; it is not a file.
	The Grievance Service still owns file type and the total files on a case.
	"""
	uploads = [
		upload
		for key in _UPLOAD_KEYS
		for upload in frappe.request.files.getlist(key)
		if upload and upload.filename
	]
	if not uploads:
		return []

	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	max_files = cint(settings.get("grievance_max_files")) or _DEFAULT_MAX_FILES
	max_size_mb = cint(settings.get("grievance_max_file_size_mb")) or _DEFAULT_MAX_FILE_SIZE_MB
	max_bytes = max_size_mb * 1024 * 1024

	if len(uploads) > max_files:
		frappe.throw(
			_("At most {0} files may be sent in one request.").format(max_files),
			frappe.ValidationError,
		)

	files = []
	for upload in uploads:
		content = upload.read()
		if len(content) > max_bytes:
			frappe.throw(
				_("{0} is larger than the {1} MB limit for one file.").format(upload.filename, max_size_mb),
				frappe.ValidationError,
			)
		files.append(EvidenceFile(upload.filename, content, upload.mimetype))
	return files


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
		return success_response(data=client.list_grievances(**kwargs))
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route("/grievances", methods=("POST",), summary="Submit a new grievance")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def submit_grievance():
	"""File a grievance. JSON when there are no files; multipart when evidence is included.

	multipart/form-data uses the same field names as the JSON body, plus one or more
	files under ``files`` (``file`` is accepted too). Attaching files requires
	``client_op_id`` so a retry after a timeout cannot file a second ticket; reuse the
	same value on the retry. Local Settings limits bound the request; upstream still
	owns MIME type rules (JPG, PNG, PDF, MP3). A refused file aborts the whole create.
	"""
	body = dict(frappe.form_dict or {})

	subject = (body.get("subject") or "").strip()
	description = (body.get("description") or "").strip()
	category = (body.get("category") or "").strip()
	subcategory = (body.get("subcategory") or "").strip()
	raised_for = (body.get("raised_for") or "").strip() or "Self"
	farmer_id = (body.get("farmer_id") or "").strip() or None
	client_op_id = (body.get("client_op_id") or "").strip() or None
	submitter_name = (body.get("submitter_name") or "").strip() or None
	contact_mobile = (body.get("contact_mobile") or "").strip() or None
	contact_email = (body.get("contact_email") or "").strip() or None
	administrative_area = (body.get("administrative_area") or "").strip() or None
	administrative_unit = (body.get("administrative_unit") or "").strip() or None
	service_category = (body.get("service_category") or "").strip() or None
	grievance_type = (body.get("grievance_type") or "").strip() or None
	desired_outcome = (body.get("desired_outcome") or "").strip() or None
	submitter_type = (body.get("submitter_type") or "").strip()
	# Multipart values are always strings; the shared truthy() reads them, and an
	# absent field keeps its default (consent given, not anonymous).
	consent_raw = body.get("consent_given")
	consent_given = True if consent_raw in (None, "") else truthy(consent_raw)
	anonymous_raw = body.get("is_anonymous")
	is_anonymous = False if anonymous_raw in (None, "") else truthy(anonymous_raw)
	skip_duplicate_raw = body.get("skip_duplicate_check")
	skip_duplicate_check = False if skip_duplicate_raw in (None, "") else truthy(skip_duplicate_raw)

	if not subject:
		frappe.throw(_("Subject is required."), frappe.ValidationError)

	if not submitter_type:
		frappe.throw(_("submitter_type is required."), frappe.ValidationError)

	if raised_for == "Farmer" and not farmer_id:
		frappe.throw(_("farmer_id is required when raised_for is Farmer."), frappe.ValidationError)

	# Scalar rules pass before any file bytes are read into memory.
	files = _read_uploads()
	if files and not client_op_id:
		frappe.throw(
			_("client_op_id is required when attaching evidence. Reuse the same value when retrying."),
			frappe.ValidationError,
		)

	# Local display / submitter_name fallback only — not sent as complainant_id upstream.
	# Identity and authorization are the FE bearer on the Grievance Service.
	user = frappe.session.user
	session_name = get_fullname(user) or user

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
		contact_email=contact_email,
		administrative_area=administrative_area,
		administrative_unit=administrative_unit,
		service_category=service_category,
		grievance_type=grievance_type,
		desired_outcome=desired_outcome,
		is_anonymous=is_anonymous,
		consent_given=consent_given,
		skip_duplicate_check=skip_duplicate_check,
	)

	try:
		client = get_client()
		result = client.submit_grievance(submission)
		frappe.response["http_status_code"] = 201
		return success_response(data=result)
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
		return success_response(data=detail)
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
		return success_response(data=client.get_timeline(ticket_id))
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

	Local Settings limits bound what one request may carry; the Grievance Service owns
	the remaining rules and its refusal comes back as a 400 with its message: JPG, PNG,
	PDF or MP3, and a limit on files per grievance in total. One request is all or
	nothing. Each stored file is scan_status "Pending" until the service's virus scan
	finishes.

	Returns 201 with the Grievance Service's rows as sent (``attachment``,
	``file_name``, ``mime_type``, ``size_bytes``, ``document_type``, ``scan_status``,
	``scanned_at``, ``creation``, ``timeline_entry``).
	"""
	files = _read_uploads()
	if not files:
		frappe.throw(_("files is required (multipart/form-data)."), frappe.ValidationError)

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


# Upstream accepts only these evidence types; anything else is a download, never
# rendered inline on this origin.
_INLINE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "application/pdf", "audio/mpeg"})


def _file_response(row: dict, content: bytes) -> Response:
	"""The file itself, not JSON. Inline by default; ``?download=1`` for Save As."""
	mime_type = row.get("mime_type") or "application/octet-stream"
	response = Response(content, mimetype=mime_type)
	disposition = (
		"inline"
		if mime_type in _INLINE_MIME_TYPES and not cint(frappe.form_dict.get("download"))
		else "attachment"
	)
	response.headers.add("Content-Disposition", disposition, filename=row.get("file_name") or "document")
	response.headers["Cache-Control"] = "private, no-store"
	response.headers["X-Content-Type-Options"] = "nosniff"
	# Tells handle_api_errors to hand the Response back as it is, not inside the JSON envelope.
	frappe.response["type"] = "download"
	return response


@grievance_route(
	"/grievances/<ticket_id>/attachments/<attachment_id>/view",
	methods=("GET",),
	summary="Open or download one evidence document",
)
@frappe.whitelist()
@handle_api_errors
def view_attachment(ticket_id: str, attachment_id: str):
	"""404 when the attachment is not on this ticket. The Grievance Service refuses a file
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

	return _file_response(row, content)


# ---------------------------------------------------------------------------
# Farmer documents (Farmer Profile Documents tab)
# ---------------------------------------------------------------------------


@grievance_route(
	"/farmers/<farmer_id>/documents",
	methods=("GET",),
	summary="List a farmer's documents across all their grievances",
)
@frappe.whitelist()
@handle_api_errors
def list_farmer_documents(farmer_id: str):
	"""Every document on any grievance filed with this farmer_id, newest first.

	The Grievance Service's ``{items, pagination}`` payload is returned as sent.
	A farmer with no documents the caller may see is a 200 with an empty list.
	Only ``page``, ``page_size``, ``document_type``, ``scan_status``, ``from_date``
	and ``to_date`` are forwarded; the service refuses anything else.
	"""
	farmer_id = (farmer_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	page = int(frappe.form_dict.get("page", 1) or 1)
	page_size = int(frappe.form_dict.get("page_size", 20) or 20)

	kwargs: dict = {"page": page, "page_size": page_size}
	for name in _FARMER_DOCUMENT_FILTERS:
		value = frappe.form_dict.get(name)
		if value is None or value == "":
			continue
		kwargs[name] = value

	try:
		return success_response(data=get_client().list_farmer_documents(farmer_id, **kwargs))
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()


@grievance_route(
	"/farmers/<farmer_id>/documents/<attachment_id>/view",
	methods=("GET",),
	summary="Open or download one of a farmer's grievance documents",
)
@frappe.whitelist()
@handle_api_errors
def view_farmer_document(farmer_id: str, attachment_id: str):
	"""404 when the attachment is not one of this farmer's documents. The Grievance
	Service refuses a file whose virus scan is not Clean; that comes back as a 400.

	Membership is checked on the caller's current documents page: pass the same
	``page`` / ``page_size`` as the list call the document was opened from
	(defaults 1 and 20). There is no scan across pages.
	"""
	farmer_id = (farmer_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	page = int(frappe.form_dict.get("page", 1) or 1)
	page_size = int(frappe.form_dict.get("page_size", 20) or 20)
	try:
		row, content = grievance_evidence.read_farmer_attachment(
			farmer_id, attachment_id, page=page, page_size=page_size
		)
	except GrievanceNotFound:
		frappe.throw(_("Document {0} not found.").format(attachment_id), frappe.DoesNotExistError)
	except GrievanceRejected as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except GrievanceServiceUnavailable:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE_MSG), "SERVICE_UNAVAILABLE")
	except GrievanceServiceError:
		return _upstream_error()

	return _file_response(row, content)
