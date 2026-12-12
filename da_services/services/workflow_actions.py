"""Workflow Actions waiting on the caller: the approvals inbox.

Frappe creates a ``Workflow Action`` row for each document of a doctype with an active
Workflow, while the document is in a state with a transition: ``reference_doctype`` /
``reference_name``, its ``workflow_state`` and the roles that may act on it. The list is read
with ``frappe.get_list``, so Frappe's own rules apply: DocPerm read (Desk User) and the
Workflow Action permission query (only Open actions whose permitted roles the caller holds;
Administrator sees all). Any doctype a Workflow is applied to shows up. Only the Workflow
Action's own fields are returned, with ``owner_full_name``: the full name of its ``owner``
(the user whose save created it).

Acting (``apply_action`` / ``apply_bulk_action``) goes through Frappe's
``frappe.model.workflow.apply_workflow``: the action must be a transition of the document's
current state allowed to one of the caller's roles (``get_transitions``, which also checks
read permission and the caller's User Permissions). The transition's role is the approval
right, so the save that moves the state does not also ask for write permission on the
document (an approver often only reads it). A remark is added to the document's comments.

DA Profile Change Request Approve syncs to the DA Registry inside document validate before
Approved is saved (FE Bearer + CSRF from the request). Bulk Approve pre-syncs PCR rows in
parallel (same credentials), persists Accepted on success, then runs sequential
``apply_workflow`` only for sync-ok items; sync failures stay Pending in ``failed``.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.workflow import WorkflowStateError, apply_workflow, get_transitions, get_workflow_name

DOCTYPE = "Workflow Action"
PCR_DOCTYPE = "DA Profile Change Request"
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
	"""The Workflow Actions the caller may read, newest first: ``{"items": [...], "total": int}``."""
	filters: dict = {}
	if status:
		if status not in STATUSES:
			frappe.throw(f"status must be one of {', '.join(STATUSES)}.", frappe.ValidationError)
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
	reference_doctype: str, reference_name: str, update_action: str, remark: str | None = None
) -> dict:
	"""Approve or reject one document with ``apply_workflow``; ``remark`` becomes a comment.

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


def apply_bulk_action(documents: list, update_action: str, remark: str | None = None) -> dict:
	"""The same action and remark on several documents, each with every rule of
	``apply_action``. Each document is applied on its own: one that fails is rolled back and
	reported, the others go on.

	On Approve, PCR registry pushes run in parallel first; only sync-ok rows get
	``apply_workflow``. Sync failures stay Pending and appear in ``failed``.
	"""
	action = _workflow_action(update_action)  # an unknown action refuses the whole call
	if not isinstance(documents, list) or not documents:
		frappe.throw(_("documents must list at least one document."), frappe.ValidationError)
	if len(documents) > BULK_LIMIT:
		frappe.throw(_("Update at most {0} documents at once.").format(BULK_LIMIT), frappe.ValidationError)

	succeeded, failed, seen = [], [], set()
	keys: list[tuple[str, str]] = []
	for raw in documents:
		raw = raw if isinstance(raw, dict) else {}
		key = (
			str(raw.get("reference_doctype") or "").strip(),
			str(raw.get("reference_name") or "").strip(),
		)
		if not key[0] or not key[1] or key in seen:
			continue
		seen.add(key)
		keys.append(key)

	sync_failed: set[str] = set()
	if action == "Approve":
		sync_failed = _bulk_presync_pcrs(keys, failed)

	for key in keys:
		if key[0] == PCR_DOCTYPE and key[1] in sync_failed:
			continue
		_bulk_one(key, update_action, remark, succeeded, failed)

	return {
		"succeeded": succeeded,
		"failed": failed,
		"summary": {"total": len(seen), "succeeded": len(succeeded), "failed": len(failed)},
		"partial": bool(succeeded) and bool(failed),
	}


def _bulk_presync_pcrs(keys: list[tuple[str, str]], failed: list) -> set[str]:
	"""Parallel PCR registry pre-sync for bulk Approve. Appends sync failures to ``failed``.

	Returns the set of PCR ``reference_name`` values that must skip ``apply_workflow``.
	"""
	from da_services.services.profile import REGISTRY_SYNC_UNABLE, presync_pcr_approves

	pcr_names = [name for doctype, name in keys if doctype == PCR_DOCTYPE]
	if not pcr_names:
		return set()
	errors = presync_pcr_approves(pcr_names)
	skip: set[str] = set()
	unable = frappe.utils.strip_html(str(REGISTRY_SYNC_UNABLE)) or str(REGISTRY_SYNC_UNABLE)
	for name in errors:
		skip.add(name)
		failed.append(
			{
				"reference_doctype": PCR_DOCTYPE,
				"reference_name": name,
				"error": unable,
				"code": "VALIDATION_ERROR",
			}
		)
	return skip


def _bulk_one(key, update_action, remark, succeeded, failed) -> None:
	frappe.db.savepoint("approval_action")
	try:
		succeeded.append(apply_action(*key, update_action, remark))
	except Exception as exc:
		frappe.db.rollback(save_point="approval_action")
		if not isinstance(exc, frappe.ValidationError | frappe.PermissionError | frappe.DoesNotExistError):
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
		frappe.clear_messages()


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
