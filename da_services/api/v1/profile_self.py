"""v1 DA profile and profile change requests (FSD 3.7; docs/api-da-screens.md 2.18).

GET  /api/v1/da-services/profile/my_profile                     the signed-in DA's own profile
GET  /api/v1/da-services/profile/agents/<da_id>                 Supervisor / Executive / Administrator
GET  /api/v1/da-services/profile/documents/<document_id>         ?da_id= (none: own record) -> {url}
POST /api/v1/da-services/profile/uploads                        multipart file → registry document_id
GET  /api/v1/da-services/profile/certificates                   ?da_id=
GET  /api/v1/da-services/profile/change-requests/<id>/file      legacy staged file (pre-upload API)
POST /api/v1/da-services/profile/change-requests                changes[{section,action,changes[{property,old,new}]}]
GET  /api/v1/da-services/profile/change-requests                ?status=a,b&user_id=&mine=1&limit=&start=

``user_id`` (Frappe User.name of the DA) is required on submit and stored as PCR ``user``
(``da_id`` via DocType ``fetch_from``). Never inferred from the session. One request may
cover multiple sections: top-level ``changes`` is ``[{section, action, changes}]``; each
group has its own ``action`` and property rows (``old`` / ``new``). Legacy single-section
bodies (top-level ``section`` + ``action`` + flat property ``changes``) still wrap into
one group. Family update/delete use ``property: family`` with ``record_id`` in old/new.
Certificate/photo files go through ``POST /profile/uploads`` first; submit carries
``document_id`` in ``new``. Multiple open PCRs may target the same field. Desk statuses:
Pending, Approved, Rejected, Cancelled. Approvals / site Workflow move status; Approve
pushes every distinct section to the registry before Accepted.

Refusals a screen treats differently have their own ``code``: ``VALIDATION_ERROR`` with
``details {field: message}`` when one field's value is not acceptable.
"""

from __future__ import annotations

import functools
import json

import frappe
from frappe import _
from frappe.utils.response import build_response
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import MAX_JSON_FIELD_CHARS, request_fields, truthy
from da_services.integrations.da_registry.client import DARegistryNotConfigured
from da_services.services import profile as svc
from da_services.services import profile_lists


def coded_refusals(endpoint):
	"""Answer a refusal that has its own code with that code.

	The shared handler derives the code from the HTTP status, so every 400 would read
	VALIDATION_ERROR and a screen could not tell "somebody decided this before you" from
	"this value is not valid". Other errors pass through to the shared handler.
	"""

	@functools.wraps(endpoint)
	def wrapper(*args, **kwargs):
		try:
			return endpoint(*args, **kwargs)
		except frappe.ValidationError as exc:
			code = getattr(exc, "api_code", None)
			if not code:
				raise
			frappe.db.rollback()  # as the shared handler does: nothing of a refused request is kept
			frappe.clear_messages()
			frappe.response["http_status_code"] = 400
			field = getattr(exc, "field", None)
			return error_response(str(exc), code, details={field: str(exc)} if field else None)

	return wrapper


def registry_settings_required(endpoint):
	"""Say that DA Services Settings does not name the DA Registry yet, and which settings
	are empty.

	The shared handler answers every 5xx with "An unexpected error occurred", so a site
	with an empty "DA Registry Tab ID" could not be told apart from a crash. This answers
	500 ``DA_REGISTRY_NOT_CONFIGURED`` with ``details.missing_settings`` (the labels of the
	empty settings, nothing else), and writes the same to the Error Log.
	"""

	@functools.wraps(endpoint)
	def wrapper(*args, **kwargs):
		try:
			return endpoint(*args, **kwargs)
		except DARegistryNotConfigured as exc:
			frappe.db.rollback()
			frappe.clear_messages()
			frappe.log_error(title="DA Registry is not configured", message=str(exc))
			frappe.response["http_status_code"] = 500
			return error_response(
				_("DA Registry is not configured."),
				"DA_REGISTRY_NOT_CONFIGURED",
				details={"missing_settings": exc.missing},
			)

	return wrapper


def _read_upload(field: str = "file") -> tuple[str | None, bytes | None, str | None]:
	"""Multipart file part; at most a byte over the list/file size limit is read."""
	request = getattr(frappe.local, "request", None)
	upload = request.files.get(field) if request is not None and request.files else None
	if upload is None:
		return None, None, None
	content_type = getattr(upload, "content_type", None) or getattr(upload, "mimetype", None)
	return upload.filename or "", upload.read(profile_lists.MAX_FILE_BYTES + 1), content_type


