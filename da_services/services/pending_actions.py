"""Pending action derivation for DA-39 (Fayda, crop/livestock visit frequency).

``STATE_CREDIT_IN_REVIEW`` is reserved for a later A2C active-check; credit list
data comes only from ``GET …/credit-applications``.

Priority (highest first): Fayda → crop survey due → livestock due → no action.
"""

from datetime import datetime
from typing import Literal

import frappe
from frappe.utils import get_datetime, now_datetime

STATE_FAYDA_CHECK = "Fayda check"
STATE_CREDIT_IN_REVIEW = "Credit in review"
STATE_CROP_SURVEY_DUE = "Crop survey due"
STATE_LIVESTOCK_DUE = "Livestock due"
STATE_NO_ACTION_DUE = "No action due"

PendingActionState = Literal[
	"Crop survey due", "Livestock due", "Credit in review", "Fayda check", "No action due"
]
PendingActionPriority = Literal["high", "medium", "low"]

# TODO: move thresholds to DA Services Settings when product wants them configurable
CROP_SURVEY_DUE_DAYS = 30
LIVESTOCK_SURVEY_DUE_DAYS = 60


class PendingActionResult:
	def __init__(
		self,
		state: PendingActionState,
		priority: PendingActionPriority,
		reason: str | None = None,
		days_overdue: int | None = None,
	):
		self.state = state
		self.priority = priority
		self.reason = reason
		self.days_overdue = days_overdue

	def to_dict(self) -> dict:
		result = {"state": self.state, "priority": self.priority}
		if self.reason:
			result["reason"] = self.reason
		if self.days_overdue is not None:
			result["days_overdue"] = self.days_overdue
		return result


def derive_pending_action(farmer_id: str, farmer_data: dict | None = None) -> PendingActionResult:
	results = derive_pending_actions_batch([farmer_id])
	return results.get(farmer_id, PendingActionResult(state=STATE_NO_ACTION_DUE, priority="low"))


def derive_pending_actions_batch(farmer_ids: list[str]) -> dict[str, PendingActionResult]:
	if not farmer_ids:
		return {}

	farmer_refs = frappe.get_all(
		"DA Farmer Reference",
		filters={"farmer_id": ["in", farmer_ids]},
		fields=["farmer_id", "registration_state"],
	)
	farmer_map = {f["farmer_id"]: f for f in farmer_refs}
	crop_visits = get_last_visits_batch(farmer_ids, "Crop Survey")
	livestock_visits = get_last_visits_batch(farmer_ids, "Livestock Survey")

	results = {}
	for farmer_id in farmer_ids:
		farmer_data = farmer_map.get(farmer_id)
		result = None

		# Fayda service is not wired yet; registration_state is the interim signal.
		if farmer_data:
			result = check_fayda_status(farmer_id, farmer_data)

		if not result:
			result = check_crop_survey_due_with_date(crop_visits.get(farmer_id))

		if not result:
			result = check_livestock_survey_due_with_date(livestock_visits.get(farmer_id))

		if not result:
			result = PendingActionResult(state=STATE_NO_ACTION_DUE, priority="low")

		results[farmer_id] = result

	return results


def check_fayda_status(farmer_id: str, farmer_data: dict | None = None) -> PendingActionResult | None:
	"""Uses registration_state until a real Fayda verification status is available."""
	if not farmer_data:
		farmer_data = frappe.db.get_value(
			"DA Farmer Reference", farmer_id, ["registration_state"], as_dict=True
		)

	if not farmer_data:
		return None

	registration_state = farmer_data.get("registration_state")
	if registration_state in ("DRAFT", "PENDING_APPROVAL"):
		return PendingActionResult(
			state=STATE_FAYDA_CHECK,
			priority="high",
			reason=f"Farmer registration {registration_state.lower().replace('_', ' ')}",
		)

	return None


def check_crop_survey_due(farmer_id: str) -> PendingActionResult | None:
	last_survey_date = frappe.db.get_value(
		"DA Visit",
		filters={
			"farmer_id": farmer_id,
			"visit_type": "Crop Survey",
			"physical_status": "Physical Visit Complete",
		},
		fieldname="completed_at",
		order_by="completed_at desc",
	)
	return check_crop_survey_due_with_date(last_survey_date)


def check_crop_survey_due_with_date(last_survey_date: datetime | None) -> PendingActionResult | None:
	if not last_survey_date:
		return PendingActionResult(
			state=STATE_CROP_SURVEY_DUE, priority="high", reason="No crop survey on record"
		)

	now = now_datetime()
	last_date = get_datetime(last_survey_date)
	days_since = (now - last_date).days

	if days_since > CROP_SURVEY_DUE_DAYS:
		days_overdue = days_since - CROP_SURVEY_DUE_DAYS
		priority = "high" if days_overdue >= 15 else "medium"
		return PendingActionResult(
			state=STATE_CROP_SURVEY_DUE,
			priority=priority,
			reason=f"Last crop survey {days_since} days ago",
			days_overdue=days_overdue,
		)

	return None


def check_livestock_survey_due(farmer_id: str) -> PendingActionResult | None:
	last_survey_date = frappe.db.get_value(
		"DA Visit",
		filters={
			"farmer_id": farmer_id,
			"visit_type": "Livestock Survey",
			"physical_status": "Physical Visit Complete",
		},
		fieldname="completed_at",
		order_by="completed_at desc",
	)
	return check_livestock_survey_due_with_date(last_survey_date)


def check_livestock_survey_due_with_date(last_survey_date: datetime | None) -> PendingActionResult | None:
	# Never surveyed does not mean overdue — the farmer may have no livestock.
	if not last_survey_date:
		return None

	now = now_datetime()
	last_date = get_datetime(last_survey_date)
	days_since = (now - last_date).days

	if days_since > LIVESTOCK_SURVEY_DUE_DAYS:
		days_overdue = days_since - LIVESTOCK_SURVEY_DUE_DAYS
		return PendingActionResult(
			state=STATE_LIVESTOCK_DUE,
			priority="medium",
			reason=f"Last livestock survey {days_since} days ago",
			days_overdue=days_overdue,
		)

	return None


def get_last_visits_batch(farmer_ids: list[str], visit_type: str) -> dict[str, datetime | None]:
	if not farmer_ids:
		return {}

	visits = frappe.get_all(
		"DA Visit",
		filters={
			"farmer_id": ["in", farmer_ids],
			"visit_type": visit_type,
			"physical_status": "Physical Visit Complete",
		},
		fields=["farmer_id", "completed_at"],
		order_by="completed_at desc",
	)

	# Rows are newest-first; keep the first row seen per farmer.
	result = {}
	for visit in visits:
		farmer_id = visit["farmer_id"]
		if farmer_id not in result:
			result[farmer_id] = visit["completed_at"]

	return result
