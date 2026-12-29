"""Approve a new document's Workflow level on behalf of its creator.

Frappe starts every document in the Workflow's first state, whoever creates it. The levels
and who may approve their own come from the site Workflow: an Approve transition with
``allow_self_approval`` whose role the creator holds. Applies to every DocType of this app
that has an active Workflow.
"""

from __future__ import annotations

import frappe
from frappe.model.workflow import (
	apply_workflow,
	get_workflow,
	get_workflow_name,
	is_transition_condition_satisfied,
)

APP = "da_services"
APPROVE = "Approve"


def approve_creator_level(doc, method: str | None = None) -> None:
	"""``after_insert``: approve ``doc`` at the highest level its creator may self-approve.

	Levels below that one are passed without their own transition, which the creator may not
	hold the role for. The creator's level goes through ``apply_workflow``, so its state's
	field update and the document's save hooks run. As in ``workflow_actions.apply_action``, the
	transition's role is the approval right: the creator need not have write permission.
	"""
	# Runs on every insert of the site. A module no app owns (a custom one) is not in module_app.
	if frappe.local.module_app.get(frappe.scrub(doc.meta.module or "")) != APP:
		return
	if not get_workflow_name(doc.doctype):
		return
	workflow = get_workflow(doc.doctype)
	field = workflow.workflow_state_field
	state = workflow.states[0].state
	if doc.get(field) != state:
		return

	roles = set(frappe.get_roles())
	own_level, seen = None, set()
	while state not in seen:
		seen.add(state)
		steps = [
			row
			for row in workflow.transitions
			if row.state == state and row.action == APPROVE and is_transition_condition_satisfied(row, doc)
		]
		if not steps:
			break
		if any(row.allowed in roles and row.allow_self_approval for row in steps):
			own_level = state
		state = steps[0].next_state

	if own_level is None:
		return
	if own_level != doc.get(field):
		doc.db_set(field, own_level, update_modified=False)
	ignore_permissions = doc.flags.ignore_permissions
	doc.flags.ignore_permissions = True
	doc.flags.skip_approval_notify = True  # the creator approved it themselves
	try:
		apply_workflow(doc, APPROVE)
	finally:
		doc.flags.ignore_permissions = ignore_permissions
		doc.flags.skip_approval_notify = False
