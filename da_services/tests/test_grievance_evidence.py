"""Grievance evidence: mapper, HTTP client (faked responses), and API routes (stubbed client)."""

import io
import json
import unittest
from unittest.mock import create_autospec, patch

import frappe
import frappe.api
from frappe.tests import IntegrationTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from da_services.api.router import ensure_routes_registered
from da_services.integrations.grievance.client import (
	GrievanceClient,
	GrievanceNotFound,
	GrievanceRejected,
	GrievanceServiceError,
	GrievanceServiceUnavailable,
	HttpGrievanceClient,
)
from da_services.integrations.grievance.mapper import to_upstream_submission
from da_services.integrations.grievance.schemas import EvidenceFile, GrievanceSubmission
from da_services.services import constants as C

TICKET = "GRV-000001"
OTHER_TICKET = "GRV-000002"
PDF = b"%PDF-1.4 evidence"
PNG = b"\x89PNG\r\n\x1a\n evidence"
MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00voice"

SUPERVISOR = "grv-evd-supervisor@da.local"
DA_USER = "grv-evd-da@da.local"


class _Response:
	"""What the client reads off a requests.Response."""

	def __init__(self, status, body=None, *, content=b""):
		self.status_code = status
		self._body = body
		self.content = content
		self.text = json.dumps(body) if body is not None else ""

	def json(self):
		if self._body is None:
			raise ValueError("not JSON")
		return self._body


# ---------------------------------------------------------------------------
# 1. HTTP client
# ---------------------------------------------------------------------------


