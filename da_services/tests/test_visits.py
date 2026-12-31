"""DA Visit doctype, lifecycle, follow-ups, scope and service layer (DA-195)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_to_date, get_datetime, now_datetime, today

from da_services.services import constants as C
from da_services.services import visits
from da_services.services.utils import is_schedule_past
from da_services.tests.fixtures import (
	cleanup_test_rows,
	ensure_da_user,
	ensure_kebele_assignment,
	live_geo,
	set_da_registry_id,
	set_username,
	stamp_visit_geo,
	visit_plan_fields,
)

DA1 = "visit-da1@da.local"  # DA-000001, ET04 / ET04-W01
DA3 = "visit-da3@da.local"  # DA-000003, ET03
SUP = "visit-sup@da.local"  # Supervisor ET04 / ET04-W01
EXEC = "visit-exec@da.local"  # Executive ET04
COMMS = "visit-comms@da.local"
ADMIN = "Administrator"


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


def _set_schedule(name, when, **values):
	"""Move a stored visit's schedule without running validate (hourly-job path)."""
	when = get_datetime(when)
	frappe.db.set_value(
		"DA Visit",
		name,
		{"scheduled_date": when.date(), "scheduled_time": when.time(), **values},
		update_modified=False,
	)


def _grant(user, role, **kw):
	doc = frappe.new_doc("DA RBAC Assignment")
	doc.user = user
	doc.role = role
	doc.effective_from = today()
	for k, v in kw.items():
		setattr(doc, k, v)
	doc.insert(ignore_permissions=True, ignore_links=True)
	return doc


