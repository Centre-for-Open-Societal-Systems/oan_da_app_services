"""v1 DA profile and profile change requests (FSD 3.7; docs/api-da-screens.md 2.18).

GET  /api/v1/da-services/profile/my_profile                     the signed-in DA's own profile
GET  /api/v1/da-services/profile/agents/<da_id>                 Supervisor / Executive / Administrator
GET  /api/v1/da-services/profile/documents/<document_id>         ?da_id= (none: own record) -> {url}
GET  /api/v1/da-services/profile/certificates                   ?da_id=
GET  /api/v1/da-services/profile/change-requests/<id>/file      the file a certificate / photo request carries
POST /api/v1/da-services/profile/change-requests                scalar ``changes`` or list/file ``section``
GET  /api/v1/da-services/profile/change-requests                ?status=a,b&da_id=&mine=1&limit=&start=

Omit ``da_id`` for the signed-in DA's own record; with ``da_id``, a Supervisor of that
DA's Woreda asks on their behalf. One request = one section: Contact / Qualifications /
Identity / Location via ``changes``, or Education records / Family members / Certificates /
Photo via ``section`` (+ multipart ``file`` when adding a certificate or photo). Edits are
stored as ``user`` + child ``change_items``. Desk statuses: Pending, Approved, Rejected,
Cancelled. Approvals / site Workflow move status; registry sync after Approved is owned
separately.

Refusals a screen treats differently have their own ``code``: ``OPEN_REQUEST_EXISTS``,
``NOTHING_TO_CHANGE``, and ``VALIDATION_ERROR`` with ``details {field: message}`` when one
field's value is not acceptable.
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


def _read_upload_if_any(field: str = "file") -> tuple[str | None, bytes | None]:
	"""Optional multipart file part; at most a byte over the list/file size limit is read."""
	request = getattr(frappe.local, "request", None)
	upload = request.files.get(field) if request is not None and request.files else None
	if upload is None:
		return None, None
	return upload.filename or "", upload.read(profile_lists.MAX_FILE_BYTES + 1)


def _request_body(**kwargs) -> dict:
	"""JSON body, multipart form fields, or test kwargs — same field names either way."""
	names = (
		"section",
		"changes",
		"action",
		"record_id",
		"member_id",
		"document_id",
		"values",
		"title",
		"issuer",
		"issued_on",
		"expires_on",
		"replaces",
		"reason",
		"client_op_id",
		"da_id",
	)
	b = request_fields(kwargs, *names, json_keys=("changes", "values"))
	form = frappe.form_dict or {}
	for name in names:
		if b.get(name) in (None, "") and name in form:
			b[name] = form.get(name)
	for key in ("changes", "values"):
		raw = b.get(key)
		if isinstance(raw, str):
			if len(raw) > MAX_JSON_FIELD_CHARS:
				frappe.throw(_("{0} is too large.").format(key), frappe.ValidationError)
			try:
				b[key] = json.loads(raw)
			except ValueError:
				frappe.throw(_("{0} must be JSON.").format(key), frappe.ValidationError)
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


@route("/profile/certificates", methods=("GET",), summary="A DA's certificates: verified, pending, rejected")
@frappe.whitelist()
@handle_api_errors
def certificates(**kwargs):
	q = request_fields(kwargs, "da_id")
	return success_response(data=svc.list_certificates(q.get("da_id")))


@route(
	"/profile/change-requests/<request_id>/file",
	methods=("GET",),
	summary="The file a certificate or photo request carries (to look at it before deciding)",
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
	"""Parse the body (and optional multipart file), then hand off to the profile service."""
	b = _request_body(**kwargs)
	filename, content = _read_upload_if_any()
	# Unit tests inject the file as kwargs when there is no real multipart request.
	if filename is None and kwargs.get("filename") is not None:
		filename, content = kwargs.get("filename"), kwargs.get("content")
	out = svc.submit_change_request(
		changes=b.get("changes"),
		section=b.get("section"),
		action=b.get("action"),
		record_id=b.get("record_id"),
		member_id=b.get("member_id"),
		document_id=b.get("document_id"),
		values=b.get("values"),
		title=b.get("title"),
		issuer=b.get("issuer"),
		issued_on=b.get("issued_on"),
		expires_on=b.get("expires_on"),
		replaces=b.get("replaces"),
		filename=filename,
		content=content,
		reason=b.get("reason"),
		client_op_id=b.get("client_op_id"),
		da_id=b.get("da_id"),
	)
	return success_response(data=out, message="Change request submitted")


@route("/profile/change-requests", methods=("GET",), summary="Profile change requests in my scope")
@frappe.whitelist()
@handle_api_errors
def list_requests(**kwargs):
	q = request_fields(kwargs, "status", "da_id", "mine", "limit", "start")
	limit = int(q.get("limit") or 50)
	start = int(q.get("start") or 0)
	rows, total = svc.list_change_requests(
		status=q.get("status"),
		da_id=q.get("da_id"),
		mine=truthy(q.get("mine")),
		limit=limit,
		start=start,
	)
	return success_response(data=rows, meta={"total": total, "limit": limit, "start": start})
