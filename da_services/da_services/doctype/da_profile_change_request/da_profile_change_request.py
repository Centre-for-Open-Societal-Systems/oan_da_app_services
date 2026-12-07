# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Profile Change Request: profile edits approved by site Workflow.

Desk statuses (Workflow / Approvals via apply_workflow):

    Pending ──Approve──▶ Approved
       │
       ├─Reject─▶ Rejected
       └─Cancel─▶ Cancelled

Registry sync after Approved is owned separately and is not hooked here.
Rows are history and are never deleted.
"""

import frappe
from frappe import _
from frappe.model.document import Document

PENDING = "Pending"
APPROVED = "Approved"
REJECTED = "Rejected"
CANCELLED = "Cancelled"

PENDING_STATES = (PENDING,)
# Blocks a second change for the same field until the registry has applied it.
OPEN_STATES = (PENDING, APPROVED)
TRANSITIONS = {
	PENDING: {APPROVED, REJECTED, CANCELLED},
	APPROVED: set(),
	REJECTED: set(),
	CANCELLED: set(),
}


def still_open(status: str, applied_at=None, registry_approval: str | None = None) -> bool:
	"""True while another request must not touch the same fields."""
	if status in PENDING_STATES:
		return True
	if status == APPROVED and not applied_at and registry_approval != "Approved":
		return True
	return False


class DAProfileChangeRequest(Document):
	def validate(self):
		self.client_op_id = (self.client_op_id or "").strip() or None  # NULL for the unique index
		if self.is_new():
			if self.status not in PENDING_STATES:
				frappe.throw(_("A new change request must start waiting for a decision."))
			return
		before = self.get_doc_before_save()
		if before and before.status != self.status and self.status not in TRANSITIONS.get(before.status, ()):
			frappe.throw(
				_("Change request {0} cannot move from {1} to {2}.").format(
					self.name, before.status, self.status
				)
			)

	def on_trash(self):
		frappe.throw(_("Change requests are history; cancel or reject them instead of deleting."))
