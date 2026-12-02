# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document


class DAServicesSettings(Document):
	def validate(self):
		if self.use_fixed_otp and not re.fullmatch(r"\d{4,8}", (self.fixed_otp or "").strip()):
			frappe.throw(_("Fixed OTP must be 4 to 8 digits."))
