"""Create the approval Workflows of DA Profile Change Request and DA Broadcast.

DA Profile Change Request, by the role of the person whose profile changes: a Development
Agent needs a Supervisor then an OAN Administrator, a Supervisor an OAN Administrator. DA
Broadcast, by the role of the sender: a Development Agent needs a Supervisor. Every other role
is approved on create by ``services.workflow_levels`` (rows with ``allow_self_approval``).

The site's earlier Workflow of the same DocType is kept, inactive. A Workflow that already has
the new name is left as admins set it.
"""

import frappe

from da_services.services import constants as C

PCR = "DA Profile Change Request"
BROADCAST = "DA Broadcast"

PENDING = "Pending"
APPROVED_BY_SUPERVISOR = "Approved by Supervisor"
REJECTED_BY_SUPERVISOR = "Rejected by Supervisor"
APPROVED_BY_ADMIN = "Approved by Admin"
REJECTED_BY_ADMIN = "Rejected by Admin"


def _holds(user_field: str, role: str) -> str:
	"""Transition condition: the user in ``user_field`` holds ``role``."""
	return (
		'frappe.db.get_value("Has Role", '
		f'{{"parent": doc.{user_field}, "parenttype": "User", "role": "{role}"}})'
	)


# States: (state, value of update_field). The first state is where every document starts.
# Transitions: (state, action, next state, allowed role, allow self approval, condition).
WORKFLOWS = (
	{
		"name": "DA Profile Change Request Approval",
		"document_type": PCR,
		"state_field": "workflow_state",
		"update_field": "status",
		"states": (
			(PENDING, "Pending"),
			(APPROVED_BY_SUPERVISOR, "Pending"),
			(REJECTED_BY_SUPERVISOR, "Rejected"),
			(APPROVED_BY_ADMIN, "Approved"),
			(REJECTED_BY_ADMIN, "Rejected"),
			("Cancelled", "Cancelled"),  # earlier requests only: nothing leads here
		),
		"transitions": (
			(PENDING, "Approve", APPROVED_BY_SUPERVISOR, C.ROLE_SUPERVISOR, 1, _holds("user", C.ROLE_DA)),
			(PENDING, "Reject", REJECTED_BY_SUPERVISOR, C.ROLE_SUPERVISOR, 0, _holds("user", C.ROLE_DA)),
			(PENDING, "Approve", APPROVED_BY_ADMIN, C.ROLE_ADMIN, 1, _holds("user", C.ROLE_SUPERVISOR)),
			(PENDING, "Reject", REJECTED_BY_ADMIN, C.ROLE_ADMIN, 0, _holds("user", C.ROLE_SUPERVISOR)),
			(PENDING, "Approve", APPROVED_BY_ADMIN, C.ROLE_ADMIN, 1, _holds("user", C.ROLE_ADMIN)),
			(PENDING, "Approve", APPROVED_BY_ADMIN, C.ROLE_COMMS, 1, _holds("user", C.ROLE_COMMS)),
			(PENDING, "Approve", APPROVED_BY_ADMIN, C.ROLE_EXECUTIVE, 1, _holds("user", C.ROLE_EXECUTIVE)),
			# An OAN Administrator's request for one of these two.
			(PENDING, "Approve", APPROVED_BY_ADMIN, C.ROLE_ADMIN, 1, _holds("user", C.ROLE_COMMS)),
			(PENDING, "Approve", APPROVED_BY_ADMIN, C.ROLE_ADMIN, 1, _holds("user", C.ROLE_EXECUTIVE)),
			(APPROVED_BY_SUPERVISOR, "Approve", APPROVED_BY_ADMIN, C.ROLE_ADMIN, 1, None),
			(APPROVED_BY_SUPERVISOR, "Reject", REJECTED_BY_ADMIN, C.ROLE_ADMIN, 1, None),
		),
	},
	{
		"name": "DA Broadcast Approval",
		"document_type": BROADCAST,
		"state_field": "approval_status",
		"update_field": None,
		"states": ((PENDING, None), ("Approved", None), ("Rejected", None)),
		"transitions": (
			(PENDING, "Approve", "Approved", C.ROLE_SUPERVISOR, 1, None),
			(PENDING, "Reject", "Rejected", C.ROLE_SUPERVISOR, 0, None),
			# Their own broadcasts only: a Development Agent's stays with the Supervisor.
			(PENDING, "Approve", "Approved", C.ROLE_ADMIN, 1, _holds("owner", C.ROLE_ADMIN)),
			(PENDING, "Approve", "Approved", C.ROLE_COMMS, 1, _holds("owner", C.ROLE_COMMS)),
			(PENDING, "Approve", "Approved", C.ROLE_EXECUTIVE, 1, _holds("owner", C.ROLE_EXECUTIVE)),
		),
	},
)


def execute():
	for config in WORKFLOWS:
		if frappe.db.exists("Workflow", config["name"]):
			continue
		_ensure_links(config)
		workflow = _create(config)
		if config["update_field"]:
			_align_states(workflow)


def _ensure_links(config: dict) -> None:
	for state, _value in config["states"]:
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert()
	for action in {row[1] for row in config["transitions"]}:
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert()


def _create(config: dict):
	return frappe.get_doc(
		{
			"doctype": "Workflow",
			"workflow_name": config["name"],
			"document_type": config["document_type"],
			"is_active": 1,  # Frappe makes the DocType's other Workflows inactive
			"send_email_alert": 0,
			"workflow_state_field": config["state_field"],
			"states": [
				{
					"state": state,
					"doc_status": "0",
					"allow_edit": "All",
					"update_field": config["update_field"],
					"update_value": value,
				}
				for state, value in config["states"]
			],
			"transitions": [
				{
					"state": state,
					"action": action,
					"next_state": next_state,
					"allowed": role,
					"allow_self_approval": self_approval,
					"condition": condition,
				}
				for state, action, next_state, role, self_approval, condition in config["transitions"]
			],
		}
	).insert()


def _align_states(workflow) -> None:
	"""Give decided documents a state that matches their status.

	Creating a Workflow puts every document without a state in the first one, so an old
	Approved or Rejected request would wait for approval again.
	"""
	field = workflow.states[0].update_field
	states_of: dict[str, list[str]] = {}
	for row in workflow.states:
		states_of.setdefault(row.update_value, []).append(row.state)
	for value, states in states_of.items():
		frappe.db.set_value(
			workflow.document_type,
			{field: value, workflow.workflow_state_field: ("not in", states)},
			workflow.workflow_state_field,
			states[-1] if value != PENDING else states[0],
			update_modified=False,
		)
