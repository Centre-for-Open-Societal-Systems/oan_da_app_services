"""Set a portal user's password in Keycloak through its admin API.

Portal users sign in through Keycloak (OAN IAM), so their password lives only there.
Keycloak is reached with the admin client of one ``OAN IAM Service`` login option
(oan_auth_service): ``admin_client_id`` and ``admin_client_secret`` (a Password field,
encrypted at rest). Which option is set only in DA Services Settings
(``password_reset_login_key``), never by the caller. Realm and Keycloak URL come from the
option's ``issuer`` (``https://<host>/realms/<realm>``).

That client's service account needs the realm-management roles ``view-users`` and
``manage-users`` in the option's realm.

As in oan_auth_service's ``keycloak_roles``: Keycloak must be https (or http to a loopback
host), and no call follows a redirect, so the admin token and the secret never leave for
another host.
"""

from __future__ import annotations

import frappe
import requests
from frappe.utils import cint
from frappe.utils.password import get_decrypted_password
from oan_auth_service.api.iam_tokens import is_secure_url
from oan_auth_service.config import settings as iam_settings

from da_services.services import utils


class KeycloakAdminError(Exception):
	"""``kind``: config (not set up, or the user is missing from the realm), rejected (Keycloak
	refused the password), unavailable."""

	def __init__(self, message: str, *, kind: str = "unavailable"):
		super().__init__(message)
		self.kind = kind


def _settings():
	return frappe.get_cached_doc(utils.SETTINGS_DOCTYPE)


def _timeout() -> int:
	return cint(_settings().keycloak_admin_timeout_seconds) or 15


def login_key() -> str:
	"""The OAN IAM Service row of the portal users (DA Services Settings > Password Reset)."""
	key = (_settings().password_reset_login_key or "").strip()
	if not key:
		raise KeycloakAdminError("DA Services Settings: set the Password Reset Login Key", kind="config")
	return key


def _call(method: str, url: str, **kwargs) -> requests.Response:
	try:
		return requests.request(method, url, timeout=_timeout(), allow_redirects=False, **kwargs)
	except requests.RequestException as exc:
		raise KeycloakAdminError(f"Keycloak is unreachable: {exc!r}") from exc


def _admin() -> tuple[str, str, dict]:
	"""(Keycloak base URL, realm, auth headers) for the Password Reset login option."""
	key = login_key()
	service = iam_settings.iam_service(key)
	issuer = ((service and service.issuer) or "").rstrip("/")
	if not (service and service.admin_client_id and "/realms/" in issuer):
		raise KeycloakAdminError(f"OAN IAM Service {key}: no admin client or issuer", kind="config")
	base, realm = issuer.split("/realms/", 1)
	if not is_secure_url(base):
		raise KeycloakAdminError(f"OAN IAM Service {key}: Keycloak must be https", kind="config")
	secret = get_decrypted_password(
		"OAN IAM Service", service.key, "admin_client_secret", raise_exception=False
	)
	if not secret:
		raise KeycloakAdminError(f"OAN IAM Service {key}: no admin client secret", kind="config")

	r = _call(
		"POST",
		f"{base}/realms/{realm}/protocol/openid-connect/token",
		data={
			"grant_type": "client_credentials",
			"client_id": service.admin_client_id,
			"client_secret": secret,
		},
	)
	if r.status_code != 200:
		raise KeycloakAdminError(f"Keycloak refused the admin client ({r.status_code})")
	return base, realm, {"Authorization": f"Bearer {r.json()['access_token']}"}


def _find_user_id(base: str, realm: str, headers: dict, username: str) -> str | None:
	r = _call(
		"GET",
		f"{base}/admin/realms/{realm}/users",
		params={"username": username, "exact": "true"},
		headers=headers,
	)
	if r.status_code != 200:
		raise KeycloakAdminError(f"Keycloak user lookup failed ({r.status_code})")
	for user in r.json() or []:
		if (user.get("username") or "").lower() == username.lower():
			return user.get("id")
	return None


def set_password(username: str, new_password: str) -> None:
	"""Set ``username``'s Keycloak password (not temporary) and end their Keycloak sessions."""
	base, realm, headers = _admin()
	user_id = _find_user_id(base, realm, headers, username)
	if not user_id:
		# The portal knows the user but this realm does not: the login key points at the wrong realm.
		raise KeycloakAdminError(f"User {username} not found in Keycloak realm {realm}", kind="config")

	r = _call(
		"PUT",
		f"{base}/admin/realms/{realm}/users/{user_id}/reset-password",
		json={"type": "password", "value": new_password, "temporary": False},
		headers=headers,
	)
	if r.status_code == 400:
		# Keycloak's password policy (length, digits, history, ...) refused it.
		body = r.json() if r.content else {}
		message = body.get("error_description") or body.get("errorMessage") or body.get("error")
		raise KeycloakAdminError(message or "Password does not meet the policy", kind="rejected")
	if r.status_code not in (200, 204):
		raise KeycloakAdminError(f"Keycloak password update failed ({r.status_code})")

	# Best effort: sign the user out everywhere, as a reset should.
	try:
		_call("POST", f"{base}/admin/realms/{realm}/users/{user_id}/logout", headers=headers)
	except KeycloakAdminError:
		pass


def end_session(session_id: str | None) -> None:
	"""Best effort: end one Keycloak user session (the one an old-password check opened)."""
	if not session_id:
		return
	try:
		base, realm, headers = _admin()
		_call("DELETE", f"{base}/admin/realms/{realm}/sessions/{session_id}", headers=headers)
	except KeycloakAdminError:
		pass
