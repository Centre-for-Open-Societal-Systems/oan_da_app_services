# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class FarmerBeneficiary(Document):
	def validate(self):
		# Trimmed, so a name of spaces is empty and the reqd check refuses it.
		self.farmer_name = (self.farmer_name or "").strip()
		self._validate_unique_farmer_in_segment()

	def _validate_unique_farmer_in_segment(self):
		"""A farmer is in a Beneficiary Segment at most once, from any path (API, Desk, import)."""
		self.farmer_id = (self.farmer_id or "").strip()
		if not self.farmer_id or not self.beneficiary_segment:
			return  # reqd fields: Frappe reports them
		duplicate = frappe.db.get_value(
			self.doctype,
			{
				"farmer_id": self.farmer_id,
				"beneficiary_segment": self.beneficiary_segment,
				"name": ("!=", self.name or ""),
			},
			"name",
		)
		if duplicate:
			frappe.throw(
				_("Farmer {0} is already in Beneficiary Segment {1} ({2}).").format(
					self.farmer_id, self.beneficiary_segment, duplicate
				),
				frappe.DuplicateEntryError,
			)
