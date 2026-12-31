"""HTTP grievance client: FE bearer forwarding and collection mapping.

These tests do not call the live service. They check that each step's response
is what the next step sends.
"""

import json
import unittest
from unittest.mock import patch

import frappe

from da_services.integrations.grievance.client import (
	GrievanceNotFound,
	GrievanceRejected,
	GrievanceServiceError,
	GrievanceServiceUnavailable,
	HttpGrievanceClient,
	get_client,
)
from da_services.integrations.grievance.mapper import (
	location_text,
	ticket_from_duplicate,
	to_upstream_submission,
)
from da_services.integrations.grievance.schemas import GrievanceSubmission

BASE = "https://grievance.example"


class _Response:
	def __init__(self, status, body=None, text="", headers=None, url="", set_cookies=None):
		self.status_code = status
		self._body = body if body is not None else {}
		self.text = text if text else json.dumps(self._body)
		self.headers = headers or {}
		self.url = url
		self.set_cookies = set_cookies or []

	def json(self):
		if isinstance(self._body, Exception):
			raise self._body
		return self._body


def _submission(**overrides) -> GrievanceSubmission:
	fields = dict(
		complainant_id="DA-000001",
		complainant_name="Abebe Kebede",
		complainant_role="Development Agent",
		subject="Fertilizer voucher",
		description="The fertilizer voucher never arrived at the kebele office.",
		category="Inputs",
		subcategory="Fertilizer Shortage",
		client_submission_uuid="uuid-1",
		submitter_type="Individual Farmer",
		submitter_name="Abebe Bikila",
		farmer_id="FRM-000123",
		contact_mobile="+251911887766",
		contact_email="farmer@example.com",
		administrative_area="kebele-ET140108101008",
		administrative_unit="Kebele 01 Center",
		desired_outcome="Reissue the fertilizer voucher.",
	)
	fields.update(overrides)
	return GrievanceSubmission(**fields)


class TestUpstreamMapping(unittest.TestCase):
	def test_k6_body(self):
		body = to_upstream_submission(_submission())
		self.assertEqual(body["submission_channel"], "Development Agent Assisted")
		self.assertEqual(body["client_submission_uuid"], "uuid-1")
		self.assertEqual(body["submitter_type"], "Individual Farmer")
		self.assertEqual(body["submitter_name"], "Abebe Bikila")
		self.assertEqual(body["farmer_id"], "FRM-000123")
		self.assertEqual(body["contact_mobile"], "+251911887766")
		self.assertEqual(body["contact_email"], "farmer@example.com")
		self.assertEqual(body["administrative_area"], "kebele-ET140108101008")
		self.assertEqual(body["administrative_unit"], "Kebele 01 Center")
		self.assertEqual(body["service_category"], "Inputs")
		self.assertEqual(body["grievance_type"], "Fertilizer Shortage")
		self.assertIn("Fertilizer voucher", body["description"])
		self.assertIn("never arrived", body["description"])
		self.assertEqual(body["desired_outcome"], "Reissue the fertilizer voucher.")
		self.assertEqual(body["is_anonymous"], 0)
		self.assertEqual(body["consent_given"], 1)
		self.assertNotIn("complainant_id", body)
		self.assertNotIn("priority", body)

	def test_k6_body_skip_duplicate_check(self):
		body = to_upstream_submission(_submission(skip_duplicate_check=True))
		self.assertEqual(body["skip_duplicate_check"], 1)
		self.assertIs(type(body["skip_duplicate_check"]), int)
		self.assertNotIn("skip_duplicate_check", to_upstream_submission(_submission()))
		self.assertNotIn(
			"skip_duplicate_check", to_upstream_submission(_submission(skip_duplicate_check=False))
		)

	def test_k6_body_omits_blank_contact_email(self):
		body = to_upstream_submission(_submission(contact_email=None))
		self.assertNotIn("contact_email", body)
		body = to_upstream_submission(_submission(contact_email=""))
		self.assertNotIn("contact_email", body)

	def test_duplicate_message_names_the_original_ticket(self):
		text = "This submission has already been filed as B-001-0012-0."
		self.assertEqual(ticket_from_duplicate(text), "B-001-0012-0")


