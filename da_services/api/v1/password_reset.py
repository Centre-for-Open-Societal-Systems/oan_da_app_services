"""v1 forgot-password and change-password API for portal users; the new password is set in Keycloak.

Forgot (guest):
POST /password/forgot          {username}                              -> {destination}: OTP for the user's mobile
                                                                          (fixed 000000 until SMS is integrated);
                                                                          404 USER_NOT_FOUND / 400 NO_MOBILE /
                                                                          429 TOO_MANY_OTPS (per user per hour)
POST /password/verify          {username, otp, new_password}           -> OTP checked, password set in Keycloak

Change (signed in, Bearer):
POST /password/change          {old_password, new_password}            -> old password checked with Keycloak (no
                                                                          sign-in), {destination}; 400 WRONG_PASSWORD
POST /password/change/verify   {otp}                                   -> OTP checked, the step-1 password set in
                                                                          Keycloak

The Keycloak realm comes from DA Services Settings (Password Reset), never from the request.
Until SMS is integrated every endpoint answers 503 unless the settings' Use Fixed OTP is on.
After a new password, the user's Keycloak, Frappe and oan_auth sessions are ended.
"""

from __future__ import annotations

import frappe
from frappe import _
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.services import password_reset as svc
from da_services.utils.ratelimit import rate_limited

route = prefixed("/api/v1/da-services")

# kind -> (HTTP status, error code)
_ERRORS = {
	"not_found": (404, "USER_NOT_FOUND"),
	"no_mobile": (400, "NO_MOBILE"),
	"invalid": (400, "INVALID_OTP"),
	"rejected": (400, "PASSWORD_REJECTED"),
	"wrong_password": (400, "WRONG_PASSWORD"),
	"same_password": (400, "SAME_PASSWORD"),
	"not_allowed": (403, "NOT_ALLOWED"),
	"too_many": (429, "TOO_MANY_OTPS"),
	"otp_unavailable": (503, "SERVICE_UNAVAILABLE"),
	"config": (503, "SERVICE_UNAVAILABLE"),
	"unavailable": (503, "SERVICE_UNAVAILABLE"),
}


def _field(name: str) -> str:
	return (frappe.form_dict.get(name) or "").strip()


def _missing(*names: str):
	missing = [n for n in names if not _field(n)]
	if not missing:
		return None
	frappe.response["http_status_code"] = 400
	return error_response(
		str(_("{0} required").format(", ".join(missing))),
		"VALIDATION_ERROR",
		details={n: str(_("This field is required")) for n in missing},
	)


@route("/password/forgot", methods=("POST",), allow_guest=True, summary="Send a password reset OTP")
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limited(limit=20, seconds=3600)
@handle_api_errors
def forgot():
	"""Body: ``username``. Returns the masked mobile number; 404 when the user does not exist."""
	if err := _missing("username"):
		return err
	try:
		destination = svc.request_otp(_field("username"), getattr(frappe.local, "request_ip", None))
	except svc.PasswordResetError as exc:
		return _failed(exc)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return success_response(
		data={"destination": destination},
		message=str(_("OTP sent to {0}.").format(destination)),
	)


@route(
	"/password/verify",
	methods=("POST",),
	allow_guest=True,
	summary="Verify the OTP and set the new password in Keycloak",
)
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limited(limit=30, seconds=3600)
@handle_api_errors
def verify():
	"""Body: ``username``, ``otp``, ``new_password``."""
	if err := _missing("username", "otp", "new_password"):
		return err
	try:
		svc.verify_otp_and_reset(
			_field("username"),
			_field("otp"),
			frappe.form_dict.get("new_password") or "",
		)
	except svc.PasswordResetError as exc:
		return _failed(exc)
	return success_response(message=str(_("Password updated. Sign in with your new password.")))


@route(
	"/password/change",
	methods=("POST",),
	summary="Check the old password and send an OTP to change it",
)
@frappe.whitelist(methods=["POST"])
@rate_limited(limit=10, seconds=3600)
@handle_api_errors
def change():
	"""Body: ``old_password``, ``new_password``. Returns the masked mobile number."""
	if err := _missing("old_password", "new_password"):
		return err
	try:
		destination = svc.request_change_otp(
			frappe.session.user,
			frappe.form_dict.get("old_password") or "",
			frappe.form_dict.get("new_password") or "",
			getattr(frappe.local, "request_ip", None),
		)
	except svc.PasswordResetError as exc:
		return _failed(exc)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return success_response(
		data={"destination": destination},
		message=str(_("OTP sent to {0}.").format(destination)),
	)


@route(
	"/password/change/verify",
	methods=("POST",),
	summary="Verify the OTP and set the changed password in Keycloak",
)
@frappe.whitelist(methods=["POST"])
@rate_limited(limit=30, seconds=3600)
@handle_api_errors
def change_verify():
	"""Body: ``otp``. The new password is the one given to /password/change."""
	if err := _missing("otp"):
		return err
	try:
		svc.verify_change_otp(frappe.session.user, _field("otp"))
	except svc.PasswordResetError as exc:
		return _failed(exc)
	return success_response(message=str(_("Password changed. Sign in again with your new password.")))


def _failed(exc: svc.PasswordResetError):
	"""Error response for a failed step; keeps a spent OTP attempt (and a Blocked status)."""
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	status, code = _ERRORS.get(exc.kind, _ERRORS["unavailable"])
	if exc.kind in ("config", "unavailable"):
		# The message can name internal hosts; log it, return a stable one.
		frappe.log_error(title="Password reset failed", message=f"{exc.kind}: {exc}")
		message = _("Password reset is unavailable. Try again shortly.")
	else:
		message = _(str(exc))
	frappe.response["http_status_code"] = status
	return error_response(str(message), code)
