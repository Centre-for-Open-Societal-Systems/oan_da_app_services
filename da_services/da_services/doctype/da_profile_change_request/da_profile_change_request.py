# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Profile Change Request: profile edits approved by site Workflow.

Desk statuses (Workflow / Approvals via apply_workflow):

    Pending ──Approve──▶ Approved
       │
       ├─Reject─▶ Rejected
       └─Cancel─▶ Cancelled

Status moves are owned by the site Workflow. Registry sync after Approved is
owned separately and is not hooked here. Rows are history.
"""

from frappe.model.document import Document

PENDING = "Pending"
APPROVED = "Approved"
REJECTED = "Rejected"
CANCELLED = "Cancelled"

PENDING_STATES = (PENDING,)
# Blocks a second change for the same field until the registry has applied it.
OPEN_STATES = (PENDING, APPROVED)


class DAProfileChangeRequest(Document):
	pass
