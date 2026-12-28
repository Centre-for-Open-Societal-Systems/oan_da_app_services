"""v1: Registry intake form by name: render, save one section, finalize.

GET  /api/v1/da-services/registry_intake_form?form_name=livestock|cropsown&form_id=<uuid>
POST /api/v1/da-services/registry_intake_form
     {form_name, form_id, submission_id?, section_id, section_register_id, section_payload: [...]}
POST /api/v1/da-services/registry_intake_form/finalize   {form_name, submission_id}
GET  /api/v1/da-services/get_all_intake_forms?form_name=livestock|cropsown
GET  /api/v1/da-services/registry_intake_form/search?form_name=&search_text=
GET  /api/v1/da-services/registry_intake_form/section_records?form_name=&record_id=&section_register_id=

Each call is one staff call with the host and ``register_id`` from DA Services Settings
and the ``form_id`` the caller sends. Render returns the staff ``render_intake_form`` payload
under ``intake_form``, with its code-list sources (``"service": "attributes"``)
pointed at ``get_master_data``; save and finalize return the staff payload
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
	FORMS,
	finalize_intake_submission,
	list_intake_forms,
	render_intake_form,
	save_intake_section,
	search_register,
	section_records,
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

# What each route was doing, in the user's words: "... so we could not {what}."
_WHAT = {
	"list": "load the survey forms",
	"open": "open this survey form",
	"save": "save this step of the survey",
	"finalize": "send the survey for approval",
	"search": "look up the farmer's earlier records",
	"records": "load the farmer's earlier records",
}

# Per kind; {registry} is the registry's name ("Livestock Registry"), {what} from _WHAT.
_MESSAGES = {
	"config": "The {registry} is not set up in DA Services yet, so we could not {what}. "
	"Please contact your administrator.",
	"unauthorized": "Your account does not have access to the {registry}, so we could not {what}. "
	"Please contact your administrator.",
	"unavailable": "The {registry} could not be reached, so we could not {what}. "
	"Please try again in a few minutes.",
	"rejected": "The {registry} could not {what} and did not say why. "
	"Please try again; if it keeps failing, contact support.",
}

# The registry refused and said why ({reason}): by route, else the default.
_REFUSED = {
	"save": "The {registry} did not accept this step: {reason}. Please correct it and submit again.",
	"finalize": "The {registry} did not accept the survey for approval: {reason}. "
	"Please correct it and submit again.",
}
_REFUSED_DEFAULT = "The {registry} could not {what}: {reason}."


def _registry_name(form_name) -> str:
	form = FORMS.get(form_name.strip().lower()) if isinstance(form_name, str) else None
	return form.label if form else "registry"


def _registry_error(exc: StaffAPIError, action: str, form_name=None):
	"""The error answer for a failed registry call, written for the user.

	It names the registry and what the call was doing (``action``, a key of ``_WHAT``), and says
	what to do next. When the registry refused and gave a reason, the reason is in the message and
	in ``details.registry_message``. The exception text can name internal hosts and Settings
	fields: it is logged, never returned.
	"""
	kind = exc.kind if exc.kind in _ERRORS else "rejected"
	status, code = _ERRORS[kind]
	frappe.log_error(title="Registry intake form failed", message=f"{action} {exc.kind}: {exc}")
	reason = getattr(exc, "registry_message", None) if kind == "rejected" else None
	words = {"registry": _registry_name(form_name), "what": _WHAT[action]}
	if reason:
		template = _REFUSED.get(action, _REFUSED_DEFAULT)
		message = _(template).format(reason=reason.rstrip("."), **words)
	else:
		message = _(_MESSAGES[kind]).format(**words)
	frappe.response["http_status_code"] = status
	return error_response(str(message), code, details={"registry_message": reason} if reason else None)


@route(
	"/get_all_intake_forms",
	methods=("GET",),
	summary="Intake forms of a registry (livestock or cropsown)",
)
@frappe.whitelist()
@handle_api_errors
def get_all_intake_forms(**kwargs):
	"""Query ``form_name`` (``livestock`` or ``cropsown``). Returns the registry's
	``get_all_intake_forms`` payload for the Settings ``register_id``, unchanged."""
	query = request_fields(kwargs, "form_name")
	try:
		data = list_intake_forms(query.get("form_name"))
	except StaffAPIError as exc:
		return _registry_error(exc, "list", query.get("form_name"))
	return success_response(data=data)


@route("/registry_intake_form", methods=("GET",), summary="Registry intake form by form_name")
@frappe.whitelist()
@handle_api_errors
def get_registry_intake_form(**kwargs):
	"""Query ``form_name`` (``livestock`` or ``cropsown``) picks the registry configured in Settings;
	``form_id`` is the registry's intake form to render."""
	query = request_fields(kwargs, "form_name", "form_id")
	try:
		data = render_intake_form(query.get("form_name"), query.get("form_id"))
	except StaffAPIError as exc:
		return _registry_error(exc, "open", query.get("form_name"))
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
		"form_id",
		"submission_id",
		"section_id",
		"section_register_id",
		"section_payload",
		json_keys=("section_payload",),
	)
	try:
		data = save_intake_section(
			body.get("form_name"),
			form_id=body.get("form_id"),
			submission_id=body.get("submission_id") or None,
			section_id=body.get("section_id"),
			section_register_id=body.get("section_register_id"),
			section_payload=body.get("section_payload"),
		)
	except StaffAPIError as exc:
		return _registry_error(exc, "save", body.get("form_name"))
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
		return _registry_error(exc, "finalize", body.get("form_name"))
	return success_response(data=data)


@route(
	"/registry_intake_form/search",
	methods=("GET",),
	summary="Search the register of a registry intake form",
)
@frappe.whitelist()
@handle_api_errors
def search_registry_intake_records(**kwargs):
	"""Query ``form_name`` and ``search_text`` (a Farmer ID, a FAN): the records of the registry's
	Settings register it finds, as the staff ``search_in_a_register`` sends them (first 50). A
	later form of a survey reads the farmer's earlier records with it (the plans a cultivation is for).
	"""
	query = request_fields(kwargs, "form_name", "search_text")
	try:
		data = search_register(query.get("form_name"), query.get("search_text"))
	except StaffAPIError as exc:
		return _registry_error(exc, "search", query.get("form_name"))
	return success_response(data=data)


@route(
	"/registry_intake_form/section_records",
	methods=("GET",),
	summary="Rows one record of a registry intake form has on a register",
)
@frappe.whitelist()
@handle_api_errors
def get_registry_intake_section_records(**kwargs):
	"""Query ``form_name``, ``record_id`` (a record of ``/registry_intake_form/search``) and
	``section_register_id``: the record's own row when that is the form's register, else its rows
	of that list section, as the staff ``get_section_records`` sends them."""
	query = request_fields(kwargs, "form_name", "record_id", "section_register_id")
	try:
		data = section_records(
			query.get("form_name"),
			record_id=query.get("record_id"),
			section_register_id=query.get("section_register_id"),
		)
	except StaffAPIError as exc:
		return _registry_error(exc, "records", query.get("form_name"))
	return success_response(data=data)
