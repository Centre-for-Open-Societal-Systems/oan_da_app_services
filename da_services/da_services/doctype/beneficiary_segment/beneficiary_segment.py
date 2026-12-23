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
		# The criteria are written here or given as a document, one of the two. Required on a new segment and
		# once set. Not `reqd`: a segment from before these fields can still be saved.
		if self.eligibility_criteria and self.criteria_document:
			frappe.throw(
				_("Give the eligibility criteria as text or as a document, not both."), frappe.ValidationError
			)
		changed = self.has_value_changed("eligibility_criteria") or self.has_value_changed(
			"criteria_document"
		)
		if not self.eligibility_criteria and not self.criteria_document and changed:
			frappe.throw(
				_("Eligibility Criteria or a criteria document is required."), frappe.ValidationError
			)

	def confirmation(self) -> str | None:
		"""What is confirmed for a farmer added to this segment: the written criteria, or the criteria
		document by its file name. None when the segment has neither yet."""
		if self.eligibility_criteria:
			return self.eligibility_criteria
		return f"Document: {self.criteria_document_name}" if self.criteria_document else None
