"""v1: Registry intake form by name: render, save one section, finalize.

GET  /api/v1/da-services/registry_intake_form?form_name=livestock
POST /api/v1/da-services/registry_intake_form
     {form_name, submission_id?, section_id, section_register_id, section_payload: [...]}
POST /api/v1/da-services/registry_intake_form/finalize   {form_name, submission_id}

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
	render_intake_form,
	save_intake_section,
)
from da_services.services.utils import StaffAPIError

# StaffAPIError kind -> (HTTP status, error code)
_ERRORS = {
	"config": (500, "REGISTRY_NOT_CONFIGURED"),
	# The registry refused the caller's token: no access to it, not a signed-out session.
	"unauthorized": (403, "REGISTRY_ACCESS_DENIED"),
	"unavailable": (503, "SERVICE_UNAVAILABLE"),
	"rejected": (502, "BAD_GATEWAY"),
}
_MESSAGES = {
	"config": "Registry is not configured.",
	"unauthorized": "Registry access is not there. Contact Admin.",
	"unavailable": "Registry is unavailable. Try again shortly.",
	"rejected": "Registry could not complete the request.",
}


def _registry_error(exc: StaffAPIError):
	"""The error answer for a failed registry call: a stable message and status per kind.

	A refusal the registry explained (its validation of the rows sent) also carries that
	explanation as ``details.registry_message``, for the user to correct the form.
	"""
	kind = exc.kind if exc.kind in _ERRORS else "rejected"
	status, code = _ERRORS[kind]
	# The message can name internal hosts and Settings fields; log it, return a stable one.
	frappe.log_error(title="Registry intake form failed", message=f"{exc.kind}: {exc}")
	frappe.response["http_status_code"] = status
	details = (
		{"registry_message": exc.registry_message} if kind == "rejected" and exc.registry_message else None
	)
	return error_response(str(_(_MESSAGES[kind])), code, details=details)


@route("/registry_intake_form", methods=("GET",), summary="Registry intake form by form_name")
@frappe.whitelist()
@handle_api_errors
def get_registry_intake_form(**kwargs):
	"""Query ``form_name`` (``livestock``) selects the registry form configured in Settings."""
	query = request_fields(kwargs, "form_name")
	try:
		data = render_intake_form(query.get("form_name"))
	except StaffAPIError as exc:
		return _registry_error(exc)
	return success_response(data=data)


@route("/registry_intake_form", methods=("POST",), summary="Save one section of a registry intake form")
@frappe.whitelist(methods=["POST"])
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
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def finalize_registry_intake(**kwargs):
	"""Send the draft for approval: ``{form_name, submission_id}``."""
	body = request_fields(kwargs, "form_name", "submission_id")
	try:
		data = finalize_intake_submission(body.get("form_name"), submission_id=body.get("submission_id"))
	except StaffAPIError as exc:
		return _registry_error(exc)
	return success_response(data=data)
