"""Shared by the services that call OAN staff APIs as the Master Data Sync account.

Used by the geo master sync (``geo_master_sync.py``) and by the DA Registry assignment
sync (``da_registry_assignment_sync.py``):

- ``sync_account_login`` signs in the Master Data Sync account of DA Services Settings
  (username, password, login key) through ``sso_login``, the function behind
  ``POST /sso/login``, and returns its ``access_token`` and ``csrf_token``.
- ``base_url_from_domain`` turns a settings domain (``host.example.org`` or a full URL)
  into a base URL (used by Grievance, Crop Sown, DA Registry sync, …).
- ``required_setting_value`` requires a non-empty Settings string (e.g. a register id).
- ``post_staff_api`` makes one staff-envelope POST with those tokens: the access token as
  ``Authorization: Bearer`` and the CSRF token as ``X-CSRF-Token``, header and cookie
  (double submit; a server-to-server call has no browser cookie).

Also ``apply_geo_user_permissions``: fills or checks the ``region_code`` / ``zone_code`` /
``woreda_code`` / ``kebele_code`` keys of a registry ``filter_by`` from the user's User
Permissions, and sends them as ``*_name`` keys holding the geo doctype's names.

``is_schedule_past`` compares a split ``scheduled_date`` / ``scheduled_time`` with now.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import frappe
import requests
from frappe import _
from frappe.utils import get_time, get_url, getdate, now_datetime, nowdate

from da_services.integrations.sso import SSOLoginResult, sso_login
from da_services.services import constants as C
from da_services.services import geo

SETTINGS_DOCTYPE = "DA Services Settings"
STORAGE_SETTINGS_DOCTYPE = "DA Storage Settings"

# filter_by key -> the doctype its User Permissions are on.
GEO_FILTER_DOCTYPES = {
	"region_code": "DA Region",
	"zone_code": "DA Zone",
	"woreda_code": "DA Woreda",
	"kebele_code": "DA Kebele",
}


class StaffAPIError(Exception):
	"""``kind`` is one of config, unauthorized, unavailable, rejected.

	``registry_message`` is the registry's own reason when it refused a request (its
	``response_error_message``, as plain text), else None. It is written for the user (a field that
	is wrong, a record that is missing) and can be shown; the exception text is for the log only.
	"""

	def __init__(self, message: str, *, kind: str = "rejected", registry_message: str | None = None):
		super().__init__(message)
		self.kind = kind
		self.registry_message = registry_message


# The registry's reason is cut to this many characters before it is shown.
REGISTRY_MESSAGE_MAX = 300


def registry_reason(value) -> str | None:
	"""A registry's ``response_error_message`` as one plain line to show, or None when it has none."""
	if not isinstance(value, str):
		return None
	text = " ".join(frappe.utils.strip_html(value).split())
	if len(text) > REGISTRY_MESSAGE_MAX:
		text = text[: REGISTRY_MESSAGE_MAX - 1].rstrip() + "…"
	return text or None


def base_url_from_domain(domain: str | None, label: str) -> str:
	"""``host.example.org`` or ``https://host.example.org/`` -> ``https://host.example.org``."""
	domain = (domain or "").strip().rstrip("/")
	if not domain:
		raise StaffAPIError(f"{SETTINGS_DOCTYPE}: set {label}", kind="config")
	if not domain.startswith(("http://", "https://")):
		domain = f"https://{domain}"
	return domain


def required_setting_value(value: str | None, label: str) -> str:
	"""Non-empty Settings string (e.g. a register UUID). Raises StaffAPIError when blank."""
	value = (value or "").strip()
	if not value:
		raise StaffAPIError(f"{SETTINGS_DOCTYPE}: set {label}", kind="config")
	return value


def caller_credentials() -> tuple[str | None, str | None]:
	"""The caller's ``(bearer_token, csrf_token)`` from the request headers, ``None`` for each one missing.

	``bearer_token`` is the token of an ``Authorization: Bearer <token>`` header, without the
	scheme; any other scheme counts as missing. ``csrf_token`` is the ``X-CSRF-Token`` header.
	Outside a request (a job, a test) both are ``None``. It only reads: each caller decides how
	a missing value is answered.
	"""
	try:
		auth = frappe.get_request_header("Authorization") or ""
		csrf = frappe.get_request_header("X-CSRF-Token") or ""
	except AttributeError, RuntimeError:  # no bound request
		return None, None
	scheme, _sep, token = str(auth).strip().partition(" ")
	token = token.strip() if scheme.lower() == "bearer" else ""
	return token or None, str(csrf).strip() or None


