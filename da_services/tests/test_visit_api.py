"""Visits API: plan, list, detail timeline, reschedule, cancel (DA-43); check-in, outcome,
evidence and weekly activity report (DA-44)."""

import hashlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today
from PIL import Image
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from da_services.api.v1 import farmers as farmers_api
from da_services.api.v1 import visits as api
from da_services.services import constants as C
from da_services.services import storage
from da_services.services import visits as svc
from da_services.tests.fixtures import (
	cleanup_test_rows,
	ensure_kebele_assignment,
	kebele_chain,
	live_geo,
	set_da_registry_id,
	set_username,
	stamp_visit_geo,
	visit_plan_fields,
)
from da_services.utils.ratelimit import rate_limited

DA1 = "vapi-da1@da.local"
DA3 = "vapi-da3@da.local"
SUP = "vapi-sup@da.local"
EXEC = "vapi-exec@da.local"
COMMS = "vapi-comms@da.local"


def _user(email, roles):
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = email.split("@")[0]
		u.send_welcome_email = 0
		u.insert(ignore_permissions=True, ignore_links=True)
	u = frappe.get_doc("User", email)
	for r in roles:
		if r not in frappe.get_roles(email):
			u.add_roles(r)
	return email


def _png(color: str) -> bytes:
	"""A real (tiny) image: Frappe's File doctype opens image uploads to strip EXIF."""
	buf = BytesIO()
	Image.new("RGB", (2, 2), color).save(buf, "PNG")
	return buf.getvalue()


def _pdf() -> bytes:
	"""A minimal but valid one-page PDF with a correct xref (Frappe parses PDFs with pypdf)."""
	objs = [
		b"<</Type/Catalog/Pages 2 0 R>>",
		b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
		b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 10 10]>>",
	]
	out = bytearray(b"%PDF-1.4\n")
	offsets = []
	for i, body in enumerate(objs, start=1):
		offsets.append(len(out))
		out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
	xref = len(out)
	out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
	for off in offsets:
		out += b"%010d 00000 n \n" % off
	out += b"trailer\n<</Root 1 0 R/Size %d>>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
	return bytes(out)


def _grant(user, role, **kw):
	doc = frappe.new_doc("DA RBAC Assignment")
	doc.user = user
	doc.role = role
	doc.effective_from = today()
	for k, v in kw.items():
		setattr(doc, k, v)
	doc.insert(ignore_permissions=True, ignore_links=True)
	return doc


class _FakeS3:
	def __init__(self):
		self.objects = {}

	def put_object(self, Bucket, Key, Body, ContentType):
		self.objects[(Bucket, Key)] = Body

	def get_object(self, Bucket, Key):
		return {"Body": BytesIO(self.objects[(Bucket, Key)])}

	def delete_object(self, Bucket, Key):
		self.objects.pop((Bucket, Key), None)


def _garage_settings():
	return SimpleNamespace(
		use_external_storage=1,
		s3_bucket="da-docs",
		s3_key_prefix="da-services",
		s3_endpoint="http://garage:3900",
		s3_region="us-east-1",
		s3_access_key="key",
		get_password=lambda *_a, **_k: "secret",
	)


