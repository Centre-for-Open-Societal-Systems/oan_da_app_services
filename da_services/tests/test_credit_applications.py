"""A2C credit pass-through tests."""

from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.integrations.a2c.client import (
	A2CError,
	HttpA2CClient,
	get_a2c_client,
	reset_client,
)
from da_services.services.utils import SETTINGS_DOCTYPE

BASE = "https://a2c.example"


class FakeResponse:
	def __init__(self, status, body=None, text=""):
		self.status_code = status
		self.payload = body if body is not None else {}
		self.text = text if text else json.dumps(self.payload)

	def json(self):
		if isinstance(self.payload, Exception):
			raise self.payload
		return self.payload


class TestHttpA2CListLoanApplications(unittest.TestCase):
	def setUp(self):
		self.auth_patch = patch(
			"da_services.integrations.a2c.client.frappe.get_request_header",
			side_effect=lambda name: "Bearer fe-token" if name == "Authorization" else None,
		)
		self.auth_patch.start()
		self.client = HttpA2CClient(BASE)

	def tearDown(self):
		self.auth_patch.stop()
		reset_client()

	def test_forwards_farmer_id_and_bearer(self):
		upstream = {
			"status": "success",
			"message": "ok",
			"data": [{"application_id": "APP-1", "farmer_id": "FR-123"}],
			"pagination": {"page": 1, "limit": 20, "total": 1},
		}
		with patch("da_services.integrations.a2c.client.requests.get") as get:
			get.return_value = FakeResponse(200, upstream)
			body = self.client.list_loan_applications("FR-123", page=2, page_size=10)

		self.assertEqual(body, upstream)
		args, kwargs = get.call_args
		self.assertEqual(args[0], f"{BASE}/v1/loan-applications")
		self.assertEqual(kwargs["params"]["farmer_id"], "FR-123")
		self.assertEqual(kwargs["params"]["page"], 2)
		self.assertEqual(kwargs["params"]["page_size"], 10)
		self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fe-token")

	def test_empty_data_forwarded(self):
		upstream = {"status": "success", "data": [], "pagination": {"total": 0}}
		with patch("da_services.integrations.a2c.client.requests.get") as get:
			get.return_value = FakeResponse(200, upstream)
			body = self.client.list_loan_applications("FR-NONE")
		self.assertEqual(body["data"], [])

	def test_missing_bearer_is_401(self):
		with patch(
			"da_services.integrations.a2c.client.frappe.get_request_header",
			return_value=None,
		):
			with self.assertRaises(A2CError) as ctx:
				self.client.list_loan_applications("FR-123")
		self.assertEqual(ctx.exception.status_code, 401)

	def test_full_profile_forwards_application_id(self):
		upstream = {
			"status": "success",
			"message": "Full profile retrieved successfully",
			"data": {"application_id": "APP-1", "status": "Submitted"},
		}
		with patch("da_services.integrations.a2c.client.requests.get") as get:
			get.return_value = FakeResponse(200, upstream)
			body = self.client.get_loan_application_full_profile("APP-1")

		self.assertEqual(body, upstream)
		args, kwargs = get.call_args
		self.assertEqual(args[0], f"{BASE}/v1/loan-applications/APP-1/full-profile")
		self.assertIsNone(kwargs.get("params"))
		self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fe-token")

	def test_full_profile_encodes_application_id(self):
		with patch("da_services.integrations.a2c.client.requests.get") as get:
			get.return_value = FakeResponse(200, {"status": "success", "data": {}})
			self.client.get_loan_application_full_profile("APP/2026")
		args, _kwargs = get.call_args
		self.assertEqual(args[0], f"{BASE}/v1/loan-applications/APP%2F2026/full-profile")

	def test_lead_credit_info_forwards_lead_id(self):
		upstream = {
			"status": "success",
			"message": "Lead credit information retrieved successfully",
			"data": [{"name": "LCR-1", "loan_amount": 78000.0}],
		}
		with patch("da_services.integrations.a2c.client.requests.get") as get:
			get.return_value = FakeResponse(200, upstream)
			body = self.client.get_lead_credit_info("LD-0345")

		self.assertEqual(body, upstream)
		args, kwargs = get.call_args
		self.assertEqual(args[0], f"{BASE}/v1/leads/LD-0345/credit-info")
		self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fe-token")

	def test_error_status_preserved_without_json(self):
		for code in (401, 403, 404):
			with self.subTest(status=code):
				with patch("da_services.integrations.a2c.client.requests.get") as get:
					get.return_value = FakeResponse(
						code,
						body=ValueError("No JSON"),
						text="<html>gateway</html>",
					)
					with self.assertRaises(A2CError) as ctx:
						self.client.list_loan_applications("FR-123")
				self.assertEqual(ctx.exception.status_code, code)

	def test_non_json_success_is_502(self):
		with patch("da_services.integrations.a2c.client.requests.get") as get:
			get.return_value = FakeResponse(200, body=ValueError("No JSON"), text="oops")
			with self.assertRaises(A2CError) as ctx:
				self.client.list_loan_applications("FR-123")
		self.assertEqual(ctx.exception.status_code, 502)


