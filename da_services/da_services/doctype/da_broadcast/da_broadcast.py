# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Broadcast: the record of one broadcast to the DAs in an area.

The area is the Region / Zone / Woreda / Kebele Links: the lowest one filled is the level it
went to, and none filled is every area. Who sent it and when are Frappe's own ``owner`` and
``creation``.

Written by services/notifications.broadcast() before the per-DA notification rows.
The unique `client_op_id` is the idempotency guard at the database, so two
concurrent replays of the same request cannot both pass a "does it exist yet"
check and notify everyone twice. Rows are history and are never deleted.
"""

import frappe
from frappe import _
from frappe.model.document import Document


class DABroadcast(Document):
	def validate(self):
		self.client_op_id = (self.client_op_id or "").strip() or None  # NULL for the unique index

	def on_trash(self):
		frappe.throw(_("Broadcasts are history; they cannot be deleted."))
