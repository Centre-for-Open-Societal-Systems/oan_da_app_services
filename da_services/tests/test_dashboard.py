"""Dashboard summary / today read models and the demo seed (DA-198 / DA-373)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, today

from da_services.da_services.doctype.da_visit.da_visit import COMPLETE, IN_PROGRESS, PLANNED
from da_services.services import constants as C
from da_services.services import dashboard, gatherings, tasks, visits
from da_services.setup import seed_demo
from da_services.tests.fixtures import (
	as_user,
	create_administrative_areas,
	ensure_da_user,
	ensure_kebele_assignment,
	set_da_registry_id,
	set_username,
)

DA1 = "dash-da1@da.local"  # DA-000001, ET04 / ET04-W01
SUP = "dash-sup@da.local"  # Supervisor ET04-W01
SUP2 = "dash-sup2@da.local"  # Supervisor with two Woredas
EXEC = "dash-exec@da.local"  # Executive ET03
DA_ID = "DA-000001"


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


def _grant(user, role, **kw):
	doc = frappe.new_doc("DA RBAC Assignment")
	doc.user = user
	doc.role = role
	doc.effective_from = today()
	for k, v in kw.items():
		setattr(doc, k, v)
	doc.insert(ignore_permissions=True, ignore_links=True)
	return doc


def _ctx(user):
	return user


class TestDashboard(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		for dt in (
			"DA Notification",
			"DA Visit",
			"DA Task",
			"DA Gathering",
			"DA RBAC Assignment",
			"DA Integration Event",
		):
			frappe.db.delete(dt)
		_user(DA1, [C.ROLE_DA])
		_user(SUP, [C.ROLE_SUPERVISOR])
		_user(EXEC, [C.ROLE_EXECUTIVE])
		_grant(DA1, C.ROLE_DA, da_id=DA_ID, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(EXEC, C.ROLE_EXECUTIVE, region_scope="ET03")
		set_da_registry_id(DA1, DA_ID)
		set_username(DA1, DA_ID)  # DA Gathering.da_id fetches User.username
		admin = "Administrator"
		t = today()
		# 3 visits in range: 2 complete, 1 still open today; 1 outside range (40 days ago)
		# Finish earlier visits before leaving one open. An open Crop Survey
		# blocks another Crop Survey for the same farmer.
		for op, when, complete in (
			("d-v4", f"{add_days(t, -40)} 09:00:00", True),
			("d-v1", f"{add_days(t, -10)} 09:00:00", True),
			("d-v2", f"{add_days(t, -3)} 11:00:00", True),
			("d-v3", f"{t} 23:30:00", False),  # late enough to stay "Upcoming" during a test run
		):
			v = visits.plan_visit(
				farmer_id="FRM-1",
				farmer_name="Test Farmer",
				scheduled_at=when,
				da_id=DA_ID,
				user=DA1,
				client_op_id=op,
			)
			if complete:
				visits.submit_outcome(v["name"], observed="ok")
		# tasks: 2 open due today (1 urgent), 1 open later, 1 done in range
		with as_user(admin):
			tasks.create_task(
				title="Report", user=DA1, da_id=DA_ID, due_at=f"{t} 13:00:00", priority="Urgent"
			)
		with as_user(admin):
			tasks.create_task(title="Sample", user=DA1, da_id=DA_ID, due_at=f"{t} 08:30:00")
		with as_user(admin):
			tasks.create_task(title="Later", user=DA1, da_id=DA_ID, due_at=f"{add_days(t, 4)} 09:00:00")
		with as_user(admin):
			done = tasks.create_task(title="Old", user=DA1, da_id=DA_ID, due_at=f"{add_days(t, -5)} 09:00:00")
		with as_user(admin):
			tasks.complete_task(done["name"])
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def tearDown(self):
		frappe.set_user("Administrator")
		for dt in (
			"DA Notification",
			"DA Visit",
			"DA Task",
			"DA Gathering",
			"DA RBAC Assignment",
			"DA Integration Event",
		):
			frappe.db.delete(dt)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def test_summary_for_da_counts_own_rows_in_range(self):
		frappe.set_user(DA1)
		with as_user(DA1):
			out = dashboard.summary(da_id="DA-000001")
		self.assertEqual(out["view"], "agent")
		self.assertEqual(out["da_id"], "DA-000001")
		self.assertEqual(out["range"]["to"], today())
		self.assertEqual(out["range"]["from"], add_days(today(), -29))
		self.assertEqual(
			out["visits"], {"planned": 3, "completed": 2, "missed": 0, "rescheduled": 0, "in_progress": 0}
		)  # planned includes completed
		self.assertEqual(out["tasks"], {"open": 3, "done": 1, "urgent": 1, "due_today": 2})
		self.assertEqual(out["sync"]["server_pending"], 0)
		self.assertEqual(out["sync"]["conflicts"], 0)
		self.assertIsNotNone(out["sync"]["last_received_at"])

	def test_summary_custom_range(self):
		with as_user(DA1):
			out = dashboard.summary(da_id="DA-000001", from_date=add_days(today(), -45), to_date=today())
		self.assertEqual(out["visits"]["completed"], 3)
		with self.assertRaises(frappe.ValidationError):
			with as_user(DA1):
				dashboard.summary(da_id="DA-000001", from_date=today(), to_date=add_days(today(), -1))

	def test_officer_da_id_is_scope_checked_for_agent_view(self):
		# Supervisor with da_id → agent tiles for that DA (still scope-checked).
		with as_user(SUP):
			out = dashboard.summary(da_id="DA-000001")
		self.assertEqual(out["view"], "agent")
		self.assertEqual(out["visits"]["completed"], 2)
		# Executive without da_id still needs a DA (no region roll-up on summary yet).
		with self.assertRaises(frappe.ValidationError):
			with as_user(EXEC):
				dashboard.summary()

	def test_supervisor_summary_without_da_id_is_woreda_view(self):
		create_administrative_areas()
		with as_user(SUP):
			out = dashboard.summary(woreda="ET04-W01")
		self.assertEqual(out["view"], "woreda")
		self.assertEqual(out["woreda"]["code"], "ET04-W01")
		self.assertIn("kebeles", out)
		self.assertIn("stats", out)

	def test_today_merges_visits_gatherings_and_tasks_in_clock_order(self):
		# The open visit is at 23:30 today; pin "now" to the morning so the
		# planner status is "Upcoming" no matter when the suite runs.
		create_administrative_areas()
		ensure_kebele_assignment(DA_ID, "ET04-W01-K03")
		with as_user(DA1):
			gatherings.plan_gathering(
				title="Kebele meeting",
				scheduled_at=f"{today()} 10:00:00",
				farmers=[{"farmer_id": "FRM-G1", "farmer_name": "Gather Farmer", "phone": "911111111"}],
				location={"name": "Hall", "landmark": "beside school", "lat": 9.0, "lng": 38.0},
				notify_farmers_sms=True,
				user=DA1,
				client_op_id="d-gath-1",
			)
		with patch(
			"da_services.services.visits.now_datetime", return_value=get_datetime(f"{today()} 08:00:00")
		):
			with patch(
				"da_services.services.gatherings.now_datetime",
				return_value=get_datetime(f"{today()} 08:00:00"),
			):
				with as_user(DA1):
					out = dashboard.today()
		self.assertNotIn("da_id", out)
		self.assertEqual(out["date"], today())
		self.assertEqual(
			[(i["kind"], i["time"]) for i in out["items"]],
			[("task", "08:30"), ("gathering", "10:00"), ("task", "13:00"), ("visit", "23:30")],
		)
		gathering = out["items"][1]
		self.assertEqual(gathering["status"], "Upcoming")
		self.assertTrue(gathering["href"].startswith("/gatherings/"))
		visit = out["items"][3]
		self.assertEqual((visit["status"], visit["href"]), ("Upcoming", f"/visits/{visit['id']}"))
		task = out["items"][2]
		self.assertEqual((task["status"], task["priority"]), ("Due today", "Urgent"))
		self.assertTrue(task["href"].startswith("/tasks/"))

	def test_today_past_date_marks_open_tasks_overdue(self):
		d = add_days(today(), -5)
		with as_user(DA1):
			out = dashboard.today(date=d)
		self.assertEqual([i["status"] for i in out["items"]], ["Done"])
		with as_user("Administrator"):
			tasks.create_task(title="Missed", user=DA1, da_id=DA_ID, due_at=f"{d} 10:00:00")
		with as_user(DA1):
			out = dashboard.today(date=d)
		self.assertEqual(sorted(i["status"] for i in out["items"]), ["Done", "Overdue"])

	def test_today_includes_cancelled_gathering(self):
		create_administrative_areas()
		ensure_kebele_assignment(DA_ID, "ET04-W01-K03")
		with as_user(DA1):
			g = gatherings.plan_gathering(
				title="Cancelled meetup",
				scheduled_at=f"{today()} 11:00:00",
				farmers=[{"farmer_id": "FRM-G2", "farmer_name": "Gather Two", "phone": "911111112"}],
				location={"name": "Yard", "landmark": "gate", "lat": 9.0, "lng": 38.0},
				notify_farmers_sms=True,
				user=DA1,
				client_op_id="d-gath-cancel",
			)
			gatherings.cancel_gathering(g["name"], reason="Rain")
		with as_user(DA1):
			out = dashboard.today()
		cancelled = [i for i in out["items"] if i["kind"] == "gathering"]
		self.assertEqual(len(cancelled), 1)
		self.assertEqual(cancelled[0]["status"], "Cancelled")

	def test_seed_demo_is_idempotent_and_guarded(self):
		# Start from an empty site so the counts below are the seed's alone.
		# Also clear kebele assignments: seed_demo.assign uses client_op_id seed-kas-1 and
		# skips the assignment notification on replay if that row already exists.
		for dt in ("DA Notification", "DA Visit", "DA Task", "DA Kebele Assignment"):
			frappe.db.delete(dt)
		saved = frappe.conf.get("developer_mode")
		frappe.conf.developer_mode = 0
		try:
			with self.assertRaises(frappe.ValidationError):
				seed_demo.run(force=False)
		finally:
			frappe.conf.developer_mode = saved
		first = seed_demo.run(force=True)
		second = seed_demo.run(force=True)
		self.assertEqual(first, second)
		self.assertEqual(first["visits"], 6)
		self.assertEqual(first["tasks"], 7)
		# assignment_created (from assign) + sync + broadcast
		self.assertEqual(first["notifications"], 3)
		with as_user("da.demo@da.local"):
			out = dashboard.summary(da_id="DA-000001")
		self.assertEqual(
			out["visits"], {"planned": 6, "completed": 4, "missed": 0, "rescheduled": 0, "in_progress": 0}
		)  # the tile's "4 of 6 planned"
		self.assertEqual(out["tasks"], {"open": 4, "done": 3, "urgent": 1, "due_today": 2})


class TestWoredaHealth(IntegrationTestCase):
	"""Supervisor Programme Health — assigned Woreda only (DA-373)."""

	def setUp(self):
		frappe.set_user("Administrator")
		create_administrative_areas()
		# Fixture skips existing rows; pin display names so assertions are stable on reused sites.
		frappe.db.set_value("DA Administrative Area", "ET04-W01", "name_en", "Bako Tibe")
		for dt in ("DA Visit", "DA Farmer Reference", "DA RBAC Assignment"):
			frappe.db.delete(dt)
		_user(DA1, [C.ROLE_DA])
		_user(SUP, [C.ROLE_SUPERVISOR])
		_user(SUP2, [C.ROLE_SUPERVISOR])
		_user(EXEC, [C.ROLE_EXECUTIVE])
		_grant(DA1, C.ROLE_DA, da_id="DA-000001", region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP2, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP2, C.ROLE_SUPERVISOR, region_scope="ET03", woreda_scope="ET03-W02")
		_grant(EXEC, C.ROLE_EXECUTIVE, region_scope="ET03")
		set_da_registry_id(DA1, "DA-000001")
		set_username(DA1, "DA-000001")

		frappe.get_doc(
			{
				"doctype": "DA Farmer Reference",
				"farmer_id": "FR-DASH-K03-1",
				"farmer_name": "Farmer K03",
				"kebele": "ET04-W01-K03",
				"woreda": "ET04-W01",
				"region": "ET04",
				"registration_state": "APPROVED",
			}
		).insert(ignore_permissions=True, ignore_links=True)
		frappe.get_doc(
			{
				"doctype": "DA Farmer Reference",
				"farmer_id": "FR-DASH-K03-2",
				"farmer_name": "Farmer K03b",
				"kebele": "ET04-W01-K03",
				"woreda": "ET04-W01",
				"region": "ET04",
				"registration_state": "APPROVED",
			}
		).insert(ignore_permissions=True, ignore_links=True)
		frappe.get_doc(
			{
				"doctype": "DA Farmer Reference",
				"farmer_id": "FR-DASH-OTHER",
				"farmer_name": "Other Woreda Farmer",
				"kebele": "ET03-W02-K01",
				"woreda": "ET03-W02",
				"region": "ET03",
				"registration_state": "APPROVED",
			}
		).insert(ignore_permissions=True, ignore_links=True)

		t = today()
		# 2 planned in K03 (1 complete) → 50% At risk; 1 complete in K07 → 100% On track
		self._insert_visit("ET04-W01-K03", f"{add_days(t, -2)} 09:00:00", COMPLETE, "wh-v1")
		self._insert_visit("ET04-W01-K03", f"{add_days(t, -1)} 10:00:00", PLANNED, "wh-v2")
		self._insert_visit("ET04-W01-K07", f"{add_days(t, -1)} 11:00:00", COMPLETE, "wh-v3")
		# Foreign woreda visit must never appear for SUP
		self._insert_visit(
			"ET03-W02-K01", f"{add_days(t, -1)} 12:00:00", COMPLETE, "wh-v4", woreda="ET03-W02"
		)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def tearDown(self):
		frappe.set_user("Administrator")
		for dt in ("DA Visit", "DA Farmer Reference", "DA RBAC Assignment"):
			frappe.db.delete(dt)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def _insert_visit(self, kebele, scheduled_at, status, client_op_id, *, woreda="ET04-W01"):
		"""Insert a visit respecting DA Visit status transitions (new rows cannot be Complete)."""
		da_id = "DA-000001" if woreda == "ET04-W01" else "DA-000003"
		user = DA1 if da_id == "DA-000001" else ensure_da_user(da_id)
		doc = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": user,
				"da_id": da_id,
				"farmer_id": "FRM-1",
				"farmer_name": "Test Farmer",
				"visit_type": "Crop Survey",
				"scheduled_at": scheduled_at,
				"physical_status": PLANNED,
				"kebele": kebele,
				"woreda": woreda,
				"region": "ET04" if woreda.startswith("ET04") else "ET03",
				"source": "Planned",
				"client_op_id": client_op_id,
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
		if status == COMPLETE:
			doc.reload()
			doc.physical_status = IN_PROGRESS
			doc.save(ignore_permissions=True)
			doc.reload()
			doc.physical_status = COMPLETE
			doc.completed_at = get_datetime(scheduled_at)
			doc.outcome = "Dashboard test outcome"
			doc.save(ignore_permissions=True)
		elif status != PLANNED:
			doc.reload()
			doc.physical_status = status
			doc.save(ignore_permissions=True)
		return doc.name

	def test_status_thresholds(self):
		self.assertEqual(dashboard.status_for_visit_pct(80), dashboard.STATUS_ON_TRACK)
		self.assertEqual(dashboard.status_for_visit_pct(60), dashboard.STATUS_WATCH)
		self.assertEqual(dashboard.status_for_visit_pct(59), dashboard.STATUS_AT_RISK)

	def test_supervisor_sees_only_assigned_woreda(self):
		with as_user(SUP):
			out = dashboard.summary(woreda="ET04-W01")
		self.assertEqual(out["view"], "woreda")
		self.assertEqual(out["woreda"]["code"], "ET04-W01")
		self.assertEqual(out["woreda"]["name"], "Bako Tibe")
		codes = {row["kebele_code"] for row in out["kebeles"]}
		self.assertTrue(codes)
		self.assertTrue(all(c.startswith("ET04-W01-") for c in codes))
		self.assertNotIn("ET03-W02-K01", codes)
		self.assertEqual(out["stats"]["farmers"], 2)  # only ET04-W01 farmers
		self.assertGreaterEqual(out["stats"]["active_agents"], 1)

	def test_multi_woreda_requires_woreda_param(self):
		with self.assertRaises(frappe.ValidationError):
			with as_user(SUP2):
				dashboard.summary()
		with as_user(SUP2):
			out = dashboard.summary(woreda="ET04-W01")
		self.assertEqual(out["woreda"]["code"], "ET04-W01")
		with as_user(SUP2):
			out_other = dashboard.summary(woreda="ET03-W02")
		self.assertEqual(out_other["woreda"]["code"], "ET03-W02")
		self.assertTrue(all(r["kebele_code"].startswith("ET03-W02-") for r in out_other["kebeles"]))

	def test_kebele_rows_visit_pct_and_status(self):
		with as_user(SUP):
			out = dashboard.summary(woreda="ET04-W01")
		by_code = {r["kebele_code"]: r for r in out["kebeles"]}
		k03 = by_code["ET04-W01-K03"]
		self.assertEqual(k03["farmers"], 2)
		self.assertEqual(k03["visit_pct"], 50)
		self.assertEqual(k03["status"], dashboard.STATUS_AT_RISK)
		self.assertIsNotNone(k03["last_sync"])
		k07 = by_code["ET04-W01-K07"]
		self.assertEqual(k07["visit_pct"], 100)
		self.assertEqual(k07["status"], dashboard.STATUS_ON_TRACK)

	def test_filters_status_kebele_agents_and_search(self):
		with as_user(SUP):
			out = dashboard.summary(woreda="ET04-W01", status=dashboard.STATUS_AT_RISK)
		self.assertTrue(out["kebeles"])
		self.assertTrue(all(r["status"] == dashboard.STATUS_AT_RISK for r in out["kebeles"]))

		with as_user(SUP):
			out_k = dashboard.summary(woreda="ET04-W01", kebele="ET04-W01-K03")
		self.assertEqual(out_k["total"], 1)
		self.assertEqual(out_k["kebeles"][0]["kebele_code"], "ET04-W01-K03")

		with self.assertRaises(frappe.ValidationError):
			with as_user(SUP):
				dashboard.summary(woreda="ET04-W01", kebele="ET03-W02-K01")

		with as_user(SUP):
			out_q = dashboard.summary(woreda="ET04-W01", q="Dambi")
		self.assertTrue(out_q["kebeles"])
		self.assertTrue(all("dambi" in r["kebele"].lower() for r in out_q["kebeles"]))

		# Stats stay full-woreda even when the table is filtered
		self.assertEqual(out["stats"]["farmers"], 2)

	def test_invalid_status_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			with as_user(SUP):
				dashboard.summary(woreda="ET04-W01", status="Needs support")

	def test_caller_without_a_da_id_gets_the_woreda_summary(self):
		# No DA-ID to default to: the programme-health view, whatever the caller's role.
		with as_user(EXEC):
			self.assertEqual(dashboard.summary(woreda="ET03-W02")["view"], "woreda")
