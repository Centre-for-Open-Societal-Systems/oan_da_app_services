"""Credit pass-through: A2C loan list, full-profile, and lead credit-info.

Forwards the caller's Bearer token upstream and returns A2C's body unchanged.
"""

from __future__ import annotations

import frappe
from frappe import _, _lt
from frappe.utils import cint
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.api.router import route
from da_services.integrations.a2c import A2CError, get_a2c_client

UNAVAILABLE_MESSAGE = _lt("Access to Credit is unavailable. Try again shortly.")


def credit_error_response(exc: A2CError):
	"""Map A2C errors so config/authz/not-found are distinct from outages."""
	status = exc.status_code or 0

	if status == 401:
		frappe.throw(_("A2C authentication failed. Sign in again."), frappe.AuthenticationError)
	if status == 403:
		frappe.throw(_("You are not allowed to access Credit for this farmer."), frappe.PermissionError)
	if status == 404:
		frappe.throw(_("Credit record not found."), frappe.DoesNotExistError)

	# Blank Settings / upstream 5xx / network: ops signal + FE outage.
	if status >= 500:
		title = "A2C is not configured" if "A2C API Domain" in str(exc) else "A2C Credit Applications Failed"
		frappe.log_error(title=title, message=str(exc))
		frappe.response["http_status_code"] = 503
		return error_response(str(UNAVAILABLE_MESSAGE), "SERVICE_UNAVAILABLE")

	# Other upstream 4xx (e.g. 400/409/422): keep A2C status, do not call it an outage.
	if 400 <= status < 500:
		frappe.log_error(title="A2C Credit Applications Failed", message=str(exc))
		frappe.response["http_status_code"] = status
		return error_response(str(exc) or str(UNAVAILABLE_MESSAGE), "UPSTREAM_REJECTED")

	frappe.log_error(title="A2C Credit Applications Failed", message=str(exc))
	frappe.response["http_status_code"] = 502
	return error_response(str(UNAVAILABLE_MESSAGE), "BAD_GATEWAY")


@route(
	"/farmers/<farmer_id>/credit-applications",
	methods=("GET",),
	summary="List credit applications for a farmer (A2C pass-through)",
)
@frappe.whitelist()
@handle_api_errors
def list_farmer_credit_applications(farmer_id: str, page=None, page_size=None):
	farmer_id = (farmer_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)

	try:
		data = get_a2c_client().list_loan_applications(
			farmer_id,
			page=cint(page) or 1,
			page_size=cint(page_size) or 20,
		)
	except A2CError as exc:
		return credit_error_response(exc)

	return success_response(data=data)


@route(
	"/farmers/<farmer_id>/credit-applications/<application_id>/full-profile",
	methods=("GET",),
	summary="Credit application full profile (A2C pass-through)",
)
@frappe.whitelist()
@handle_api_errors
def get_credit_application_full_profile(farmer_id: str, application_id: str):
	# farmer_id keeps the FE path under the farmer Credit tab; A2C full-profile
	# is keyed only by application_id.
	farmer_id = (farmer_id or "").strip()
	application_id = (application_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	if not application_id:
		frappe.throw(_("application_id is required."), frappe.ValidationError)

	try:
		data = get_a2c_client().get_loan_application_full_profile(application_id)
	except A2CError as exc:
		return credit_error_response(exc)

	return success_response(data=data)


@route(
	"/farmers/<farmer_id>/leads/<lead_id>/credit-info",
	methods=("GET",),
	summary="Lead credit info (A2C pass-through)",
)
@frappe.whitelist()
@handle_api_errors
def get_lead_credit_info(farmer_id: str, lead_id: str):
	# farmer_id keeps the path under the farmer Credit tab; A2C credit-info
	# is keyed only by lead_id (from the list row).
	farmer_id = (farmer_id or "").strip()
	lead_id = (lead_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	if not lead_id:
		frappe.throw(_("lead_id is required."), frappe.ValidationError)

	try:
		data = get_a2c_client().get_lead_credit_info(lead_id)
	except A2CError as exc:
		return credit_error_response(exc)

	return success_response(data=data)
