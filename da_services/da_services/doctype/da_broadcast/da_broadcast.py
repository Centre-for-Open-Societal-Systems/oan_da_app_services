# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Broadcast: the record of one broadcast to the Development Agents or farmers of an area.

The area is the Region / Zone / Woreda / Kebele Links: the lowest one filled is the level it
goes to, and none filled is every area. Who sent it and when are Frappe's own ``owner`` and
``creation``.

Saving a new one starts the send: ``after_insert`` queues ``broadcast_delivery.build_recipient_logs``.
Rows are history; no role has delete permission.
"""

import frappe
from frappe import _
from frappe.model.document import Document

from da_services.services import broadcast_delivery, da_service, geo


class DABroadcast(Document):
	def before_insert(self):
		"""Refuse an area with no agent of the sender's My Team list: it would reach nobody."""
		if self.recipient_group == "Farmers":
			return
		_agents, self.recipients = da_service.query_da_agents(self.area_filter(), limit=1)
		if not self.recipients:
			frappe.throw(
				_("No Development Agent of your team list is in this area; check the area."),
				frappe.ValidationError,
			)

	def after_insert(self):
		broadcast_delivery.enqueue_job("build_recipient_logs", self.name)

	def area_filter(self) -> dict[str, list[str]]:
		"""The lowest area level filled, as ``{level: [code]}``; empty for every area."""
		level = next((level for level in reversed(geo.LEVEL_DOCTYPE) if self.get(level)), None)
		return {level: [self.get(level)]} if level else {}
