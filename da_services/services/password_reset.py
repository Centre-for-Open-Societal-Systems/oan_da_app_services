"""Forgot password and change password for portal users who sign in through Keycloak (OAN IAM).

Both flows send an OTP (``DA Password Reset OTP``) to the user's mobile number and, once the
OTP is right, set the new password in Keycloak (``integrations.keycloak_admin``), then end the
user's Keycloak, Frappe and oan_auth sessions.

Settings: DA Services Settings > Password Reset (login option, OTP validity, attempts, resend
window, timeouts). The Keycloak realm comes only from there, never from the caller.

OTP: a random 6-digit code sent by SMS through OAN Messaging (``oan_messaging_service``
``sms_hook.send_sms``), from a job enqueued after the OTP row commits; the code lives only in that
job's arguments, and only an HMAC of it is stored. ``use_fixed_otp`` (development only) makes
every OTP ``fixed_otp`` and sends nothing. With neither (OAN Messaging disabled or not configured)
the APIs answer 503.

Forgot (signed out, row purpose ``Reset``):
1. ``request_otp(username)``
2. ``verify_otp_and_reset(username, otp, new_password)``

Change (signed in, row purpose ``Change``); the new password is given once, in step 1:
1. ``request_change_otp(user, old_password, new_password)``: the old password is checked with
   Keycloak without signing the user in, and the new password is kept encrypted on the row.
2. ``verify_change_otp(user, otp)``: sets the password from step 1.

The user is the local ``User`` that oan_auth_service created at their first Keycloak sign-in
(``<hash>@iam.internal``). An OTP of one purpose never works for the other, each OTP allows
``otp_max_attempts`` wrong tries (then Blocked), and a user is sent at most ``otp_max_per_hour`` OTPs
an hour.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import frappe
from frappe.sessions import clear_sessions
from frappe.utils import (
	add_to_date,
	cint,
	get_datetime,
	get_system_timezone,
	get_url,
	now_datetime,
	time_diff_in_seconds,
)
from frappe.utils.password import get_decrypted_password, get_encryption_key, set_encrypted_password
from oan_auth_service.api.v1.auth import revoke_all_for_user
from oan_messaging_service.outbox import enabled as sms_enabled
from oan_messaging_service.sms import clean_mobile
from oan_messaging_service.sms_hook import send_sms

from da_services.da_services.doctype.da_password_reset_otp.da_password_reset_otp import (
	DOCTYPE,
	drop_new_passwords,
)
from da_services.integrations import keycloak_admin
from da_services.integrations.sso import SSOLoginError, check_password
from da_services.services import utils

DELEGATED_DOMAIN = "iam.internal"
INVALID = "Invalid or expired OTP"
RESET = "Reset"
CHANGE = "Change"
_USER_FIELDS = ["name", "username", "mobile_no"]
HIERARCHY = "DA Hierarchy"
OTP_SMS_TEXT = "Your OpenAgriNet password code is {otp}. It expires in {minutes} minutes. Do not share it."


class PasswordResetError(Exception):
	"""``kind``: not_found, no_mobile, invalid (bad/expired OTP), rejected (Keycloak refused the
	password), wrong_password, same_password, not_allowed, otp_unavailable (no way to send an
	OTP), unavailable, config."""

	def __init__(self, message: str, *, kind: str = "invalid"):
		super().__init__(message)
		self.kind = kind


@dataclass(frozen=True)
class Config:
	use_fixed_otp: bool
	fixed_otp: str
	valid_minutes: int
	max_attempts: int
	resend_seconds: int
	max_per_hour: int
	sso_return_url: str
	sso_timeout_seconds: int


def config() -> Config:
	"""DA Services Settings > Password Reset, with the documented defaults for empty fields."""
	s = frappe.get_cached_doc(utils.SETTINGS_DOCTYPE)
	return Config(
		use_fixed_otp=bool(cint(s.use_fixed_otp)),
		fixed_otp=(s.fixed_otp or "000000").strip(),
		valid_minutes=cint(s.otp_valid_minutes) or 5,
		max_attempts=cint(s.otp_max_attempts) or 5,
		resend_seconds=cint(s.otp_resend_seconds) or 60,
		max_per_hour=cint(s.otp_max_per_hour) or 5,
		sso_return_url=(s.sso_return_url or "").strip() or get_url(),
		sso_timeout_seconds=cint(s.sso_timeout_seconds) or 20,
	)


def _otp_hash(user: str, otp: str) -> str:
	"""HMAC of the OTP keyed with the site encryption key: a 6-digit OTP cannot be brute-forced
	from the stored value without the key."""
	key = get_encryption_key().encode()
	return hmac.new(key, f"{user}:{otp}".encode(), hashlib.sha256).hexdigest()


def _sms_available() -> bool:
	try:
		return sms_enabled()
	except Exception:
		frappe.log_error(title="Password reset: OAN Messaging settings unreadable")
		return False


def _aware(value: datetime) -> datetime:
	"""A site-local naive datetime as a timezone-aware one (OAN Messaging needs aware times)."""
	return value.replace(tzinfo=ZoneInfo(get_system_timezone()))


def _new_otp(cfg: Config, *, mobile: str, issued_at: datetime, expires_at: datetime) -> str:
	"""Create the OTP and, unless it is the fixed development OTP, send it by SMS to ``mobile``.

	The SMS goes through ``oan_messaging_service.sms_hook.send_sms`` from a job enqueued
	after the transaction commits, so no SMS leaves for an OTP row that was rolled back, and the
	code is never written to the database (only in the job's arguments).
	"""
	if cfg.use_fixed_otp:
		return cfg.fixed_otp
	if not _sms_available():
		raise PasswordResetError(
			"Password reset by OTP is not available. Contact your administrator.",
			kind="otp_unavailable",
		)
	otp = f"{secrets.randbelow(10**6):06d}"
	delivery_id = str(uuid.uuid4())  # the OAN Idempotency-Key: a retry never sends a second SMS
	frappe.enqueue(
		send_otp_sms,
		queue="short",
		enqueue_after_commit=True,
		delivery_id=delivery_id,
		mobile=mobile,
		text=OTP_SMS_TEXT.format(otp=otp, minutes=cfg.valid_minutes),
		issued_at=_aware(issued_at),
		expires_at=_aware(expires_at),  # the OTP's own expiry: OTP Valid Minutes
	)
	return otp


def send_otp_sms(
	*, delivery_id: str, mobile: str, text: str, issued_at: datetime, expires_at: datetime
) -> None:
	"""Background job: submit the OTP SMS to OAN Messaging. Failures are logged without the
	number or the text (OAN Messaging's errors never contain them); the user asks again."""
	try:
		# OTPs bypass the outbox (it stores the text), so they go through the send_sms hook directly.
		send_sms(receiver_list=[mobile], msg=text, success_msg=False)
	except Exception as exc:
		frappe.log_error(
			title=f"Password reset OTP SMS not sent ({exc.__class__.__name__})",
			message=f"delivery_id {delivery_id}: {exc}",
		)


def _require_otp_channel(cfg: Config) -> None:
	"""Refuse early (503) when no OTP can be sent, before any lookup or password check."""
	if not cfg.use_fixed_otp and not _sms_available():
		raise PasswordResetError(
			"Password reset by OTP is not available. Contact your administrator.",
			kind="otp_unavailable",
		)


def _find_user(username: str) -> frappe._dict | None:
	"""Keycloak user by username, or by login email (users sign in with either), with the mobile
	number of ``_with_hierarchy_mobile``."""
	username = (username or "").strip()
	if not username:
		return None
	base = {"name": ("like", f"%@{DELEGATED_DOMAIN}"), "enabled": 1}
	# Keycloak usernames (preferred_username) are lower case; users type DA-IDs as displayed (DA-000001).
	# Postgres compares case-sensitively, so lower-case before the lookup.
	user = frappe.db.get_value("User", {**base, "username": username.lower()}, _USER_FIELDS, as_dict=True)
	if not user and "@" in username:
		user = frappe.db.get_value(
			"User", {**base, "oan_login_email": username.lower()}, _USER_FIELDS, as_dict=True
		)
	return _with_hierarchy_mobile(user) if user else None


def _with_hierarchy_mobile(row: frappe._dict) -> frappe._dict:
	"""``mobile_no`` becomes the user's DA Hierarchy ``mobile_number`` (from the DA Registry record)
	when set; otherwise the User's own ``mobile_no`` stays."""
	hierarchy_mobile = (frappe.db.get_value(HIERARCHY, {"user": row.name}, "mobile_number") or "").strip()
	if hierarchy_mobile:
		row.mobile_no = hierarchy_mobile
	return row


def _signed_in_user(user: str) -> frappe._dict:
	"""The signed-in Keycloak user, with the mobile number of ``_with_hierarchy_mobile``; local
	accounts (Administrator, demo users) are refused."""
	row = None
	if user and user.endswith(f"@{DELEGATED_DOMAIN}"):
		row = frappe.db.get_value("User", {"name": user, "enabled": 1}, _USER_FIELDS, as_dict=True)
	if not row or not row.username:
		raise PasswordResetError(
			"Password change is only available for accounts that sign in through Keycloak",
			kind="not_allowed",
		)
	return _with_hierarchy_mobile(row)


def _mask(phone: str) -> str:
	return f"{phone[:-6]}****{phone[-2:]}" if len(phone) > 6 else "****"


def _close_open(user: str) -> None:
	"""Expire every Pending OTP of the user and drop their pending passwords."""
	names = frappe.get_all(DOCTYPE, filters={"user": user, "status": "Pending"}, pluck="name")
	if names:
		frappe.db.set_value(DOCTYPE, {"name": ("in", names)}, "status", "Expired", update_modified=False)
		drop_new_passwords(names)


def _issue(
	user: frappe._dict, purpose: str, cfg: Config, request_ip: str | None, new_password: str | None = None
) -> str:
	"""Create an OTP row for ``user`` and return the masked mobile number.

	A request inside ``resend_seconds`` of a still-open OTP of the same purpose keeps that OTP
	(for Change, its kept password is replaced by the one just checked); otherwise every open
	OTP of the user is expired and a new one is created.
	"""
	if not user.mobile_no:
		raise PasswordResetError("No mobile number is registered for this user", kind="no_mobile")
	if not cfg.use_fixed_otp and clean_mobile(user.mobile_no) is None:
		raise PasswordResetError(
			"The registered mobile number cannot receive SMS (Ethiopian 09/07 numbers only)",
			kind="no_mobile",
		)
	destination = _mask(user.mobile_no)

	last = frappe.db.get_value(
		DOCTYPE,
		{"user": user.name, "purpose": purpose, "status": "Pending", "expires_at": (">", now_datetime())},
		["name", "created_at"],
		order_by="creation desc",
		as_dict=True,
	)
	if last and time_diff_in_seconds(now_datetime(), get_datetime(last.created_at)) < cfg.resend_seconds:
		if new_password is not None:
			# Same OTP, but the password set on verify is the one checked just now.
			set_encrypted_password(DOCTYPE, str(last.name), new_password, "new_password")
		return destination

	# Per user, not per IP: each OTP allows only a few wrong tries, but without this limit someone using
	# many IPs could keep asking for new ones and keep guessing.
	sent_last_hour = frappe.db.count(
		DOCTYPE, {"user": user.name, "created_at": (">", add_to_date(now_datetime(), hours=-1))}
	)
	if sent_last_hour >= cfg.max_per_hour:
		raise PasswordResetError("Too many codes requested. Try again later.", kind="too_many")

	now = now_datetime()
	expires_at = add_to_date(now, minutes=cfg.valid_minutes)
	otp = _new_otp(cfg, mobile=user.mobile_no, issued_at=now, expires_at=expires_at)
	_close_open(user.name)
	frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"user": user.name,
			"purpose": purpose,
			"channel": "SMS",
			"destination": destination,
			"otp_hash": _otp_hash(user.name, otp),
			"new_password": new_password,
			"created_at": now,
			"expires_at": expires_at,
			"request_ip": request_ip,
		}
	).insert(ignore_permissions=True)
	return destination