class TestDAVisit(IntegrationTestCase):
	USERS = (DA1, DA3, SUP, EXEC, COMMS)
	DA_IDS = ("DA-000001", "DA-000003")

	def setUp(self):
		frappe.set_user(ADMIN)
		cleanup_test_rows(users=self.USERS, da_ids=self.DA_IDS)
		# Rows with blank region pass every geo User Permission filter and poison scope asserts.
		for name in frappe.get_all("DA Visit", filters={"region": ["is", "not set"]}, pluck="name"):
			frappe.delete_doc("DA Visit", name, ignore_permissions=True, force=True)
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
			DA3,
			C.ROLE_DA,
			da_id="DA-000003",
			region_scope=self.geo["foreign_region"],
			woreda_scope=self.geo["foreign_woreda"],
		)
		_grant(SUP, C.ROLE_SUPERVISOR, region_scope=self.geo["region"], woreda_scope=self.geo["woreda"])
		_grant(EXEC, C.ROLE_EXECUTIVE, region_scope=self.geo["region"])
		_grant(COMMS, C.ROLE_COMMS)
		ensure_kebele_assignment("DA-000001", self.geo["kebele"])
		self.tomorrow = f"{add_days(today(), 1)} 09:00:00"
		# Future on today so validate does not auto-Miss, but today_items still finds the row.
		self.today_slot = add_to_date(now_datetime(), minutes=30)
		frappe.set_user(DA1)
		self.v1 = visits.plan_visit(
			farmer_id="FR-88466",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.today_slot),
			purpose="Crop inspection",
			user=DA1,
		)
		frappe.set_user(ADMIN)
		self.foreign_geo = {
			"region": self.geo["foreign_region"],
			"zone": frappe.db.get_value("DA Woreda", self.geo["foreign_woreda"], "zone"),
			"woreda": self.geo["foreign_woreda"],
			"kebele": self.geo["foreign_kebele"],
		}
		self.v3 = visits.plan_visit(
			farmer_id="FR-77001",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow, geo=self.foreign_geo),
			user=DA3,
			da_id="DA-000003",
		)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def tearDown(self):
		frappe.set_user(ADMIN)
		cleanup_test_rows(users=self.USERS, da_ids=self.DA_IDS)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	# -- plan ---------------------------------------------------------------------

	def test_plan_fills_posting_and_defaults(self):
		doc = frappe.get_doc("DA Visit", self.v1["name"])
		self.assertTrue(doc.name.startswith("DA-VIS-"))
		self.assertEqual(
			(doc.region, doc.woreda, doc.kebele), (self.geo["region"], self.geo["woreda"], self.geo["kebele"])
		)
		self.assertEqual(doc.physical_status, "Planned")
		self.assertEqual(doc.source, "Planned")
		self.assertEqual(doc.farmer_name, "Test Farmer")
		self.assertEqual(self.v1["farmer_name"], "Test Farmer")
		self.assertEqual(doc.owner, DA1)  # self-planned
		self.assertNotIn("assigned_by", self.v1)  # derived only on list
		self.assertEqual(self.v1["ui_status"], "Planned")

	def test_plan_requires_farmer_name(self):
		with self.assertRaises(frappe.ValidationError):
			visits.plan_visit(
				farmer_id="FR-1",
				farmer_name="",
				**visit_plan_fields(self.tomorrow),
				user=DA1,
			)

	def test_da_plans_only_for_own_da_id(self):
		out = visits.plan_visit(
			farmer_id="FR-1",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
			da_id="DA-000003",
		)
		self.assertEqual(out["da_id"], "DA-000001")

	def test_supervisor_plans_for_own_woreda_and_is_recorded(self):
		da2_user = ensure_da_user("DA-000002")
		frappe.set_user(SUP)
		out = visits.plan_visit(
			farmer_id="FR-2",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow),
			user=da2_user,
			da_id="DA-000002",
		)
		self.assertEqual(frappe.db.get_value("DA Visit", out["name"], "owner"), SUP)
		self.assertNotIn("assigned_by", out)
		# Row da_id comes from User.da_registry_id (fetch_from); visibility from DocType hooks.
		out = visits.plan_visit(
			farmer_id="FR-3",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA3,
			da_id="DA-000003",
		)
		self.assertEqual(out["da_id"], "DA-000003")
		self.assertEqual(frappe.db.get_value("DA Visit", out["name"], "owner"), SUP)

	def test_plan_requires_schedule_and_is_idempotent(self):
		with self.assertRaises(frappe.ValidationError):
			visits.plan_visit(
				farmer_id="FR-1",
				farmer_name="Test Farmer",
				**visit_plan_fields(self.tomorrow, scheduled_date=None),
				user=DA1,
			)
		with self.assertRaises(frappe.ValidationError):
			visits.plan_visit(
				farmer_id="FR-1",
				farmer_name="Test Farmer",
				**visit_plan_fields(self.tomorrow, scheduled_time=""),
				user=DA1,
			)
		a = visits.plan_visit(
			farmer_id="FR-1",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
			client_op_id="op-v1",
		)
		b = visits.plan_visit(
			farmer_id="FR-1",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
			client_op_id="op-v1",
		)
		self.assertEqual(a["name"], b["name"])

	def test_advisory_qa_only_on_advisory_visits(self):
		out = visits.plan_visit(
			farmer_id="FR-1",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow, visit_type="Advisory"),
			advisory_qa=[{"question": "Rust on teff?", "answer": "Spray within 3 days"}],
			user=DA1,
		)
		self.assertEqual(len(out["advisory_qa"]), 1)
		doc = frappe.get_doc("DA Visit", self.v1["name"])
		doc.append("advisory_qa", {"question": "x"})
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	# -- lifecycle ----------------------------------------------------------------

	def test_start_then_submit_creates_follow_up_task_and_visit(self):
		out = visits.start_visit(self.v1["name"], gps={"lat": 9.1236, "lng": 37.0521, "accuracy_m": 12})
		self.assertEqual(out["physical_status"], "In progress")
		doc = frappe.get_doc("DA Visit", self.v1["name"])
		self.assertEqual(doc.gps_lat, 9.1236)
		self.assertIsNotNone(doc.arrived_at)

		out = visits.submit_outcome(
			self.v1["name"],
			observed="Rust pustules on ~15% of the plot",
			advice_given="Propiconazole within 3 days",
			farmer_response="Will apply",
			next_action={
				"type": "Follow-up visit",
				"note": "Check spray result",
				"date": add_days(today(), 14),
				"time": "09:30",
			},
		)
		self.assertEqual(out["physical_status"], "Physical Visit Complete")
		self.assertEqual(out["ui_status"], "Completed")
		self.assertIsNotNone(out["completed_at"])
		self.assertTrue(out["follow_up_task"])
		self.assertTrue(out["follow_up_visit"])
		self.assertIsNone(out["follow_up_skipped"])

		task = frappe.get_doc("DA Task", out["follow_up_task"])
		self.assertEqual(
			(task.task_type, task.status, task.visit, task.da_id),
			("Follow-up", "Open", self.v1["name"], "DA-000001"),
		)
		self.assertEqual(task.generated_by_rule, "visit.follow_up")
		fu = frappe.get_doc("DA Visit", out["follow_up_visit"])
		self.assertEqual(
			(fu.visit_type, fu.physical_status, fu.farmer_id, fu.farmer_name),
			("Follow-up", "Planned", "FR-88466", "Test Farmer"),
		)

	def test_submit_with_task_only_creates_no_visit(self):
		out = visits.submit_outcome(
			self.v1["name"],
			observed="ok",
			next_action={
				"type": "Task",
				"note": "Bring seed sample",
				"date": add_days(today(), 3),
				"time": "11:00",
			},
		)
		self.assertTrue(out["follow_up_task"])
		self.assertFalse(out["follow_up_visit"])
		self.assertEqual(frappe.db.count("DA Visit", {"da_id": "DA-000001"}), 1)

	def test_closed_visit_cannot_change(self):
		visits.submit_outcome(self.v1["name"], observed="done")
		with self.assertRaises(frappe.ValidationError):
			visits.submit_outcome(self.v1["name"], observed="again")
		doc = frappe.get_doc("DA Visit", self.v1["name"])
		doc.physical_status = "Planned"
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_reschedule_supersedes_and_links(self):
		new = visits.reschedule_visit(
			self.v1["name"],
			scheduled_date=add_days(today(), 1),
			scheduled_time="09:00",
			reason="Farmer unavailable",
		)
		self.assertEqual((new["scheduled_date"], new["scheduled_time"]), (add_days(today(), 1), "09:00:00"))
		self.assertNotIn("scheduled_at", new)
		old = frappe.get_doc("DA Visit", self.v1["name"])
		self.assertEqual((old.physical_status, old.reschedule_reason), ("Superseded", "Farmer unavailable"))
		self.assertEqual(new["physical_status"], "Planned")
		self.assertEqual(new["rescheduled_from"], self.v1["name"])
		self.assertTrue(new["is_reschedule"])
		with self.assertRaises(frappe.ValidationError):
			visits.start_visit(self.v1["name"])

	def test_reschedule_from_missed(self):
		doc = frappe.get_doc("DA Visit", self.v1["name"])
		doc.mark_missed()
		new = visits.reschedule_visit(
			self.v1["name"], scheduled_date=add_days(today(), 1), scheduled_time="09:00", reason="Other"
		)
		old = frappe.get_doc("DA Visit", self.v1["name"])
		self.assertEqual(old.physical_status, "Superseded")
		self.assertEqual(old.is_missed, 1)
		self.assertEqual(new.get("is_missed") or 0, 0)
		self.assertTrue(new["is_reschedule"])
		self.assertEqual(new["rescheduled_from"], self.v1["name"])

	def test_derived_statuses(self):
		# Future schedule so validate does not auto-Miss; Confirmed chip is farmer_confirmation.
		planned = visits.plan_visit(
			farmer_id="FR-9",
			farmer_name="Test Farmer",
			**visit_plan_fields(add_to_date(now_datetime(), hours=3)),
			user=DA1,
		)
		stamp_visit_geo(planned["name"], self.geo)
		self.assertEqual(planned["planner_status"], "scheduled")
		doc = frappe.get_doc("DA Visit", planned["name"])
		doc.farmer_confirmation = "Confirmed"
		doc.save()
		self.assertEqual(visits.get_visit(planned["name"])["ui_status"], "Confirmed")

	def test_validate_marks_past_due_planned_missed(self):
		doc = visits.plan_visit(
			farmer_id="FR-PAST-1",
			farmer_name="Past Due Farmer",
			**visit_plan_fields(add_to_date(now_datetime(), hours=2)),
			user=DA1,
		)
		stamp_visit_geo(doc["name"], self.geo)
		_set_schedule(doc["name"], add_to_date(now_datetime(), hours=-2))
		saved = frappe.get_doc("DA Visit", doc["name"])
		saved.confirmation_note = "ping"
		saved.save()
		self.assertEqual(saved.physical_status, "Missed")

	def test_start_past_due_planned_still_allowed(self):
		doc = visits.plan_visit(
			farmer_id="FR-PAST-START",
			farmer_name="Late Start Farmer",
			**visit_plan_fields(add_to_date(now_datetime(), hours=2)),
			user=DA1,
		)
		stamp_visit_geo(doc["name"], self.geo)
		_set_schedule(doc["name"], add_to_date(now_datetime(), hours=-1))
		out = visits.start_visit(doc["name"])
		self.assertEqual(out["physical_status"], "In progress")

	def test_mark_past_planned_visits_missed(self):
		# Insert as future Planned, then backdate so validate has not run yet (hourly job path).
		past = visits.plan_visit(
			farmer_id="FR-MISS-1",
			farmer_name="Missed Farmer",
			**visit_plan_fields(add_to_date(now_datetime(), hours=2)),
			user=DA1,
		)
		stamp_visit_geo(past["name"], self.geo)
		_set_schedule(past["name"], add_to_date(now_datetime(), hours=-2))
		confirmed = visits.plan_visit(
			farmer_id="FR-MISS-2",
			farmer_name="Confirmed Farmer",
			**visit_plan_fields(add_to_date(now_datetime(), hours=2)),
			user=DA1,
		)
		stamp_visit_geo(confirmed["name"], self.geo)
		_set_schedule(confirmed["name"], add_to_date(now_datetime(), hours=-2), physical_status="Confirmed")
		future = visits.plan_visit(
			farmer_id="FR-MISS-3",
			farmer_name="Future Farmer",
			**visit_plan_fields(add_to_date(now_datetime(), hours=2)),
			user=DA1,
		)
		stamp_visit_geo(future["name"], self.geo)
		with patch("da_services.services.visits.notify_da") as notify:
			visits.mark_past_planned_visits_missed()
			notify.assert_called()
		self.assertEqual(frappe.db.get_value("DA Visit", past["name"], "physical_status"), "Missed")
		self.assertEqual(frappe.db.get_value("DA Visit", confirmed["name"], "physical_status"), "Confirmed")
		self.assertEqual(frappe.db.get_value("DA Visit", future["name"], "physical_status"), "Planned")

	def test_summarize_visits_counts(self):
		frappe.set_user(DA1)
		visits.submit_outcome(self.v1["name"], observed="ok")
		missed = visits.plan_visit(
			farmer_id="FR-SUM-1",
			farmer_name="Summary Farmer",
			**visit_plan_fields(f"{today()} 18:00:00"),
			user=DA1,
		)
		stamp_visit_geo(missed["name"], self.geo)
		missed_doc = frappe.get_doc("DA Visit", missed["name"])
		if missed_doc.physical_status == "Planned":
			missed_doc.mark_missed()
		else:
			self.assertEqual(missed_doc.physical_status, "Missed")
		replacement = visits.reschedule_visit(
			missed["name"], scheduled_date=add_days(today(), 1), scheduled_time="09:00", reason="Other"
		)
		stamp_visit_geo(replacement["name"], self.geo)
		counts = visits.summarize_visits(date=today())
		self.assertEqual(counts["completed"], 1)
		self.assertEqual(counts["missed"], 1)  # superseded + is_missed
		self.assertEqual(counts["superseded"], 1)
		self.assertGreaterEqual(counts["total"], 2)
		all_counts = visits.summarize_visits(from_date=today(), to_date=self.tomorrow)
		self.assertEqual(all_counts["rescheduled"], 1)

	# -- scope --------------------------------------------------------------------

	def _visible(self, user, names: set[str]) -> set[str]:
		"""da_ids visible among *fixture* visits only — ignore site leftovers (e.g. Postman)."""
		frappe.set_user(user)
		return {
			r.da_id
			for r in frappe.get_list(
				"DA Visit",
				fields=["da_id"],
				filters={"name": ["in", list(names)]},
			)
		}

	def test_list_scope_per_role(self):
		fixture = {self.v1["name"], self.v3["name"]}
		self.assertEqual(self._visible(DA1, fixture), {"DA-000001"})
		self.assertEqual(self._visible(SUP, fixture), {"DA-000001"})
		self.assertEqual(self._visible(EXEC, fixture), {"DA-000001"})
		self.assertEqual(self._visible(ADMIN, fixture), {"DA-000001", "DA-000003"})
		frappe.set_user(COMMS)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_list("DA Visit", fields=["da_id"])

	def test_executive_read_only_on_write(self):
		# Detail is plain get_doc (no service gate). Write still uses Role DocPerm.
		frappe.set_user(EXEC)
		visits.get_visit(self.v1["name"])
		with self.assertRaises(frappe.PermissionError):
			visits.start_visit(self.v1["name"])

	# -- dashboard ------------------------------------------------------------------

	def test_dashboard_counts_and_today_items(self):
		frappe.set_user(ADMIN)
		for i in range(3):
			# Insert keeps Planned; re-save of existing past-due Planned → Missed.
			planned = visits.plan_visit(
				farmer_id=f"FR-{i}",
				farmer_name="Test Farmer",
				**visit_plan_fields(f"{add_days(today(), -i - 1)} 10:00:00"),
				user=DA1,
			)
			frappe.get_doc("DA Visit", planned["name"]).save()
		frappe.set_user(DA1)
		visits.submit_outcome(self.v1["name"], observed="ok")
		counts = visits.dashboard_counts("DA-000001", add_days(today(), -30), today())
		self.assertEqual(
			counts, {"planned": 4, "completed": 1, "missed": 3, "rescheduled": 0, "in_progress": 0}
		)

		items = visits.today_items()
		self.assertEqual(len(items), 1)
		self.assertEqual(items[0]["kind"], "visit")
		self.assertEqual(items[0]["time"], get_datetime(self.today_slot).strftime("%H:%M"))
		self.assertEqual(items[0]["status"], "Done")
		self.assertIn("Test Farmer", items[0]["title"])
		kebele = frappe.db.get_value("DA Visit", items[0]["id"], "kebele")
		kebele_name = frappe.db.get_value("DA Kebele", kebele, "kebele_name")
		self.assertTrue(items[0]["title"].endswith(f", {kebele_name}"))

	def test_list_filters(self):
		frappe.set_user(DA1)
		rows, total = visits.list_visits(date=today())
		self.assertEqual(total, 1)
		self.assertEqual(rows[0]["name"], self.v1["name"])
		self.assertEqual(rows[0]["assigned_by"], "you")
		self.assertNotIn("owner", rows[0])
		rows, total = visits.list_visits(status="Completed")
		self.assertEqual(total, 0)

	def test_list_assigned_by_from_owner(self):
		frappe.set_user(SUP)
		planned = visits.plan_visit(
			farmer_id="FR-list-owner",
			farmer_name="Test Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
			da_id="DA-000001",
		)
		rows, _ = visits.list_visits(farmer_id="FR-list-owner")
		self.assertEqual(rows[0]["name"], planned["name"])
		self.assertEqual(rows[0]["assigned_by"], "you")

		frappe.set_user(DA1)
		rows, _ = visits.list_visits(farmer_id="FR-list-owner")
		sup_name = frappe.db.get_value("User", SUP, "full_name") or SUP
		self.assertEqual(rows[0]["assigned_by"], sup_name)

	def test_farmer_advisory_lists_all_questions_newest_first(self):
		frappe.set_user(DA1)
		older = visits.plan_visit(
			farmer_id="FR-ADV-1",
			farmer_name="Advisory Farmer",
			**visit_plan_fields(self.tomorrow, visit_type="Advisory"),
			advisory_qa=[
				{"question": "Rust on teff?", "answer": "Spray within 3 days"},
				{"question": "When to top-dress?", "answer": ""},
			],
			user=DA1,
		)
		# A farmer has one open Advisory visit at a time, so each is closed before the next is planned.
		frappe.db.set_value("DA Visit", older["name"], "physical_status", visits.COMPLETE)
		newer = visits.plan_visit(
			farmer_id="FR-ADV-1",
			farmer_name="Advisory Farmer",
			**visit_plan_fields(add_days(self.tomorrow, 2), visit_type="Advisory"),
			advisory_qa=[{"question": "Which seed rate?", "answer": "25 kg/ha"}],
			user=DA1,
		)
		frappe.db.set_value("DA Visit", newer["name"], "physical_status", visits.COMPLETE)
		# This farmer's Advisory visit with no questions, and another farmer's Advisory visit.
		empty = visits.plan_visit(
			farmer_id="FR-ADV-1",
			farmer_name="Advisory Farmer",
			**visit_plan_fields(add_days(self.tomorrow, 4), visit_type="Advisory"),
			user=DA1,
		)
		other = visits.plan_visit(
			farmer_id="FR-ADV-2",
			farmer_name="Other Farmer",
			**visit_plan_fields(self.tomorrow, visit_type="Advisory"),
			advisory_qa=[{"question": "Not this farmer", "answer": ""}],
			user=DA1,
		)
		for visit in (older, newer, empty, other):
			stamp_visit_geo(visit["name"], self.geo)

		rows = visits.list_farmer_advisory("FR-ADV-1")
		self.assertEqual(
			[(row.question, row.answer) for row in rows],
			[
				("Which seed rate?", "25 kg/ha"),
				("Rust on teff?", "Spray within 3 days"),
				("When to top-dress?", ""),
			],
		)
		self.assertEqual(set(rows[0]), {"question", "answer", "creation", "modified"})
		self.assertTrue(all(row.creation and row.modified for row in rows))
		self.assertEqual(len(visits.list_farmer_advisory("FR-ADV-1", limit=1, start=1)), 1)

		# Every caller gets all of the farmer's questions, whatever their kebele or role.
		frappe.set_user(DA3)
		self.assertEqual(len(visits.list_farmer_advisory("FR-ADV-1")), 3)

	def test_list_area_filters_use_user_permissions(self):
		# Out-of-scope geography filters no longer throw; get_list + User Permissions return empty.
		frappe.set_user(SUP)
		try:
			rows, total = visits.list_visits(woreda=self.geo["woreda"])
			self.assertEqual(total, 1)
			self.assertEqual(rows[0]["name"], self.v1["name"])
			rows, total = visits.list_visits(kebele=self.geo["kebele"])
			self.assertEqual(total, 1)
			_rows, total = visits.list_visits(woreda=self.geo["foreign_woreda"])
			self.assertEqual(total, 0)
		finally:
			frappe.set_user(ADMIN)

		frappe.set_user(DA1)
		try:
			rows, total = visits.list_visits(kebele=self.geo["kebele"])
			self.assertEqual(total, 1)
			# Equality filter on a kebele this visit does not carry (sibling may equal primary).
			_rows, total = visits.list_visits(kebele=self.geo["foreign_kebele"])
			self.assertEqual(total, 0)
		finally:
			frappe.set_user(ADMIN)

	def test_plan_notify_true_requires_farmer_mobile(self):
		frappe.set_user(DA1)
		with self.assertRaises(frappe.ValidationError) as ctx:
			visits.plan_visit(
				farmer_id="FR-SMS-1",
				farmer_name="SMS Farmer",
				**visit_plan_fields(self.tomorrow),
				user=DA1,
				notify_farmer_sms=True,
			)
		self.assertIn("farmer_mobile", str(ctx.exception))

	def test_plan_notify_true_queues_sms(self):
		frappe.set_user(DA1)
		with (
			patch("da_services.services.visits.queue_sms") as queue_sms,
			patch("da_services.services.visits.clean_mobile", return_value="+251911234567"),
		):
			out = visits.plan_visit(
				farmer_id="FR-SMS-2",
				farmer_name="SMS Farmer",
				**visit_plan_fields(self.tomorrow),
				user=DA1,
				notify_farmer_sms=True,
				farmer_mobile="0911234567",
				client_op_id="visit-sms-queue",
			)
		self.assertEqual(out["notify_farmer_sms"], 1)
		self.assertEqual(out["farmer_mobile"], "0911234567")
		queue_sms.assert_called_once()
		kwargs = queue_sms.call_args.kwargs
		self.assertEqual(kwargs["recipient"], "0911234567")
		self.assertEqual(kwargs["purpose"], "transactional")
		self.assertEqual(kwargs["reference_doctype"], "DA Visit")
		self.assertEqual(kwargs["reference_name"], out["name"])
		self.assertEqual(kwargs["source_reference"], out["name"])
		self.assertEqual(kwargs["event"], "visit.planned.sms")
		self.assertIn("Dear Farmer, your DA", kwargs["text"])

	def test_plan_notify_false_does_not_queue_sms(self):
		frappe.set_user(DA1)
		with patch("da_services.services.visits.queue_sms") as queue_sms:
			visits.plan_visit(
				farmer_id="FR-SMS-3",
				farmer_name="SMS Farmer",
				**visit_plan_fields(self.tomorrow),
				user=DA1,
				notify_farmer_sms=False,
				client_op_id="visit-sms-off",
			)
		queue_sms.assert_not_called()

	# -- notification to the DA of a visit someone else created ----------------------------

	def _plan_as(self, creator, farmer_id, **more):
		frappe.set_user(creator)
		try:
			return visits.plan_visit(
				farmer_id=farmer_id,
				farmer_name="Notify Farmer",
				**visit_plan_fields(self.tomorrow),
				user=DA1,
				**more,
			)["name"]
		finally:
			frappe.set_user(ADMIN)

	def _reschedule_as(self, user, name):
		frappe.set_user(user)
		try:
			return visits.reschedule_visit(name, scheduled_date=add_days(today(), 3), scheduled_time="09:30")[
				"name"
			]
		finally:
			frappe.set_user(ADMIN)

	def _notifications(self, *visit_names):
		return frappe.get_all(
			"DA Notification",
			filters={"reference_doctype": "DA Visit", "reference_name": ("in", visit_names)},
			fields=["user", "kind", "event", "title", "body", "href", "reference_name"],
		)

	def test_a_visit_planned_by_someone_else_notifies_the_da(self):
		name = self._plan_as(ADMIN, "FR-NTF-1")
		[row] = self._notifications(name)
		self.assertEqual(
			(row.user, row.kind, row.event, row.title, row.href),
			(DA1, "Visit", "visit.assigned", "New visit planned: Notify Farmer", f"/visits/{name}"),
		)
		self.assertIn(frappe.utils.get_fullname(ADMIN), row.body)
		self.assertIn(str(frappe.db.get_value("DA Visit", name, "scheduled_date")), row.body)

	def test_a_visit_the_da_plans_notifies_no_one(self):
		self.assertEqual(self._notifications(self._plan_as(DA1, "FR-NTF-2")), [])

	def test_a_reschedule_by_someone_else_notifies_the_da(self):
		first = self._plan_as(DA1, "FR-NTF-3")
		own = self._reschedule_as(DA1, first)
		self.assertEqual(self._notifications(first, own), [])
		new = self._reschedule_as(ADMIN, own)
		[row] = self._notifications(first, own, new)
		self.assertEqual(
			(row.user, row.event, row.title, row.reference_name),
			(DA1, "visit.rescheduled", "Visit rescheduled: Notify Farmer", new),
		)
		self.assertIn(f"{add_days(today(), 3)} 09:30", row.body)

	def test_a_replayed_plan_does_not_notify_twice(self):
		name = self._plan_as(ADMIN, "FR-NTF-4", client_op_id="visit-ntf-replay")
		self.assertEqual(self._plan_as(ADMIN, "FR-NTF-4", client_op_id="visit-ntf-replay"), name)
		self.assertEqual(len(self._notifications(name)), 1)

	def test_a_failed_notification_keeps_the_visit(self):
		with patch("da_services.da_services.doctype.da_visit.da_visit.notify", side_effect=RuntimeError):
			name = self._plan_as(ADMIN, "FR-NTF-5")
		self.assertTrue(frappe.db.exists("DA Visit", name))
		self.assertEqual(self._notifications(name), [])

	# -- plan contract (plot_name, required fields, schedule, geo, coordinates) ------------

	def test_plot_name_is_stored_and_returned(self):
		frappe.set_user(DA1)
		named = visits.plan_visit(
			farmer_id="FR-PLOT-1",
			farmer_name="Plot Farmer",
			**visit_plan_fields(self.tomorrow, plot_ref="BT-0472", plot_name="North field"),
			user=DA1,
		)
		self.assertEqual((named["plot_ref"], named["plot_name"]), ("BT-0472", "North field"))
		rows, _ = visits.list_visits(farmer_id="FR-PLOT-1")
		self.assertEqual(rows[0]["plot_name"], "North field")
		unnamed = visits.plan_visit(
			farmer_id="FR-PLOT-2",
			farmer_name="Plot Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
		)
		self.assertIsNone(unnamed["plot_name"])
		batch = visits.plan_visits_batch(
			visits=[
				{
					"farmer_id": "FR-PLOT-3",
					"farmer_name": "Plot Farmer",
					**visit_plan_fields(self.tomorrow, plot_name="Batch field"),
					"notify_farmer_sms": False,
				}
			],
			user=DA1,
		)
		self.assertEqual(batch["created"][0]["plot_name"], "Batch field")

	def test_plan_requires_visit_type_and_positive_duration(self):
		frappe.set_user(DA1)
		for overrides in (
			{"visit_type": None},
			{"visit_type": "  "},
			{"duration_min": None},
			{"duration_min": 0},
			{"duration_min": -5},
			{"duration_min": "abc"},
		):
			with self.subTest(**{k: repr(v) for k, v in overrides.items()}):
				with self.assertRaises(frappe.ValidationError):
					visits.plan_visit(
						farmer_id="FR-REQ-1",
						farmer_name="Required Farmer",
						**visit_plan_fields(self.tomorrow, **overrides),
						user=DA1,
					)
		out = visits.plan_visits_batch(
			visits=[
				{
					"farmer_id": "FR-REQ-2",
					"farmer_name": "Required Farmer",
					**visit_plan_fields(self.tomorrow, visit_type=None),
					"notify_farmer_sms": False,
				}
			],
			user=DA1,
		)
		self.assertEqual(out["failed"][0]["code"], "validation")
		self.assertIn("visit_type", out["failed"][0]["error"])

	def test_plan_keeps_priority_empty_when_not_sent(self):
		frappe.set_user(DA1)
		out = visits.plan_visit(
			farmer_id="FR-PRIO-1",
			farmer_name="Priority Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
		)
		self.assertIsNone(out["priority"])
		self.assertEqual(out["duration_min"], 45)

	def test_schedule_is_split_in_every_response(self):
		frappe.set_user(DA1)
		out = visits.plan_visit(
			farmer_id="FR-SPLIT-1",
			farmer_name="Split Farmer",
			**visit_plan_fields(f"{add_days(today(), 2)} 14:05:00"),
			user=DA1,
		)
		detail = visits.get_visit(out["name"])
		rows, _ = visits.list_visits(farmer_id="FR-SPLIT-1")
		for payload in (out, detail, rows[0]):
			self.assertEqual(str(payload["scheduled_date"]), add_days(today(), 2))
			self.assertEqual(payload["scheduled_time"], "14:05:00")
			self.assertNotIn("scheduled_at", payload)

	def test_is_schedule_past_compares_date_then_time(self):
		noon = get_datetime("2026-06-10 12:00:00")
		with (
			patch("da_services.services.utils.nowdate", return_value="2026-06-10"),
			patch("da_services.services.utils.now_datetime", return_value=noon),
		):
			self.assertTrue(is_schedule_past("2026-06-09", "23:59:00"))
			self.assertTrue(is_schedule_past("2026-06-10", "11:59:00"))
			self.assertFalse(is_schedule_past("2026-06-10", "12:00:00"))
			self.assertFalse(is_schedule_past("2026-06-11", "00:00:00"))
			self.assertFalse(is_schedule_past("2026-06-10", None))

	def test_plan_rejects_an_invalid_time(self):
		frappe.set_user(DA1)
		with self.assertRaises(frappe.ValidationError):
			visits.plan_visit(
				farmer_id="FR-BADTIME",
				farmer_name="Bad Time Farmer",
				**visit_plan_fields(self.tomorrow, scheduled_time="25:99"),
				user=DA1,
			)

	def test_plan_stores_and_returns_geo_codes(self):
		frappe.set_user(DA1)
		out = visits.plan_visit(
			farmer_id="FR-GEO-1",
			farmer_name="Geo Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
		)
		self.assertEqual(
			(out["region"], out["zone"], out["woreda"], out["kebele"]),
			(self.geo["region"], self.geo["zone"], self.geo["woreda"], self.geo["kebele"]),
		)
		rows, _ = visits.list_visits(farmer_id="FR-GEO-1")
		self.assertEqual([r["name"] for r in rows], [out["name"]])

	def test_plan_rejects_missing_unknown_or_mismatched_geo_codes(self):
		frappe.set_user(DA1)
		for key in ("region_code", "zone_code", "woreda_code", "kebele_code"):
			for bad in (None, ""):
				with self.subTest(key=key, value=bad):
					with self.assertRaises(frappe.ValidationError) as ctx:
						visits.plan_visit(
							farmer_id="FR-GEO-BAD",
							farmer_name="Geo Farmer",
							**visit_plan_fields(self.tomorrow, **{key: bad}),
							user=DA1,
						)
					self.assertIn(f"{key} is required", str(ctx.exception))
		# Administrator has no geo User Permissions, so the code checks themselves answer.
		frappe.set_user(ADMIN)
		with self.assertRaises(frappe.ValidationError) as ctx:
			visits.plan_visit(
				farmer_id="FR-GEO-BAD",
				farmer_name="Geo Farmer",
				**visit_plan_fields(self.tomorrow, kebele_code="GEO-DOES-NOT-EXIST"),
				user=DA1,
			)
		self.assertIn("Unknown DA Kebele", str(ctx.exception))
		with self.assertRaises(frappe.ValidationError) as ctx:
			visits.plan_visit(
				farmer_id="FR-GEO-BAD",
				farmer_name="Geo Farmer",
				**visit_plan_fields(self.tomorrow, kebele_code=self.geo["foreign_kebele"]),
				user=DA1,
			)
		self.assertIn("kebele_code", str(ctx.exception))

	def test_plan_outside_user_permissions_is_forbidden(self):
		frappe.set_user(DA1)
		with self.assertRaises(frappe.PermissionError):
			visits.plan_visit(
				farmer_id="FR-GEO-FOREIGN",
				farmer_name="Geo Farmer",
				**visit_plan_fields(self.tomorrow, geo=self.foreign_geo),
				user=DA1,
			)
		self.assertFalse(frappe.db.exists("DA Visit", {"farmer_id": "FR-GEO-FOREIGN"}))

	def test_coordinates_are_returned_as_latitude_longitude(self):
		frappe.set_user(DA1)
		located = visits.plan_visit(
			farmer_id="FR-COORD-1",
			farmer_name="Coord Farmer",
			**visit_plan_fields(self.tomorrow),
			location={"lat": 9.032, "lng": 38.7469},
			user=DA1,
		)
		self.assertEqual((located["latitude"], located["longitude"]), (9.032, 38.7469))
		detail = visits.get_visit(located["name"])
		self.assertEqual((detail["latitude"], detail["longitude"]), (9.032, 38.7469))
		rows, _ = visits.list_visits(farmer_id="FR-COORD-1")
		self.assertEqual((rows[0]["latitude"], rows[0]["longitude"]), (9.032, 38.7469))

		unlocated = visits.plan_visit(
			farmer_id="FR-COORD-2",
			farmer_name="Coord Farmer",
			**visit_plan_fields(self.tomorrow),
			user=DA1,
		)
		self.assertEqual((unlocated["latitude"], unlocated["longitude"]), (None, None))

		equator = visits.plan_visit(
			farmer_id="FR-COORD-3",
			farmer_name="Coord Farmer",
			**visit_plan_fields(self.tomorrow),
			location={"lat": 0, "lng": 38.7469},
			user=DA1,
		)
		self.assertEqual((equator["latitude"], equator["longitude"]), (0, 38.7469))

	def test_follow_up_visit_copies_plan_fields(self):
		frappe.set_user(DA1)
		parent = visits.plan_visit(
			farmer_id="FR-FU-COPY",
			farmer_name="Follow-up Farmer",
			**visit_plan_fields(self.today_slot, plot_ref="BT-9", plot_name="River plot", duration_min=30),
			location={"lat": 9.1, "lng": 37.2},
			user=DA1,
		)
		follow_date = add_days(today(), 7)
		out = visits.submit_outcome(
			parent["name"],
			observed="ok",
			next_action={"type": "Follow-up visit", "note": "Recheck", "date": follow_date, "time": "14:15"},
		)
		fu = visits.get_visit(out["follow_up_visit"])
		self.assertEqual(
			(fu["plot_ref"], fu["plot_name"], fu["duration_min"], fu["latitude"], fu["longitude"]),
			("BT-9", "River plot", 30, 9.1, 37.2),
		)
		self.assertEqual(
			(fu["region"], fu["zone"], fu["woreda"], fu["kebele"]),
			(self.geo["region"], self.geo["zone"], self.geo["woreda"], self.geo["kebele"]),
		)
		self.assertEqual((fu["scheduled_date"], fu["scheduled_time"]), (follow_date, "14:15:00"))
		self.assertEqual(out["next_action_time"], "14:15:00")
		self.assertTrue(fu["specializations"])
		task_due = frappe.db.get_value("DA Task", out["follow_up_task"], "due_at")
		self.assertEqual(str(task_due), f"{follow_date} 14:15:00")

	def test_follow_up_needs_date_and_time_from_the_client(self):
		frappe.set_user(DA1)
		for kind in ("Task", "Follow-up visit"):
			for next_action in (
				{"type": kind, "note": "x", "date": add_days(today(), 3)},
				{"type": kind, "note": "x", "time": "10:00"},
				{"type": kind, "note": "x", "date": add_days(today(), 3), "time": "25:99"},
			):
				with self.subTest(next_action=next_action):
					with self.assertRaises(frappe.ValidationError):
						visits.submit_outcome(self.v1["name"], observed="ok", next_action=next_action)
		self.assertFalse(frappe.db.get_value("DA Visit", self.v1["name"], "follow_up_task"))

	def test_completed_visit_from_before_follow_up_time_still_saves(self):
		visits.submit_outcome(self.v1["name"], observed="ok")
		# Pre-change rows: Task next action stored without date or time.
		frappe.db.set_value(
			"DA Visit",
			self.v1["name"],
			{"next_action_type": "Task", "next_action_date": None, "next_action_time": None},
			update_modified=False,
		)
		doc = frappe.get_doc("DA Visit", self.v1["name"])
		doc.outcome = "Evidence added later"
		doc.save()
		self.assertEqual(frappe.db.get_value("DA Visit", doc.name, "outcome"), "Evidence added later")

	def test_reschedule_copies_geo_codes(self):
		new = visits.reschedule_visit(
			self.v1["name"], scheduled_date=add_days(today(), 3), scheduled_time="10:00", reason="Other"
		)
		self.assertEqual(
			(new["region"], new["zone"], new["woreda"], new["kebele"]),
			(self.geo["region"], self.geo["zone"], self.geo["woreda"], self.geo["kebele"]),
		)