class TestA2CFactorySettings(IntegrationTestCase):
	def setUp(self):
		reset_client()
		self.settings = frappe.get_single(SETTINGS_DOCTYPE)
		self.previous_domain = self.settings.get("a2c_api_domain") or ""

	def tearDown(self):
		reset_client()
		self.settings.reload()
		self.settings.a2c_api_domain = self.previous_domain
		self.settings.save(ignore_permissions=True)
		frappe.clear_cache()

	def test_missing_a2c_api_domain_raises(self):
		self.settings.a2c_api_domain = ""
		self.settings.save(ignore_permissions=True)
		frappe.clear_cache()
		with self.assertRaises(A2CError) as ctx:
			get_a2c_client()
		self.assertEqual(ctx.exception.status_code, 503)
		self.assertIn("A2C API Domain", str(ctx.exception))

	def test_factory_builds_http_client(self):
		self.settings.a2c_api_domain = "a2c.example"
		self.settings.save(ignore_permissions=True)
		frappe.clear_cache()
		client = get_a2c_client()
		self.assertIsInstance(client, HttpA2CClient)
		self.assertEqual(client.base_url, "https://a2c.example")


def error_code(response: dict) -> str:
	return response.get("code") if response.get("status") == "error" else "ok"


class TestCreditApplicationsApi(IntegrationTestCase):
	def setUp(self):
		from da_services.api.v1 import credit as credit_api

		self.api = credit_api
		reset_client()
		frappe.local.response = frappe._dict()

	def tearDown(self):
		reset_client()
		frappe.local.response = frappe._dict()

	def test_blank_settings_domain_is_service_unavailable(self):
		with patch(
			"da_services.api.v1.credit.get_a2c_client",
			side_effect=A2CError("DA Services Settings: set A2C API Domain", status_code=503),
		):
			with patch("da_services.api.v1.credit.frappe.log_error") as log_error:
				body = self.api.list_farmer_credit_applications("FR-123")
		self.assertEqual(error_code(body), "SERVICE_UNAVAILABLE")
		self.assertEqual(frappe.response.get("http_status_code"), 503)
		log_error.assert_called_once()
		self.assertEqual(log_error.call_args.kwargs.get("title"), "A2C is not configured")

	def test_a2c_403_is_permission_denied(self):
		client = Mock()
		client.list_loan_applications.side_effect = A2CError("forbidden", status_code=403)
		with patch("da_services.api.v1.credit.get_a2c_client", return_value=client):
			body = self.api.list_farmer_credit_applications("FR-123")
		self.assertEqual(error_code(body), "PERMISSION_DENIED")

	def test_a2c_404_is_not_found(self):
		client = Mock()
		client.list_loan_applications.side_effect = A2CError("missing", status_code=404)
		with patch("da_services.api.v1.credit.get_a2c_client", return_value=client):
			body = self.api.list_farmer_credit_applications("FR-123")
		self.assertEqual(error_code(body), "NOT_FOUND")

	def test_a2c_5xx_is_service_unavailable(self):
		client = Mock()
		client.list_loan_applications.side_effect = A2CError("boom", status_code=503)
		with patch("da_services.api.v1.credit.get_a2c_client", return_value=client):
			with patch("da_services.api.v1.credit.frappe.log_error"):
				body = self.api.list_farmer_credit_applications("FR-123")
		self.assertEqual(error_code(body), "SERVICE_UNAVAILABLE")
		self.assertEqual(frappe.response.get("http_status_code"), 503)

	def test_full_profile_success(self):
		upstream = {
			"status": "success",
			"message": "Full profile retrieved successfully",
			"data": {"application_id": "APP-1", "status": "Submitted"},
		}
		client = Mock()
		client.get_loan_application_full_profile.return_value = upstream
		with patch("da_services.api.v1.credit.get_a2c_client", return_value=client):
			body = self.api.get_credit_application_full_profile("FR-123", "APP-1")
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data"), upstream)
		client.get_loan_application_full_profile.assert_called_once_with("APP-1")

	def test_full_profile_blank_application_id(self):
		body = self.api.get_credit_application_full_profile("FR-123", "  ")
		self.assertEqual(error_code(body), "VALIDATION_ERROR")

	def test_full_profile_404(self):
		client = Mock()
		client.get_loan_application_full_profile.side_effect = A2CError("missing", status_code=404)
		with patch("da_services.api.v1.credit.get_a2c_client", return_value=client):
			body = self.api.get_credit_application_full_profile("FR-123", "APP-MISSING")
		self.assertEqual(error_code(body), "NOT_FOUND")

	def test_lead_credit_info_success(self):
		upstream = {
			"status": "success",
			"message": "Lead credit information retrieved successfully",
			"data": [{"name": "LCR-1", "loan_amount": 78000.0}],
		}
		client = Mock()
		client.get_lead_credit_info.return_value = upstream
		with patch("da_services.api.v1.credit.get_a2c_client", return_value=client):
			body = self.api.get_lead_credit_info("FR-123", "LD-0345")
		self.assertEqual(body.get("status"), "success")
		self.assertEqual(body.get("data"), upstream)
		client.get_lead_credit_info.assert_called_once_with("LD-0345")

	def test_lead_credit_info_blank_lead_id(self):
		body = self.api.get_lead_credit_info("FR-123", "  ")
		self.assertEqual(error_code(body), "VALIDATION_ERROR")
