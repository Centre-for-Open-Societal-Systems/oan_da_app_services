# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import add_to_date, now_datetime
from frappe.utils.password import delete_all_passwords_for

DOCTYPE = "DA Password Reset OTP"
KEEP_HOURS = 24


class DAPasswordResetOTP(Document):
	def before_insert(self):
		self.created_at = self.created_at or now_datetime()


def drop_new_passwords(names: list) -> None:
	"""Remove the encrypted pending passwords of these rows (kept only while an OTP is Pending)."""
	# __Auth.name is varchar, but this doctype's names are integers (autoincrement).
	# Postgres has no varchar = integer operator, so pass them as text.
	for name in names:
		delete_all_passwords_for(DOCTYPE, str(name))


def cleanup_expired():
	"""Hourly: mark lapsed Pending rows Expired, delete rows older than KEEP_HOURS, and drop the
	pending passwords of rows that are no longer Pending."""
	now = now_datetime()
	frappe.db.set_value(
		DOCTYPE,
		{"status": "Pending", "expires_at": ("<", now)},
		"status",
		"Expired",
		update_modified=False,
	)
	old = frappe.get_all(
		DOCTYPE, filters={"expires_at": ("<", add_to_date(now, hours=-KEEP_HOURS))}, pluck="name"
	)
	if old:
		frappe.db.delete(DOCTYPE, {"name": ("in", old)})
	drop_new_passwords(old + frappe.get_all(DOCTYPE, filters={"status": ("!=", "Pending")}, pluck="name"))
