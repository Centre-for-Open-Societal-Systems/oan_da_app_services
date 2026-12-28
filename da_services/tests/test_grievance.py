"""Grievance API: thin proxy over a stubbed Grievance client (HTTP-only in production)."""

import json
from unittest.mock import create_autospec, patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.integrations.grievance.client import (
	GrievanceClient,
	GrievanceNotFound,
	GrievanceServiceError,
	GrievanceServiceUnavailable,
)
from da_services.services import constants as C

SUPERVISOR = "grv-test-supervisor@da.local"
DA_USER = "grv-test-da@da.local"


def _user(email, roles=None):
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = email.split("@")[0]
		u.send_welcome_email = 0
		u.insert(ignore_permissions=True, ignore_links=True)
	if roles:
		existing = set(frappe.get_roles(email))
		for role in roles:
			if role not in existing:
				frappe.get_doc("User", email).add_roles(role)
	return email


def _detail(**overrides) -> dict:
	"""One grievance case in the Grievance Service's own field names (timeline envelope)."""
	fields = {
		"ticket_id": "GRV-000001",
		"ticket_number": "GRV-000001",
		"status": "Open",
		"description": "Expected delivery has not arrived.",
		"service_category": "Supply Chain",
		"grievance_type": "Input Delivery",
		"submitter": {
			"name": "Abebe Bikila",
			"submitter_type": "Individual Farmer",
			"farmer_id": "FRM-000123",
			"is_anonymous": False,
		},
		"timeline": [
			{
				"entry_type": "created",
				"body": "Grievance submitted",
				"author_name": "Abebe Bikila",
				"created_on": "2026-09-20T10:00:00Z",
			}
		],
	}
	fields.update(overrides)
	return fields