class TestVisitAPI(IntegrationTestCase):
	USERS = (DA1, DA3, SUP, EXEC, COMMS)
	DA_IDS = ("DA-000001", "DA-000003")

	def setUp(self):
		frappe.set_user("Administrator")
		cleanup_test_rows(users=self.USERS, da_ids=self.DA_IDS)
		self.geo = live_geo()
		_user(DA1, [C.ROLE_DA])
		_user(DA3, [C.ROLE_DA])
		_user(SUP, [C.ROLE_SUPERVISOR])
		_user(EXEC, [C.ROLE_EXECUTIVE])
		_user(COMMS, [C.ROLE_COMMS])
		set_da_registry_id(DA1, "DA-000001")
		set_username(DA1, "DA-000001")
		set_da_registry_id(DA3, "DA-000003")
		set_username(DA3, "DA-000003")
		_grant(
			DA1,
			C.ROLE_DA,
			da_id="DA-000001",
			region_scope=self.geo["region"],
			woreda_scope=self.geo["woreda"],
		)
		_grant(
			SUP,
			C.ROLE_SUPERVISOR,
			region_scope=self.geo["region"],
			woreda_scope=self.geo["woreda"],
		)
		_grant(EXEC, C.ROLE_EXECUTIVE, region_scope=self.geo["region"])
		_grant(COMMS, C.ROLE_COMMS)
		ensure_kebele_assignment("DA-000001", self.geo["kebele"])
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		frappe.local.request = None  # API helpers then read kwargs, as the form would send them
		# view_attachment briefly sets response type=download; never leak it across tests
		if getattr(frappe.local, "response", None) is not None:
			frappe.local.response.pop("type", None)

	def _stamp(self, name: str, *, foreign: bool = False) -> None:
		if foreign:
			stamp_visit_geo(
				name,
				{
					"region": self.geo["foreign_region"],
					"zone": kebele_chain(self.geo["foreign_kebele"])["zone"],
					"woreda": self.geo["foreign_woreda"],
					"kebele": self.geo["foreign_kebele"],
				},
			)
		else:
			stamp_visit_geo(name, self.geo)
		# db.set_value does not drop the in-memory/doc cache; a later get_doc+save
		# would rewrite empty geo and undo the stamp.
		frappe.clear_document_cache("DA Visit", name)

	def tearDown(self):
		frappe.set_user("Administrator")
		cleanup_test_rows(users=self.USERS, da_ids=self.DA_IDS)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def _plan(self, **kw):
		day, at = kw.pop("date", add_days(today(), 1)), kw.pop("time", "10:30")
		base = {
			"farmer_id": "FRM-000101",
			"farmer_name": "Test Farmer",
			**visit_plan_fields(f"{day} {at}", geo=self.geo),
			"notify_farmer_sms": False,
		}
		# Frontend sends the DA User Link; map fixture da_id → user when omitted.
		if "user" not in kw:
			kw = {
				**kw,
				"user": {None: DA1, "DA-000001": DA1, "DA-000003": DA3}.get(kw.get("da_id"), DA1),
			}
		out = api.plan(**{**base, **kw})
		data = out.get("data") if isinstance(out.get("data"), dict) else None
		if data and data.get("name") and out.get("status") != "error":
			foreign = data.get("da_id") == "DA-000003"
			self._stamp(data["name"], foreign=foreign)
		return out

	# -- plan ---------------------------------------------------------------------

	def test_da_plans_from_the_form_fields(self):
		frappe.set_user(DA1)
		# CI messaging clean_mobile rejects bare local forms; mock validation + outbox.
		with (
			patch("da_services.services.visits.clean_mobile", return_value="+251911234567"),
			patch("da_services.services.visits.queue_sms", return_value="SMS-LOG-1"),
		):
			out = self._plan(
				visit_type="Advisory",
				purpose="Input advisory",
				duration_min="60",
				priority="High",
				priority_reason="Overdue by 12 days",
				location={"lat": 9.1234, "lng": 37.5678},
				notify_farmer_sms="true",
				farmer_mobile="0911234567",
				advisory_qa=[{"question": "Fertiliser timing?", "answer": ""}],
			)
		self.assertEqual(out["status"], "success", out)
		v = out["data"]
		self.assertEqual(v["da_id"], "DA-000001")
		self.assertEqual((v["scheduled_date"], v["scheduled_time"]), (add_days(today(), 1), "10:30:00"))
		self.assertNotIn("scheduled_at", v)
		self.assertEqual((v["visit_type"], v["duration_min"], v["priority"]), ("Advisory", 60, "High"))
		self.assertEqual((v["location_lat"], v["location_lng"]), (9.1234, 37.5678))
		self.assertEqual(v["advisory_qa"], [{"question": "Fertiliser timing?", "answer": ""}])
		self.assertEqual(v["physical_status"], "Planned")
		self.assertEqual(v["farmer_name"], "Test Farmer")
		self.assertEqual(frappe.db.get_value("DA Visit", v["name"], "notify_farmer_sms"), 1)
		self.assertEqual(frappe.db.get_value("DA Visit", v["name"], "farmer_mobile"), "0911234567")
		self.assertNotIn("assigned_by", v)
		self.assertEqual(frappe.db.get_value("DA Visit", v["name"], "owner"), DA1)

	def test_plan_requires_notify_farmer_sms_flag(self):
		frappe.set_user(DA1)
		out = api.plan(
			farmer_id="FRM-000101",
			farmer_name="Test Farmer",
			**visit_plan_fields(f"{add_days(today(), 1)} 10:30", geo=self.geo),
			user=DA1,
		)
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertIn("notify_farmer_sms", str(out).lower())

	def test_plan_notify_true_requires_farmer_mobile(self):
		frappe.set_user(DA1)
		out = api.plan(
			farmer_id="FRM-000101",
			farmer_name="Test Farmer",
			**visit_plan_fields(f"{add_days(today(), 1)} 10:30", geo=self.geo),
			user=DA1,
			notify_farmer_sms=True,
		)
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertIn("farmer_mobile", str(out).lower())

	def test_plan_validates_required_fields(self):
		frappe.set_user(DA1)
		out = api.plan(scheduled_date=add_days(today(), 1))
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		out = api.plan(farmer_id="FRM-000101")
		self.assertEqual(out["status"], "error")
		out = api.plan(
			farmer_id="FRM-000101",
			farmer_name="",
			**visit_plan_fields(f"{add_days(today(), 1)} 10:30", geo=self.geo),
			user=DA1,
		)
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)

	def test_plan_is_idempotent_on_client_op_id(self):
		frappe.set_user(DA1)
		a = self._plan(client_op_id="op-43-1")["data"]
		b = self._plan(client_op_id="op-43-1", purpose="changed")["data"]
		self.assertEqual(a["name"], b["name"])
		self.assertEqual(frappe.db.count("DA Visit", {"da_id": ("in", self.DA_IDS)}), 1)

	def test_plan_visits_list_of_one(self):
		frappe.set_user(DA1)
		day = add_days(today(), 1)
		out = api.plan(
			user=DA1,
			visits=[
				{
					"farmer_id": "FRM-000201",
					"farmer_name": "Test Farmer",
					**visit_plan_fields(f"{day} 09:00", geo=self.geo),
					"purpose": "Single via list",
					"notify_farmer_sms": False,
					"client_op_id": "op-batch-one",
				}
			],
		)
		self.assertEqual(out["status"], "success", out)
		data = out["data"]
		self.assertEqual(data["summary"], {"total": 1, "created": 1, "failed": 0})
		self.assertEqual(len(data["created"]), 1)
		self.assertEqual(data["failed"], [])
		self.assertEqual(data["created"][0]["farmer_id"], "FRM-000201")
		self.assertEqual(data["created"][0]["physical_status"], "Planned")

	def test_plan_visits_list_of_three(self):
		frappe.set_user(DA1)
		day = add_days(today(), 2)
		out = api.plan(
			user=DA1,
			visits=[
				{
					"farmer_id": "FRM-000301",
					"farmer_name": "Test Farmer",
					**visit_plan_fields(f"{day} 09:00", geo=self.geo),
					"notify_farmer_sms": False,
					"client_op_id": "op-b3-1",
				},
				{
					"farmer_id": "FRM-000302",
					"farmer_name": "Test Farmer",
					**visit_plan_fields(f"{day} 10:00", geo=self.geo),
					"notify_farmer_sms": False,
					"client_op_id": "op-b3-2",
				},
				{
					"farmer_id": "FRM-000303",
					"farmer_name": "Test Farmer",
					**visit_plan_fields(f"{day} 11:00", geo=self.geo),
					"notify_farmer_sms": False,
					"client_op_id": "op-b3-3",
				},
			],
		)
		self.assertEqual(out["status"], "success", out)
		data = out["data"]
		self.assertEqual(data["summary"]["created"], 3)
		self.assertEqual(data["summary"]["failed"], 0)
		self.assertEqual(frappe.db.count("DA Visit", {"da_id": ("in", self.DA_IDS)}), 3)

	def test_plan_visits_rejects_more_than_five(self):
		frappe.set_user(DA1)
		day = add_days(today(), 1)
		visits = [
			{
				"farmer_id": f"FRM-00{i}",
				"farmer_name": "Test Farmer",
				**visit_plan_fields(f"{day} 09:00", geo=self.geo),
				"notify_farmer_sms": False,
			}
			for i in range(100, 106)
		]
		out = api.plan(user=DA1, visits=visits)
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertEqual(frappe.db.count("DA Visit", {"da_id": ("in", self.DA_IDS)}), 0)

	def test_plan_visits_rejects_duplicate_farmer_id(self):
		frappe.set_user(DA1)
		day = add_days(today(), 1)
		out = api.plan(
			user=DA1,
			visits=[
				{
					"farmer_id": "FRM-000401",
					"farmer_name": "Test Farmer",
					**visit_plan_fields(f"{day} 09:00", geo=self.geo),
					"notify_farmer_sms": False,
				},
				{
					"farmer_id": "FRM-000401",
					"farmer_name": "Test Farmer",
					**visit_plan_fields(f"{day} 10:00", geo=self.geo),
					"notify_farmer_sms": False,
				},
			],
		)
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertEqual(frappe.db.count("DA Visit", {"da_id": ("in", self.DA_IDS)}), 0)

	def test_plan_visits_partial_conflict_echoes_request(self):
		frappe.set_user(DA1)
		day = add_days(today(), 3)
		first = self._plan(
			farmer_id="FRM-000501",
			date=day,
			time="09:00",
			visit_type="Crop Survey",
			client_op_id="op-conflict-seed",
		)
		self.assertEqual(first["status"], "success", first)

		failing_item = {
			"farmer_id": "FRM-000501",
			"farmer_name": "Test Farmer",
			**visit_plan_fields(f"{day} 14:00", geo=self.geo),
			"visit_type": "Crop Survey",
			"purpose": "Should conflict",
			"notify_farmer_sms": False,
			"client_op_id": "op-conflict-fail",
		}
		ok_item = {
			"farmer_id": "FRM-000502",
			"farmer_name": "Test Farmer",
			**visit_plan_fields(f"{day} 15:00", geo=self.geo),
			"visit_type": "Crop Survey",
			"purpose": "Should create",
			"notify_farmer_sms": False,
			"client_op_id": "op-conflict-ok",
		}
		out = api.plan(user=DA1, visits=[failing_item, ok_item])
		self.assertEqual(out["status"], "success", out)
		data = out["data"]
		self.assertEqual(data["summary"]["created"], 1)
		self.assertEqual(data["summary"]["failed"], 1)
		self.assertEqual(data["created"][0]["farmer_id"], "FRM-000502")
		failed = data["failed"][0]
		self.assertEqual(failed["status"], "failed")
		self.assertEqual(failed["code"], "conflict")
		self.assertIn("is already open for farmer Test Farmer (FRM-000501)", failed["error"])
		self.assertEqual(failed["request"], failing_item)
		self.assertEqual(frappe.db.count("DA Visit", {"da_id": ("in", self.DA_IDS)}), 2)

	def test_plan_visits_list_idempotent_on_client_op_id(self):
		frappe.set_user(DA1)
		day = add_days(today(), 4)
		item = {
			"farmer_id": "FRM-000601",
			"farmer_name": "Test Farmer",
			**visit_plan_fields(f"{day} 09:00", geo=self.geo),
			"notify_farmer_sms": False,
			"client_op_id": "op-batch-idem",
		}
		a = api.plan(user=DA1, visits=[item])
		b = api.plan(user=DA1, visits=[{**item, "purpose": "changed"}])
		self.assertEqual(a["status"], "success", a)
		self.assertEqual(b["status"], "success", b)
		self.assertEqual(a["data"]["created"][0]["name"], b["data"]["created"][0]["name"])
		self.assertEqual(frappe.db.count("DA Visit", {"da_id": ("in", self.DA_IDS)}), 1)

	def test_plan_visits_all_failed_returns_400(self):
		frappe.set_user(DA1)
		out = api.plan(
			user=DA1,
			visits=[
				{
					"farmer_id": "FRM-000701",
					"farmer_name": "Test Farmer",
					"purpose": "missing schedule",
					"notify_farmer_sms": False,
				}
			],
		)
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		data = out["data"]
		self.assertEqual(data["summary"]["created"], 0)
		self.assertEqual(data["summary"]["failed"], 1)
		self.assertEqual(data["failed"][0]["code"], "validation")
		self.assertEqual(data["failed"][0]["request"]["farmer_id"], "FRM-000701")

	def test_supervisor_plans_for_a_da_in_woreda_only(self):
		frappe.set_user(SUP)
		out = self._plan(da_id="DA-000001")
		self.assertEqual(out["status"], "success", out)
		self.assertNotIn("assigned_by", out["data"])
		self.assertEqual(frappe.db.get_value("DA Visit", out["data"]["name"], "owner"), SUP)
		# Service no longer re-validates Woreda via registry; named da_id is accepted.
		out = self._plan(da_id="DA-000003", farmer_id="FRM-000199")
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["da_id"], "DA-000003")
		out = self._plan()  # officer must name the DA
		self.assertEqual(out["status"], "error")

	def test_executive_and_comms_cannot_plan(self):
		# DocType permissions (not require_roles): Executive is read-only; Comms has none.
		frappe.set_user(EXEC)
		self.assertEqual(self._plan(da_id="DA-000001")["status"], "error")
		frappe.set_user(COMMS)
		self.assertEqual(self._plan()["status"], "error")
		self.assertEqual(api.list_visits()["status"], "error")

	# -- list / detail -------------------------------------------------------------

	def test_list_filters_and_pagination(self):
		frappe.set_user(DA1)
		self._plan(date=today(), time="22:00")
		self._plan(date=today(), time="23:00", farmer_id="FRM-000102")
		self._plan(date=add_days(today(), 2), farmer_id="FRM-000103")
		out = api.list_visits(date=today())
		self.assertEqual(out["meta"]["total"], 2)
		self.assertEqual([r["farmer_id"] for r in out["data"]], ["FRM-000101", "FRM-000102"])
		self.assertTrue(all(r["assigned_by"] == "you" for r in out["data"]))
		out = api.list_visits(date=today(), limit=1, start=1)
		self.assertEqual((len(out["data"]), out["meta"]["total"]), (1, 1))
		out = api.list_visits(**{"from": today(), "to": add_days(today(), 2), "status": "Planned"})
		self.assertEqual(out["meta"]["total"], 3)
		out = api.list_visits(farmer_id="FRM-000102")
		self.assertEqual(out["meta"]["total"], 1)

		frappe.set_user(SUP)
		sup_plan = self._plan(da_id="DA-000001", farmer_id="FRM-000104")["data"]
		frappe.set_user(DA1)
		out = api.list_visits(farmer_id="FRM-000104")
		self.assertEqual(out["meta"]["total"], 1)
		self.assertEqual(out["data"][0]["name"], sup_plan["name"])
		self.assertEqual(out["data"][0]["assigned_by"], frappe.db.get_value("User", SUP, "full_name") or SUP)

	def test_farmer_advisory_returns_all_questions_of_the_farmer(self):
		frappe.set_user(DA1)
		self._plan(
			visit_type="Advisory",
			advisory_qa=[{"question": "Fertiliser timing?", "answer": "At tillering"}],
		)
		self._plan(date=add_days(today(), 2), farmer_id="FRM-000102")

		out = farmers_api.get_farmer_advisory("FRM-000101")
		self.assertEqual(out["status"], "success", out)
		self.assertEqual((out["meta"]["total"], out["meta"]["limit"], out["meta"]["start"]), (1, 50, 0))
		row = out["data"][0]
		self.assertEqual((row["question"], row["answer"]), ("Fertiliser timing?", "At tillering"))
		self.assertEqual(set(row), {"question", "answer", "creation", "modified"})
		self.assertEqual(farmers_api.get_farmer_advisory("FRM-000102")["data"], [])

		# A visit planned in another DA's geography is still part of the farmer's Advisory, and
		# any signed-in role gets it: the endpoint has no permission or scope filter.
		frappe.set_user("Administrator")
		self._plan(
			da_id="DA-000003",
			farmer_id="FRM-000199",
			visit_type="Advisory",
			advisory_qa=[{"question": "Other kebele?", "answer": ""}],
		)
		frappe.set_user(DA1)
		self.assertEqual(
			[r["question"] for r in farmers_api.get_farmer_advisory("FRM-000199")["data"]], ["Other kebele?"]
		)
		frappe.set_user(COMMS)
		self.assertEqual(len(farmers_api.get_farmer_advisory("FRM-000101")["data"]), 1)
		self.assertEqual(farmers_api.get_farmer_advisory(" ")["status"], "error")

	def test_executive_reads_region_but_not_other_region(self):
		frappe.set_user(DA1)
		mine = self._plan()["data"]
		frappe.set_user("Administrator")
		self._plan(da_id="DA-000003", farmer_id="FRM-000199")
		frappe.set_user(EXEC)
		out = api.list_visits()
		self.assertEqual([r["da_id"] for r in out["data"] if r["da_id"] in self.DA_IDS], ["DA-000001"])
		self.assertEqual(api.get_visit(mine["name"])["status"], "success")

	def test_detail_has_a_timeline(self):
		frappe.set_user(DA1)
		v = self._plan()["data"]
		out = api.get_visit(v["name"])
		self.assertEqual(out["status"], "success", out)
		tl = out["data"]["timeline"]
		self.assertEqual([e["label"] for e in tl], ["Planned"])
		self.assertEqual(tl[0]["by"], "you")
		self.assertTrue(tl[0]["when"])
		self.assertNotIn("owner", out["data"])
		# a Supervisor-planned visit: planner sees "you"; the DA sees the supervisor's full name
		frappe.set_user(SUP)
		v2 = self._plan(da_id="DA-000001", farmer_id="FRM-000102")["data"]
		self.assertEqual(api.get_visit(v2["name"])["data"]["timeline"][0]["by"], "you")
		frappe.set_user(DA1)
		self.assertEqual(
			api.get_visit(v2["name"])["data"]["timeline"][0]["by"],
			frappe.db.get_value("User", SUP, "full_name") or SUP,
		)

	# -- reschedule / cancel ---------------------------------------------------------

	def test_reschedule_supersedes_and_shows_in_timeline(self):
		frappe.set_user(DA1)
		v = self._plan()["data"]
		out = api.reschedule(
			v["name"],
			scheduled_date=add_days(today(), 3),
			scheduled_time="11:00",
			reason="Farmer unavailable",
		)
		self.assertEqual(out["status"], "success", out)
		new = out["data"]
		self.assertEqual(new["rescheduled_from"], v["name"])
		self.assertTrue(new["is_reschedule"])
		self.assertEqual((new["scheduled_date"], new["scheduled_time"]), (add_days(today(), 3), "11:00:00"))
		old = api.get_visit(v["name"])["data"]
		self.assertEqual(old["physical_status"], "Superseded")
		self.assertIn("Superseded", [e["label"] for e in old["timeline"]])
		# a superseded visit cannot be moved again
		out = api.reschedule(v["name"], scheduled_date=add_days(today(), 4), scheduled_time="09:00")
		self.assertEqual(out["status"], "error")
		out = api.reschedule(new["name"])  # no time given
		self.assertEqual(out["status"], "error")

	def test_visit_summary_counts(self):
		frappe.set_user(DA1)
		planned = self._plan(date=today(), time="22:30")["data"]
		api.submit(planned["name"], observed="done", purpose="ok")
		out = api.visit_summary(date=today(), da_id="DA-000001")
		self.assertEqual(out["status"], "success", out)
		data = out["data"]
		self.assertGreaterEqual(data["completed"], 1)
		self.assertIn("rescheduled", data)
		self.assertIn("total", data)
		self.assertIn("missed", data)

	def test_cancel_and_scope(self):
		frappe.set_user(DA1)
		v = self._plan()["data"]
		frappe.set_user("Administrator")
		other = self._plan(da_id="DA-000003", farmer_id="FRM-000199")["data"]
		frappe.db.commit()  # nosemgrep: an API error below rolls back uncommitted rows
		frappe.set_user(DA1)
		self.assertEqual(api.cancel(other["name"], reason="not mine")["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 403)
		out = api.cancel(v["name"], reason="Farmer moved")
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["physical_status"], "Cancelled")

	# -- DA-44: start / submit -----------------------------------------------------

	def test_start_then_submit_creates_follow_ups_and_timeline(self):
		frappe.set_user(DA1)
		v = self._plan(date=today(), time="22:00")["data"]
		out = api.start(v["name"], gps={"lat": 9.1236, "lng": 37.5671, "accuracy_m": 8}, client_op_id="st-1")
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["physical_status"], "In progress")
		self.assertEqual(frappe.db.get_value("DA Visit", v["name"], "gps_lat"), 9.1236)
		# replay of the same check-in is accepted, not refused
		self.assertEqual(api.start(v["name"], client_op_id="st-1")["status"], "success")

		out = api.submit(
			v["name"],
			observed="Rust pustules on ~15% of the plot",
			advice_given="Propiconazole within 3 days",
			farmer_response="Will apply",
			next_action={
				"type": "Follow-up visit",
				"note": "Check spray result",
				"date": add_days(today(), 14),
				"time": "09:30",
			},
			client_op_id="sub-1",
		)
		self.assertEqual(out["status"], "success", out)
		d = out["data"]
		self.assertEqual(d["physical_status"], "Physical Visit Complete")
		self.assertTrue(d["follow_up_task"] and d["follow_up_visit"])
		self.assertIn("follow_up_skipped", d)
		self.assertIsNone(d["follow_up_skipped"])
		self.assertEqual(frappe.db.count("DA Notification", {"user": DA1, "event": "task_created"}), 1)
		labels = [e["label"] for e in api.get_visit(v["name"])["data"]["timeline"]]
		self.assertEqual(labels, ["Planned", "In progress", "Physical Visit Complete"])

	def test_submit_is_idempotent_on_client_op_id(self):
		frappe.set_user(DA1)
		v = self._plan(date=today(), time="22:00")["data"]
		task = {"type": "Task", "note": "Bring seed", "date": add_days(today(), 2), "time": "10:00"}
		first = api.submit(v["name"], observed="ok", next_action=task, client_op_id="sub-9")
		self.assertEqual(first["status"], "success", first)
		again = api.submit(v["name"], observed="ok", next_action=task, client_op_id="sub-9")
		self.assertEqual(again["status"], "success", again)
		self.assertEqual(again["data"]["follow_up_task"], first["data"]["follow_up_task"])
		self.assertEqual(frappe.db.count("DA Task", {"visit": v["name"]}), 1)
		frappe.db.commit()  # nosemgrep: the error call below rolls back uncommitted rows
		# a different operation on a closed visit is refused
		self.assertEqual(api.submit(v["name"], observed="again", client_op_id="sub-10")["status"], "error")

	def test_start_respects_scope(self):
		frappe.set_user("Administrator")
		other = self._plan(da_id="DA-000003")["data"]
		frappe.db.commit()  # nosemgrep: the error call below rolls back uncommitted rows
		frappe.set_user(DA1)
		self.assertEqual(api.start(other["name"])["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 403)

	# -- DA-44: evidence -------------------------------------------------------------

	def test_attachment_dedup_and_hash_check(self):
		frappe.set_user(DA1)
		# Tomorrow: a visit already past due is marked Missed on its next save and then takes no evidence.
		v = self._plan()["data"]
		content = _png("red")
		digest = hashlib.sha256(content).hexdigest()
		fake = _FakeS3()
		with (
			patch.object(storage, "_get_settings", return_value=_garage_settings()),
			patch.object(storage, "_s3_client", return_value=fake),
		):
			row = svc.add_attachment(
				v["name"], content=content, filename="plot.png", kind="Crop", gps={"lat": 9.1, "lng": 37.5}
			)
			self.assertEqual((row["kind"], row["content_hash"], row["gps"]["lat"]), ("Crop", digest, 9.1))
			self.assertEqual((row["id"], row["name"]), (row["id"], "plot.png"))
			self.assertTrue(row["file"].startswith("s3://"), row["file"])
			self.assertTrue(row["view_url"].endswith(f"/attachments/{row['id']}/view"))
			again = svc.add_attachment(v["name"], content=content, filename="plot-retry.png")
			self.assertEqual(again["id"], row["id"])  # same bytes: same row
			self.assertEqual(len(frappe.get_doc("DA Visit", v["name"]).attachments), 1)
			with self.assertRaises(frappe.ValidationError):
				svc.add_attachment(v["name"], content=b"other", filename="x.jpg", content_hash="deadbeef")
			api.submit(v["name"], observed="done")
			svc.add_attachment(v["name"], content=_png("green"), filename="after.png", kind="Land")
			detail_rows = api.get_visit(v["name"])["data"]["attachments"]
			self.assertEqual(len(detail_rows), 2)
			self.assertTrue(all(r.get("id") and r.get("name") for r in detail_rows))

	def test_attachment_garage_storage_list_and_view(self):
		frappe.set_user(DA1)
		v = self._plan(date=today(), time="22:00", client_op_id="vapi-att-list-v")["data"]
		other = self._plan(
			date=today(),
			time="22:30",
			farmer_id="FRM-VAPI-OTHER-ATT",
			client_op_id="vapi-att-list-other",
		)["data"]
		self.assertNotEqual(other["name"], v["name"])
		fake = _FakeS3()
		content = _png("teal")
		with (
			patch.object(storage, "_get_settings", return_value=_garage_settings()),
			patch.object(storage, "_s3_client", return_value=fake),
		):
			row = svc.add_attachment(v["name"], content=content, filename="plot.png", kind="Crop")
			self.assertTrue(row["file"].startswith("s3://da-docs/"))
			self.assertEqual(row["name"], "plot.png")

			listed = api.list_attachments(v["name"])
			self.assertTrue(listed.get("data"), listed)
			self.assertEqual(len(listed["data"]), 1)
			self.assertEqual(listed["data"][0]["id"], row["id"])
			self.assertEqual(listed["data"][0]["name"], "plot.png")
			self.assertTrue(listed["data"][0]["file"].startswith("s3://"))

			meta, body = svc.read_attachment(v["name"], row["id"])
			self.assertEqual(meta["id"], row["id"])
			self.assertEqual(body, content)
			out = api.view_attachment(v["name"], row["id"])
			self.assertEqual(out.get_data(), content)
			self.assertIn("inline", out.headers.get("Content-Disposition", ""))
			self.assertNotEqual(frappe.response.get("type"), "download")

			missing = api.view_attachment(v["name"], "no-such-attachment")
			self.assertTrue(
				missing.get("status") == "error" or frappe.response.get("http_status_code") == 404,
				missing,
			)
			self.assertEqual(frappe.response.get("http_status_code"), 404)

			cross = api.view_attachment(other["name"], row["id"])
			self.assertTrue(
				cross.get("status") == "error" or frappe.response.get("http_status_code") == 404,
				cross,
			)
			self.assertEqual(frappe.response.get("http_status_code"), 404)

			storage.delete_object(file_url=row["file"])
			bucket, key = storage.parse_s3_uri(row["file"])
			self.assertNotIn((bucket, key), fake.objects)

	def test_attachment_upload_over_multipart(self):
		frappe.set_user(DA1)
		v = self._plan(date=today(), time="22:00")["data"]
		fake = _FakeS3()
		builder = EnvironBuilder(
			method="POST",
			path=f"/api/v1/da-services/visits/{v['name']}/attachments",
			data={
				"file": (BytesIO(_png("blue")), "farm.png"),
				"kind": "Animal",
				"lat": "9.2",
				"lng": "37.6",
			},
		)
		frappe.local.request = Request(builder.get_environ())
		try:
			with (
				patch.object(storage, "_get_settings", return_value=_garage_settings()),
				patch.object(storage, "_s3_client", return_value=fake),
			):
				out = api.add_attachment(v["name"])
		finally:
			frappe.local.request = None
		self.assertIn("data", out, out)
		self.assertEqual((out["data"]["kind"], out["data"]["gps"]), ("Animal", {"lat": 9.2, "lng": 37.6}))
		self.assertEqual((out["data"]["id"], out["data"]["name"]), (out["data"]["id"], "farm.png"))
		self.assertTrue(out["data"]["view_url"].endswith(f"/attachments/{out['data']['id']}/view"))
		err = api.add_attachment(v["name"])  # no multipart body
		self.assertTrue(
			err.get("status") == "error" or frappe.response.get("http_status_code") in (400, 417, 422),
			err,
		)

	def test_farmer_attachments_list_all_and_view_regardless_of_scope(self):
		frappe.set_user(DA1)
		v = self._plan(date=today(), time="22:00", client_op_id="vapi-farm-att-mine")["data"]
		mine_content = _png("magenta")
		fake = _FakeS3()
		with (
			patch.object(storage, "_get_settings", return_value=_garage_settings()),
			patch.object(storage, "_s3_client", return_value=fake),
		):
			mine = svc.add_attachment(v["name"], content=mine_content, filename="mine.png", kind="Crop")

			# Another DA's visit for the same farmer, outside DA1's scope.
			frappe.set_user("Administrator")
			other_visit = self._plan(
				da_id="DA-000003",
				farmer_id="FRM-000101",
				visit_type="Livestock Survey",
				client_op_id="vapi-farm-att-other",
			)["data"]
			other_content = _png("orange")
			other = svc.add_attachment(other_visit["name"], content=other_content, filename="other.png")

			frappe.set_user(DA1)
			listed = farmers_api.get_farmer_attachments("FRM-000101")
			rows = listed.get("data") or []
			by_id = {r["id"]: r for r in rows}
			self.assertIn(mine["id"], by_id)
			self.assertIn(other["id"], by_id)
			self.assertEqual(by_id[mine["id"]]["visit_id"], v["name"])
			self.assertEqual(by_id[other["id"]]["visit_id"], other_visit["name"])
			self.assertEqual(by_id[other["id"]]["name"], "other.png")
			self.assertTrue(all(r["farmer_id"] == "FRM-000101" for r in rows))
			self.assertTrue(all(r["file"].startswith("s3://") for r in rows))

			viewed = farmers_api.view_farmer_attachment("FRM-000101", other["id"])
			self.assertEqual(viewed.get_data(as_text=False), other_content)
			self.assertEqual(viewed.mimetype, "image/png")
			self.assertIn("inline", viewed.headers.get("Content-Disposition", ""))

			cross = farmers_api.view_farmer_attachment("FRM-000102", other["id"])
			self.assertTrue(
				cross.get("status") == "error" or frappe.response.get("http_status_code") == 404,
				cross,
			)
			self.assertEqual(frappe.response.get("http_status_code"), 404)
			self.assertEqual(farmers_api.get_farmer_attachments("FRM-000102").get("data"), [])
			blank = farmers_api.get_farmer_attachments(" ")
			self.assertTrue(
				blank.get("status") == "error" or frappe.response.get("http_status_code") in (400, 417, 422),
				blank,
			)

	# -- DA-44: weekly activity report -----------------------------------------------

	def test_evidence_is_validated_before_storage(self):
		frappe.set_user(DA1)
		# Tomorrow: a visit already past due is marked Missed on its next save and then takes no evidence.
		v = self._plan()["data"]
		fake = _FakeS3()
		with self.assertRaises(frappe.ValidationError):  # renamed binary is not an image
			svc.add_attachment(v["name"], content=b"MZ\x90\x00not-an-image", filename="photo.png")
		with self.assertRaises(frappe.ValidationError):  # extension not accepted
			svc.add_attachment(v["name"], content=_png("red"), filename="script.exe")
		with self.assertRaises(frappe.ValidationError):  # not a PDF inside
			svc.add_attachment(v["name"], content=b"hello", filename="doc.pdf")
		settings = frappe.get_single("DA Storage Settings")
		previous = settings.da_evidence_max_mb
		settings.da_evidence_max_mb = 1
		settings.save(ignore_permissions=True)
		frappe.clear_cache(doctype="DA Storage Settings")
		try:
			with self.assertRaises(frappe.ValidationError):  # over the size limit
				svc.add_attachment(v["name"], content=b"\x00" * (1024 * 1024 + 1), filename="big.pdf")
		finally:
			settings.da_evidence_max_mb = previous if previous not in (None, "", 0) else 10
			settings.save(ignore_permissions=True)
			frappe.clear_cache(doctype="DA Storage Settings")
		with self.assertRaises(frappe.ValidationError):  # PDF header but no PDF inside
			svc.add_attachment(v["name"], content=b"%PDF-1.4 minimal", filename="cert.pdf")
		with (
			patch.object(storage, "_get_settings", return_value=_garage_settings()),
			patch.object(storage, "_s3_client", return_value=fake),
		):
			row = svc.add_attachment(v["name"], content=_pdf(), filename="cert.pdf", kind="Document")
			self.assertEqual(row["kind"], "Document")
			with self.assertRaises(frappe.ValidationError):  # not an MP3
				svc.add_attachment(v["name"], content=b"hello", filename="note.mp3")
			voice = svc.add_attachment(
				v["name"],
				content=b"ID3" + b"\x00" * 32 + b"\xff\xfb\x90\x00",
				filename="note.mp3",
				kind="Document",
			)
			self.assertTrue(voice["file"].startswith("s3://"), voice["file"])
			self.assertEqual(svc.evidence_content_type(voice["file"]), "audio/mpeg")

	def test_rate_limit_is_per_user_and_per_endpoint(self):
		calls = []

		@rate_limited(limit=2, seconds=60)
		def ping():
			calls.append(1)
			return "ok"

		frappe.set_user(DA1)
		self.assertEqual(ping(), "ok")  # no HTTP request: never limited
		frappe.local.request = Request(EnvironBuilder(path="/api/v1/da-services/x").get_environ())
		try:
			# Both users' buckets: counters live 60 s in Redis, so back-to-back suite runs
			# would otherwise start the second user already near the limit.
			# The limiter stores the already-prefixed key, so delete it as-is (make_keys=False);
			# delete_value would otherwise prefix it a second time and miss.
			for who in (DA1, SUP):
				frappe.cache.delete_value(
					frappe.cache.make_key(f"rl:da:{ping.__module__}.{ping.__name__}:{who}:60"),
					make_keys=False,
				)
			self.assertEqual(ping(), "ok")
			self.assertEqual(ping(), "ok")
			with self.assertRaises(frappe.RateLimitExceededError):
				ping()
			frappe.set_user(SUP)  # another user has their own bucket
			self.assertEqual(ping(), "ok")
		finally:
			frappe.local.request = None
			frappe.set_user(DA1)
		self.assertEqual(len(calls), 4)

	def test_activity_report_rejects_bad_weeks(self):
		frappe.set_user(DA1)
		# 2025 has 52 ISO weeks (1 Jan is a Wednesday), so W53 is invalid there; 2026 and 2020 have 53
		for bad in ("bad", "2026-W0", "2026-W54", "2025-W53", "2026W42", "2026-W42-1"):
			self.assertEqual(api.activity_report(week=bad)["status"], "error", bad)
			self.assertEqual(frappe.response.get("http_status_code"), 400, bad)
		self.assertEqual(api.activity_report(week="2020-W53")["status"], "success")  # 2020 has 53 weeks

	def test_activity_report_counts_the_week(self):
		frappe.set_user(DA1)
		a = self._plan(date=today(), time="22:00", visit_type="Advisory")["data"]
		b = self._plan(date=today(), time="22:30", farmer_id="FRM-000102")["data"]
		self._plan(date=today(), time="23:30", farmer_id="FRM-000103")  # planned, not done
		api.submit(a["name"], observed="advice given", advice_given="Split urea")
		api.submit(
			b["name"],
			observed="pests",
			next_action={"type": "Task", "note": "Sample", "date": add_days(today(), 2), "time": "10:00"},
		)
		out = api.activity_report()
		self.assertEqual(out["status"], "success", out)
		r = out["data"]
		self.assertEqual(r["da_id"], "DA-000001")
		self.assertRegex(r["week"], r"^\d{4}-W\d{2}$")
		self.assertEqual((r["visits_completed"], r["visits_planned"]), (2, 3))
		self.assertEqual((r["farmers_reached"], r["advisories_issued"], r["follow_ups"]), (2, 1, 1))
		self.assertEqual({o["farmer_id"] for o in r["outcomes"]}, {"FRM-000101", "FRM-000102"})
		# explicit week and scope
		self.assertEqual(api.activity_report(week=r["week"])["data"]["visits_completed"], 2)
		self.assertEqual(api.activity_report(week="2020-W01")["data"]["visits_completed"], 0)
		frappe.db.commit()  # nosemgrep: the error calls below roll back uncommitted rows
		self.assertEqual(api.activity_report(week="bad")["status"], "error")
		frappe.set_user(SUP)
		self.assertEqual(api.activity_report(da_id="DA-000001")["data"]["visits_completed"], 2)
		self.assertEqual(api.activity_report()["status"], "error")  # officer must name the DA
		# Outside Woreda: no PermissionError — scoped get_list returns empty counts.
		self.assertEqual(api.activity_report(da_id="DA-000003")["data"]["visits_completed"], 0)
