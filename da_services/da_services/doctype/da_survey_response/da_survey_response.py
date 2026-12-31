# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""One farmer response to a published survey. Writes go through services/surveys.py."""

import frappe
from frappe import _
from frappe.model.document import Document

SYNC_STATES = ("Draft", "Queued", "Synced", "Rejected", "Conflict", "Declined")
CONSENTS = ("granted", "declined")


class DASurveyResponse(Document):
	def validate(self):
		self.client_op_id = (self.client_op_id or "").strip() or None
		self.duplicate_guard_key = (self.duplicate_guard_key or "").strip() or None
		if self.sync_state not in SYNC_STATES:
			frappe.throw(_("sync_state must be one of {0}.").format(", ".join(SYNC_STATES)))
		if self.consent and self.consent not in CONSENTS:
			frappe.throw(_("consent must be granted or declined."))
		if not self.survey or not self.farmer_id or not self.da_id:
			frappe.throw(_("survey, farmer_id and collector DA-ID are required."))
		self.farmer_id = self.farmer_id.strip()
		self.validate_one_response_per_farmer()

	def validate_one_response_per_farmer(self):
		"""A farmer answers a survey once: any earlier response of this farmer to this survey,
		whatever its consent or sync state, refuses a new one (409 via handle_api_errors)."""
		existing = frappe.db.get_value(
			"DA Survey Response",
			{"survey": self.survey, "farmer_id": self.farmer_id, "name": ("!=", self.name or "")},
			["name", "consent"],
			as_dict=True,
		)
		if not existing:
			return
		if existing.consent == "declined":
			message = _(
				"Farmer {0} declined consent for this survey, so it cannot be filled for them again ({1})."
			)
		else:
			message = _("Farmer {0} has already answered this survey, so it cannot be filled again ({1}).")
		frappe.throw(message.format(self.farmer_id, existing.name), frappe.DuplicateEntryError)

	def on_trash(self):
		frappe.throw(_("Survey responses are history and cannot be deleted."))
