"""Forgot password and change password (api/v1/password_reset.py, services/password_reset.py).

Keycloak and the SSO old-password check are mocked; nothing leaves the site. Each test makes its
own delegated users and removes only those users and their OTP rows.
"""

import random
import unittest
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime
from frappe.utils.password import get_decrypted_password

from da_services.api.v1 import password_reset as api
from da_services.integrations import keycloak_admin
from da_services.integrations.sso import SSOLoginError
from da_services.services import password_reset as svc

DOCTYPE = "DA Password Reset OTP"
OTP = "482913"
NEW = "N3w-pass!word"
OLD = "0ld-pass!word"
SETTINGS = {
	"use_fixed_otp": 1,
	"fixed_otp": OTP,
	"otp_valid_minutes": 5,
	"otp_max_attempts": 3,
	"otp_resend_seconds": 60,
	"otp_max_per_hour": 3,
}


def _make_user(mobile: str | None = "random") -> frappe._dict:
	suffix = frappe.generate_hash(length=10)
	if mobile == "random":  # mobile_no is unique on User
		mobile = f"+2519{random.randint(10**7, 10**8 - 1)}"
	name = f"pwreset-{suffix}@iam.internal"
	frappe.get_doc(
		{
			"doctype": "User",
			"email": name,
			"first_name": "Pw Reset",
			"username": f"pwreset-{suffix}",
			"mobile_no": mobile,
			"enabled": 1,
			"send_welcome_email": 0,
		}
	).insert(ignore_permissions=True)
	return frappe._dict(name=name, username=f"pwreset-{suffix}", mobile=mobile)


