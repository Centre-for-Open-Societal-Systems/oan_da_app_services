"""Plot + specialization visit scheduling conflicts (DA-211 Phase 5)."""

from __future__ import annotations

from datetime import datetime, timedelta

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today

from da_services.api.v1 import visits as api
from da_services.patches.v1_0.backfill_visit_plot_ref import backfill_plot_ref
from da_services.services import visit_specializations as spec_svc
from da_services.services import visits as svc
from da_services.tests.fixtures import (
	cleanup_test_rows,
	live_geo,
	set_da_registry_id,
	set_username,
	visit_plan_fields,
)

PLOT_A = "PLOT-BLOCK-A"
PLOT_B = "PLOT-BLOCK-B"
PLOT_C = "PLOT-BLOCK-C"
TWO_PLOT_FARMER = "FARMER-BLOCK-002"


class TestScheduleBlocking(IntegrationTestCase):
	"""An open visit blocks another one on the same farmer plot covering the same specialization."""

	def setUp(self):
		self.da_crop = "DA-BLOCK-CROP"
		self.da_livestock = "DA-BLOCK-LIVESTOCK"
		self.farmer_id = "FARMER-BLOCK-001"
		self.user_crop = "da-crop@test.com"
		self.user_livestock = "da-livestock@test.com"
		self.other_user = "da-other@test.com"
		self.geo = live_geo()

		cleanup_test_rows(
			users=(self.user_crop, self.user_livestock, self.other_user),
			da_ids=(self.da_crop, self.da_livestock),
			farmer_ids=(self.farmer_id, TWO_PLOT_FARMER),
		)

		for email, da_id in (
			(self.user_crop, self.da_crop),
			(self.user_livestock, self.da_livestock),
			(self.other_user, "DA-OTHER-CROP"),
		):
			if not frappe.db.exists("User", email):
				frappe.get_doc(
					{
						"doctype": "User",
						"email": email,
						"first_name": email.split("@")[0],
						"send_welcome_email": 0,
					}
				).insert(ignore_permissions=True)
			set_da_registry_id(email, da_id)
			set_username(email, da_id)

	def tearDown(self):
		frappe.set_user("Administrator")
		cleanup_test_rows(
			users=(self.user_crop, self.user_livestock, self.other_user),
			da_ids=(self.da_crop, self.da_livestock),
			farmer_ids=(self.farmer_id, TWO_PLOT_FARMER),
		)

	def _plan(self, plot_ref: str = PLOT_A, visit_type: str = "Crop Survey", *, days: int = 1, **kwargs):
		kwargs.setdefault("user", self.user_crop)
		return svc.plan_visit(
			farmer_id=self.farmer_id,
			farmer_name="Test Farmer",
			**visit_plan_fields(
				datetime.now() + timedelta(days=days), geo=self.geo, plot_ref=plot_ref, visit_type=visit_type
			),
			**kwargs,
		)

	def _insert_visit(
		self, status: str, specializations: list[str], plot_ref: str = PLOT_A, farmer_id: str | None = None
	):
		"""Insert a visit with a stored status; terminal statuses skip validation."""
		visit = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": self.user_crop,
				"da_id": self.da_crop,
				"farmer_id": farmer_id or self.farmer_id,
				"farmer_name": "Test Farmer",
				"visit_type": "Services",
				"physical_status": status,
				"plot_ref": plot_ref,
				"scheduled_date": add_days(today(), -1),
				"scheduled_time": "09:00:00",
			}
		)
		spec_svc.set_visit_specializations(visit, specializations)
		visit.flags.ignore_validate = status not in ("Planned", "Confirmed", "In progress")
		visit.insert(ignore_permissions=True, ignore_links=True)
		return visit

	# -- plot rules ------------------------------------------------------------------

	def test_first_visit_on_a_plot_is_allowed(self):
		result = self._plan()
		self.assertEqual((result["visit_type"], result["plot_ref"]), ("Crop Survey", PLOT_A))

	def test_same_plot_same_specialization_is_a_conflict(self):
		self._plan(PLOT_A)
		with self.assertRaises(spec_svc.VisitSchedulingConflict) as cm:
			self._plan(PLOT_A, days=2)
		message = str(cm.exception)
		self.assertIn(PLOT_A, message)
		self.assertIn("Crop Production", message)
		self.assertEqual(cm.exception.http_status_code, 409)

	def test_other_plot_same_specialization_is_allowed(self):
		self._plan(PLOT_A)
		self.assertEqual(self._plan(PLOT_B, days=2)["plot_ref"], PLOT_B)

	def test_same_plot_other_specialization_is_allowed(self):
		self._plan(PLOT_A, "Crop Survey")
		result = self._plan(PLOT_A, "Livestock Survey", days=2, user=self.user_livestock)
		self.assertEqual(result["visit_type"], "Livestock Survey")

	def test_open_visits_on_two_plots_do_not_block_a_third(self):
		self._plan(PLOT_A)
		self._plan(PLOT_B, days=2)
		self.assertEqual(self._plan(PLOT_C, days=3)["plot_ref"], PLOT_C)

	def test_plot_ref_is_required(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self._plan(plot_ref="")
		self.assertNotIsInstance(cm.exception, spec_svc.VisitSchedulingConflict)
		self.assertIn("plot_ref", str(cm.exception))

	# -- statuses --------------------------------------------------------------------

	def test_closed_visits_do_not_block(self):
		for status in ("Physical Visit Complete", "Missed", "Cancelled", "Superseded"):
			with self.subTest(status=status):
				self._insert_visit(status, ["Crop Production"])
		self.assertIsNotNone(self._plan())

	def test_in_progress_visit_blocks(self):
		self._insert_visit("In progress", ["Crop Production"])
		with self.assertRaises(spec_svc.VisitSchedulingConflict) as cm:
			self._plan()
		self.assertIn("Crop Production", str(cm.exception))

	def test_combined_visit_blocks_all_its_specializations_on_its_plot(self):
		self._insert_visit("Planned", ["Crop Production", "Livestock"])
		with self.assertRaises(spec_svc.VisitSchedulingConflict):
			self._plan(visit_type="Crop Survey", days=2)
		with self.assertRaises(spec_svc.VisitSchedulingConflict) as cm:
			self._plan(visit_type="Livestock Survey", days=2, user=self.user_livestock)
		self.assertIn("Livestock", str(cm.exception))
		self.assertIsNotNone(self._plan(PLOT_B, "Livestock Survey", days=2, user=self.user_livestock))

	def test_idempotent_retry_returns_the_existing_visit(self):
		first = self._plan(client_op_id="test-op-unique-123")
		retry = self._plan(days=2, client_op_id="test-op-unique-123")
		self.assertEqual(first["name"], retry["name"])

	def test_conflict_applies_across_das(self):
		self._plan()
		with self.assertRaises(spec_svc.VisitSchedulingConflict):
			self._plan(days=2, user=self.other_user)

	# -- entry points ----------------------------------------------------------------

	def test_api_conflict_returns_409(self):
		self._plan()
		frappe.local.response = frappe._dict()
		out = api.plan(
			farmer_id=self.farmer_id,
			farmer_name="Test Farmer",
			**visit_plan_fields(datetime.now() + timedelta(days=2), geo=self.geo, plot_ref=PLOT_A),
			notify_farmer_sms=False,
			user=self.user_crop,
		)
		self.assertEqual(frappe.local.response.get("http_status_code"), 409)
		self.assertEqual(out["code"], "DUPLICATE_ENTRY")

	def test_api_validation_error_stays_400(self):
		frappe.local.response = frappe._dict()
		api.plan(
			farmer_id=self.farmer_id,
			farmer_name="Test Farmer",
			**visit_plan_fields(datetime.now() + timedelta(days=2), geo=self.geo, visit_type=None),
			notify_farmer_sms=False,
			user=self.user_crop,
		)
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)

	def test_batch_reports_conflict_per_item(self):
		self._plan()
		out = svc.plan_visits_batch(
			visits=[
				{
					"farmer_id": self.farmer_id,
					"farmer_name": "Test Farmer",
					**visit_plan_fields(datetime.now() + timedelta(days=2), geo=self.geo, plot_ref=PLOT_A),
					"notify_farmer_sms": False,
				}
			],
			user=self.user_crop,
		)
		self.assertEqual(out["summary"]["failed"], 1)
		self.assertEqual(out["failed"][0]["code"], "conflict")
		self.assertIn(PLOT_A, out["failed"][0]["error"])

	def test_follow_up_conflict_keeps_task_and_skips_visit(self):
		parent = self._plan(PLOT_A, "Services", days=0)
		blocker = self._insert_visit("Planned", ["Services"])
		out = svc.submit_outcome(
			parent["name"],
			observed="ok",
			next_action={
				"type": "Follow-up visit",
				"note": "Recheck",
				"date": add_days(today(), 7),
				"time": "10:00",
			},
		)
		self.assertTrue(out["follow_up_task"])
		self.assertFalse(out["follow_up_visit"])
		self.assertEqual(out["follow_up_skipped"]["conflicting_visit_id"], blocker.name)
		self.assertEqual(out["follow_up_skipped"]["plot_ref"], PLOT_A)
		self.assertEqual(
			frappe.db.count("DA Visit", {"farmer_id": self.farmer_id, "visit_type": "Follow-up"}), 0
		)
		self.assertTrue(frappe.db.exists("DA Visit", blocker.name))

	def test_follow_up_on_free_plot_is_created_with_specializations(self):
		parent = self._plan(PLOT_A, "Services", days=0)
		out = svc.submit_outcome(
			parent["name"],
			observed="ok",
			next_action={
				"type": "Follow-up visit",
				"note": "Recheck",
				"date": add_days(today(), 7),
				"time": "10:00",
			},
		)
		self.assertIsNone(out["follow_up_skipped"])
		follow_up = frappe.get_doc("DA Visit", out["follow_up_visit"])
		self.assertEqual(follow_up.plot_ref, PLOT_A)
		self.assertEqual([r.specialization for r in follow_up.specializations], ["Services"])

	# -- legacy plot_ref backfill ----------------------------------------------------

	def test_backfill_fills_a_single_known_plot_and_then_blocks(self):
		self._insert_visit("Physical Visit Complete", ["Crop Production"], plot_ref=PLOT_A)
		legacy = self._insert_visit("Planned", ["Crop Production"], plot_ref="")
		self.assertEqual(backfill_plot_ref([self.farmer_id]), (1, 0))
		self.assertEqual(frappe.db.get_value("DA Visit", legacy.name, "plot_ref"), PLOT_A)
		with self.assertRaises(spec_svc.VisitSchedulingConflict):
			self._plan(PLOT_A, days=2)

	def test_backfill_leaves_a_farmer_with_two_plots_empty(self):
		for plot_ref in (PLOT_A, PLOT_B):
			self._insert_visit("Physical Visit Complete", ["Crop Production"], plot_ref, TWO_PLOT_FARMER)
		legacy = self._insert_visit("Planned", ["Crop Production"], "", TWO_PLOT_FARMER)
		self.assertEqual(backfill_plot_ref([TWO_PLOT_FARMER]), (0, 1))
		self.assertFalse(frappe.db.get_value("DA Visit", legacy.name, "plot_ref"))