class TestGrievanceAPI(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from da_services.api.router import ensure_routes_registered

		ensure_routes_registered()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.client = create_autospec(GrievanceClient, instance=True)
		self._get_client_patch = patch("da_services.api.v1.grievance.get_client", return_value=self.client)
		self._get_client_patch.start()
		_user(SUPERVISOR, [C.ROLE_SUPERVISOR])
		_user(DA_USER, [C.ROLE_DA])

	def tearDown(self):
		self._get_client_patch.stop()
		frappe.set_user("Administrator")
		super().tearDown()

	def _request(self, path, method="GET", data=None, user=None, multipart=False):
		import frappe.api
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request as WerkzeugRequest

		if user:
			frappe.set_user(user)

		query_string = None
		if "?" in path:
			path, query_string = path.split("?", 1)

		builder_kwargs = {
			"path": path,
			"method": method.upper(),
			"base_url": "http://testsite.localhost",
		}
		if query_string:
			builder_kwargs["query_string"] = query_string
		if data is not None:
			if multipart:
				builder_kwargs["data"] = data
				builder_kwargs["content_type"] = "multipart/form-data"
			else:
				builder_kwargs["json"] = data

		builder = EnvironBuilder(**builder_kwargs)
		req = WerkzeugRequest(builder.get_environ())

		frappe.local.request = req
		frappe.local.request_ip = "127.0.0.1"
		form_data = dict(req.args)
		if data:
			form_data.update(data)
		frappe.local.form_dict = frappe._dict(form_data)
		frappe.local.response = frappe._dict({})

		return frappe.api.handle(req)

	def test_list_grievances_as_supervisor(self):
		self.client.list_grievances.return_value = {
			"items": [
				{
					"ticket_number": "GRV-000001",
					"status": "Open",
					"service_category": "Supply Chain",
					"submitter_name": "Abebe Bikila",
					"farmer_id": "FRM-000123",
				}
			],
			"pagination": {"page": 1, "page_size": 10, "total_count": 1},
		}
		res = self._request("/api/v1/da-services/grievances", user=SUPERVISOR)
		self.assertEqual(res.status_code, 200)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["status"], "success")
		self.assertIsInstance(body["data"]["items"], list)
		self.assertEqual(body["data"]["items"][0]["farmer_id"], "FRM-000123")
		self.assertEqual(body["data"]["items"][0]["submitter_name"], "Abebe Bikila")

	def test_list_grievances_by_farmer_id(self):
		self.client.list_grievances.return_value = {
			"items": [],
			"pagination": {"page": 1, "page_size": 10, "total_count": 0},
		}
		res = self._request("/api/v1/da-services/grievances?farmer_id=FRM-000123", user=SUPERVISOR)
		self.assertEqual(res.status_code, 200)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["data"]["pagination"]["total_count"], 0)
		self.assertEqual(self.client.list_grievances.call_args.kwargs["farmer_id"], "FRM-000123")

	def test_list_forwards_sort_by_and_sort_order(self):
		self.client.list_grievances.return_value = {"items": [], "pagination": {}}
		res = self._request("/api/v1/da-services/grievances?sort_by=status&sort_order=asc", user=DA_USER)
		self.assertEqual(res.status_code, 200)
		kwargs = self.client.list_grievances.call_args.kwargs
		self.assertEqual(kwargs["sort_by"], "status")
		self.assertEqual(kwargs["sort_order"], "asc")

	def test_list_without_sort_keeps_the_upstream_default(self):
		self.client.list_grievances.return_value = {"items": [], "pagination": {}}
		res = self._request("/api/v1/da-services/grievances", user=DA_USER)
		self.assertEqual(res.status_code, 200)
		kwargs = self.client.list_grievances.call_args.kwargs
		self.assertNotIn("sort_by", kwargs)
		self.assertNotIn("sort_order", kwargs)

	def test_get_grievance_detail(self):
		self.client.get_grievance.return_value = _detail()
		res = self._request("/api/v1/da-services/grievances/GRV-000001", user=SUPERVISOR)
		self.assertEqual(res.status_code, 200)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["data"]["ticket_number"], "GRV-000001")
		self.assertEqual(body["data"]["submitter"]["farmer_id"], "FRM-000123")

	def test_get_unknown_grievance_404(self):
		self.client.get_grievance.side_effect = GrievanceNotFound("missing")
		res = self._request("/api/v1/da-services/grievances/GRV-999999", user=SUPERVISOR)
		self.assertIn(res.status_code, (404, 417))

	def test_submit_grievance(self):
		self.client.submit_grievance.return_value = {
			"ticket_number": "GRV-100001",
			"status": "Submitted",
			"attachments": [],
		}
		res = self._request(
			"/api/v1/da-services/grievances",
			method="POST",
			data={
				"subject": "API test grievance",
				"description": "Test via API",
				"category": "Supply Chain",
				"subcategory": "Input Delivery",
				"submitter_type": "Individual Farmer",
			},
			user=SUPERVISOR,
		)
		self.assertEqual(res.status_code, 201)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["data"]["ticket_number"], "GRV-100001")
		self.assertEqual(body["data"]["attachments"], [])
		self.client.submit_grievance.assert_called_once()
		# JSON creates may omit client_op_id; the server generates the upstream UUID.
		submission = self.client.submit_grievance.call_args.args[0]
		self.assertTrue(submission.client_submission_uuid)
		self.assertEqual(submission.files, [])

	def test_submit_grievance_skip_duplicate_check(self):
		self.client.submit_grievance.return_value = {"ticket_number": "GRV-VOICE-1"}
		cases = []
		for multipart in (False, True):
			cases.append((multipart, {}, False))
			for value in ("1", "true", "yes", "on", "TRUE", "Yes", "ON"):
				cases.append((multipart, {"skip_duplicate_check": value}, True))
			for value in ("0", "false", "FALSE", "no", "off", "", "unknown"):
				cases.append((multipart, {"skip_duplicate_check": value}, False))
		cases.extend(
			[
				(False, {"skip_duplicate_check": 1}, True),
				(False, {"skip_duplicate_check": True}, True),
				(False, {"skip_duplicate_check": 0}, False),
				(False, {"skip_duplicate_check": False}, False),
				(False, {"skip_duplicate_check": None}, False),
			]
		)
		for multipart, extra, expected in cases:
			with self.subTest(multipart=multipart, extra=extra):
				self.client.submit_grievance.reset_mock()
				res = self._request(
					"/api/v1/da-services/grievances",
					method="POST",
					data={
						"subject": "Voice grievance",
						"description": "Voice note submitted by development agent.",
						"submitter_type": "Individual Farmer",
						**extra,
					},
					user=DA_USER,
					multipart=multipart,
				)
				self.assertEqual(res.status_code, 201)
				self.client.submit_grievance.assert_called_once()
				submission = self.client.submit_grievance.call_args.args[0]
				self.assertIs(submission.skip_duplicate_check, expected)

	def test_skip_duplicate_check_preserves_required_fields(self):
		base = {
			"subject": "Voice grievance",
			"description": "Voice note submitted by development agent.",
			"submitter_type": "Individual Farmer",
			"skip_duplicate_check": "1",
		}
		cases = [
			({"subject": ""}, "Subject is required"),
			({"submitter_type": ""}, "submitter_type is required"),
			({"raised_for": "Farmer"}, "farmer_id is required"),
		]
		for multipart in (False, True):
			for overrides, message in cases:
				with self.subTest(multipart=multipart, overrides=overrides):
					res = self._request(
						"/api/v1/da-services/grievances",
						method="POST",
						data={**base, **overrides},
						user=DA_USER,
						multipart=multipart,
					)
					self.assertEqual(res.status_code, 400)
					self.assertIn(message, json.loads(res.get_data(as_text=True))["message"])
					self.client.submit_grievance.assert_not_called()

	def test_submit_grievance_requires_submitter_type(self):
		res = self._request(
			"/api/v1/da-services/grievances",
			method="POST",
			data={"subject": "No submitter type", "description": "Missing the mandatory type"},
			user=SUPERVISOR,
		)
		self.assertEqual(res.status_code, 400)
		self.client.submit_grievance.assert_not_called()

	def test_submit_for_farmer_keeps_farmer_id_and_name(self):
		self.client.submit_grievance.return_value = {
			"ticket_number": "GRV-F1",
			"farmer_id": "FRM-000555",
			"submitter_name": "Abebe Bikila",
		}
		res = self._request(
			"/api/v1/da-services/grievances",
			method="POST",
			data={
				"subject": "Farmer grievance",
				"description": "Raised on behalf of a farmer",
				"raised_for": "Farmer",
				"farmer_id": "FRM-000555",
				"submitter_name": "Abebe Bikila",
				"submitter_type": "Individual Farmer",
			},
			user=DA_USER,
		)
		self.assertEqual(res.status_code, 201)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["data"]["farmer_id"], "FRM-000555")
		self.assertEqual(body["data"]["submitter_name"], "Abebe Bikila")
		submission = self.client.submit_grievance.call_args.args[0]
		self.assertEqual(submission.farmer_id, "FRM-000555")
		self.assertEqual(submission.submitter_name, "Abebe Bikila")

	def test_submit_grievance_requires_subject(self):
		res = self._request(
			"/api/v1/da-services/grievances",
			method="POST",
			data={"description": "No subject"},
			user=SUPERVISOR,
		)
		self.assertNotEqual(res.status_code, 201)
		self.client.submit_grievance.assert_not_called()

	def test_timeline(self):
		self.client.get_timeline.return_value = {
			"ticket_number": "GRV-000002",
			"timeline": [
				{
					"entry_type": "created",
					"body": "",
					"author_name": DA_USER,
					"created_on": "2026-09-20T10:00:00Z",
				}
			],
		}
		res = self._request("/api/v1/da-services/grievances/GRV-000002/timeline", user=SUPERVISOR)
		self.assertEqual(res.status_code, 200)
		body = json.loads(res.get_data(as_text=True))
		self.assertIsInstance(body["data"]["timeline"], list)
		self.assertGreaterEqual(len(body["data"]["timeline"]), 1)

	def test_options(self):
		self.client.get_options.return_value = {"service_categories": [], "statuses": ["Open"]}
		res = self._request("/api/v1/da-services/grievances/options", user=SUPERVISOR)
		self.assertEqual(res.status_code, 200)
		body = json.loads(res.get_data(as_text=True))
		self.assertIn("service_categories", body["data"])

	def test_retry_sync(self):
		res = self._request(
			"/api/v1/da-services/grievances/sync/retry",
			method="POST",
			data={},
			user=SUPERVISOR,
		)
		self.assertEqual(res.status_code, 200)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["data"]["count"], 0)

	def test_da_sees_own_ticket_after_submit(self):
		self.client.submit_grievance.return_value = {"ticket_number": "GRV-DA-1", "status": "Submitted"}
		self.client.list_grievances.return_value = {
			"items": [{"ticket_number": "GRV-DA-1", "status": "Open", "service_category": "Supply Chain"}],
			"pagination": {"page": 1, "page_size": 10, "total_count": 1},
		}
		res = self._request(
			"/api/v1/da-services/grievances",
			method="POST",
			data={
				"subject": "DA own ticket test",
				"category": "Supply Chain",
				"submitter_type": "Individual Farmer",
			},
			user=DA_USER,
		)
		self.assertEqual(res.status_code, 201)

		res = self._request("/api/v1/da-services/grievances", user=DA_USER)
		self.assertEqual(res.status_code, 200)
		body = json.loads(res.get_data(as_text=True))
		tickets = [g["ticket_number"] for g in body["data"]["items"]]
		self.assertIn("GRV-DA-1", tickets)

	def test_body_complainant_id_ignored(self):
		"""Body complainant fields are not trusted; session user is the local fallback only."""
		self.client.submit_grievance.return_value = {"ticket_number": "GRV-SPOOF-1", "status": "Submitted"}
		self.client.get_grievance.return_value = _detail(
			ticket_id="GRV-SPOOF-1",
			ticket_number="GRV-SPOOF-1",
			submitter={
				"name": "Test DA",
				"submitter_type": "Individual Farmer",
				"farmer_id": None,
				"is_anonymous": False,
			},
		)
		res = self._request(
			"/api/v1/da-services/grievances",
			method="POST",
			data={
				"subject": "Spoofed identity test",
				"complainant_id": "DA-FAKE-999",
				"complainant_name": "Evil Actor",
				"submitter_type": "Individual Farmer",
			},
			user=DA_USER,
		)
		self.assertEqual(res.status_code, 201)
		submission = self.client.submit_grievance.call_args.args[0]
		self.assertEqual(submission.complainant_id, DA_USER)
		self.assertNotEqual(submission.complainant_name, "Evil Actor")

		res = self._request("/api/v1/da-services/grievances/GRV-SPOOF-1", user=DA_USER)
		detail = json.loads(res.get_data(as_text=True))
		self.assertNotEqual(detail["data"]["submitter"]["name"], "Evil Actor")

	def test_upstream_unavailable_returns_503(self):
		self.client.submit_grievance.side_effect = GrievanceServiceUnavailable("test")
		res = self._request(
			"/api/v1/da-services/grievances",
			method="POST",
			data={"subject": "Unavailable fallback test", "submitter_type": "Individual Farmer"},
			user=DA_USER,
		)
		self.assertEqual(res.status_code, 503)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["status"], "error")
		self.assertEqual(body["code"], "SERVICE_UNAVAILABLE")

	def test_list_upstream_fault_is_bad_gateway(self):
		self.client.list_grievances.side_effect = GrievanceServiceError("upstream refused: HTTP 401")
		res = self._request("/api/v1/da-services/grievances", user=DA_USER)

		self.assertEqual(res.status_code, 502)
		body = json.loads(res.get_data(as_text=True))
		self.assertEqual(body["status"], "error")
		self.assertEqual(body["code"], "BAD_GATEWAY")
		self.assertNotIn("401", body["message"])