class TestHttpClient(unittest.TestCase):
	def setUp(self):
		self._auth = patch(
			"da_services.integrations.grievance.client.frappe.get_request_header",
			side_effect=lambda name: "Bearer fe-sso-token" if name == "Authorization" else None,
		)
		self._auth.start()
		self.addCleanup(self._auth.stop)

	def _client(self):
		return HttpGrievanceClient(BASE, timeout=5)

	def test_get_client_reads_timeouts_and_base_url_from_settings(self):
		settings = frappe._dict(
			{
				"grievance_base_url": "grievance.example",
				"grievance_timeout_seconds": 3,
				"grievance_transfer_timeout_seconds": 9,
			}
		)
		with patch("frappe.get_cached_doc", return_value=settings):
			client = get_client()
		self.assertEqual(client.base_url, BASE)
		self.assertEqual(client.timeout, 3)
		self.assertEqual(client.transfer_timeout, 9)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_forwards_fe_authorization_bearer(self, request):
		request.return_value = _Response(
			200, {"status": "success", "data": {"ticket_number": "B-1", "status": "Submitted"}}
		)
		with patch(
			"da_services.integrations.grievance.client.frappe.get_request_header",
			side_effect=lambda name: "Bearer from-request" if name == "Authorization" else None,
		):
			HttpGrievanceClient(BASE, timeout=5).submit_grievance(_submission())
		headers = request.call_args.kwargs["headers"]
		self.assertEqual(headers["Authorization"], "Bearer from-request")

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_404_is_not_found(self, request):
		request.return_value = _Response(404, {"status": "error", "message": "Not found"})
		with self.assertRaises(GrievanceNotFound):
			self._client().get_grievance("missing")

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_submit_list_detail_and_timeline_use_the_token_and_ticket(self, request):
		ticket = "B-014-0007-6"
		request.side_effect = [
			_Response(200, {"status": "success", "data": {"ticket_number": ticket, "status": "Submitted"}}),
			_Response(
				200,
				{
					"status": "success",
					"data": {
						"items": [
							{
								"ticket_number": ticket,
								"status": "Submitted",
								"service_category": "Inputs",
								"grievance_type": "FERTILIZER_SHORTAGE",
								"grievance_type_name": "Fertilizer Shortage",
								"submitter_name": "Abebe Bikila",
								"farmer_id": "FRM-000123",
								"creation": "2026-10-27T10:00:00Z",
								"modified": "2026-10-28T10:00:00Z",
								"administrative_area": "kebele-ET140108101008",
								"administrative_unit": "Kebele 01 Center",
							}
						],
						"pagination": {"total_count": 1},
					},
				},
			),
			_Response(
				200,
				{
					"status": "success",
					"data": {
						"ticket_number": ticket,
						"status": "Submitted",
						"description": "The fertilizer voucher never arrived.",
						"service_category": "Inputs",
						"grievance_type": "FERTILIZER_SHORTAGE",
						"grievance_type_name": "Fertilizer Shortage",
						"administrative_area": "kebele-ET140108101008",
						"submitter": {
							"name": "Abebe Bikila",
							"submitter_type": "Individual Farmer",
							"farmer_id": "FRM-000123",
							"is_anonymous": False,
						},
						"sla": {"sla_due_date": "2026-11-10T00:00:00Z", "is_paused": False},
						"timeline": [
							{
								"entry_type": "submission",
								"body": "The fertilizer voucher never arrived.",
								"author_name": "Abebe Bikila",
								"created_on": "2026-10-27T10:00:00Z",
							}
						],
					},
				},
			),
			_Response(
				200,
				{
					"status": "success",
					"data": {
						"ticket_number": ticket,
						"timeline": [
							{
								"entry_type": "submission",
								"body": "filed",
								"author_role": "Individual Farmer",
								"created_on": "2026-10-27T10:00:00Z",
							}
						],
					},
				},
			),
		]
		client = self._client()
		created = client.submit_grievance(_submission())
		self.assertEqual(created["ticket_number"], ticket)
		sent = request.call_args_list[0]
		self.assertEqual(sent.args[0], "POST")
		self.assertEqual(sent.args[1], f"{BASE}/v1/grievances")
		self.assertEqual(sent.kwargs["headers"]["Authorization"], "Bearer fe-sso-token")
		self.assertEqual(sent.kwargs["json"]["client_submission_uuid"], "uuid-1")
		self.assertNotIn("X-CSRF-Token", sent.kwargs["headers"])

		data = client.list_grievances(
			complainant_id="DA-000001", farmer_id="FRM-000123", page=1, page_size=20
		)
		self.assertEqual(data["pagination"]["total_count"], 1)
		row = data["items"][0]
		self.assertEqual(row["ticket_number"], ticket)
		self.assertEqual(row["service_category"], "Inputs")
		self.assertEqual(row["grievance_type_name"], "Fertilizer Shortage")
		self.assertEqual(row["farmer_id"], "FRM-000123")
		self.assertEqual(row["creation"], "2026-10-27T10:00:00Z")
		self.assertEqual(row["modified"], "2026-10-28T10:00:00Z")
		list_call = request.call_args_list[1]
		self.assertNotIn("complainant_id", list_call.kwargs["params"])
		self.assertEqual(list_call.kwargs["params"]["farmer_id"], "FRM-000123")
		self.assertEqual(list_call.kwargs["params"]["sort_order"], "desc")
		self.assertNotIn("sort_by", list_call.kwargs["params"])

		detail = client.get_grievance(ticket)
		self.assertEqual(detail["ticket_number"], ticket)
		self.assertEqual(detail["service_category"], "Inputs")
		self.assertEqual(detail["grievance_type"], "FERTILIZER_SHORTAGE")
		self.assertEqual(detail["submitter"]["farmer_id"], "FRM-000123")
		self.assertEqual(detail["sla"]["sla_due_date"], "2026-11-10T00:00:00Z")
		self.assertFalse(detail["sla"]["is_paused"])
		self.assertEqual(
			request.call_args_list[2].args[1],
			f"{BASE}/v1/grievances/{ticket}/timeline",
		)

		timeline = client.get_timeline(ticket)
		self.assertEqual(
			request.call_args_list[3].args[1],
			f"{BASE}/v1/grievances/{ticket}/timeline",
		)
		self.assertEqual(timeline["timeline"][0]["entry_type"], "submission")
		self.assertEqual(timeline["timeline"][0]["body"], "filed")

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_list_forwards_filters_and_passes_rows_through(self, request):
		request.return_value = _Response(
			200,
			{
				"status": "success",
				"data": {
					"items": [
						{
							"ticket_number": "B-014-0007-6",
							"status": "Submitted",
							"description": "Seed arrived late.",
							"service_category": "Inputs",
							"submitter_name": "Agent Walk-in Farmer",
							"administrative_hierarchy": {
								"kebele": "Kebele 01",
								"woreda": "Adama",
								"zone": "East Shewa",
								"region": "Oromia",
							},
						}
					],
					"pagination": {"total_count": 1},
				},
			},
		)
		data = self._client().list_grievances(
			page=2,
			page_size=10,
			status="Submitted,In Progress",
			region=["ET04", "ET05"],
			zone="East Shewa",
			kebele="Kebele 01",
			category="Inputs",
			department="Agriculture",
			channel="Web Portal",
			escalated="0",
			is_anonymous=False,
			sort_by="creation",
			sort_order="asc",
			search="seed",
		)
		self.assertEqual(data["pagination"]["total_count"], 1)
		self.assertEqual(data["items"][0]["administrative_hierarchy"]["kebele"], "Kebele 01")
		params = request.call_args.kwargs["params"]
		self.assertEqual(params["page"], 2)
		self.assertEqual(params["page_size"], 10)
		self.assertEqual(params["status"], "Submitted,In Progress")
		self.assertEqual(params["region"], "ET04,ET05")
		self.assertEqual(params["zone"], "East Shewa")
		self.assertEqual(params["kebele"], "Kebele 01")
		self.assertEqual(params["category"], "Inputs")
		self.assertEqual(params["department"], "Agriculture")
		self.assertEqual(params["channel"], "Web Portal")
		self.assertEqual(params["escalated"], "0")
		self.assertEqual(params["is_anonymous"], "0")
		self.assertEqual(params["sort_by"], "creation")
		self.assertEqual(params["sort_order"], "asc")
		self.assertEqual(params["search"], "seed")
		self.assertNotIn("complainant_id", params)

	def test_location_falls_back_to_area_names(self):
		self.assertEqual(
			location_text({"woreda": "Adama", "region": "Oromia"}),
			"Adama, Oromia",
		)
		self.assertEqual(
			location_text({"administrative_hierarchy": {"woreda": "Adama", "region": "Oromia"}}),
			"Adama, Oromia",
		)
		self.assertEqual(
			location_text({"administrative_area": "kebele-ET140108101008"}),
			"kebele-ET140108101008",
		)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_repeated_uuid_returns_the_named_ticket(self, request):
		request.return_value = _Response(
			417,
			{"status": "error", "message": "This submission has already been filed as B-014-0007-6."},
		)
		result = self._client().submit_grievance(_submission())
		self.assertEqual(result, {"ticket_number": "B-014-0007-6"})

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_summary_passes_through_a_success_payload(self, request):
		cards = {
			"cards": [
				{"status": "All", "label": "All", "count": 4, "order": 1, "is_terminal": False},
				{
					"status": "In Progress",
					"label": "In Progress",
					"count": 2,
					"order": 2,
					"is_terminal": False,
				},
			]
		}
		request.return_value = _Response(
			200,
			{"status": "success", "message": "Grievance status summary fetched successfully", "data": cards},
		)
		summary = self._client().get_summary()
		self.assertEqual(summary, cards)
		self.assertEqual(request.call_args.args[0], "GET")
		self.assertEqual(request.call_args.args[1], f"{BASE}/v1/grievances/summary")
		self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer fe-sso-token")

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_summary_upstream_http_failure(self, request):
		request.return_value = _Response(503, {"status": "error", "message": "upstream down"})
		with self.assertRaises(GrievanceServiceUnavailable):
			self._client().get_summary()

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_summary_rejects_http_200_error_body(self, request):
		request.return_value = _Response(
			200,
			{"status": "error", "message": "Not permitted to read grievances."},
		)
		with self.assertRaises(GrievanceRejected) as raised:
			self._client().get_summary()
		self.assertIn("Not permitted", str(raised.exception))

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_summary_rejects_a_non_object_success_body(self, request):
		request.return_value = _Response(200, {"status": "success", "data": ["not", "a", "summary"]})
		with self.assertRaises(GrievanceServiceError):
			self._client().get_summary()

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_options_keep_labels_and_load_statuses_with_the_token(self, request):
		request.side_effect = [
			_Response(
				200,
				{
					"status": "success",
					"data": {
						"service_categories": [
							{"value": "Inputs", "label": "Agricultural Inputs", "code": "IN"}
						],
						"grievance_types": [
							{"value": "FERTILIZER_SHORTAGE", "label": "Fertilizer Shortage", "code": "FS"}
						],
						"submitter_types": [{"type_name": "Individual Farmer", "code": "IND_FARMER"}],
						"submission_types": [{"type_name": "Development Agent Assisted", "code": "DA"}],
					},
				},
			),
			_Response(
				200,
				{
					"status": "success",
					"data": {
						"statuses": [
							{
								"status": "Submitted",
								"label": "Submitted",
								"order": 1,
								"is_open": 1,
								"is_terminal": 0,
							}
						],
						"departments": [{"department_id": "AG", "department_name": "Agriculture"}],
						"service_categories": [{"value": "Inputs", "label": "Agricultural Inputs"}],
						"grievance_types": [{"value": "FERTILIZER_SHORTAGE", "label": "Fertilizer Shortage"}],
						"submission_channels": ["Development Agent Assisted"],
					},
				},
			),
		]
		options = self._client().get_options(service_category="Inputs")
		self.assertEqual(options["service_categories"][0]["value"], "Inputs")
		self.assertEqual(options["service_categories"][0]["label"], "Agricultural Inputs")
		self.assertEqual(options["service_categories"][0]["code"], "IN")
		self.assertEqual(options["grievance_types"][0]["label"], "Fertilizer Shortage")
		self.assertEqual(options["statuses"][0]["status"], "Submitted")
		self.assertEqual(options["departments"][0]["department_name"], "Agriculture")
		intake, staff = request.call_args_list
		self.assertTrue(intake.args[1].endswith("/v1/submitters/options"))
		self.assertNotIn("Authorization", intake.kwargs["headers"])
		self.assertEqual(intake.kwargs["params"]["service_category"], "Inputs")
		self.assertTrue(staff.args[1].endswith("/v1/grievances/options"))
		self.assertEqual(staff.kwargs["headers"]["Authorization"], "Bearer fe-sso-token")
		self.assertEqual(staff.kwargs["params"]["service_category"], "Inputs")

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_farmer_documents_pass_through_as_sent(self, request):
		payload = {
			"items": [
				{
					"attachment": "GR-ATT-000042",
					"ticket_number": "3-001-002A-0",
					"file_name": "land_certificate.pdf",
					"mime_type": "application/pdf",
					"size_bytes": 284311,
					"document_type": "Land Certificate",
					"timeline_entry": None,
					"scan_status": "Clean",
					"scanned_at": "2026-01-20T10:16:02+03:00",
					"uploaded_by_user": None,
					"uploaded_by_submitter": "GSP-000981",
					"uploaded_on": "2026-01-20T10:15:00+03:00",
					"view_url": "/api/v1/attachments/GR-ATT-000042/view",
				}
			],
			"pagination": {"page": 1, "page_size": 20, "total_count": 1},
		}
		request.return_value = _Response(200, {"status": "success", "data": payload})
		data = self._client().list_farmer_documents(
			"FRM-000123", page=1, page_size=20, scan_status="Clean", document_type="Land Certificate"
		)
		self.assertEqual(data, payload)
		self.assertEqual(request.call_args.args[0], "GET")
		self.assertEqual(request.call_args.args[1], f"{BASE}/v1/farmers/FRM-000123/documents")
		params = request.call_args.kwargs["params"]
		self.assertEqual(params["scan_status"], "Clean")
		self.assertEqual(params["document_type"], "Land Certificate")
		self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer fe-sso-token")


if __name__ == "__main__":
	unittest.main()
