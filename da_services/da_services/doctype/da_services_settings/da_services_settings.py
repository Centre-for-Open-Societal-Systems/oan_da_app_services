# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

OTP_MAX_VALID_MINUTES = 30


class DAServicesSettings(Document):
	def validate(self):
		if self.use_fixed_otp and not re.fullmatch(r"\d{4,8}", (self.fixed_otp or "").strip()):
			frappe.throw(_("Fixed OTP must be 4 to 8 digits."))
		# The OTP SMS expires with the OTP, and OAN Messaging refuses an otp message that
		# expires more than 30 minutes ahead.
		if cint(self.otp_valid_minutes) > OTP_MAX_VALID_MINUTES:
			frappe.throw(_("OTP Valid Minutes must be at most {0}.").format(OTP_MAX_VALID_MINUTES))
