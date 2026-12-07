# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Profile Change Request: profile edits approved by site Workflow.

States (Workflow owns transitions; Desk / Approvals call apply_workflow):

    Pending Supervisor ──Approve──▶ Pending Administrator ──Approve──▶ Approved
            │                               │                              │
            ├─Reject─▶ Rejected             ├─Reject─▶ Rejected            └─▶ (registry sync enqueue later)
            └─Cancel─▶ Cancelled            └─Cancel─▶ Cancelled

A Supervisor's own request may start at Pending Administrator. Registry sync / BG enqueue is
temporarily skipped (see ``profile_registry_sync.REGISTRY_SYNC_ENABLED``). Rows are history
and are never deleted.
"""

import frappe
from frappe import _
from frappe.model.document import Document

PENDING_SUPERVISOR = "Pending Supervisor"
PENDING_ADMINISTRATOR = "Pending Administrator"
APPROVED = "Approved"
REJECTED = "Rejected"
CANCELLED = "Cancelled"

PENDING_STATES = (PENDING_SUPERVISOR, PENDING_ADMINISTRATOR)
# Still blocks a second change for the same field until the registry has applied it.
OPEN_STATES = (PENDING_SUPERVISOR, PENDING_ADMINISTRATOR, APPROVED)
TRANSITIONS = {
	PENDING_SUPERVISOR: {PENDING_ADMINISTRATOR, REJECTED, CANCELLED},
	PENDING_ADMINISTRATOR: {APPROVED, REJECTED, CANCELLED},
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
			if not self.change_items:
				frappe.throw(_("Add at least one change row."), frappe.ValidationError)
			return
		before = self.get_doc_before_save()
		if before and before.status != self.status and self.status not in TRANSITIONS.get(before.status, ()):
			frappe.throw(
				_("Change request {0} cannot move from {1} to {2}.").format(
					self.name, before.status, self.status
				)
			)

	def on_update(self):
		before = self.get_doc_before_save()
		if not before or before.status == self.status:
			return
		if self.status != APPROVED:
			return
		# Hook kept for when registry sync is re-enabled (no-op while flag is False).
		from da_services.services.profile_registry_sync import enqueue_registry_sync

		enqueue_registry_sync(self.name)

	def on_trash(self):
		frappe.throw(_("Change requests are history; cancel or reject them instead of deleting."))