def caller_tokens(action: str) -> SSOLoginResult:
	"""The caller's own session (``access_token``, ``csrf_token``), for forwarding to another service.

	Raises StaffAPIError ``unauthorized`` when the Bearer token or the CSRF token is missing, before
	any outside call. Callers map it with the rest of their StaffAPIError kinds.
	"""
	access_token, csrf_token = caller_credentials()
	if not access_token or not csrf_token:
		raise StaffAPIError(f"Missing Bearer Authorization or X-CSRF-Token ({action})", kind="unauthorized")
	return SSOLoginResult(access_token=access_token, csrf_token=csrf_token, user={})


def sync_account_login(*, also_required: dict[str, str | None] | None = None, login=None) -> SSOLoginResult:
	"""Sign in the Master Data Sync account of DA Services Settings; returns its tokens.

	``also_required`` maps more settings labels to their values; a blank one is reported
	with the account fields. Raises StaffAPIError (kind ``config``) naming every missing
	setting, before any login is attempted, or SSOLoginError when the login fails.
	"""
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	username = (settings.master_sync_username or "").strip()
	password = settings.get_password("master_sync_password", raise_exception=False) or ""
	key = (settings.master_sync_login_key or "").strip()
	required = {**(also_required or {}), "Username": username, "Password": password, "Login Key": key}
	missing = [label for label, value in required.items() if not value]
	if missing:
		raise StaffAPIError(f"{SETTINGS_DOCTYPE}: set {', '.join(missing)}", kind="config")
	conf = frappe.conf
	return (login or sso_login)(
		username=username,
		password=password,
		key=key,
		return_url=conf.get("sso_return_url") or get_url(),
		timeout=int(conf.get("sso_timeout_seconds") or 20),
	)


def post_staff_api(
	url: str,
	request_payload: dict,
	*,
	tokens: SSOLoginResult,
	action: str,
	page_size: int = 5,
	filter_by: dict | str = "",
	search_text: str = "",
	timeout: int = 20,
):
	"""One staff-envelope POST to ``url``; returns ``response_body.response_payload``.

	``page_size``, ``filter_by`` and ``search_text`` go into ``pagination_request`` (``filter_by`` is
	``""`` unless a call needs an object; ``search_text`` is what ``search_in_a_register`` searches by).

	Raises StaffAPIError: ``unauthorized`` for HTTP 401/403, ``unavailable`` when the
	server cannot be reached or answers 5xx, ``rejected`` for anything else that is not a
	JSON envelope with ``response_status`` SUCCESS (with the registry's reason, when it gave
	one, as ``registry_message``).
	"""
	envelope = {
		"request_header": {
			"request_id": str(uuid.uuid4()),
			"request_timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
			"sender_app_mnemonic": C.SENDER_APP,
			"sender_app_url": "",
		},
		"request_body": {
			"request_payload": request_payload,
			"pagination_request": {
				"current_page": 1,
				"page_size": page_size,
				"search_text": search_text,
				"sort_by": "",
				"filter_by": filter_by,
			},
		},
	}
	try:
		response = requests.post(
			url,
			headers={
				"Authorization": f"Bearer {tokens.access_token}",
				"X-CSRF-Token": tokens.csrf_token,
				"Content-Type": "application/json",
			},
			cookies={"X-CSRF-Token": tokens.csrf_token},
			json=envelope,
			timeout=timeout,
		)
	except requests.RequestException as exc:
		raise StaffAPIError(f"Could not reach the server to {action}: {exc!r}", kind="unavailable") from exc

	if response.status_code in (401, 403):
		raise StaffAPIError(f"Token refused ({action}): HTTP {response.status_code}", kind="unauthorized")
	if response.status_code >= 500:
		raise StaffAPIError(f"Server failed to {action}: HTTP {response.status_code}", kind="unavailable")
	try:
		data = response.json()
	except ValueError:
		data = None
	if not isinstance(data, dict):
		raise StaffAPIError(f"Non-JSON answer to {action} (HTTP {response.status_code})")
	header = data.get("response_header") or {}
	if response.status_code >= 400 or header.get("response_status") != "SUCCESS":
		message = header.get("response_error_message") or header.get("response_error_code") or ""
		raise StaffAPIError(
			f"Refused to {action}: {message or response.status_code}",
			registry_message=registry_reason(header.get("response_error_message")),
		)
	return (data.get("response_body") or {}).get("response_payload")