def _end_sessions(user: str) -> None:
	"""After a new password: no Frappe session or oan_auth refresh token of the user survives
	(Keycloak's own sessions are ended by keycloak_admin.set_password)."""
	clear_sessions(user, force=True)
	revoke_all_for_user(user)


def _consume(user: frappe._dict | None, purpose: str, otp: str, new_password: str | None) -> None:
	"""Check the OTP and, when right, set the new password in Keycloak.

	``new_password`` is given for Reset; for Change it is the one kept on the row in step 1.
	A wrong OTP spends one try (Blocked after ``otp_max_attempts``). A right OTP whose password
	Keycloak refuses (policy) stays Pending, so a forgot-password user can try another password.
	"""
	cfg = config()
	row = (
		frappe.db.get_value(
			DOCTYPE,
			{"user": user.name, "purpose": purpose, "status": "Pending"},
			["name", "otp_hash", "expires_at", "attempts"],
			order_by="creation desc",
			as_dict=True,
			for_update=True,
		)
		if user
		else None
	)
	if not row:
		raise PasswordResetError(INVALID)

	now = now_datetime()
	# An OTP issued with the fixed code stops working as soon as Use Fixed OTP is turned off.
	issued_fixed = not cfg.use_fixed_otp and secrets.compare_digest(
		row.otp_hash or "", _otp_hash(user.name, cfg.fixed_otp)
	)
	if issued_fixed or now > get_datetime(row.expires_at):
		frappe.db.set_value(DOCTYPE, row.name, "status", "Expired")
		drop_new_passwords([row.name])
		raise PasswordResetError(INVALID)

	attempts = (row.attempts or 0) + 1
	if not secrets.compare_digest(row.otp_hash or "", _otp_hash(user.name, (otp or "").strip())):
		blocked = attempts >= cfg.max_attempts
		frappe.db.set_value(
			DOCTYPE, row.name, {"attempts": attempts, "status": "Blocked" if blocked else "Pending"}
		)
		if blocked:
			drop_new_passwords([row.name])
		raise PasswordResetError(INVALID)

	if new_password is None:
		new_password = get_decrypted_password(DOCTYPE, str(row.name), "new_password", raise_exception=False)
		if not new_password:
			raise PasswordResetError(INVALID)

	frappe.db.set_value(DOCTYPE, row.name, {"attempts": attempts, "verified_at": now})
	try:
		keycloak_admin.set_password(user.username, new_password)
	except keycloak_admin.KeycloakAdminError as exc:
		raise PasswordResetError(str(exc), kind=exc.kind) from exc

	frappe.db.set_value(DOCTYPE, row.name, {"status": "Used", "used_at": now_datetime()})
	drop_new_passwords([row.name])
	_end_sessions(user.name)


