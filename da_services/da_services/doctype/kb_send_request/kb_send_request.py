# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""KB Send Request: one Send to Farmers of a KB Article, as the sender submitted it.

Saving a new one starts the send: ``after_insert`` queues ``kb_send_delivery.build_farmer_logs``,
which writes a KB Send Log row for each farmer of the area and then queues their SMS.
Rows are history; no role has delete permission.
"""

import frappe
from frappe import _
from frappe.model.document import Document

from da_services.services import kb_send_delivery


class KBSendRequest(Document):
	def after_insert(self):
		kb_send_delivery.enqueue_job("build_farmer_logs", self.name)

	def on_trash(self):
		frappe.throw(_("Send requests are history; they cannot be deleted."))