class TestPasswordReset(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_single("DA Services Settings")
		self._saved = {k: settings.get(k) for k in SETTINGS}
		settings.update(SETTINGS)
		settings.save()

		self.user = _make_user()
		self.users = [self.user.name]
		self.set_password = MagicMock()
		self.check_password = MagicMock(return_value="kc-session-1")
		self.end_session = MagicMock()
		self.clear_sessions = MagicMock()
		self.revoke = MagicMock()
		self.sms_configured = MagicMock(return_value=False)  # OAN Messaging: off unless a test says so
		self.enqueue = MagicMock()
		self.send_sms = MagicMock()
		for target, mock in (
			("da_services.services.password_reset.sms_enabled", self.sms_configured),
			("da_services.services.password_reset.send_sms", self.send_sms),
			("da_services.services.password_reset.frappe.enqueue", self.enqueue),
			("da_services.services.password_reset.keycloak_admin.set_password", self.set_password),
			("da_services.services.password_reset.keycloak_admin.end_session", self.end_session),
			("da_services.services.password_reset.keycloak_admin.login_key", MagicMock(return_value="agent")),
			("da_services.services.password_reset.check_password", self.check_password),
			("da_services.services.password_reset.clear_sessions", self.clear_sessions),
			("da_services.services.password_reset.revoke_all_for_user", self.revoke),
		):
			self.enterContext(patch(target, mock))
		# The API commits; keep everything in the test transaction instead.
		self.enterContext(patch.object(frappe.local.db, "commit"))
		self._form_dict = frappe.local.form_dict

	def tearDown(self):
		frappe.local.form_dict = self._form_dict
		frappe.set_user("Administrator")
		rows = frappe.get_all(DOCTYPE, filters={"user": ("in", self.users)}, pluck="name")
		if rows:
			frappe.db.delete("__Auth", {"doctype": DOCTYPE, "name": ("in", [str(r) for r in rows])})
			frappe.db.delete(DOCTYPE, {"name": ("in", rows)})
		for user in self.users:
			frappe.delete_doc("User", user, ignore_permissions=True, force=True)
		settings = frappe.get_single("DA Services Settings")
		settings.update({k: v if v is not None else "" for k, v in self._saved.items()})
		settings.save()

	# helpers -----------------------------------------------------------------------------

	def _call(self, fn, **body):
		# Set the request-local dict: assigning frappe.form_dict would replace the proxy for
		# every later test in the run.
		frappe.local.form_dict = frappe._dict(body)
		frappe.response.pop("http_status_code", None)
		out = fn()
		return out, frappe.response.get("http_status_code")

	def _error(self, fn, **body):
		out, status = self._call(fn, **body)
		self.assertEqual(out["status"], "error", out)
		return status, out["code"]

	def _rows(self, user=None):
		return frappe.get_all(
			DOCTYPE,
			filters={"user": user or self.user.name},
			fields=["name", "purpose", "status", "otp_hash", "attempts", "created_at"],
			order_by="creation asc",
		)

	def _forgot(self):
		out, _status = self._call(api.forgot, username=self.user.username)
		self.assertEqual(out["status"], "success", out)
		return out

	def _change(self, old=OLD, new=NEW):
		frappe.set_user(self.user.name)
		return self._call(api.change, old_password=old, new_password=new)

	# forgot password ---------------------------------------------------------------------

	def test_forgot_stores_only_a_hash_and_masks_the_number(self):
		out = self._forgot()
		mobile = self.user.mobile
		self.assertEqual(out["data"]["destination"], f"{mobile[:-6]}****{mobile[-2:]}")
		(row,) = self._rows()
		self.assertEqual((row.purpose, row.status), ("Reset", "Pending"))
		self.assertEqual(len(row.otp_hash), 64)
		self.assertNotIn(OTP, row.otp_hash)

	def test_forgot_errors(self):
		self.assertEqual(self._error(api.forgot, username="nobody-here"), (404, "USER_NOT_FOUND"))
		self.assertEqual(self._error(api.forgot), (400, "VALIDATION_ERROR"))
		no_mobile = _make_user(mobile=None)
		self.users.append(no_mobile.name)
		self.assertEqual(self._error(api.forgot, username=no_mobile.username), (400, "NO_MOBILE"))

	def test_without_fixed_otp_or_sms_every_request_is_503(self):
		settings = frappe.get_single("DA Services Settings")
		settings.use_fixed_otp = 0
		settings.save()
		self.assertEqual(self._error(api.forgot, username=self.user.username), (503, "SERVICE_UNAVAILABLE"))
		out, status = self._change()
		self.assertEqual((status, out["code"]), (503, "SERVICE_UNAVAILABLE"))
		self.assertEqual(self._rows(), [])
		self.check_password.assert_not_called()

	def test_without_fixed_otp_a_random_otp_is_sent_by_sms_after_commit(self):
		settings = frappe.get_single("DA Services Settings")
		settings.use_fixed_otp = 0
		settings.save()
		self.sms_configured.return_value = True

		self._forgot()
		self.enqueue.assert_called_once()
		args, job = self.enqueue.call_args
		self.assertIs(args[0], svc.send_otp_sms)
		self.assertTrue(job["enqueue_after_commit"])
		self.assertEqual(job["mobile"], self.user.mobile)
		otp = job["text"].split("code is ")[1][:6]
		self.assertRegex(otp, r"^\d{6}$")
		self.assertNotIn(otp, str(self._rows()[0]))  # only the HMAC is stored
		self.assertEqual(self._rows()[0].otp_hash, svc._otp_hash(self.user.name, otp))
		self.assertIsNotNone(job["expires_at"].tzinfo)
		self.assertLessEqual((job["expires_at"] - job["issued_at"]).total_seconds(), 5 * 60)

		# The job hands the SMS straight to OAN Messaging's send_sms hook (never the outbox).
		job.pop("queue"), job.pop("enqueue_after_commit")
		svc.send_otp_sms(**job)
		self.send_sms.assert_called_once_with(
			receiver_list=[self.user.mobile], msg=job["text"], success_msg=False
		)

		out, _status = self._call(api.verify, username=self.user.username, otp=otp, new_password=NEW)
		self.assertEqual(out["status"], "success", out)
		self.set_password.assert_called_once_with(self.user.username, NEW)

	def test_a_failed_sms_is_logged_without_the_code(self):
		self.send_sms.side_effect = RuntimeError("OAN said no")
		with patch("da_services.services.password_reset.frappe.log_error") as log_error:
			svc.send_otp_sms(
				delivery_id="d-1",
				mobile="+251911223344",
				text="Your OpenAgriNet password code is 123456.",
				issued_at=now_datetime(),
				expires_at=now_datetime(),
			)
		logged = str(log_error.call_args)
		self.assertIn("d-1", logged)
		self.assertNotIn("123456", logged)
		self.assertNotIn("+251911223344", logged)

	def test_otp_valid_minutes_is_at_most_30(self):
		settings = frappe.get_single("DA Services Settings")
		settings.otp_valid_minutes = 31
		with self.assertRaises(frappe.ValidationError):
			settings.save()
		settings.reload()
		settings.otp_valid_minutes = 30
		settings.save()

	def test_with_fixed_otp_no_sms_is_sent(self):
		self._forgot()
		self.enqueue.assert_not_called()

	def test_verify_sets_the_password_and_ends_every_session(self):
		self._forgot()
		out, _status = self._call(api.verify, username=self.user.username, otp=OTP, new_password=NEW)
		self.assertEqual(out["status"], "success", out)
		self.set_password.assert_called_once_with(self.user.username, NEW)
		self.clear_sessions.assert_called_once_with(self.user.name, force=True)
		self.revoke.assert_called_once_with(self.user.name)
		self.assertEqual(self._rows()[0].status, "Used")

	def test_an_otp_cannot_be_used_twice(self):
		self._forgot()
		self._call(api.verify, username=self.user.username, otp=OTP, new_password=NEW)
		self.assertEqual(
			self._error(api.verify, username=self.user.username, otp=OTP, new_password=NEW),
			(400, "INVALID_OTP"),
		)
		self.set_password.assert_called_once()

	def test_an_expired_otp_is_refused(self):
		self._forgot()
		(row,) = self._rows()
		frappe.db.set_value(DOCTYPE, row.name, "expires_at", add_to_date(now_datetime(), minutes=-1))
		self.assertEqual(
			self._error(api.verify, username=self.user.username, otp=OTP, new_password=NEW),
			(400, "INVALID_OTP"),
		)
		self.assertEqual(self._rows()[0].status, "Expired")
		self.set_password.assert_not_called()

	def test_blocked_after_the_maximum_wrong_tries(self):
		self._forgot()
		for _ in range(3):
			self._error(api.verify, username=self.user.username, otp="000001", new_password=NEW)
		self.assertEqual((self._rows()[0].status, self._rows()[0].attempts), ("Blocked", 3))
		self.assertEqual(
			self._error(api.verify, username=self.user.username, otp=OTP, new_password=NEW),
			(400, "INVALID_OTP"),
		)
		self.set_password.assert_not_called()

	def test_resend_window_keeps_the_open_otp(self):
		self._forgot()
		self._forgot()
		self.assertEqual(len(self._rows()), 1)
		first = self._rows()[0].name
		frappe.db.set_value(DOCTYPE, first, "created_at", add_to_date(now_datetime(), seconds=-61))
		self._forgot()
		self.assertEqual([r.status for r in self._rows()], ["Expired", "Pending"])

	def test_the_username_is_matched_ignoring_case(self):
		# Keycloak usernames are lower case; a DA types their DA-ID as displayed, in upper case.
		out, _status = self._call(api.forgot, username=self.user.username.upper())
		self.assertEqual(out["status"], "success", out)
		out, _status = self._call(api.verify, username=self.user.username.upper(), otp=OTP, new_password=NEW)
		self.assertEqual(out["status"], "success", out)
		self.set_password.assert_called_once_with(self.user.username, NEW)

	def test_a_user_gets_at_most_otp_max_per_hour_codes(self):
		for _ in range(3):
			self._forgot()
			# step past the resend window so the next request issues a new OTP
			for row in self._rows():
				frappe.db.set_value(DOCTYPE, row.name, "created_at", add_to_date(row.created_at, seconds=-61))
		self.assertEqual(self._error(api.forgot, username=self.user.username), (429, "TOO_MANY_OTPS"))
		self.assertEqual([r.status for r in self._rows()], ["Expired", "Expired", "Pending"])
		# the open OTP still works
		out, _status = self._call(api.verify, username=self.user.username, otp=OTP, new_password=NEW)
		self.assertEqual(out["status"], "success", out)

	def test_a_fixed_otp_stops_working_when_use_fixed_otp_is_turned_off(self):
		self._forgot()
		settings = frappe.get_single("DA Services Settings")
		settings.use_fixed_otp = 0
		settings.save()
		self.assertEqual(
			self._error(api.verify, username=self.user.username, otp=OTP, new_password=NEW),
			(400, "INVALID_OTP"),
		)
		self.assertEqual(self._rows()[0].status, "Expired")
		self.set_password.assert_not_called()

	def test_keycloak_refusals_and_outages(self):
		self._forgot()
		self.set_password.side_effect = keycloak_admin.KeycloakAdminError("too short", kind="rejected")
		self.assertEqual(
			self._error(api.verify, username=self.user.username, otp=OTP, new_password="x"),
			(400, "PASSWORD_REJECTED"),
		)
		self.assertEqual(self._rows()[0].status, "Pending")  # the user may try another password

		self.set_password.side_effect = keycloak_admin.KeycloakAdminError("no realm user", kind="config")
		with patch("da_services.api.v1.password_reset.frappe.log_error") as log:
			self.assertEqual(
				self._error(api.verify, username=self.user.username, otp=OTP, new_password=NEW),
				(503, "SERVICE_UNAVAILABLE"),
			)
		log.assert_called_once()

	# change password ---------------------------------------------------------------------

	def test_change_checks_the_old_password_without_a_session_and_sets_the_step1_password(self):
		out, _status = self._change()
		self.assertEqual(out["status"], "success", out)
		kwargs = self.check_password.call_args.kwargs
		self.assertEqual(
			(kwargs["username"], kwargs["password"], kwargs["key"]), (self.user.username, OLD, "agent")
		)
		self.end_session.assert_called_once_with("kc-session-1")
		(row,) = self._rows()
		self.assertEqual(row.purpose, "Change")
		self.assertEqual(get_decrypted_password(DOCTYPE, str(row.name), "new_password"), NEW)

		out, _status = self._call(api.change_verify, otp=OTP)
		self.assertEqual(out["status"], "success", out)
		self.set_password.assert_called_once_with(self.user.username, NEW)
		self.assertIsNone(
			get_decrypted_password(DOCTYPE, str(row.name), "new_password", raise_exception=False)
		)
		self.clear_sessions.assert_called_once_with(self.user.name, force=True)

	def test_forgot_and_change_send_the_otp_to_the_da_hierarchy_mobile_first(self):
		from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root

		hierarchy_mobile = f"09{random.randint(10**7, 10**8 - 1)}"
		masked = f"{hierarchy_mobile[:-6]}****{hierarchy_mobile[-2:]}"
		# Other suites can leave the root as a leaf; parent insert requires is_group.
		ensure_root()
		frappe.db.set_value("DA Hierarchy", ROOT, "is_group", 1, update_modified=False)
		frappe.get_doc(
			{"doctype": "DA Hierarchy", "user": self.user.name, "mobile_number": hierarchy_mobile}
		).insert(ignore_permissions=True)
		try:
			self.assertEqual(self._forgot()["data"]["destination"], masked)
			out, _status = self._change()
			self.assertEqual(out["status"], "success", out)
			self.assertEqual(out["data"]["destination"], masked)
		finally:
			frappe.set_user("Administrator")
			frappe.db.delete("DA Hierarchy", {"user": self.user.name})

	def test_change_verify_takes_no_new_password(self):
		self._change()
		self._call(api.change_verify, otp=OTP, new_password=OLD)  # ignored
		self.set_password.assert_called_once_with(self.user.username, NEW)

	def test_change_refusals(self):
		frappe.set_user(self.user.name)
		self.assertEqual(self._error(api.change, old_password=OLD, new_password=OLD), (400, "SAME_PASSWORD"))
		self.check_password.side_effect = SSOLoginError("bad", kind="invalid_credentials")
		self.assertEqual(
			self._error(api.change, old_password="wrong", new_password=NEW), (400, "WRONG_PASSWORD")
		)
		frappe.set_user("Administrator")
		self.assertEqual(self._error(api.change, old_password=OLD, new_password=NEW), (403, "NOT_ALLOWED"))
		self.assertEqual(self._rows(), [])
		self.set_password.assert_not_called()

	def test_a_reset_otp_does_not_work_for_change_and_back(self):
		self._forgot()
		frappe.set_user(self.user.name)
		self.assertEqual(self._error(api.change_verify, otp=OTP), (400, "INVALID_OTP"))

		self._change()  # a new OTP closes the open Reset one
		frappe.set_user("Guest")
		self.assertEqual(
			self._error(api.verify, username=self.user.username, otp=OTP, new_password=NEW),
			(400, "INVALID_OTP"),
		)
		self.set_password.assert_not_called()


def _resp(status=200, body=None):
	r = MagicMock()
	r.status_code = status
	r.json.return_value = body if body is not None else {}
	r.content = b"x" if body is not None else b""
	return r


class TestKeycloakAdmin(unittest.TestCase):
	def _run(self, issuer, responses):
		service = frappe._dict(key="agent", issuer=issuer, admin_client_id="admin-cli")
		with (
			patch.object(keycloak_admin, "login_key", return_value="agent"),
			patch.object(keycloak_admin, "_timeout", return_value=5),
			patch.object(keycloak_admin.iam_settings, "iam_service", return_value=service),
			patch.object(keycloak_admin, "get_decrypted_password", return_value="s3cret"),
			patch.object(keycloak_admin.requests, "request", side_effect=responses) as request,
		):
			try:
				keycloak_admin.set_password("da-1", NEW)
			finally:
				self.calls = request.call_args_list

	def test_plain_http_keycloak_is_refused_before_any_call(self):
		with self.assertRaises(keycloak_admin.KeycloakAdminError) as ctx:
			self._run("http://kc.example/realms/staff", [])
		self.assertEqual(ctx.exception.kind, "config")
		self.assertEqual(self.calls, [])

	def test_no_redirects_and_a_user_missing_from_the_realm_is_config(self):
		with self.assertRaises(keycloak_admin.KeycloakAdminError) as ctx:
			self._run("https://kc.example/realms/staff", [_resp(200, {"access_token": "t"}), _resp(200, [])])
		self.assertEqual(ctx.exception.kind, "config")
		self.assertTrue(all(c.kwargs["allow_redirects"] is False for c in self.calls))

	def test_password_policy_refusal_is_rejected(self):
		with self.assertRaises(keycloak_admin.KeycloakAdminError) as ctx:
			self._run(
				"https://kc.example/realms/staff",
				[
					_resp(200, {"access_token": "t"}),
					_resp(200, [{"id": "u1", "username": "da-1"}]),
					_resp(400, {"error_description": "Invalid password: minimum length 12."}),
				],
			)
		self.assertEqual(
			(ctx.exception.kind, str(ctx.exception)), ("rejected", "Invalid password: minimum length 12.")
		)
