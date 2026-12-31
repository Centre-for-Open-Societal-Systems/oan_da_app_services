# Workflow Actions (approvals inbox)

`GET /api/v1/da-services/approvals` lists the Frappe **Workflow Actions** waiting on the caller, for
any doctype a Workflow is applied to. Today that is **DA Profile Change Request**, **DA Kebele
Assignment**, and **DA Broadcast** (when the site Workflow is configured); a doctype that gets a
Workflow later shows up without a code change.

Code: `da_services/api/v1/workflow.py` (endpoints), `da_services/services/workflow_actions.py` (list and actions). Tests: `da_services/tests/test_workflow_actions.py` (the action tests run on a temporary workflow on Frappe's Note, since the DA workflows live in the site database, not in this repo). Postman: `postman/Workflow/`.

## Who sees what

Frappe creates one `Workflow Action` row per document while it is in a state with a transition, with
the roles allowed to act (`permitted_roles`). The list applies Frappe's own permissions, on the action
and on its document:

- DocPerm read on Workflow Action is for **Desk User**: Supervisor, Executive and OAN Administrator have
  desk access; a Development Agent does not and gets `403 PERMISSION_DENIED`.
- Frappe's Workflow Action permission query shows a user only the **Open** actions whose permitted roles
  they hold. Administrator sees every action.
- An **Open** action is listed only when the caller may read its document (DocPerm and User Permissions
  of the reference doctype: area and team). `meta.total` counts the same rows. The Completed actions the
  caller completed stay listed even when the document is no longer in their scope.

## Approval on create (DA Services module)

`services/workflow_levels.py` runs on `after_insert` of every DocType of the **DA Services** module
(not DA Master or DA Settings) that has an active Workflow. It approves the highest level whose role the creator holds and whose **Approve** row has
**Allow Self Approval**. Untick it on a row to stop that. The level is a normal save, so the
document's own hooks run, and one that fails refuses the create.

Patch `create_approval_workflows` creates the Workflows of DA Profile Change Request and DA Broadcast
(`docs/broadcast-integration.md`) on `bench migrate`. A site's earlier Workflow of the same DocType
is kept, inactive.

## DA Profile Change Request levels

| Role of the person whose profile changes | Approvals |
| --- | --- |
| Development Agent | Supervisor, then OAN Administrator |
| Supervisor | OAN Administrator |
| OAN Administrator, Executive, Communications Officer | Approved on create |

A Supervisor's request for their DA starts at the OAN Administrator, and an OAN Administrator's
request for anyone is approved at once. The DA Registry push runs at the last level; one that fails
on create refuses the request.

## Request

| Query | Default | Notes |
| --- | --- | --- |
| `status` | `Open` | `Open`, `Completed` or `all`. Anything else is `400 VALIDATION_ERROR`. Administrator gets every action of that status. Anyone else gets the Open actions whose permitted roles they hold, on documents they may read, and, for `Completed` / `all`, the Completed actions they completed themselves (`completed_by` = the caller). |
| `reference_doctype` | | Multi-select (comma-separated, JSON array or repeated): e.g. `DA Profile Change Request`. |
| `workflow_state` | | Multi-select: values from each doctype's Workflow (PCR: `Pending`, `Approved by Supervisor`, `Rejected by Supervisor`, `Approved by Admin`, `Rejected by Admin`; Broadcast: `Pending`, `Approved`, `Rejected`). |
| `limit`, `start` | 50, 0 | `limit` at most 500. |

## Response

Newest first; the Workflow Action's own fields, plus `owner_full_name`. `meta.total` counts every matching action, not
only the page.

```json
{
  "status": "success",
  "data": [
    {
      "name": "8f1c2a7d3e",
      "reference_doctype": "DA Profile Change Request",
      "reference_name": "DA-PCR-2026-0000012",
      "workflow_state": "Pending",
      "status": "Open",
      "user": null,
      "completed_by": null,
      "completed_by_role": null,
      "owner": "da1@iam.internal",
      "owner_full_name": "Meseret Bekele",
      "creation": "2026-12-04 09:40:00.123456",
      "modified": "2026-12-04 09:40:00.123456"
    }
  ],
  "meta": {"total": 5, "limit": 50, "start": 0}
}
```

| Field | Meaning |
| --- | --- |
| `name` | The Workflow Action id. |
| `reference_doctype`, `reference_name` | The document waiting for an action. |
| `workflow_state` | The document's state when the action was created (the badge). |
| `status` | `Open`, or `Completed` once someone acted. |
| `user` | Frappe's per-user field; usually empty, since actions are by role. |
| `completed_by`, `completed_by_role` | Who acted, and with which role, once `Completed`. |
| `owner`, `owner_full_name` | The user whose save created the action (usually who submitted or last moved the document), and their full name (the user id when they have none). |
| `creation`, `modified` | When the action was created and last changed. |

Anything about the document itself (who it is about, where, who started it) is read from the document
by the UI, with `reference_doctype` / `reference_name`.

## One document: `GET /approvals/{reference_doctype}/{reference_name}`

The detail screen: the document a Workflow Action points at, read with `frappe.get_doc`. Use
`reference_doctype` / `reference_name` from the list; URL-encode the doctype
(`/approvals/DA%20Kebele%20Assignment/DA-KAS-2026-0000001`).

- Only for a doctype with an active workflow.
- `frappe.get_doc` checks no permission, so the endpoint checks read permission (DocPerm and User
  Permissions) and removes the fields above the caller's permlevel.

```json
{"data": {"reference_doctype": "DA Kebele Assignment", "reference_name": "DA-KAS-2026-0000001",
          "workflow_state": "Pending Supervisor",
          "actions": ["Approve", "Reject"],
          "document": {"name": "DA-KAS-2026-0000001", "doctype": "DA Kebele Assignment", "...": "..."},
          "history": [{"type": "Workflow", "content": "Pending Supervisor", "by": "da1@iam.internal",
                       "by_full_name": "Meseret Bekele", "at": "2026-12-04 09:40:00.123456"},
                      {"type": "Comment", "content": "Checked on site", "by": "...", "by_full_name": "...",
                       "at": "..."}]}}
```

| Field | Meaning |
| --- | --- |
| `workflow_state` | The document's current state. |
| `actions` | The workflow actions the caller may take now (their roles' transitions of the current state); empty when there are none. Show Approve / Reject from this. |
| `document` | Every field of the document the caller may read, child tables included; dates as text. |
| `history` | The audit trail, oldest first: Frappe's **Workflow** comments (each state change, `content` is the new state) and remarks (**Comment**, HTML removed), with who and when. |

| Status | When |
| --- | --- |
| 400 `VALIDATION_ERROR` | the doctype has no active workflow |
| 403 `PERMISSION_DENIED` | no read permission on the document |
| 404 `NOT_FOUND` | the document does not exist |

## Approve or reject one document: `POST /approvals/action`

```json
{"update_action": "approve", "reference_doctype": "DA Kebele Assignment",
 "reference_name": "DA-KAS-2026-0000001", "remark": "Checked on site"}
```

- `update_action`: `approve` or `reject` (any case), applied as the workflow action `Approve` / `Reject`.
- Applied with Frappe's `frappe.model.workflow.apply_workflow`. The action must be a transition of the
  document's current state allowed to one of the caller's roles (`get_transitions`, which also checks read
  permission and the caller's User Permissions); Frappe's self-approval rule applies.
- The transition's role is the approval right: the save that moves the state does not also ask for write
  permission on the document.
- `remark` (optional) is added to the document's comments. Frappe also adds its own **Workflow** comment
  with the new state; both are the document's audit trail.

Response `data`: `{"reference_doctype", "reference_name", "action", "workflow_state", "remark"}`.

| Status | When |
| --- | --- |
| 400 `VALIDATION_ERROR` | unknown `update_action`; missing document fields; the doctype has no active workflow; the action is not available in the current state for the caller's roles; self approval |
| 403 `PERMISSION_DENIED` | no read permission on the document |
| 404 `NOT_FOUND` | the document does not exist |

## Approve or reject several documents: `POST /approvals/bulk_action`

```json
{"update_action": "reject",
 "documents": [{"reference_doctype": "DA Kebele Assignment", "reference_name": "DA-KAS-2026-0000001"},
               {"reference_doctype": "DA Profile Change Request", "reference_name": "DA-PCR-2026-0000012"}],
 "remark": "Bulk rejected: kebele boundary wrong"}
```

- At most 50 documents; doctypes may be mixed; a repeated document is applied once.
- Each document goes through `apply_workflow` with every rule of `/approvals/action`, and gets the same
  remark. A document that fails is rolled back (its remark too) and listed in `failed`; the others go on.
- FE derives mixed outcomes from `summary.succeeded` / `summary.failed` (no `partial` flag).
- Always 200 once the request itself is valid:

```json
{"data": {"succeeded": [{"reference_doctype": "...", "reference_name": "...", "action": "Approve",
                         "workflow_state": "Approved", "remark": "..."}],
          "failed": [{"reference_doctype": "...", "reference_name": "...", "error": "...", "code": "VALIDATION_ERROR"}],
          "summary": {"total": 2, "succeeded": 1, "failed": 1}}}
```

Why not `frappe.model.workflow.bulk_workflow_approval`: it takes one doctype, returns nothing (its results
are desk pop-ups), takes no remark, and from 20 documents on runs in a background job, so the caller cannot
learn the outcome. It calls `apply_workflow` for each document too, so it is not faster.

**DA Profile Change Request:** Use Approvals / `apply_workflow` for Desk decisions. On Approve (single,
bulk, or Desk), PCR `before_save` runs registry `create_change_request` **before** status becomes
`Approved`. Sync failure blocks Approved (row stays `Pending`) and appears in bulk `failed`. HTTP
decide / cancel / retry / close / bulk-decide on `/profile/change-requests/…` remain removed — status
moves only through this Approvals API (or Desk Workflow).

**DA Broadcast:** Site Workflow on `DA Broadcast` with `workflow_state_field = approval_status`,
states `Pending` / `Approved` / `Rejected`, transitions Approve / Reject from Pending for
**Supervisor only** (do not put OAN Administrator on those transitions). Development Agent
create starts Pending; Approve notifies the DA (`broadcast_approved`) but does **not** deliver —
Send is `POST /notifications/broadcast/{id}/send` by the owner, that DA's respective Supervisor,
or Admin. When Supervisor/Admin Sends, the owner gets `broadcast_live`. Reject notifies
(`broadcast_rejected`). Privileged senders (Comms / Admin / Supervisor) skip this inbox (create
as Approved + Queued). Contract: [broadcast-integration.md](broadcast-integration.md).