def _filter_values(value) -> list[str]:
	"""The codes a filter asks for: ``"X"``, ``{"eq": "X"}`` or ``{"in": ["X", "Y"]}``."""
	if isinstance(value, dict):
		value = value.get("eq", value.get("in"))
	values = value if isinstance(value, list | tuple) else [value]
	return [str(v).strip() for v in values if v not in (None, "") and str(v).strip()]


def permitted_geo_values(user: str, doctype: str) -> list[str]:
	"""The values of ``doctype`` the user's User Permissions allow; empty means no restriction.

	The Not Assigned DA Kebele is a placeholder, not a place, and is left out."""
	rows = frappe.permissions.get_user_permissions(user).get(doctype) or []
	values = sorted({row.get("doc") for row in rows if row.get("doc")})
	if doctype == "DA Kebele":
		values = [v for v in values if v != C.NOT_ASSIGNED_KEBELE]
	return values


def _as_filter(values: list[str]) -> dict:
	return {"eq": values[0]} if len(values) == 1 else {"in": values}


def _names_of(doctype: str, codes: list[str]) -> list[str]:
	"""The display names of ``codes`` (``region_name`` etc. of the geo doctype), in order.
	An unknown code is a ValidationError: sent as is it would match nothing."""
	names = geo.display_names(doctype, codes)
	missing = [code for code in codes if code not in names]
	if missing:
		frappe.throw(_("Unknown {0}: {1}.").format(doctype, ", ".join(missing)), frappe.ValidationError)
	return [names[code] for code in codes]


def apply_geo_user_permissions(filter_by: dict | None, user: str | None = None) -> dict:
	"""``filter_by`` with the geo codes filled or checked against ``user``'s User
	Permissions, then sent as names.

	For ``region_code``, ``zone_code``, ``woreda_code`` and ``kebele_code``:

	- empty or missing, and the user has User Permissions on that level: set to them;
	- given, and the user has User Permissions on that level: every code asked for must be
	  one of them, else PermissionError;
	- the user has none on that level: left as asked (that level is not restricted).

	Each code key is then replaced by its name key (``woreda_code`` -> ``woreda_name``)
	holding the names from the geo doctype (``DA Woreda.woreda_name``): ``{"eq": name}`` for
	one, ``{"in": [names]}`` for several. Administrator is not restricted, as in Frappe,
	but codes are still sent as names. Other keys are returned unchanged.
	"""
	user = user or frappe.session.user
	out = dict(filter_by or {})
	for key, doctype in GEO_FILTER_DOCTYPES.items():
		asked = _filter_values(out.pop(key, None))
		allowed = [] if user == "Administrator" else permitted_geo_values(user, doctype)
		if allowed and not asked:
			asked = allowed
		elif allowed:
			denied = [code for code in asked if code not in allowed]
			if denied:
				frappe.throw(
					_("You do not have permission for {0} {1}.").format(doctype, ", ".join(denied)),
					frappe.PermissionError,
				)
		if asked:
			out[key.replace("_code", "_name")] = _as_filter(_names_of(doctype, asked))
	return out


def user_full_names(users) -> dict[str, str]:
	"""{user: full name} for the given User ids, in one query. Empty ids are skipped, and a
	User with no full name is left out."""
	users = {u for u in users if u}
	if not users:
		return {}
	return {
		u.name: u.full_name
		for u in frappe.get_all("User", filters={"name": ("in", list(users))}, fields=["name", "full_name"])
		if u.full_name
	}


def is_schedule_past(scheduled_date, scheduled_time) -> bool:
	"""True when the date is before today, or is today and the time is before now (site time).

	A schedule with no time counts as past only once its day is over.
	"""
	today = getdate(nowdate())
	day = getdate(scheduled_date)
	if day != today or not scheduled_time:
		return day < today
	return get_time(scheduled_time) < now_datetime().time()
