"""GET /farmers/{farmer_id}/credit-applications — A2C loan list pass-through.

Forwards the caller's Bearer token upstream and returns A2C's body unchanged.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.api.router import route
from da_services.integrations.a2c import A2CError, get_a2c_client

UNAVAILABLE_MESSAGE = _("Access to Credit is unavailable. Try again shortly.")


def credit_error_response(exc: A2CError):
	"""Map A2C errors so config/authz/not-found are distinct from outages."""
	status = exc.status_code or 0

	if status == 400:
		frappe.throw(str(exc) or _("A2C is not configured."), frappe.ValidationError)
	if status == 401:
		frappe.throw(_("A2C authentication failed. Sign in again."), frappe.AuthenticationError)
	if status == 403:
		frappe.throw(_("You are not allowed to access Credit for this farmer."), frappe.PermissionError)
	if status == 404:
		frappe.throw(_("Credit record not found."), frappe.DoesNotExistError)

	frappe.log_error(title="A2C Credit Applications Failed", message=str(exc))
	if status >= 500:
		frappe.response["http_status_code"] = 503
		return error_response(str(UNAVAILABLE_MESSAGE), "SERVICE_UNAVAILABLE")

	# Other upstream 4xx (e.g. 409/422): keep A2C status, do not call it an outage.
	if 400 <= status < 500:
		frappe.response["http_status_code"] = status
		return error_response(str(exc) or str(UNAVAILABLE_MESSAGE), "UPSTREAM_REJECTED")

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
