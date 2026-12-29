"""POST /sso/login: the ``X-Client`` header and the DA App's Development-Agent-only rule."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.api.v1 import sso as api
from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root
from da_services.da_settings.doctype.da_clients.da_clients import ensure_default_clients
from da_services.integrations.sso import SSOLoginResult
from da_services.services import da_service

DA_USER = "sso-da@example.com"
BOSS_USER = "sso-boss@example.com"
LONE_USER = "sso-lone@example.com"  # no DA Hierarchy node
DA_POS = "TEST_SSO_DA"
BOSS_POS = "TEST_SSO_BOSS"
TEST_CLIENT = "Test SSO Kiosk"
COOKIES = {"X-Access-Token": "at", "X-CSRF-Token": "ct", "session": "s1"}


def _user(email):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0}
		).insert(ignore_permissions=True)


class TestSSOLoginClient(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		for code, is_da in ((DA_POS, 1), (BOSS_POS, 0)):
			if not frappe.db.exists("DA Position", code):
				frappe.get_doc(
					{"doctype": "DA Position", "position_code": code, "position_name": code}
				).insert(ignore_permissions=True)
			frappe.db.set_value("DA Position", code, {"is_development_agent": is_da, "is_active": 1})
		ensure_root()
		for email, position in ((DA_USER, DA_POS), (BOSS_USER, BOSS_POS), (LONE_USER, None)):
			_user(email)
			if position and not frappe.db.exists("DA Hierarchy", {"user": email}):
				frappe.get_doc(
					{
						"doctype": "DA Hierarchy",
						"user": email,
						"full_name": email.split("@")[0],
						"parent_da_hierarchy": ROOT,
						"designation": position,
					}
				).insert(ignore_permissions=True)
		ensure_default_clients()  # DA Web (open) and DA App (Development Agents only)
		frappe.local.response = frappe._dict()

	def tearDown(self):
		frappe.set_user("Administrator")
		for name in frappe.get_all(
			"DA Hierarchy", filters={"user": ("in", [DA_USER, BOSS_USER, LONE_USER])}, pluck="name"
		):
			frappe.delete_doc("DA Hierarchy", name, ignore_permissions=True, force=True)
		frappe.db.delete("DA Position", {"name": ("in", [DA_POS, BOSS_POS])})
		if frappe.db.exists("DA Clients", TEST_CLIENT):
			frappe.delete_doc("DA Clients", TEST_CLIENT, ignore_permissions=True, force=True)
		frappe.form_dict.clear()

	def _login(self, client, user=DA_USER, end_login_error=None):
		"""Call the endpoint with a faked Keycloak login for ``user``. Returns (body, status, login, end)."""
		frappe.form_dict.clear()
		frappe.form_dict.update({"username": "u", "password": "p", "key": "agent", "client": "DA App"})
		headers = {} if client is None else {api.CLIENT_HEADER.lower(): client}
		frappe.local.response = frappe._dict()
		result = SSOLoginResult(
			access_token="at", csrf_token="ct", user={"user": user, "roles": []}, cookies=dict(COOKIES)
		)
		with (
			patch.object(api, "sso_login", return_value=result) as login,
			patch.object(api, "end_login", side_effect=end_login_error) as end,
			patch.object(
				api.frappe,
				"get_request_header",
				side_effect=lambda name, default=None: headers.get(name.lower(), default),
			),
		):
			out = api.login()
		return out, frappe.local.response.get("http_status_code"), login, end

	# -- client ----------------------------------------------------------------------

	def test_missing_or_unknown_client_is_an_unauthorized_application(self):
		for client in (None, "", "   ", "Other", "DA Mobile"):
			out, status, login, _end = self._login(client)
			self.assertEqual(status, 400, client)
			self.assertEqual(out["message"], "Unauthorized Application")
			self.assertEqual(out["code"], "VALIDATION_ERROR")
			login.assert_not_called()  # refused before Keycloak is called

	def test_client_ignores_case_and_spaces(self):
		out, status, _login, _end = self._login("  da app ", user=BOSS_USER)
		self.assertEqual(status, 403)  # read as DA App, so the rule applied
		out, status, _login, _end = self._login("da web", user=BOSS_USER)
		self.assertIsNone(status)
		self.assertEqual(out["data"]["access_token"], "at")

	# -- DA Web ----------------------------------------------------------------------

	def test_da_web_lets_in_anyone_who_can_log_in(self):
		for user in (DA_USER, BOSS_USER, LONE_USER):
			out, status, _login, end = self._login("DA Web", user=user)
			self.assertIsNone(status, user)
			self.assertEqual(out["data"]["access_token"], "at")
			end.assert_not_called()

	# -- DA App ----------------------------------------------------------------------

	def test_da_app_lets_in_a_development_agent(self):
		out, status, _login, end = self._login("DA App", user=DA_USER)
		self.assertIsNone(status)
		self.assertEqual(out["data"]["access_token"], "at")
		self.assertEqual(out["data"]["csrf_token"], "ct")
		end.assert_not_called()

	def test_da_app_refuses_a_non_da_position_and_logs_out(self):
		out, status, _login, end = self._login("DA App", user=BOSS_USER)
		self.assertEqual(status, 403)
		self.assertEqual(out["code"], "ACCOUNT_NOT_ALLOWED")
		self.assertIn("Development Agents only", out["message"])
		self.assertNotIn("data", out)
		end.assert_called_once_with("agent", COOKIES)

	def test_da_app_refuses_an_inactive_da_position(self):
		frappe.db.set_value("DA Position", DA_POS, "is_active", 0)
		_out, status, _login, _end = self._login("DA App", user=DA_USER)
		self.assertEqual(status, 403)

	def test_da_app_refuses_a_user_without_a_hierarchy_node(self):
		_out, status, _login, end = self._login("DA App", user=LONE_USER)
		self.assertEqual(status, 403)
		end.assert_called_once()

	def test_da_app_refuses_a_development_agent_with_an_inactive_node(self):
		frappe.db.set_value("DA Hierarchy", {"user": DA_USER}, "status", "Inactive")
		_out, status, _login, end = self._login("DA App", user=DA_USER)
		self.assertEqual(status, 403)
		end.assert_called_once()

	def test_a_failed_logout_still_refuses(self):
		with patch.object(api.frappe, "log_error") as log_error:
			out, status, _login, _end = self._login(
				"DA App", user=BOSS_USER, end_login_error=RuntimeError("IAM down")
			)
		self.assertEqual(status, 403)
		self.assertEqual(out["code"], "ACCOUNT_NOT_ALLOWED")
		log_error.assert_called_once()

	# -- DA Clients rows decide --------------------------------------------------------

	def test_a_new_restricted_client_works_without_code(self):
		frappe.get_doc(
			{"doctype": "DA Clients", "client_name": TEST_CLIENT, "restrict_to_development_agents": 1}
		).insert(ignore_permissions=True)
		_out, status, _login, _end = self._login(TEST_CLIENT, user=BOSS_USER)
		self.assertEqual(status, 403)
		_out, status, _login, _end = self._login(TEST_CLIENT, user=DA_USER)
		self.assertIsNone(status)

	def test_client_name_is_trimmed_and_stays_the_header_value(self):
		doc = frappe.get_doc({"doctype": "DA Clients", "client_name": f"  {TEST_CLIENT} "}).insert(
			ignore_permissions=True
		)
		self.assertEqual(doc.name, TEST_CLIENT)
		self.assertTrue(frappe.get_meta("DA Clients").get_field("client_name").set_only_once)
		# Frappe keeps a field-named DocType's field equal to its name, so an edit does not stick
		doc.client_name = "Renamed Kiosk"
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("DA Clients", TEST_CLIENT, "client_name"), TEST_CLIENT)
		_out, status, _login, _end = self._login(TEST_CLIENT, user=DA_USER)
		self.assertIsNone(status)
		_out, status, _login, _end = self._login("Renamed Kiosk", user=DA_USER)
		self.assertEqual(status, 400)

	def test_unticking_restrict_opens_the_client(self):
		doc = frappe.get_doc("DA Clients", "DA App")
		doc.restrict_to_development_agents = 0
		doc.save(ignore_permissions=True)
		try:
			_out, status, _login, _end = self._login("DA App", user=BOSS_USER)
			self.assertIsNone(status)
		finally:
			doc.restrict_to_development_agents = 1
			doc.save(ignore_permissions=True)

	def test_a_disabled_client_is_an_unauthorized_application(self):
		frappe.get_doc({"doctype": "DA Clients", "client_name": TEST_CLIENT, "enabled": 0}).insert(
			ignore_permissions=True
		)
		out, status, login, _end = self._login(TEST_CLIENT, user=DA_USER)
		self.assertEqual(status, 400)
		self.assertEqual(out["message"], "Unauthorized Application")
		login.assert_not_called()

	# -- helpers ---------------------------------------------------------------------

	def test_is_development_agent_user(self):
		self.assertTrue(da_service.is_development_agent_user(DA_USER))
		self.assertFalse(da_service.is_development_agent_user(BOSS_USER))
		self.assertFalse(da_service.is_development_agent_user(LONE_USER))
		self.assertFalse(da_service.is_development_agent_user(None))
		self.assertEqual(da_service.user_designation(BOSS_USER), BOSS_POS)
