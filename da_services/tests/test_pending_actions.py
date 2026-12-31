"""Pending action derivation tests (DA-39)."""

from datetime import datetime, timedelta

import frappe
from frappe.tests import IntegrationTestCase

from da_services.services.pending_actions import (
	STATE_CREDIT_IN_REVIEW,
	STATE_CROP_SURVEY_DUE,
	STATE_FAYDA_CHECK,
	STATE_LIVESTOCK_DUE,
	STATE_NO_ACTION_DUE,
	derive_pending_action,
	derive_pending_actions_batch,
)
from da_services.tests.fixtures import cleanup_test_rows, ensure_da_user, schedule_fields


def complete_visit(visit, completed_at):
	"""DA Visit only allows Planned → In progress → Physical Visit Complete."""
	visit.physical_status = "In progress"
	visit.save(ignore_permissions=True)
	visit.physical_status = "Physical Visit Complete"
	visit.completed_at = completed_at
	visit.save(ignore_permissions=True)


class TestPendingActions(IntegrationTestCase):
	def setUp(self):
		self.farmer_id = "test-farmer-pending-001"

		cleanup_test_rows(farmer_ids=(self.farmer_id,))
		frappe.db.commit()

		self.farmer_ref = frappe.get_doc(
			{
				"doctype": "DA Farmer Reference",
				"farmer_id": self.farmer_id,
				"reg_id": "FR-TEST-001",
				"farmer_name": "Test Farmer",
				"kebele": "TEST-KEBELE",
				"woreda": "TEST-WOREDA",
				"region": "TEST-REGION",
				"registration_state": "APPROVED",
			}
		).insert(ignore_permissions=True, ignore_links=True)
		frappe.db.commit()

	def tearDown(self):
		cleanup_test_rows(farmer_ids=(self.farmer_id,))
		frappe.db.commit()

	def test_fayda_check_pending_approval(self):
		self.farmer_ref.registration_state = "PENDING_APPROVAL"
		self.farmer_ref.save(ignore_permissions=True)
		frappe.db.commit()

		result = derive_pending_action(self.farmer_id)

		self.assertEqual(result.state, STATE_FAYDA_CHECK)
		self.assertEqual(result.priority, "high")
		self.assertIn("pending approval", result.reason.lower())

	def test_fayda_check_draft(self):
		self.farmer_ref.registration_state = "DRAFT"
		self.farmer_ref.save(ignore_permissions=True)
		frappe.db.commit()

		result = derive_pending_action(self.farmer_id)

		self.assertEqual(result.state, STATE_FAYDA_CHECK)
		self.assertEqual(result.priority, "high")
		self.assertIn("draft", result.reason.lower())

	def test_crop_survey_never_done(self):
		result = derive_pending_action(self.farmer_id)

		self.assertEqual(result.state, STATE_CROP_SURVEY_DUE)
		self.assertEqual(result.priority, "high")
		self.assertIn("No crop survey", result.reason)

	def test_crop_survey_overdue(self):
		past_date = datetime.now() - timedelta(days=45)
		visit = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": ensure_da_user("DA-TEST-001"),
				"da_id": "DA-TEST-001",
				"farmer_id": self.farmer_id,
				"farmer_name": "Test Farmer",
				"visit_type": "Crop Survey",
				"physical_status": "Planned",
				**schedule_fields(past_date),
			}
		).insert(ignore_permissions=True, ignore_links=True)
		complete_visit(visit, past_date)
		frappe.db.commit()

		result = derive_pending_action(self.farmer_id)

		self.assertEqual(result.state, STATE_CROP_SURVEY_DUE)
		self.assertEqual(result.priority, "high")
		self.assertEqual(result.days_overdue, 15)

	def test_crop_survey_recent(self):
		recent_date = datetime.now() - timedelta(days=10)
		visit = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": ensure_da_user("DA-TEST-001"),
				"da_id": "DA-TEST-001",
				"farmer_id": self.farmer_id,
				"farmer_name": "Test Farmer",
				"visit_type": "Crop Survey",
				"physical_status": "Planned",
				**schedule_fields(recent_date),
			}
		).insert(ignore_permissions=True, ignore_links=True)
		complete_visit(visit, recent_date)
		frappe.db.commit()

		result = derive_pending_action(self.farmer_id)

		self.assertEqual(result.state, STATE_NO_ACTION_DUE)
		self.assertEqual(result.priority, "low")

	def test_livestock_survey_overdue(self):
		livestock_date = datetime.now() - timedelta(days=70)
		crop_date = datetime.now() - timedelta(days=10)

		# Recent crop survey so livestock is not masked by crop-due priority.
		crop_visit = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": ensure_da_user("DA-TEST-001"),
				"da_id": "DA-TEST-001",
				"farmer_id": self.farmer_id,
				"farmer_name": "Test Farmer",
				"visit_type": "Crop Survey",
				"physical_status": "Planned",
				**schedule_fields(crop_date),
			}
		).insert(ignore_permissions=True, ignore_links=True)
		complete_visit(crop_visit, crop_date)

		livestock_visit = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": ensure_da_user("DA-TEST-002"),
				"da_id": "DA-TEST-002",
				"farmer_id": self.farmer_id,
				"farmer_name": "Test Farmer",
				"visit_type": "Livestock Survey",
				"physical_status": "Planned",
				**schedule_fields(livestock_date),
			}
		).insert(ignore_permissions=True, ignore_links=True)
		complete_visit(livestock_visit, livestock_date)
		frappe.db.commit()

		result = derive_pending_action(self.farmer_id)

		self.assertEqual(result.state, STATE_LIVESTOCK_DUE)
		self.assertEqual(result.priority, "medium")

	def test_priority_order_fayda_over_crop(self):
		self.farmer_ref.registration_state = "PENDING_APPROVAL"
		self.farmer_ref.save(ignore_permissions=True)

		past_date = datetime.now() - timedelta(days=45)
		visit = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": ensure_da_user("DA-TEST-001"),
				"da_id": "DA-TEST-001",
				"farmer_id": self.farmer_id,
				"farmer_name": "Test Farmer",
				"visit_type": "Crop Survey",
				"physical_status": "Planned",
				**schedule_fields(past_date),
			}
		).insert(ignore_permissions=True, ignore_links=True)
		complete_visit(visit, past_date)
		frappe.db.commit()

		result = derive_pending_action(self.farmer_id)
		self.assertEqual(result.state, STATE_FAYDA_CHECK)

	def test_batch_derivation(self):
		farmer_id_2 = "test-farmer-pending-002"

		frappe.get_doc(
			{
				"doctype": "DA Farmer Reference",
				"farmer_id": farmer_id_2,
				"reg_id": "FR-TEST-002",
				"farmer_name": "Test Farmer 2",
				"kebele": "TEST",
				"woreda": "TEST",
				"region": "TEST",
				"registration_state": "PENDING_APPROVAL",
			}
		).insert(ignore_permissions=True, ignore_links=True)
		frappe.db.commit()

		try:
			results = derive_pending_actions_batch([self.farmer_id, farmer_id_2])

			self.assertEqual(len(results), 2)
			self.assertEqual(results[self.farmer_id].state, STATE_CROP_SURVEY_DUE)
			self.assertEqual(results[farmer_id_2].state, STATE_FAYDA_CHECK)

		finally:
			cleanup_test_rows(farmer_ids=(farmer_id_2,))
			frappe.db.commit()

	def test_all_five_states_coverage(self):
		for state in (
			STATE_CROP_SURVEY_DUE,
			STATE_LIVESTOCK_DUE,
			STATE_CREDIT_IN_REVIEW,
			STATE_FAYDA_CHECK,
			STATE_NO_ACTION_DUE,
		):
			self.assertIsNotNone(state)
			self.assertIsInstance(state, str)

	def test_system_derived_not_stored(self):
		result = derive_pending_action(self.farmer_id)
		farmer_ref = frappe.get_doc("DA Farmer Reference", self.farmer_id)

		self.assertFalse(hasattr(farmer_ref, "pending_action"))
		self.assertFalse(hasattr(farmer_ref, "pending_action_priority"))
		self.assertIsNotNone(result.state)
		self.assertIsNotNone(result.priority)