def _submit_body(**kwargs) -> dict:
	"""JSON body or test kwargs for FE-owned change-request submit.

	Reads ``changes`` (required), optional legacy ``section``/``action``, plus
	``reason`` / ``client_op_id`` / ``user_id``.
	"""
	b = request_fields(kwargs, "changes", "reason", "client_op_id", "user_id", "section", "action")
	raw = b.get("changes")
	if isinstance(raw, str):
		if len(raw) > MAX_JSON_FIELD_CHARS:
			frappe.throw(_("changes is too large."), frappe.ValidationError)
		try:
			b["changes"] = json.loads(raw)
		except ValueError:
			frappe.throw(_("changes must be JSON."), frappe.ValidationError)
	return b


@route(
	"/profile/my_profile",
	methods=("GET",),
	summary="The signed-in DA's own profile from the DA Registry, with open change requests",
)
@frappe.whitelist()
@handle_api_errors
@registry_settings_required
def my_profile():
	return success_response(data=svc.my_profile())


@route("/profile/agents/<da_id>", methods=("GET",), summary="A DA's profile and open change requests")
@frappe.whitelist()
@handle_api_errors
def agent_profile(da_id: str):
	return success_response(data=svc.agent_profile(da_id))


@route(
	"/profile/documents/<document_id>",
	methods=("GET",),
	summary="A short-lived link to one of a DA's registry documents (certificate, photo)",
)
@frappe.whitelist()
@handle_api_errors
@registry_settings_required
def document(document_id: str, **kwargs):
	q = request_fields(kwargs, "da_id")
	return success_response(data=svc.document_link(document_id, da_id=q.get("da_id")))


@route(
	"/profile/uploads",
	methods=("POST",),
	status=201,
	summary="Upload a certificate or photo file to the DA Registry document store",
)
@frappe.whitelist(methods=["POST"])
@handle_api_errors
@registry_settings_required
@coded_refusals
def upload_document(**kwargs):
	"""multipart ``file`` → ``{document_id, file_name, url?}`` for a later change request."""
	filename, content, _content_type = _read_upload()
	if filename is None and kwargs.get("filename") is not None:
		filename, content = kwargs.get("filename"), kwargs.get("content")
	if filename is None or content is None:
		frappe.throw(_("file is required (multipart/form-data)."), frappe.ValidationError)
	out = svc.upload_profile_document(filename=filename, content=content)
	return success_response(data=out, message=_("Document uploaded."))


@route("/profile/certificates", methods=("GET",), summary="A DA's certificates: verified, pending, rejected")
@frappe.whitelist()
@handle_api_errors
def certificates(**kwargs):
	q = request_fields(kwargs, "da_id")
	return success_response(data=svc.list_certificates(q.get("da_id")))


@route(
	"/profile/change-requests/<request_id>/file",
	methods=("GET",),
	summary="Legacy staged certificate/photo file on a change request (pre-upload API rows)",
)
@frappe.whitelist()
@handle_api_errors
def request_file(request_id: str):
	"""A raw download, not a JSON envelope (see api/v1/surveys.py export_responses)."""
	filename, content, content_type = svc.request_file(request_id)
	frappe.response["type"] = "download"
	frappe.response["filename"] = filename
	frappe.response["filecontent"] = content
	frappe.response["content_type"] = content_type
	return build_response("download")


@route("/profile/change-requests", methods=("POST",), status=201, summary="Request a profile change")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
@coded_refusals
def submit(**kwargs):
	"""Parse FE-owned JSON body, then hand off to the profile service."""
	b = _submit_body(**kwargs)
	out = svc.submit_change_request(
		section=b.get("section"),
		action=b.get("action"),
		changes=b.get("changes"),
		reason=b.get("reason"),
		client_op_id=b.get("client_op_id"),
		user_id=b.get("user_id"),
	)
	return success_response(data=out, message="Change request submitted")


@route("/profile/change-requests", methods=("GET",), summary="Profile change requests in my scope")
@frappe.whitelist()
@handle_api_errors
def list_requests(**kwargs):
	q = request_fields(kwargs, "status", "user_id", "mine", "limit", "start")
	limit = int(q.get("limit") or 50)
	start = int(q.get("start") or 0)
	rows, total = svc.list_change_requests(
		status=q.get("status"),
		user_id=q.get("user_id"),
		mine=truthy(q.get("mine")),
		limit=limit,
		start=start,
	)
	return success_response(data=rows, meta={"total": total, "limit": limit, "start": start})
