"""Workflow Actions waiting on the caller: the approvals inbox.

Frappe creates a ``Workflow Action`` row for each document of a doctype with an active
Workflow, while the document is in a state with a transition: ``reference_doctype`` /
``reference_name``, its ``workflow_state`` and the roles that may act on it. The list is read
with ``frappe.get_list``, so Frappe's own rules apply: DocPerm read (Desk User) and the
Workflow Action permission query (only Open actions whose permitted roles the caller holds;
Administrator sees all). A non-Administrator asking for ``Completed`` or every status also
gets the Completed actions they completed themselves (``completed_by``), which Frappe's
query cannot return; those are read with an explicit scope (``_own_rows``). Any doctype a Workflow is applied to shows up. Only the Workflow
Action's own fields are returned, with ``owner_full_name``: the full name of its ``owner``
(the user whose save created it).

Acting (``apply_action`` / ``apply_bulk_action``) goes through Frappe's
``frappe.model.workflow.apply_workflow``: the action must be a transition of the document's
current state allowed to one of the caller's roles (``get_transitions``, which also checks
read permission and the caller's User Permissions). The transition's role is the approval
right, so the save that moves the state does not also ask for write permission on the
document (an approver often only reads it). A remark is added to the document's comments.

Product side effects on Approve (for example DA Profile Change Request registry sync) live
on that DocType's ``before_save``, not in this service.

``auto_approve`` moves a document along its Approve transition with no approver, for a record
another system has already approved (a DA Kebele Assignment from the DA Registry onboarding).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.workflow import (
	WorkflowStateError,
	apply_workflow,
	get_transitions,
	get_workflow,
	get_workflow_name,
)
from frappe.query_builder import Order
from frappe.query_builder.functions import Count
from frappe.utils import cint, now_datetime
from frappe.workflow.doctype.workflow_action.workflow_action import process_workflow_actions

from da_services.utils.permissions import require_permission

DOCTYPE = "Workflow Action"
# update_action -> the workflow action it applies (matched to the transitions, ignoring case)
UPDATE_ACTIONS = {"approve": "Approve", "reject": "Reject"}
# Each document is a full save with its hooks: keep one request well under the gateway timeout.
BULK_LIMIT = 50
STATUSES = ("Open", "Completed")
FIELDS = (
	"name",
	"reference_doctype",
	"reference_name",
	"workflow_state",
	"status",
	"user",
	"completed_by",
	"completed_by_role",
	"owner",
	"creation",
	"modified",
)


def list_workflow_actions(
	*,
	status: str | None = "Open",
	reference_doctypes: list[str] | None = None,
	workflow_states: list[str] | None = None,
	limit: int = 50,
	start: int = 0,
) -> dict:
	"""The Workflow Actions the caller may read, newest first: ``{"items": [...], "total": int}``.

	``status`` None means every status. For a non-Administrator, Completed rows are the ones
	they completed themselves (see ``_own_rows``).
	"""
	if status and status not in STATUSES:
		frappe.throw(f"status must be one of {', '.join(STATUSES)}.", frappe.ValidationError)

	user = frappe.session.user
	if user == "Administrator" or status == "Open":
		rows, total = _permitted_rows(status, reference_doctypes, workflow_states, limit, start)
	else:
		rows, total = _own_rows(user, status, reference_doctypes, workflow_states, limit, start)
	owners = _full_names({row.owner for row in rows})
	items = [
		{
			**row,
			"owner_full_name": owners.get(row.owner) or row.owner,
			"creation": _text(row.creation),
			"modified": _text(row.modified),
		}
		for row in rows
	]
	return {"items": items, "total": total}


def _permitted_rows(status, reference_doctypes, workflow_states, limit, start) -> tuple[list, int]:
	"""``frappe.get_list``: DocPerm read plus Frappe's Workflow Action permission query (for a
	non-Administrator, only Open rows whose permitted roles they hold)."""
	filters: dict = {}
	if status:
		filters["status"] = status
	if reference_doctypes:
		filters["reference_doctype"] = ("in", reference_doctypes)
	if workflow_states:
		filters["workflow_state"] = ("in", workflow_states)
	rows = frappe.get_list(
		DOCTYPE,
		filters=filters,
		fields=list(FIELDS),
		order_by="creation desc",
		limit_start=start,
		limit_page_length=limit,
	)
	# Same permission-aware query, counted. order_by="" drops the default ORDER BY, which
	# PostgreSQL refuses next to COUNT(*).
	total = frappe.get_list(DOCTYPE, filters=filters, fields=[{"COUNT": "*", "as": "total"}], order_by="")[
		0
	].total
	return rows, total


def _own_rows(user, status, reference_doctypes, workflow_states, limit, start) -> tuple[list, int]:
	"""A non-Administrator asking for Completed or every status.

	Frappe's permission query on Workflow Action keeps only Open rows, and cannot be widened,
	so this reads the table with ``frappe.qb``, with the scope written out: the Open rows
	Frappe would give (a permitted role is one of the caller's) and the Completed rows the
	caller completed (``completed_by``). DocPerm read on Workflow Action is still required.
	"""
	require_permission(DOCTYPE, "read", user=user)
	action = frappe.qb.DocType(DOCTYPE)
	permitted = frappe.qb.DocType("Workflow Action Permitted Role")

	completed_by_me = (action.status == "Completed") & (action.completed_by == user)
	if status == "Completed":
		scope = completed_by_me
	else:
		open_for_my_roles = (action.status == "Open") & action.name.isin(
			frappe.qb.from_(permitted)
			.select(permitted.parent)
			.where(permitted.role.isin(frappe.get_roles(user)))
		)
		scope = open_for_my_roles | completed_by_me
	if reference_doctypes:
		scope &= action.reference_doctype.isin(reference_doctypes)
	if workflow_states:
		scope &= action.workflow_state.isin(workflow_states)

	rows = (
		frappe.qb.from_(action)
		.select(*(action[field] for field in FIELDS))
		.where(scope)
		.orderby(action.creation, order=Order.desc)
		.limit(limit)
		.offset(start)
	).run(as_dict=True)
	total = frappe.qb.from_(action).select(Count("*")).where(scope).run()[0][0]
	return rows, int(total or 0)


def _full_names(users: set[str]) -> dict[str, str]:
	"""{user: full name}, in one query."""
	users = {u for u in users if u}
	if not users:
		return {}
	return {
		u.name: u.full_name
		for u in frappe.get_all("User", filters={"name": ("in", list(users))}, fields=["name", "full_name"])
		if u.full_name
	}


def _text(value) -> str | None:
	return str(value) if value else None


# ---------------------------------------------------------------- one document

# The document's audit trail: Frappe's own Workflow comments (each state change) and remarks.
HISTORY_TYPES = ("Workflow", "Comment")


def get_document(reference_doctype: str, reference_name: str) -> dict:
	"""One document of a doctype with an active workflow, for the approval detail screen.

	``frappe.get_doc`` does not check permission, so read permission is checked here (DocPerm and
	User Permissions) and fields above the caller's permlevel are removed.

	Returns ``{"reference_doctype", "reference_name", "workflow_state", "actions", "document",
	"history"}``: ``actions`` are the workflow actions the caller may take now, ``history`` the
	Workflow comments and remarks, oldest first.

	Raises ValidationError (no active workflow), DoesNotExistError or PermissionError.
	"""
	reference_doctype = (reference_doctype or "").strip()
	reference_name = (reference_name or "").strip()
	if not reference_doctype or not reference_name:
		frappe.throw(_("reference_doctype and reference_name are required."), frappe.ValidationError)
	if not frappe.db.exists("DocType", reference_doctype) or not get_workflow_name(reference_doctype):
		frappe.throw(_("{0} has no active workflow.").format(reference_doctype), frappe.ValidationError)

	doc = frappe.get_doc(reference_doctype, reference_name)
	doc.check_permission("read")
	doc.apply_fieldlevel_read_permissions()
	state = doc.get(_state_field(reference_doctype))
	try:
		actions = [t.action for t in get_transitions(doc)] if state else []
	except WorkflowStateError:
		actions = []
	return {
		"reference_doctype": doc.doctype,
		"reference_name": doc.name,
		"workflow_state": state,
		"actions": list(dict.fromkeys(actions)),  # two transitions may share an action
		"document": doc.as_dict(convert_dates_to_str=True, no_private_properties=True),
		"history": _history(doc.doctype, doc.name),
	}


def _history(reference_doctype: str, reference_name: str) -> list[dict]:
	rows = frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"comment_type": ("in", HISTORY_TYPES),
		},
		fields=["comment_type", "content", "comment_email", "creation"],
		order_by="creation asc",
	)
	names = _full_names({row.comment_email for row in rows})
	return [
		{
			"type": row.comment_type,
			"content": frappe.utils.strip_html(row.content or ""),
			"by": row.comment_email,
			"by_full_name": names.get(row.comment_email) or row.comment_email,
			"at": _text(row.creation),
		}
		for row in rows
	]


# ---------------------------------------------------------------- acting


def apply_action(
	reference_doctype: str,
	reference_name: str,
	update_action: str,
	remark: str | None = None,
	*,
	credentials: tuple[str | None, str | None] | None = None,
) -> dict:
	"""Approve or reject one document with ``apply_workflow``; ``remark`` becomes a comment.

	``credentials`` (the caller's Bearer token and CSRF value) go on ``doc.flags.caller_credentials``
	for the document's save hooks, e.g. the DA Registry push of DA Profile Change Request.

	Raises ValidationError (no workflow, unknown action, not an action of the current state),
	DoesNotExistError, or PermissionError (no read permission).
	"""
	action = _workflow_action(update_action)
	reference_doctype = (reference_doctype or "").strip()
	reference_name = (reference_name or "").strip()
	if not reference_doctype or not reference_name:
		frappe.throw(_("reference_doctype and reference_name are required."), frappe.ValidationError)
	if not frappe.db.exists("DocType", reference_doctype) or not get_workflow_name(reference_doctype):
		frappe.throw(_("{0} has no active workflow.").format(reference_doctype), frappe.ValidationError)

	doc = frappe.get_doc(reference_doctype, reference_name)
	transition = next(
		(t for t in get_transitions(doc) if (t.action or "").lower() == action.lower()), None
	)  # get_transitions checks read permission and keeps the caller's roles' transitions
	if not transition:
		frappe.throw(
			_("{0} is not an action you can take on {1} {2} in state {3}.").format(
				action, reference_doctype, reference_name, doc.get(_state_field(reference_doctype))
			),
			frappe.ValidationError,
		)
	# The transition's role is the approval right; the approver need not have write permission.
	doc.flags.ignore_permissions = True
	# apply_workflow saves this same object (get_doc returns it as is), so the flag reaches before_save.
	doc.flags.caller_credentials = credentials
	doc = apply_workflow(doc, transition.action)
	remark = (remark or "").strip()
	if remark:
		doc.add_comment("Comment", text=remark)
	return {
		"reference_doctype": doc.doctype,
		"reference_name": doc.name,
		"action": transition.action,
		"workflow_state": doc.get(_state_field(doc.doctype)),
		"remark": remark or None,
	}


def apply_bulk_action(
	documents: list,
	update_action: str,
	remark: str | None = None,
	*,
	credentials: tuple[str | None, str | None] | None = None,
) -> dict:
	"""The same action and remark on several documents, each with every rule of
	``apply_action``. Each document is applied on its own: one that fails is rolled back and
	reported, the others go on.
	"""
	_workflow_action(update_action)  # an unknown action refuses the whole call
	if not isinstance(documents, list) or not documents:
		frappe.throw(_("documents must list at least one document."), frappe.ValidationError)
	if len(documents) > BULK_LIMIT:
		frappe.throw(_("Update at most {0} documents at once.").format(BULK_LIMIT), frappe.ValidationError)

	succeeded, failed, seen = [], [], set()
	for item in documents:
		item = item if isinstance(item, dict) else {}
		key = (
			str(item.get("reference_doctype") or "").strip(),
			str(item.get("reference_name") or "").strip(),
		)
		if key in seen:
			continue
		seen.add(key)
		frappe.db.savepoint("approval_action")
		try:
			succeeded.append(apply_action(*key, update_action, remark, credentials=credentials))
		except Exception as exc:
			frappe.db.rollback(save_point="approval_action")
			if not isinstance(
				exc, frappe.ValidationError | frappe.PermissionError | frappe.DoesNotExistError
			):
				frappe.log_error(title=f"Approval {update_action} failed for {key[0]} {key[1]}")
			failed.append(
				{
					"reference_doctype": key[0],
					"reference_name": key[1],
					"error": _error_message(exc),
					"code": _error_code(exc),
				}
			)
		finally:
			frappe.clear_messages()  # one document's messages are not the next one's
	return {
		"succeeded": succeeded,
		"failed": failed,
		"summary": {"total": len(seen), "succeeded": len(succeeded), "failed": len(failed)},
	}


# ---------------------------------------------------------------- approved elsewhere

# Who completes the Workflow Action of an automatic approval: the system, not a person.
AUTO_APPROVER = "Administrator"


def auto_approve(doc, remark: str) -> str | None:
	"""Approve ``doc`` directly, whoever the caller is: for a record another system approved.

	When the doctype has an active Workflow and the document's current state has an Approve
	transition, the state becomes that transition's next state (and the state's Update Field
	is set), with no role check and no save: the record itself does not change, so none of its
	hooks run again. Its Open Workflow Actions are completed by ``AUTO_APPROVER``, the change is
	on its timeline (a Workflow comment with the new state and ``remark``), and actions are
	opened for the new state if it has transitions of its own.

	Returns the new state, or None when there is nothing to do: no active Workflow, no Approve
	transition from the current state, or one that would submit or cancel (that needs a real
	save); the document then waits in the approvals inbox as usual.
	"""
	if not get_workflow_name(doc.doctype):
		return None
	workflow = get_workflow(doc.doctype)
	field = workflow.workflow_state_field
	current = doc.get(field) or workflow.states[0].state
	transition = next(
		(
			t
			for t in workflow.transitions
			if t.state == current and (t.action or "").lower() == UPDATE_ACTIONS["approve"].lower()
		),
		None,
	)
	if not transition:
		return None
	state = next(s for s in workflow.states if s.state == transition.next_state)
	if cint(state.doc_status) != cint(doc.docstatus):
		return None
	values = {field: state.state}
	if state.update_field:
		values[state.update_field] = state.update_value
	doc.db_set(values)
	_complete_open_actions(doc)
	doc.add_comment("Workflow", _(state.state))
	doc.add_comment("Comment", text=remark)
	process_workflow_actions(doc, "on_update")  # actions for the new state's transitions, if any
	return state.state


def _complete_open_actions(doc) -> None:
	action = frappe.qb.DocType(DOCTYPE)
	(
		frappe.qb.update(action)
		.set(action.status, "Completed")
		.set(action.completed_by, AUTO_APPROVER)
		.set(action.modified, now_datetime())
		.set(action.modified_by, AUTO_APPROVER)
		.where(
			(action.reference_doctype == doc.doctype)
			& (action.reference_name == doc.name)
			& (action.status == "Open")
		)
	).run()


def _workflow_action(update_action: str) -> str:
	action = UPDATE_ACTIONS.get((update_action or "").strip().lower())
	if not action:
		frappe.throw(
			_("update_action must be one of {0}.").format(", ".join(UPDATE_ACTIONS)), frappe.ValidationError
		)
	return action


def _state_field(doctype: str) -> str:
	return frappe.get_cached_value("Workflow", get_workflow_name(doctype), "workflow_state_field")


def _error_code(exc: Exception) -> str:
	if isinstance(exc, frappe.PermissionError):
		return "PERMISSION_DENIED"
	if isinstance(exc, frappe.DoesNotExistError):
		return "NOT_FOUND"
	if isinstance(exc, frappe.ValidationError):
		return "VALIDATION_ERROR"
	return "INTERNAL_ERROR"


def _error_message(exc: Exception) -> str:
	if isinstance(exc, frappe.ValidationError | frappe.PermissionError | frappe.DoesNotExistError):
		return frappe.utils.strip_html(str(exc)) or exc.__class__.__name__
	return "An unexpected error occurred"