class TestHttpEvidenceClient(unittest.TestCase):
	BASE = "https://grievance.example"
	TICKET = "B-014-0007-6"

	def setUp(self):
		self._auth = patch(
			"da_services.integrations.grievance.client.frappe.get_request_header",
			side_effect=lambda name: "Bearer fe-sso-token" if name == "Authorization" else None,
		)
		self._auth.start()
		self.addCleanup(self._auth.stop)

	def _client(self):
		return HttpGrievanceClient(self.BASE, timeout=5)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_upload_sends_multipart_to_the_ticket(self, request):
		request.return_value = _Response(
			200,
			{
				"status": "success",
				"message": "2 document(s) uploaded and queued for scanning",
				"data": [
					{"attachment": "GAT-00001", "file_name": "a.pdf", "scan_status": "Pending"},
					{"attachment": "GAT-00002", "file_name": "b.png", "scan_status": "Pending"},
				],
			},
		)
		rows = self._client().upload_attachments(
			self.TICKET,
			[EvidenceFile("a.pdf", PDF, "application/pdf"), EvidenceFile("b.png", PNG, None)],
			document_type="Receipt",
		)

		self.assertEqual([r["attachment"] for r in rows], ["GAT-00001", "GAT-00002"])
		call = request.call_args
		self.assertEqual(call.args[0], "POST")
		self.assertEqual(call.args[1], f"{self.BASE}/v1/grievances/{self.TICKET}/attachments")
		self.assertEqual(
			call.kwargs["files"],
			[
				("files", ("a.pdf", PDF, "application/pdf")),
				("files", ("b.png", PNG, "application/octet-stream")),
			],
		)
		self.assertEqual(call.kwargs["data"], {"document_type": "Receipt"})
		self.assertIsNone(call.kwargs["json"])
		self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer fe-sso-token")
		# requests writes the multipart Content-Type, boundary included.
		self.assertNotIn("Content-Type", call.kwargs["headers"])
		self.assertGreaterEqual(call.kwargs["timeout"], 120)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_upload_uses_the_configured_transfer_timeout(self, request):
		request.return_value = _Response(200, {"status": "success", "data": []})
		client = HttpGrievanceClient(self.BASE, timeout=5, transfer_timeout=9)
		client.upload_attachments(self.TICKET, [EvidenceFile("a.pdf", PDF)])
		self.assertEqual(request.call_args.kwargs["timeout"], 9)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_create_with_evidence_sends_multipart_to_grievances(self, request):
		request.return_value = _Response(
			200,
			{
				"status": "success",
				"data": {
					"ticket_number": "B-014-0008-1",
					"attachments": [
						{"attachment": "GAT-00009", "file_name": "voice.mp3", "scan_status": "Pending"},
					],
				},
			},
		)
		result = self._client().submit_grievance(
			GrievanceSubmission(
				complainant_id="da@example.com",
				complainant_name="DA",
				complainant_role="",
				subject="Canal silted",
				description="The irrigation canal has not been cleaned for two seasons.",
				category="Inputs",
				client_submission_uuid="create-with-files-1",
				files=[EvidenceFile("voice.mp3", MP3, "audio/mpeg")],
			)
		)

		self.assertEqual(result["ticket_number"], "B-014-0008-1")
		self.assertEqual(result["attachments"][0]["attachment"], "GAT-00009")
		self.assertEqual(result["attachments"][0]["scan_status"], "Pending")
		call = request.call_args
		self.assertEqual(call.args[0], "POST")
		self.assertEqual(call.args[1], f"{self.BASE}/v1/grievances")
		self.assertEqual(call.kwargs["files"], [("files", ("voice.mp3", MP3, "audio/mpeg"))])
		self.assertIsNone(call.kwargs["json"])
		self.assertIn("description", call.kwargs["data"])
		self.assertNotIn("Content-Type", call.kwargs["headers"])
		self.assertGreaterEqual(call.kwargs["timeout"], 120)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_create_without_files_stays_json(self, request):
		request.return_value = _Response(
			200, {"status": "success", "data": {"ticket_number": "B-014-0009-2", "attachments": []}}
		)
		result = self._client().submit_grievance(
			GrievanceSubmission(
				complainant_id="da@example.com",
				complainant_name="DA",
				complainant_role="",
				subject="Canal silted",
				description="The irrigation canal has not been cleaned for two seasons.",
				category="Inputs",
				client_submission_uuid="create-json-1",
			)
		)
		self.assertEqual(result["attachments"], [])
		call = request.call_args
		self.assertIsNotNone(call.kwargs["json"])
		self.assertIsNone(call.kwargs["files"])
		self.assertEqual(call.kwargs["headers"]["Content-Type"], "application/json")

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_create_duplicate_with_files_returns_the_existing_attachments(self, request):
		request.side_effect = [
			_Response(
				417,
				{
					"status": "error",
					"message": "This submission has already been filed as B-014-0007-6.",
				},
			),
			_Response(
				200,
				{
					"status": "success",
					"data": [
						{
							"name": "GAT-00001",
							"file_name": "a.pdf",
							"scan_status": "Clean",
							"creation": "2026-11-15 09:59:00",
						}
					],
				},
			),
		]
		result = self._client().submit_grievance(
			GrievanceSubmission(
				complainant_id="da@example.com",
				complainant_name="DA",
				complainant_role="",
				subject="Canal silted",
				client_submission_uuid="create-duplicate-1",
				files=[EvidenceFile("a.pdf", PDF, "application/pdf")],
			)
		)
		self.assertEqual(result["ticket_number"], "B-014-0007-6")
		self.assertEqual(len(result["attachments"]), 1)
		self.assertEqual(result["attachments"][0]["name"], "GAT-00001")
		self.assertEqual(result["attachments"][0]["creation"], "2026-11-15 09:59:00")
		list_call = request.call_args_list[1]
		self.assertEqual(list_call.args[0], "GET")
		self.assertEqual(list_call.args[1], f"{self.BASE}/v1/grievances/B-014-0007-6/attachments")

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_upload_without_a_document_type_sends_no_form_field(self, request):
		request.return_value = _Response(200, {"status": "success", "data": []})
		self._client().upload_attachments(self.TICKET, [EvidenceFile("a.pdf", PDF)])
		self.assertIsNone(request.call_args.kwargs["data"])

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_upload_refusals_keep_their_kind(self, request):
		files = [EvidenceFile("a.pdf", PDF)]
		request.return_value = _Response(
			400, {"status": "error", "message": "A grievance may carry at most 10 attachments."}
		)
		with self.assertRaises(GrievanceRejected) as refused:
			self._client().upload_attachments(self.TICKET, files)
		self.assertIn("at most 10", str(refused.exception))

		request.return_value = _Response(404, {"status": "error", "message": "No such grievance."})
		with self.assertRaises(GrievanceNotFound):
			self._client().upload_attachments(self.TICKET, files)

		request.return_value = _Response(503, {"status": "error", "message": "down"})
		with self.assertRaises(GrievanceServiceUnavailable):
			self._client().upload_attachments(self.TICKET, files)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_list_passes_the_rows_through(self, request):
		request.return_value = _Response(
			200,
			{
				"status": "success",
				"data": [
					{"name": "GAT-00001", "file_name": "a.pdf", "scan_status": "Clean", "size_bytes": 17},
					{"name": "GAT-00002", "file_name": "b.png", "scan_status": "Infected"},
				],
			},
		)
		rows = self._client().list_attachments(self.TICKET)

		self.assertEqual(request.call_args.args[0], "GET")
		self.assertEqual(request.call_args.args[1], f"{self.BASE}/v1/grievances/{self.TICKET}/attachments")
		self.assertEqual([r["name"] for r in rows], ["GAT-00001", "GAT-00002"])
		self.assertEqual([r["scan_status"] for r in rows], ["Clean", "Infected"])
		self.assertEqual(rows[0]["size_bytes"], 17)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_view_returns_the_file_bytes(self, request):
		request.return_value = _Response(200, content=PDF)
		content = self._client().get_attachment_content("GAT-00001")

		self.assertEqual(request.call_args.args[1], f"{self.BASE}/v1/attachments/GAT-00001/view")
		self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer fe-sso-token")
		self.assertEqual(content, PDF)

	@patch("da_services.integrations.grievance.client.requests.request")
	def test_view_of_a_withheld_file_is_a_refusal(self, request):
		request.return_value = _Response(
			417,
			{"status": "error", "message": "<b>a.pdf</b> is not available: its scan status is Pending."},
		)
		with self.assertRaises(GrievanceRejected) as refused:
			self._client().get_attachment_content("GAT-00001")
		self.assertIn("scan status is Pending", str(refused.exception))
		self.assertNotIn("<b>", str(refused.exception))


