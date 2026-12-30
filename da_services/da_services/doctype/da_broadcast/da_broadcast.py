# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Broadcast: the record of one broadcast to the Development Agents or farmers of an area.

The area is the Region / Zone / Woreda / Kebele Links: the lowest one filled is the level it
goes to, and none filled is every area. Who sent it and when are Frappe's own ``owner`` and
``creation``.

A Development Agent submission starts ``Pending`` and waits for Supervisor Approve/Reject
(Frappe Workflow / Approvals). Delivery starts only after an explicit Send once ``Approved``,
or immediately for privileged senders (Comms / Admin / Supervisor / Executive) who insert as ``Approved``
with ``delivery_status=Queued``.

Rows are history; no role has delete permission.
"""

import frappe
from frappe import _
from frappe.model.document import Document

from da_services.services import broadcast_delivery, geo

APPROVAL_PENDING = "Pending"
APPROVAL_APPROVED = "Approved"
APPROVAL_REJECTED = "Rejected"


class DABroadcast(Document):
	def before_insert(self):
		"""Refuse an area with no agent of the sender's My Team list: it would reach nobody."""
		if self.recipient_group == "Farmers":
			return
		self.recipients = len(broadcast_delivery.team_agents(self.area_filter()))
		if not self.recipients:
			frappe.throw(
				_("No Development Agent of your team list is in this area; check the area."),
				frappe.ValidationError,
			)

	def after_insert(self):
		# Privileged create-and-send only. DA Pending waits for Approve then explicit Send.
		if self.approval_status == APPROVAL_APPROVED and self.delivery_status == "Queued":
			broadcast_delivery.enqueue_job("build_recipient_logs", self.name)

	def on_update(self):
		if self.flags.in_insert:
			return
		before = self.get_doc_before_save()
		if not before or before.approval_status == self.approval_status:
			return
		if before.approval_status != APPROVAL_PENDING:
			return
		if self.approval_status in (APPROVAL_APPROVED, APPROVAL_REJECTED):
			self._notify_owner_outcome()

	def _notify_owner_outcome(self):
		"""Tell the submitting DA that their broadcast was approved or rejected.

		Best effort: a failure is logged and never fails the workflow save.
		"""
		if self.flags.get("skip_approval_notify"):
			return
		if not self.owner or self.owner in ("Administrator", "Guest"):
			return
		from da_services.services.notifications import notify

		approved = self.approval_status == APPROVAL_APPROVED
		try:
			notify(
				self.owner,
				kind="Approval",
				title=(_("Your broadcast was approved") if approved else _("Your broadcast was rejected")),
				body=self.title or None,
				href="/broadcast",
				event="broadcast_approved" if approved else "broadcast_rejected",
				reference_doctype=self.doctype,
				reference_name=self.name,
			)
		except Exception:
			frappe.log_error(title=f"DA Broadcast {self.name}: approval notification failed")

	def area_filter(self) -> dict[str, str]:
		"""The lowest area level filled, as ``{level: code}``; empty for every area."""
		level = next((level for level in reversed(geo.LEVEL_DOCTYPE) if self.get(level)), None)
		return {level: self.get(level)} if level else {}
