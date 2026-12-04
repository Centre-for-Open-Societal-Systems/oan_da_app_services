# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import re
from urllib.parse import urlparse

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
		self._validate_external_storage()

	def _validate_external_storage(self):
		if not cint(self.use_external_storage):
			return

		required = {
			"s3_endpoint": _("Endpoint URL"),
			"s3_bucket": _("Bucket"),
			"s3_region": _("Region"),
			"s3_access_key": _("Access Key ID"),
		}
		for field, label in required.items():
			if not (self.get(field) or "").strip():
				frappe.throw(_("{0} is required for external storage.").format(label), frappe.ValidationError)

		secret = self.get_password("s3_secret_key", raise_exception=False)
		if not secret:
			frappe.throw(_("Secret Access Key is required for external storage."), frappe.ValidationError)

		parsed = urlparse((self.s3_endpoint or "").strip())
		if parsed.scheme not in ("http", "https") or not parsed.netloc:
			frappe.throw(
				_("Endpoint URL must be a valid http:// or https:// URL."),
				frappe.ValidationError,
			)
