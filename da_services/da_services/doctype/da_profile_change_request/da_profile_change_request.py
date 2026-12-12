# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Profile Change Request: profile edits approved by site Workflow.

Desk statuses (Workflow / Approvals via apply_workflow):

    Pending ──Approve──▶ Approved
       │
       ├─Reject─▶ Rejected
       └─Cancel─▶ Cancelled

Status moves are owned by the site Workflow. On Pending→Approved, registry sync runs
in ``validate`` **before** Approved is saved; failure blocks the transition.
"""

import frappe
from frappe.model.document import Document

PENDING = "Pending"
APPROVED = "Approved"
REJECTED = "Rejected"
CANCELLED = "Cancelled"

PENDING_STATES = (PENDING,)
# Blocks a second change for the same field until the registry has applied it.
OPEN_STATES = (PENDING, APPROVED)


class DAProfileChangeRequest(Document):
	def validate(self):
		if self.is_new() or self.status != APPROVED:
			return
		previous = frappe.db.get_value(self.doctype, self.name, "status")
		if previous == PENDING:
			# Lazy: profile.py imports this module's status constants at load time.
			from da_services.services.profile import sync_approved_change

			sync_approved_change(self)