# ---------------------------------------------------------------------------
# 2. API routes (stubbed client)
# ---------------------------------------------------------------------------


def _user(email: str, role: str) -> None:
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0}
		).insert(ignore_permissions=True)
	if role not in frappe.get_roles(email):
		frappe.get_doc("User", email).add_roles(role)


def _evidence_row(**overrides) -> dict:
	row = {
		"attachment": "GAT-00001",
		"file_name": "receipt.pdf",
		"mime_type": "application/pdf",
		"size_bytes": len(PDF),
		"document_type": None,
		"scan_status": "Pending",
		"scanned_at": None,
		"creation": "2026-11-15 09:59:00",
		"timeline_entry": None,
	}
	row.update(overrides)
	return row


class TestGrievanceEvidenceAPI(IntegrationTestCase):
	BASE = "/api/v1/da-services/grievances"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_routes_registered()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.client = create_autospec(GrievanceClient, instance=True)
		self._api_client_patch = patch("da_services.api.v1.grievance.get_client", return_value=self.client)
		self._svc_client_patch = patch(
			"da_services.services.grievance_evidence.get_client", return_value=self.client
		)
		self._api_client_patch.start()
		self._svc_client_patch.start()
		_user(SUPERVISOR, C.ROLE_SUPERVISOR)
		_user(DA_USER, C.ROLE_DA)

	def tearDown(self):
		self._api_client_patch.stop()
		self._svc_client_patch.stop()
		frappe.set_user("Administrator")
		super().tearDown()

	def _request(self, path, method="GET", *, files=None, form=None, user=DA_USER):
		"""One request through the router. ``files`` is [(field, file name, bytes)]."""
		frappe.set_user(user)
		path, _, query_string = path.partition("?")
		kwargs = {"path": path, "method": method, "base_url": "http://testsite.localhost"}
		if query_string:
			kwargs["query_string"] = query_string
		if files is not None:
			data: dict = dict(form or {})
			for field, name, content in files:
				data.setdefault(field, []).append((io.BytesIO(content), name))
			kwargs["data"] = data
			kwargs["content_type"] = "multipart/form-data"

		req = Request(EnvironBuilder(**kwargs).get_environ())
		frappe.local.request = req
		frappe.local.request_ip = "127.0.0.1"
		frappe.local.form_dict = frappe._dict({**dict(req.args), **(form or {})})
		frappe.local.response = frappe._dict({})
		return frappe.api.handle(req)

	def _upload(self, files, *, ticket=TICKET, form=None, user=DA_USER):
		return self._request(f"{self.BASE}/{ticket}/attachments", "POST", files=files, form=form, user=user)

	def _list(self, ticket=TICKET, user=DA_USER):
		return self._request(f"{self.BASE}/{ticket}/attachments", user=user)

	def _view(self, attachment_id, *, ticket=TICKET, query="", user=DA_USER):
		return self._request(f"{self.BASE}/{ticket}/attachments/{attachment_id}/view{query}", user=user)

	def _create(self, *, files=None, form=None, user=DA_USER):
		# submitter_type is mandatory from the FE, so creates send it unless a test overrides it.
		form = {"submitter_type": "Individual Farmer", **(form or {})}
		return self._request(self.BASE, "POST", files=files, form=form, user=user)

	def _farmer_documents(self, farmer_id, query="", user=DA_USER):
		return self._request(f"/api/v1/da-services/farmers/{farmer_id}/documents{query}", user=user)

	def _farmer_view(self, farmer_id, attachment_id, query="", user=DA_USER):
		return self._request(
			f"/api/v1/da-services/farmers/{farmer_id}/documents/{attachment_id}/view{query}", user=user
		)

	@staticmethod
	def _json(res):
		return json.loads(res.get_data(as_text=True))

	# ------------------------------------------------------------------ upload / create

	def test_create_with_evidence_returns_attachments_and_lists_them(self):
		rows = [
			_evidence_row(attachment="GAT-1", file_name="receipt.pdf"),
			_evidence_row(
				attachment_id="GAT-2",
				file_name="voice.mp3",
				mime_type="audio/mpeg",
				size_bytes=len(MP3),
			),
		]
		self.client.submit_grievance.return_value = {
			"ticket_number": "GRV-CREATE-1",
			"status": "Submitted",
			"attachments": rows,
		}
		self.client.list_attachments.return_value = rows
		form = {
			"subject": "Canal silted up near kebele office",
			"description": "The irrigation canal has not been cleaned for two seasons.",
			"service_category": "Inputs",
			"grievance_type": "Fertilizer Shortage",
			"client_op_id": "evd-create-ok-1",
		}
		res = self._create(
			files=[("files", "receipt.pdf", PDF), ("files", "voice.mp3", MP3)],
			form=form,
		)
		self.assertEqual(res.status_code, 201)
		body = self._json(res)
		self.assertEqual(body["data"]["ticket_number"], "GRV-CREATE-1")
		self.assertEqual([r["file_name"] for r in body["data"]["attachments"]], ["receipt.pdf", "voice.mp3"])
		self.assertEqual(
			[r["mime_type"] for r in body["data"]["attachments"]], ["application/pdf", "audio/mpeg"]
		)
		listed = self._json(self._list(ticket="GRV-CREATE-1"))["data"]
		self.assertEqual([r["file_name"] for r in listed], ["receipt.pdf", "voice.mp3"])
		submission = self.client.submit_grievance.call_args.args[0]
		self.assertEqual([f.file_name for f in submission.files], ["receipt.pdf", "voice.mp3"])
		self.assertEqual([f.content for f in submission.files], [PDF, MP3])
		self.assertEqual(submission.client_submission_uuid, "evd-create-ok-1")

	def test_create_with_voice_file_forwards_skip_duplicate_check(self):
		self.client.submit_grievance.return_value = {"ticket_number": "GRV-VOICE-1", "attachments": []}
		res = self._create(
			files=[("files", "voice.mp3", MP3)],
			form={
				"subject": "Voice grievance",
				"description": "Voice note submitted by development agent.",
				"client_op_id": "evd-create-voice-1",
				"skip_duplicate_check": "1",
			},
		)
		self.assertEqual(res.status_code, 201)
		self.client.submit_grievance.assert_called_once()
		submission = self.client.submit_grievance.call_args.args[0]
		self.assertIs(submission.skip_duplicate_check, True)
		self.assertEqual(submission.files, [EvidenceFile("voice.mp3", MP3, "audio/mpeg")])
		self.assertEqual(to_upstream_submission(submission)["skip_duplicate_check"], 1)

	def test_skip_duplicate_check_reaches_upstream_with_any_attachment(self):
		client = HttpGrievanceClient("https://grievance.example", timeout=5)
		cases = [
			([], "1", True),
			([("files", "voice.mp3", MP3)], "1", True),
			([("file", "voice.mp3", MP3)], "true", True),
			([("files", "photo.png", PNG)], "1", True),
			([("files", "voice.mp3", MP3)], "0", False),
			([("files", "voice.mp3", MP3)], None, False),
			([], None, False),
		]
		with (
			patch("da_services.api.v1.grievance.get_client", return_value=client),
			patch("da_services.integrations.grievance.client.requests.request") as request,
		):
			for files, flag, expected in cases:
				with self.subTest(files=[f[1] for f in files], flag=flag):
					request.reset_mock()
					request.return_value = _Response(
						201,
						{"status": "success", "data": {"ticket_number": "GRV-VOICE-1", "attachments": []}},
					)
					form = {
						"subject": "Voice grievance",
						"description": "Voice note submitted by development agent.",
						"client_op_id": "evd-skip-duplicate-1",
						"submission_channel": "Self Service",
					}
					if flag is not None:
						form["skip_duplicate_check"] = flag
					res = self._create(files=files, form=form)
					self.assertEqual(res.status_code, 201)
					self.assertEqual(self._json(res)["data"]["ticket_number"], "GRV-VOICE-1")
					request.assert_called_once()
					call = request.call_args
					self.assertEqual(call.args, ("POST", "https://grievance.example/v1/grievances"))
					sent = call.kwargs["data"] if files else call.kwargs["json"]
					if expected:
						self.assertEqual(sent["skip_duplicate_check"], 1)
					else:
						self.assertNotIn("skip_duplicate_check", sent)
					self.assertEqual(sent["submission_channel"], "Development Agent Assisted")
					self.assertEqual(sent["client_submission_uuid"], "evd-skip-duplicate-1")
					if files:
						self.assertIsNone(call.kwargs["json"])
						self.assertEqual(
							[(name, content) for _, (name, content, _) in call.kwargs["files"]],
							[(name, content) for _, name, content in files],
						)
					else:
						self.assertIsNone(call.kwargs["files"])

	def test_skip_duplicate_check_keeps_evidence_validation(self):
		res = self._create(
			files=[("files", "voice.mp3", MP3)],
			form={"subject": "Voice grievance", "skip_duplicate_check": "1"},
		)
		self.assertEqual(res.status_code, 400)
		self.assertIn("client_op_id", self._json(res)["message"])
		self.client.submit_grievance.assert_not_called()

	def test_skip_duplicate_check_preserves_retry_and_upstream_errors(self):
		client = HttpGrievanceClient("https://grievance.example", timeout=5)
		form = {
			"subject": "Voice grievance",
			"description": "Voice note submitted by development agent.",
			"client_op_id": "evd-skip-duplicate-retry",
			"skip_duplicate_check": "1",
		}
		files = [("files", "voice.mp3", MP3)]
		with (
			patch("da_services.api.v1.grievance.get_client", return_value=client),
			patch("da_services.integrations.grievance.client.requests.request") as request,
		):
			request.side_effect = [
				_Response(
					417,
					{
						"status": "error",
						"message": "This submission has already been filed as GRV-VOICE-1.",
					},
				),
				_Response(200, {"status": "success", "data": [_evidence_row(file_name="voice.mp3")]}),
			]
			res = self._create(files=files, form=form)
			self.assertEqual(res.status_code, 201)
			self.assertEqual(self._json(res)["data"]["ticket_number"], "GRV-VOICE-1")
			self.assertEqual(self._json(res)["data"]["attachments"][0]["file_name"], "voice.mp3")
			self.assertEqual(request.call_args_list[0].kwargs["data"]["skip_duplicate_check"], 1)

			for status, message, expected in (
				(400, "A similar grievance already exists.", 400),
				(503, "Upstream unavailable.", 503),
			):
				with self.subTest(status=status):
					request.reset_mock()
					request.side_effect = None
					request.return_value = _Response(status, {"status": "error", "message": message})
					res = self._create(files=files, form=form)
					self.assertEqual(res.status_code, expected)
					request.assert_called_once()

	def test_create_with_a_bad_file_is_refused(self):
		self.client.submit_grievance.side_effect = GrievanceRejected(
			"notes.docx is not a file type we recognise. Allowed: JPG, PNG, PDF and MP3."
		)
		res = self._create(
			files=[("files", "notes.docx", b"word")],
			form={
				"subject": "Canal silted up near kebele office",
				"description": "The irrigation canal has not been cleaned for two seasons.",
				"client_op_id": "evd-create-bad-1",
			},
		)
		self.assertEqual(res.status_code, 400)
		self.assertIn("notes.docx is not a file type we recognise", self._json(res)["message"])

	def test_create_multipart_without_files_succeeds_as_a_plain_create(self):
		self.client.submit_grievance.return_value = {"ticket_number": "GRV-CREATE-NOFILE"}
		res = self._create(
			files=[],
			form={"subject": "Canal silted up near kebele office", "description": "No evidence attached."},
		)
		self.assertEqual(res.status_code, 201)
		submission = self.client.submit_grievance.call_args.args[0]
		self.assertEqual(submission.files, [])
		self.assertEqual(submission.subject, "Canal silted up near kebele office")

	def test_create_with_an_empty_file_part_is_a_plain_create(self):
		self.client.submit_grievance.return_value = {"ticket_number": "GRV-CREATE-EMPTY"}
		res = self._create(files=[("files", "", PDF)], form={"subject": "Canal silted up"})
		self.assertEqual(res.status_code, 201)
		submission = self.client.submit_grievance.call_args.args[0]
		self.assertEqual(submission.files, [])

	def test_upload_with_only_an_empty_file_part_is_refused(self):
		res = self._upload([("files", "", PDF)])
		self.assertEqual(res.status_code, 400)
		self.assertIn("files is required", self._json(res)["message"])
		self.client.upload_attachments.assert_not_called()

	def test_create_with_evidence_without_client_op_id_is_refused(self):
		res = self._create(
			files=[("files", "receipt.pdf", PDF)],
			form={"subject": "Canal silted up near kebele office"},
		)
		self.assertEqual(res.status_code, 400)
		self.assertIn("client_op_id is required", self._json(res)["message"])
		self.client.submit_grievance.assert_not_called()

	def test_create_consent_given_false_strings_are_not_consent(self):
		self.client.submit_grievance.return_value = {"ticket_number": "GRV-CONSENT"}
		for value in ("False", "FALSE", "0", "no"):
			with self.subTest(consent_given=value):
				res = self._create(
					files=[("files", "receipt.pdf", PDF)],
					form={
						"subject": "Canal silted up",
						"client_op_id": f"evd-consent-{value}",
						"consent_given": value,
					},
				)
				self.assertEqual(res.status_code, 201)
				submission = self.client.submit_grievance.call_args.args[0]
				self.assertIs(submission.consent_given, False)

	def test_create_over_the_local_file_count_is_refused_before_the_client(self):
		settings = frappe._dict({"grievance_max_files": 1, "grievance_max_file_size_mb": 10})
		with patch("frappe.get_cached_doc", return_value=settings):
			res = self._create(
				files=[("files", "receipt.pdf", PDF), ("files", "photo.png", PNG)],
				form={"subject": "Canal silted up", "client_op_id": "evd-too-many-1"},
			)
		self.assertEqual(res.status_code, 400)
		self.assertIn("At most 1 files", self._json(res)["message"])
		self.client.submit_grievance.assert_not_called()

	def test_create_over_the_local_file_size_is_refused_before_the_client(self):
		settings = frappe._dict({"grievance_max_files": 10, "grievance_max_file_size_mb": 1})
		with patch("frappe.get_cached_doc", return_value=settings):
			res = self._create(
				files=[("files", "receipt.pdf", b"x" * (1024 * 1024 + 1))],
				form={"subject": "Canal silted up", "client_op_id": "evd-too-big-1"},
			)
		self.assertEqual(res.status_code, 400)
		self.assertIn("larger than", self._json(res)["message"])
		self.client.submit_grievance.assert_not_called()

	def test_upload_over_the_local_file_count_is_refused_before_the_client(self):
		settings = frappe._dict({"grievance_max_files": 1, "grievance_max_file_size_mb": 10})
		with patch("frappe.get_cached_doc", return_value=settings):
			res = self._upload([("files", "receipt.pdf", PDF), ("files", "photo.png", PNG)])
		self.assertEqual(res.status_code, 400)
		self.assertIn("At most 1 files", self._json(res)["message"])
		self.client.upload_attachments.assert_not_called()

	def test_upload_one_document(self):
		self.client.upload_attachments.return_value = [
			_evidence_row(document_type="Receipt", size_bytes=len(PDF))
		]
		res = self._upload([("files", "receipt.pdf", PDF)], form={"document_type": "Receipt"})
		self.assertEqual(res.status_code, 201)
		body = self._json(res)
		row = body["data"][0]
		self.assertEqual(row["attachment"], "GAT-00001")
		self.assertEqual(row["file_name"], "receipt.pdf")
		self.assertEqual(row["mime_type"], "application/pdf")
		self.assertEqual(row["size_bytes"], len(PDF))
		self.assertEqual(row["document_type"], "Receipt")
		self.assertEqual(row["scan_status"], "Pending")

	def test_upload_several_documents_in_one_request(self):
		self.client.upload_attachments.return_value = [
			_evidence_row(attachment="GAT-1", file_name="receipt.pdf"),
			_evidence_row(attachment="GAT-2", file_name="photo.PNG", mime_type="image/png"),
		]
		res = self._upload([("files", "receipt.pdf", PDF), ("files", "photo.PNG", PNG)], user=SUPERVISOR)
		self.assertEqual(res.status_code, 201)
		self.assertEqual([r["file_name"] for r in self._json(res)["data"]], ["receipt.pdf", "photo.PNG"])

	def test_the_field_name_file_is_accepted_too(self):
		self.client.upload_attachments.return_value = [_evidence_row()]
		res = self._upload([("file", "receipt.pdf", PDF)])
		self.assertEqual(res.status_code, 201)
		self.assertEqual(len(self._json(res)["data"]), 1)
		files = self.client.upload_attachments.call_args.args[1]
		self.assertEqual(files[0].file_name, "receipt.pdf")

	def test_upload_without_a_file_is_refused(self):
		res = self._upload([], form={"document_type": "Receipt"})
		self.assertEqual(res.status_code, 400)
		self.assertIn("files is required", self._json(res)["message"])
		self.client.upload_attachments.assert_not_called()

	def test_the_services_refusal_is_passed_on(self):
		self.client.upload_attachments.side_effect = GrievanceRejected(
			"notes.docx is not a file type we recognise. Allowed: JPG, PNG, PDF and MP3."
		)
		self.client.list_attachments.return_value = []
		res = self._upload([("files", "receipt.pdf", PDF), ("files", "notes.docx", b"word")])
		self.assertEqual(res.status_code, 400)
		self.assertIn("notes.docx is not a file type we recognise", self._json(res)["message"])
		self.assertEqual(self._json(self._list())["data"], [])

	def test_upload_limit_refusal_is_passed_on(self):
		self.client.upload_attachments.side_effect = GrievanceRejected(
			"A grievance may carry at most 10 attachments."
		)
		res = self._upload([("files", "eleventh.pdf", PDF)])
		self.assertEqual(res.status_code, 400)
		self.assertIn("at most 10", self._json(res)["message"])

	def test_upload_to_an_unknown_grievance_is_404(self):
		self.client.upload_attachments.side_effect = GrievanceNotFound("GRV-999999")
		res = self._upload([("files", "receipt.pdf", PDF)], ticket="GRV-999999")
		self.assertEqual(res.status_code, 404)

	def test_upload_is_not_queued_when_the_service_is_down(self):
		queued = frappe.db.count("DA Integration Event")
		self.client.upload_attachments.side_effect = GrievanceServiceUnavailable("test")
		res = self._upload([("files", "receipt.pdf", PDF)])
		self.assertEqual(res.status_code, 503)
		self.assertEqual(self._json(res)["code"], "SERVICE_UNAVAILABLE")
		self.assertEqual(frappe.db.count("DA Integration Event"), queued)

	def test_an_upstream_fault_is_bad_gateway_without_the_cause(self):
		self.client.upload_attachments.side_effect = GrievanceServiceError("IAM login refused: HTTP 401")
		res = self._upload([("files", "receipt.pdf", PDF)])
		self.assertEqual(res.status_code, 502)
		body = self._json(res)
		self.assertEqual(body["code"], "BAD_GATEWAY")
		self.assertNotIn("IAM", body["message"])

	# ------------------------------------------------------------------ list

	def test_list_shows_the_documents_with_their_scan_status(self):
		self.client.list_attachments.return_value = [
			_evidence_row(file_name="receipt.pdf", scan_status="Clean"),
			_evidence_row(
				attachment="GAT-2", file_name="photo.png", mime_type="image/png", scan_status="Clean"
			),
		]
		res = self._list(user=SUPERVISOR)
		self.assertEqual(res.status_code, 200)
		rows = self._json(res)["data"]
		self.assertEqual([r["file_name"] for r in rows], ["receipt.pdf", "photo.png"])
		self.assertEqual([r["scan_status"] for r in rows], ["Clean", "Clean"])

	def test_list_of_an_unknown_grievance_is_404(self):
		self.client.list_attachments.side_effect = GrievanceNotFound("GRV-999999")
		self.assertEqual(self._list(ticket="GRV-999999").status_code, 404)

	# ------------------------------------------------------------------ view

	def test_view_returns_the_file_inline(self):
		row = _evidence_row(scan_status="Clean")
		self.client.list_attachments.return_value = [row]
		self.client.get_attachment_content.return_value = PDF
		res = self._view(row["attachment"])
		self.assertEqual(res.status_code, 200)
		self.assertEqual(res.get_data(), PDF)
		self.assertEqual(res.mimetype, "application/pdf")
		disposition = res.headers["Content-Disposition"]
		self.assertTrue(disposition.startswith("inline"), disposition)
		self.assertIn("receipt.pdf", disposition)
		self.assertEqual(res.headers["X-Content-Type-Options"], "nosniff")
		self.assertIn("no-store", res.headers["Cache-Control"])

	def test_view_with_download_is_a_save_as(self):
		row = _evidence_row(scan_status="Clean")
		self.client.list_attachments.return_value = [row]
		self.client.get_attachment_content.return_value = PDF
		res = self._view(row["attachment"], query="?download=1")
		self.assertEqual(res.status_code, 200)
		self.assertTrue(res.headers["Content-Disposition"].startswith("attachment"))

	def test_view_of_an_unsafe_mime_type_is_a_download_not_inline(self):
		row = _evidence_row(file_name="page.html", mime_type="text/html", scan_status="Clean")
		self.client.list_attachments.return_value = [row]
		self.client.get_attachment_content.return_value = b"<html></html>"
		res = self._view(row["attachment"])
		self.assertEqual(res.status_code, 200)
		self.assertTrue(res.headers["Content-Disposition"].startswith("attachment"))

	def test_view_through_another_grievance_is_404(self):
		self.client.list_attachments.return_value = []
		res = self._view("GAT-00001", ticket=OTHER_TICKET)
		self.assertEqual(res.status_code, 404)
		self.assertNotEqual(res.get_data(), PDF)

	def test_the_services_scan_refusal_is_passed_on(self):
		self.client.list_attachments.return_value = [
			{
				"name": "GAT-00001",
				"file_name": "a.pdf",
				"mime_type": "application/pdf",
				"scan_status": "Pending",
			}
		]
		self.client.get_attachment_content.side_effect = GrievanceRejected(
			"a.pdf is not available: its scan status is Pending."
		)
		res = self._view("GAT-00001")
		self.assertEqual(res.status_code, 400)
		self.assertIn("scan status is Pending", self._json(res)["message"])

	# ------------------------------------------------------- farmer documents

	def test_farmer_documents_lists_only_that_farmers_documents(self):
		self.client.list_farmer_documents.return_value = {
			"items": [
				{
					"attachment": "GAT-00001",
					"ticket_number": TICKET,
					"file_name": "receipt.pdf",
					"mime_type": "application/pdf",
					"size_bytes": len(PDF),
					"document_type": "Receipt",
					"timeline_entry": None,
					"scan_status": "Pending",
					"scanned_at": None,
					"uploaded_by_user": None,
					"uploaded_by_submitter": "GSP-000981",
					"uploaded_on": "2026-11-15 09:59:00",
					"view_url": None,
				}
			],
			"pagination": {"page": 1, "page_size": 20, "total_count": 1},
		}
		res = self._farmer_documents("FRM-000123", user=SUPERVISOR)
		self.assertEqual(res.status_code, 200)
		data = self._json(res)["data"]
		self.assertEqual([r["file_name"] for r in data["items"]], ["receipt.pdf"])
		self.assertEqual(data["items"][0]["ticket_number"], TICKET)
		self.assertEqual(data["items"][0]["scan_status"], "Pending")
		self.assertIsNone(data["items"][0]["view_url"])
		self.assertEqual(data["pagination"]["total_count"], 1)
		self.assertEqual(self.client.list_farmer_documents.call_args.args[0], "FRM-000123")

	def test_farmer_documents_of_an_unknown_farmer_is_an_empty_list(self):
		self.client.list_farmer_documents.return_value = {
			"items": [],
			"pagination": {"page": 1, "page_size": 20, "total_count": 0},
		}
		res = self._farmer_documents("FRM-999999")
		self.assertEqual(res.status_code, 200)
		self.assertEqual(self._json(res)["data"]["items"], [])

	def test_farmer_document_view_returns_the_file(self):
		self.client.list_farmer_documents.return_value = {
			"items": [
				{
					"attachment": "GAT-00001",
					"ticket_number": TICKET,
					"file_name": "receipt.pdf",
					"mime_type": "application/pdf",
					"scan_status": "Clean",
				}
			],
			"pagination": {"page": 2, "page_size": 1, "total_count": 2, "total_pages": 2},
		}
		self.client.get_attachment_content.return_value = PDF
		res = self._farmer_view("FRM-000123", "GAT-00001", query="?page=2&page_size=1")
		self.assertEqual(res.status_code, 200)
		self.assertEqual(res.get_data(), PDF)
		self.assertEqual(res.mimetype, "application/pdf")
		call = self.client.list_farmer_documents.call_args
		self.assertEqual(call.args[0], "FRM-000123")
		self.assertEqual(call.kwargs, {"page": 2, "page_size": 1})
		# One list call for the passed page — never a scan across pages.
		self.assertEqual(self.client.list_farmer_documents.call_count, 1)

	def test_farmer_document_view_under_another_farmer_is_404(self):
		self.client.list_farmer_documents.return_value = {
			"items": [],
			"pagination": {"page": 1, "page_size": 20, "total_count": 0, "total_pages": 0},
		}
		res = self._farmer_view("FRM-999999", "GAT-00001")
		self.assertEqual(res.status_code, 404)
		self.assertNotEqual(res.get_data(), PDF)
		self.client.get_attachment_content.assert_not_called()

	def test_farmer_document_view_off_the_passed_page_is_404(self):
		# The document is the farmer's, but it is not on the page the caller passed.
		self.client.list_farmer_documents.return_value = {
			"items": [
				{
					"attachment": "GAT-00002",
					"ticket_number": TICKET,
					"file_name": "photo.png",
					"mime_type": "image/png",
					"scan_status": "Clean",
				}
			],
			"pagination": {"page": 2, "page_size": 1, "total_count": 2, "total_pages": 2},
		}
		res = self._farmer_view("FRM-000123", "GAT-00001", query="?page=2&page_size=1")
		self.assertEqual(res.status_code, 404)
		self.assertNotEqual(res.get_data(), PDF)
		self.client.get_attachment_content.assert_not_called()
		self.assertEqual(self.client.list_farmer_documents.call_count, 1)
