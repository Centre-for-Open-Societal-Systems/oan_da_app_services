"""v1: Registry intake form by name: render, save one section, finalize, read the register.

GET  /api/v1/da-services/registry_intake_form?form_name=livestock
POST /api/v1/da-services/registry_intake_form
     {form_name, submission_id?, section_id, section_register_id, section_payload: [...]}
POST /api/v1/da-services/registry_intake_form/finalize   {form_name, submission_id}
GET  /api/v1/da-services/registry_intake_form/search?form_name=&search_text=
GET  /api/v1/da-services/registry_intake_form/section_records
     ?form_name=&subject_record_id=&section_register_id=

Each call is one staff call with the host, ``register_id`` and ``form_id`` from
DA Services Settings. Render returns the staff ``render_intake_form`` payload
unchanged under ``intake_form``; save and finalize return the staff payload
unchanged. The caller's ``Authorization`` and ``X-CSRF-Token`` are forwarded to
the registry's staff host, which authorizes the user.
"""

from __future__ import annotations

import frappe
from frappe import _
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import request_fields
from da_services.integrations.registry_intake_form import (
	finalize_intake_submission,
	get_section_records,
	render_intake_form,
	save_intake_section,
	search_register,
)
from da_services.services.utils import StaffAPIError

# StaffAPIError kind -> (HTTP status, error code)
_ERRORS = {
	"config": (500, "REGISTRY_NOT_CONFIGURED"),
	"unauthorized": (401, "UNAUTHORIZED"),
	"unavailable": (503, "SERVICE_UNAVAILABLE"),
	"rejected": (502, "BAD_GATEWAY"),
}


def _registry_error(exc: StaffAPIError):
	status, code = _ERRORS.get(exc.kind, _ERRORS["rejected"])
	if status >= 500:
		frappe.log_error(title="Registry intake form failed", message=f"{exc.kind}: {exc}")
	frappe.response["http_status_code"] = status
	message = _("Registry is unavailable. Try again shortly.") if status == 503 else str(exc)
	return error_response(str(message), code)


@route("/registry_intake_form", methods=("GET",), summary="Registry intake form by form_name")
@frappe.whitelist()
@handle_api_errors
def get_registry_intake_form():
	"""Query ``form_name`` (``livestock``) selects the registry form configured in Settings."""
	try:
		data = render_intake_form(frappe.form_dict.get("form_name"))
	except StaffAPIError as exc:
		return _registry_error(exc)
	return success_response(data=data)


@route("/registry_intake_form", methods=("POST",), summary="Save one section of a registry intake form")
@frappe.whitelist()
@handle_api_errors
def save_registry_intake_section(**kwargs):
	"""Save one section into a draft. The first save sends no ``submission_id``; later ones send it.

	A list section's rows carry ``link_internal_record_id``: the ``internal_record_id`` of the
	form's own register row, from the first save's ``section_payloads``.
	"""
	body = request_fields(
		kwargs,
		"form_name",
		"submission_id",
		"section_id",
		"section_register_id",
		"section_payload",
		json_keys=("section_payload",),
	)
	try:
		data = save_intake_section(
			body.get("form_name"),
			submission_id=body.get("submission_id") or None,
			section_id=body.get("section_id"),
			section_register_id=body.get("section_register_id"),
			section_payload=body.get("section_payload"),
		)
	except StaffAPIError as exc:
		return _registry_error(exc)
	return success_response(data=data)


@route(
	"/registry_intake_form/finalize",
	methods=("POST",),
	summary="Finalize a registry intake form submission",
)
@frappe.whitelist()
@handle_api_errors
def finalize_registry_intake(**kwargs):
	"""Send the draft for approval: ``{form_name, submission_id}``."""
	body = request_fields(kwargs, "form_name", "submission_id")
	try:
		data = finalize_intake_submission(body.get("form_name"), submission_id=body.get("submission_id"))
	except StaffAPIError as exc:
		return _registry_error(exc)
	return success_response(data=data)


@route("/registry_intake_form/search", methods=("GET",), summary="Search a registry form's own register")
@frappe.whitelist()
@handle_api_errors
def search_registry_register():
	"""Query ``form_name`` and ``search_text``: the first 100 hits of the form's own register."""
	try:
		rows = search_register(
			frappe.form_dict.get("form_name"), search_text=frappe.form_dict.get("search_text")
		)
	except StaffAPIError as exc:
		return _registry_error(exc)
	return success_response(data=rows)


@route(
	"/registry_intake_form/section_records",
	methods=("GET",),
	summary="Rows of one register record on a register of the form",
)
@frappe.whitelist()
@handle_api_errors
def get_registry_section_records():
	"""Query ``form_name``, ``subject_record_id`` (a search hit's ``internal_record_id``) and
	``section_register_id`` (the register of a section of the rendered form)."""
	try:
		rows = get_section_records(
			frappe.form_dict.get("form_name"),
			subject_record_id=frappe.form_dict.get("subject_record_id"),
			section_register_id=frappe.form_dict.get("section_register_id"),
		)
	except StaffAPIError as exc:
		return _registry_error(exc)
	return success_response(data=rows)
