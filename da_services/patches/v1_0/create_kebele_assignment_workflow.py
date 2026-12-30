"""Create the approval Workflow of DA Kebele Assignment.

A Supervisor's assignment waits for an OAN Administrator. An OAN Administrator's own assignment
and a system-generated one (DA Registry sync) are approved on create by
``services.workflow_levels``.

The site's earlier Workflow of the DocType is kept, inactive. A Workflow that already has the
new name is left as admins set it.
"""

import frappe

from da_services.patches.v1_0.create_approval_workflows import _create, _ensure_links
from da_services.services import constants as C

DOCTYPE = "DA Kebele Assignment"

PENDING = "Pending"
APPROVED = "Approved"
REJECTED = "Rejected"
SUPERSEDED = "Superseded"

# Same layout as create_approval_workflows.WORKFLOWS.
WORKFLOW = {
	"name": "DA Kebele Assignment Approval",
	"document_type": DOCTYPE,
	"state_field": "workflow_state",
	"update_field": "state",
	"states": (
		(PENDING, "Proposed"),
		(APPROVED, "Effective"),
		(REJECTED, "Superseded"),  # `state` has no Rejected option
		(SUPERSEDED, "Superseded"),  # set by the DocType when a newer row replaces this one
	),
	"transitions": (
		(PENDING, "Approve", APPROVED, C.ROLE_ADMIN, 1, None),
		(PENDING, "Reject", REJECTED, C.ROLE_ADMIN, 0, None),
	),
}


def execute():
	if frappe.db.exists("Workflow", WORKFLOW["name"]):
		return
	_ensure_links(WORKFLOW)
	_create(WORKFLOW)
	# Existing rows: Frappe leaves them without a state in the first one, and a row may still
	# carry a state of the earlier Workflow. Neither may ask for a decision already made.
	for states, workflow_state in (
		(("Proposed", "Validated", "Flagged"), PENDING),
		(("Effective",), APPROVED),
		(("Superseded",), SUPERSEDED),
	):
		frappe.db.set_value(
			DOCTYPE,
			{"state": ("in", states)},
			"workflow_state",
			workflow_state,
			update_modified=False,
		)
