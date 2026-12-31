# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Profile Change Request: profile edits approved by site Workflow.

Desk statuses (Workflow / Approvals via apply_workflow):

    Pending ──Approve──▶ Approved
       │
       ├─Reject─▶ Rejected
       └─Cancel─▶ Cancelled

Status moves are owned by the site Workflow. On Pending→Approved, registry sync runs
in ``before_save`` **before** Approved is persisted; failure blocks the transition.
"""

from frappe.model.document import Document

PENDING = "Pending"
APPROVED = "Approved"
REJECTED = "Rejected"
CANCELLED = "Cancelled"

PENDING_STATES = (PENDING,)
# Shown as open on the DA profile until Rejected / Cancelled / applied_at.
OPEN_STATES = (PENDING, APPROVED)


class DAProfileChangeRequest(Document):
	def validate(self):
		# DA Hierarchy user nodes are named as User.name — keep the Link aligned with ``user``.
		if self.user:
			self.da_hierarchy = self.user

	def before_save(self):
		if self.is_new() or self.status != APPROVED:
			return
		before = self.get_doc_before_save()
		if not before or before.status != PENDING:
			return
		# Lazy: profile.py imports this module's status constants at load time.
		from da_services.services.profile import sync_approved_change

		# Set by POST /approvals/action (workflow_actions.apply_action) from the request headers.
		sync_approved_change(self, credentials=self.flags.get("caller_credentials"))
