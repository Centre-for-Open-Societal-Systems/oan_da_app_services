"""v1 SSO API: one call that runs the whole Keycloak login through OAN IAM."""

from __future__ import annotations

import frappe
from frappe import _
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.da_settings.doctype.da_clients.da_clients import enabled_client
from da_services.integrations.sso import SSOLoginError, sso_login
from da_services.integrations.sso.auth_service import end_login
from da_services.services import da_service
from da_services.utils import audit

sso_route = prefixed("/api/v1/da-services")

# Which app is logging in: an enabled DA Clients row, named in this request header.
CLIENT_HEADER = "X-Client"

# kind -> (HTTP status, error code)
_ERRORS = {
	"invalid_key": (400, "INVALID_LOGIN_KEY"),
	"invalid_credentials": (401, "INVALID_CREDENTIALS"),
	"rejected": (403, "ACCOUNT_NOT_ALLOWED"),
	"unavailable": (503, "SERVICE_UNAVAILABLE"),
	"upstream": (502, "BAD_GATEWAY"),
}


@sso_route(
	"/sso/login",
	methods=("POST",),
	allow_guest=True,
	summary="Log in through an IAM (Keycloak) with username, password and login key; X-Client header names the app",
)
@frappe.whitelist(allow_guest=True)
@handle_api_errors
def login():
	"""Body: ``username``, ``password``, ``key``. Returns access_token, csrf_token and the whoami user.

	The ``X-Client`` header names the app: an enabled DA Clients row (e.g. ``DA Web``, ``DA App``),
	set up in Desk. None, or one that matches no enabled row, is refused before Keycloak is called.
	A client with Restrict to Development Agents ticked lets in only a user whose DA Hierarchy
	designation is an active DA Position with Is Development Agent ticked; anyone else gets 403 and
	the session the login just opened is logged out again.
	"""
	client = enabled_client(frappe.get_request_header(CLIENT_HEADER))
	if not client:
		frappe.response["http_status_code"] = 400
		return error_response(str(_("Unauthorized Application")), "VALIDATION_ERROR")

	username = (frappe.form_dict.get("username") or "").strip()
	password = frappe.form_dict.get("password") or ""
	key = (frappe.form_dict.get("key") or "").strip()
	missing = [n for n, v in (("username", username), ("password", password), ("key", key)) if not v]
	if missing:
		frappe.response["http_status_code"] = 400
		return error_response(
			str(_("username, password and key are required")),
			"VALIDATION_ERROR",
			details={name: str(_("This field is required")) for name in missing},
		)

	conf = frappe.conf
	try:
		result = sso_login(
			username=username,
			password=password,
			key=key,
			return_url=conf.get("sso_return_url") or frappe.utils.get_url(),
			timeout=int(conf.get("sso_timeout_seconds") or 20),
		)
	except SSOLoginError as exc:
		status, code = _ERRORS.get(exc.kind, _ERRORS["upstream"])
		if exc.kind in ("unavailable", "upstream"):
			# The message can name internal hosts; log it, return a stable one.
			frappe.log_error(title="SSO login failed", message=f"{exc.kind}: {exc}")
			message = _("Login service is unavailable. Try again shortly.")
		else:
			message = _(str(exc))
		frappe.response["http_status_code"] = status
		return error_response(str(message), code)

	if client["restrict_to_development_agents"] and not da_service.is_development_agent_user(
		result.user.get("user")
	):
		return _refuse_app_login(result, key=key, client=client["name"])

	return success_response(
		data={
			"access_token": result.access_token,
			"csrf_token": result.csrf_token,
			"user": result.user,
		}
	)


def _refuse_app_login(result, *, key: str, client: str):
	"""403 for a user who is not a Development Agent on a restricted client: no tokens, session ended."""
	user = result.user.get("user")
	try:
		end_login(key, result.cookies)
	except Exception:
		frappe.log_error(title="SSO login: logout after a refused DA App login failed")
	audit.record(
		"sso_login",
		decision="denied",
		entity_type="User",
		entity_name=user,
		reason=f"{client} is for Development Agents only",
		details={"client": client, "designation": da_service.user_designation(user)},
		user=user,
	)
	frappe.response["http_status_code"] = _ERRORS["rejected"][0]
	return error_response(
		str(_("This app is for Development Agents only. Please sign in through the web portal.")),
		_ERRORS["rejected"][1],
	)
