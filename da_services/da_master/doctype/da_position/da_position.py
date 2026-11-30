# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class DAPosition(Document):
	def before_insert(self):
		# Runs before naming: the name is the code, so normalise it first.
		self.position_code = (self.position_code or "").strip().upper()

	def validate(self):
		self.position_name = (self.position_name or "").strip()
