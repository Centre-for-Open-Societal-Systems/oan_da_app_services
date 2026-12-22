# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""One punch-in or punch-out. Per user and punched_date: at most one Punch In and one Punch Out,
and the Punch Out needs that day's Punch In at an earlier or equal time."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_time, getdate

PUNCH_IN = "Punch In"
PUNCH_OUT = "Punch Out"
INSERT_SAVEPOINT = "da_attendance_punch_insert"


class DAAttendancePunch(Document):
	def validate(self):
		if self.is_new():
			self.validate_one_punch_per_day()

	def validate_one_punch_per_day(self):
		if not (self.user and self.action and self.punched_date):
			return  # reqd meta raises MandatoryError
		# Integrity check: every same-day punch of the user, not only those the caller may see.
		punched = {
			p.action: p.punched_time
			for p in frappe.get_all(
				self.doctype,
				filters={"user": self.user, "punched_date": getdate(self.punched_date)},
				fields=["action", "punched_time"],
			)
		}
		if self.action in punched:
			self.throw_already_punched()
		if self.action == PUNCH_OUT:
			if PUNCH_IN not in punched:
				frappe.throw(_("Punch In is required before Punch Out."), frappe.ValidationError)
			if self.punched_time and get_time(self.punched_time) < get_time(punched[PUNCH_IN]):
				frappe.throw(
					_("Punch Out time cannot be earlier than Punch In time."), frappe.ValidationError
				)

	def throw_already_punched(self):
		if self.action == PUNCH_IN:
			message = _("You have already punched in on {0}.")
		else:
			message = _("You have already punched out on {0}.")
		frappe.throw(message.format(getdate(self.punched_date)), frappe.DuplicateEntryError)

	def db_insert(self, *args, **kwargs):
		# A concurrent duplicate passes validate and hits the unique index; Frappe's own
		# "<index> must be unique" message would name the index, so mute it and throw ours.
		# PostgreSQL aborts the whole transaction on that error, so roll back to a savepoint
		# to keep it usable for the caller.
		frappe.db.savepoint(INSERT_SAVEPOINT)
		muted = frappe.flags.mute_messages
		frappe.flags.mute_messages = True
		try:
			result = super().db_insert(*args, **kwargs)
		except frappe.UniqueValidationError:
			frappe.db.rollback(save_point=INSERT_SAVEPOINT)
			frappe.flags.mute_messages = muted
			self.throw_already_punched()
		finally:
			frappe.flags.mute_messages = muted
		frappe.db.release_savepoint(INSERT_SAVEPOINT)
		return result


def on_doctype_update():
	# PostgreSQL: Frappe recognises a unique violation only when the constraint name has "_key".
	frappe.db.add_unique(
		"DA Attendance Punch",
		["user", "punched_date", "action"],
		constraint_name="unique_user_punched_date_action_key",
	)
