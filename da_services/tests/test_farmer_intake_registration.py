"""Farmer Registry intake calls of the HTTP client, checked against stubbed Staff API envelopes."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

CONF_KEYS = (
	"farmer_registry_url",
	"farmer_registry_master_data_url",
	"farmer_registry_api_key",
	"farmer_registry_keycloak",
	"farmer_registry_ingest",
)


def _envelope(payload, status="SUCCESS", error=None):
	return {
		"response_header": {
			"response_status": status,
			"response_error_code": "E" if error else None,
			"response_error_message": error,
		},
		"response_body": {"response_payload": payload, "pagination_response": {}},
	}


class _Resp:
	def __init__(self, body, status_code=200):
		self._body, self.status_code, self.url, self.text = body, status_code, "https://x", str(body)

	def json(self):
		return self._body


class TestHttpIntake(IntegrationTestCase):
	def setUp(self):
		self._saved = {k: frappe.conf.get(k) for k in CONF_KEYS}
		frappe.conf.update(
			{
				"farmer_registry_url": "https://registry.test",
				"farmer_registry_master_data_url": "https://master.test",
				"farmer_registry_api_key": "static-test-token",
				"farmer_registry_keycloak": {},
				"farmer_registry_ingest": {"register_id": "reg-farmer", "intake_form_id": "form-1"},
			}
		)
		from da_services.integrations.farmer_registry.http import HTTPFarmerRegistryClient

		self.client = HTTPFarmerRegistryClient()
		# Staff calls forward the caller's SSO headers; tests have no live request.
		request_headers = {"Authorization": "Bearer sso-user-token", "X-CSRF-Token": "sso-csrf"}
		header_patch = patch(
			"da_services.integrations.farmer_registry.http.frappe.get_request_header",
			side_effect=lambda key, default=None: request_headers.get(key, default),
		)
		header_patch.start()
		self.addCleanup(header_patch.stop)

	def tearDown(self):
		for k, v in self._saved.items():
			if v is None:
				frappe.conf.pop(k, None)
			else:
				frappe.conf[k] = v

	@patch("da_services.integrations.farmer_registry.http.requests.post")
	def test_save_and_finalize_use_the_staff_envelope(self, post):
		post.side_effect = [
			_Resp(_envelope({"submission_id": "sub-1"})),
			_Resp(
				_envelope({"submission_id": "sub-1", "draft_status": "FINAL", "approval_status": "PENDING"})
			),
		]
		saved = self.client.save_intake_section(
			{"submission_id": None, "section_id": "s1", "section_payload": [{}]}
		)
		self.assertEqual((saved["success"], saved["submission_id"]), (True, "sub-1"))
		url, kwargs = post.call_args_list[0].args[0], post.call_args_list[0].kwargs
		self.assertEqual(url, "https://registry.test/intake-form-data/save_intake_form_submission")
		self.assertEqual(kwargs["json"]["request_body"]["request_payload"]["section_id"], "s1")
		self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sso-user-token")
		self.assertEqual(kwargs["headers"]["X-CSRF-Token"], "sso-csrf")
		self.assertEqual(kwargs["cookies"], {"X-CSRF-Token": "sso-csrf"})

		final = self.client.finalize_intake_submission("sub-1")
		self.assertEqual((final["draft_status"], final["approval_status"]), ("FINAL", "PENDING"))

	@patch("da_services.integrations.farmer_registry.http.requests.post")
	def test_validation_error_comes_back_readable(self, post):
		post.return_value = _Resp(
			_envelope(None, status="ERROR", error="Household: Other Land Owner are empty.")
		)
		saved = self.client.save_intake_section({"section_id": "s1"})
		self.assertFalse(saved["success"])
		self.assertEqual(saved["error_message"], "Household: Other Land Owner are empty.")

	@patch("da_services.integrations.farmer_registry.http.requests.post")
	def test_upload_is_multipart_without_json_content_type(self, post):
		post.return_value = _Resp(_envelope([{"document_id": "doc-9"}]))
		self.assertEqual(self.client.upload_document("id.pdf", b"%PDF", "application/pdf"), "doc-9")
		kwargs = post.call_args.kwargs
		self.assertEqual(kwargs["files"]["documents"], ("id.pdf", b"%PDF", "application/pdf"))
		self.assertNotIn("Content-Type", kwargs["headers"])
		self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sso-user-token")
		self.assertNotIn("json", kwargs)

	@patch("da_services.integrations.farmer_registry.http.requests.post")
	def test_master_data_calls_go_to_master_data_host(self, post):
		post.return_value = _Resp(_envelope({"attribute_values": [{"value_id": "MALE"}]}))
		self.assertEqual(self.client.get_attribute_values("GENDER"), [{"value_id": "MALE"}])
		self.assertEqual(post.call_args.args[0], "https://master.test/attributes/get_attribute_values")

	def test_master_data_url_is_required_for_intake(self):
		from da_services.integrations.farmer_registry.client import FarmerRegistryError

		frappe.conf["farmer_registry_master_data_url"] = None
		from da_services.integrations.farmer_registry.http import HTTPFarmerRegistryClient

		with self.assertRaises(FarmerRegistryError):
			HTTPFarmerRegistryClient().get_geo_levels()
