"""v1 Workflow: the approvals inbox.

GET  /api/v1/da-services/approvals                Workflow Actions waiting on the caller
GET  /api/v1/da-services/approvals/<doctype>/<name> One document with its actions and history
POST /api/v1/da-services/approvals/action         Approve / reject one document
POST /api/v1/da-services/approvals/bulk_action    Approve / reject several documents
"""

from __future__ import annotations

from urllib.parse import unquote

import frappe
from frappe import _
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.agents import _parse_page
from da_services.api.v1.assignments import _multi
from da_services.api.v1.common import request_fields
from da_services.services import workflow_actions as svc
from da_services.services.utils import caller_credentials


@route("/approvals", methods=("GET",), summary="Workflow Actions waiting on the caller")
@frappe.whitelist()
@handle_api_errors
def list_workflow_actions(**kwargs):
	"""The Workflow Actions of any doctype with a Workflow that the caller may act on, newest first.

	Query: status (Open | Completed | all, default Open). Open: the Open actions whose permitted
	roles the caller holds, on documents they may read (Administrator: all). Completed: for a non-Administrator, only the ones
	they completed themselves (completed_by); Administrator: all. all: both together.
	reference_doctype and workflow_state (multi-select: list, JSON array or comma-separated),
	limit (default 50, at most 500), start (default 0).

	Response (the Workflow Action fields only):
		{"data": [{"name", "reference_doctype", "reference_name", "workflow_state", "status",
		           "user", "completed_by", "completed_by_role", "owner", "owner_full_name",
		           "creation", "modified"}],
		 "meta": {"total": 12, "limit": 50, "start": 0}}

	403 without read permission on Workflow Action (Desk User).
	"""
	q = request_fields(kwargs, "status", "reference_doctype", "workflow_state", "limit", "start")
	limit, start = _parse_page(q.get("limit"), q.get("start"))
	status = (q.get("status") or "Open").strip()
	result = svc.list_workflow_actions(
		status=None if status.lower() == "all" else status,
		reference_doctypes=_multi(q.get("reference_doctype")),
		workflow_states=_multi(q.get("workflow_state")),
		limit=limit,
		start=start,
	)
	return success_response(
		data=result["items"], meta={"total": result["total"], "limit": limit, "start": start}
	)


@route("/approvals/action", methods=("POST",), summary="Approve or reject one document")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def apply_action(**kwargs):
	"""Apply the workflow action to one document with ``frappe.model.workflow.apply_workflow``.

	Body:
		{"update_action": "approve" | "reject", "reference_doctype": "DA Kebele Assignment",
		 "reference_name": "DA-KAS-2026-0000001", "remark": "Checked on site"}

	The remark (optional) is added to the document's comments. The caller's
	``Authorization: Bearer`` token and ``X-CSRF-Token`` are handed to the document's save
	(``doc.flags.caller_credentials``), e.g. the DA Registry push of an approved
	DA Profile Change Request.

	Response:
		{"data": {"reference_doctype", "reference_name", "action", "workflow_state", "remark"}}

	Errors:
		400: unknown update_action; the doctype has no active workflow; the action is not one
		     of the document's current state for the caller's roles; self approval
		403: no read permission on the document (DocPerm or User Permissions)
		404: the document does not exist
	"""
	b = request_fields(kwargs, "update_action", "reference_doctype", "reference_name", "remark")
	data = svc.apply_action(
		b.get("reference_doctype"),
		b.get("reference_name"),
		b.get("update_action"),
		b.get("remark"),
		credentials=caller_credentials(),
	)
	return success_response(data=data, message=f"{data['action']} applied")


@route("/approvals/bulk_action", methods=("POST",), summary="Approve or reject several documents")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def apply_bulk_action(**kwargs):
	"""The same workflow action and remark on several documents (at most 50), each with
	``apply_workflow`` and every rule of POST /approvals/action. A document that fails is rolled
	back and listed in ``failed``; the others go on.

	Body:
		{"update_action": "approve" | "reject",
		 "documents": [{"reference_doctype": "DA Kebele Assignment", "reference_name": "DA-KAS-..."}, ...],
		 "remark": "Bulk approved after review"}

	Response (200 even when some fail):
		{"data": {"succeeded": [{...as POST /approvals/action...}],
		          "failed": [{"reference_doctype", "reference_name", "error", "code"}],
		          "summary": {"total", "succeeded", "failed"}}}

	400: unknown update_action, no documents, or more than 50.
	"""
	b = request_fields(kwargs, "update_action", "documents", "remark", json_keys=("documents",))
	data = svc.apply_bulk_action(
		b.get("documents"), b.get("update_action"), b.get("remark"), credentials=caller_credentials()
	)
	if data["summary"]["failed"] and not data["summary"]["succeeded"]:
		return success_response(
			data=data,
			message=_("None of the selected documents could be saved. See the reason for each in failed."),
		)
	return success_response(data=data)


@route(
	"/approvals/<reference_doctype>/<reference_name>",
	methods=("GET",),
	summary="One document awaiting approval, with its actions and history",
)
@frappe.whitelist()
@handle_api_errors
def get_document(reference_doctype: str, reference_name: str, **kwargs):
	"""One document of a doctype with an active workflow, read with ``frappe.get_doc``.

	Path: the doctype (URL-encoded, e.g. ``DA%20Kebele%20Assignment``) and the document name,
	as ``reference_doctype`` / ``reference_name`` of GET /approvals.

	Response:
		{"data": {"reference_doctype", "reference_name", "workflow_state",
		          "actions": ["Approve", "Reject"],      # what the caller may do now
		          "document": {...every field the caller may read...},
		          "history": [{"type": "Workflow" | "Comment", "content", "by", "by_full_name", "at"}]}}

	Errors:
		400: the doctype has no active workflow
		403: no read permission on the document (DocPerm or User Permissions)
		404: the document does not exist
	"""
	# WSGI already decodes the path; unquote again in case a proxy passed it still encoded.
	return success_response(data=svc.get_document(unquote(reference_doctype), unquote(reference_name)))