# Forgot password (signed out) --------------------------------------------------------------


def request_otp(username: str, request_ip: str | None = None) -> str:
	"""Issue a forgot-password OTP; returns the masked mobile number.

	Raises PasswordResetError ``otp_unavailable`` when no OTP can be sent, ``not_found`` for an
	unknown or disabled username and ``no_mobile`` when the user has no mobile number.
	"""
	cfg = config()
	_require_otp_channel(cfg)
	user = _find_user(username)
	if not user:
		raise PasswordResetError("User not found", kind="not_found")
	return _issue(user, RESET, cfg, request_ip)


def verify_otp_and_reset(username: str, otp: str, new_password: str) -> None:
	"""Check a forgot-password OTP and set ``new_password`` in Keycloak. Raises PasswordResetError."""
	_consume(_find_user(username), RESET, otp, new_password)


# Change password (signed in) ---------------------------------------------------------------


def _check_old_password(username: str, password: str, cfg: Config) -> None:
	"""Check the old password with Keycloak without signing the user in (no portal session or
	token is created), then end the Keycloak session the check opened."""
	try:
		session_id = check_password(
			username=username,
			password=password,
			key=keycloak_admin.login_key(),
			return_url=cfg.sso_return_url,
			timeout=cfg.sso_timeout_seconds,
		)
	except keycloak_admin.KeycloakAdminError as exc:
		raise PasswordResetError(str(exc), kind=exc.kind) from exc
	except SSOLoginError as exc:
		if exc.kind == "invalid_credentials":
			raise PasswordResetError("Old password is incorrect", kind="wrong_password") from exc
		kind = "config" if exc.kind == "invalid_key" else "unavailable"
		raise PasswordResetError(f"old password check failed: {exc.kind}: {exc}", kind=kind) from exc
	keycloak_admin.end_session(session_id)


def request_change_otp(user: str, old_password: str, new_password: str, request_ip: str | None = None) -> str:
	"""Check the old password, keep the new one (encrypted) and issue a change-password OTP;
	returns the masked mobile number."""
	cfg = config()
	row = _signed_in_user(user)
	_require_otp_channel(cfg)
	if not row.mobile_no:
		raise PasswordResetError("No mobile number is registered for this user", kind="no_mobile")
	if old_password == new_password:
		raise PasswordResetError("New password must be different from the old password", kind="same_password")
	_check_old_password(row.username, old_password, cfg)
	return _issue(row, CHANGE, cfg, request_ip, new_password=new_password)


def verify_change_otp(user: str, otp: str) -> None:
	"""Check a change-password OTP and set the password given in step 1. Raises PasswordResetError."""
	_consume(_signed_in_user(user), CHANGE, otp, None)
