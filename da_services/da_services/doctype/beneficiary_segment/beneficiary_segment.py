# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class BeneficiarySegment(Document):
	def validate(self):
		# One criterion per line: trimmed, without blank or repeated lines.
		lines = (line.strip() for line in (self.eligibility_criteria or "").splitlines())
		self.eligibility_criteria = "\n".join(dict.fromkeys(filter(None, lines))) or None
		# Required on a new segment and once set. Not `reqd`: a segment from before this field can still be saved.
		if not self.eligibility_criteria and self.has_value_changed("eligibility_criteria"):
			frappe.throw(_("Eligibility Criteria is required."), frappe.ValidationError)
