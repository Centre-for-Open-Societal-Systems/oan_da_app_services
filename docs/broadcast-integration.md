# Broadcast integration

Live free-text broadcast to Development Agents or farmers in an area. Code:
`da_services/api/v1/notifications.py` (create + send), `da_services/api/v1/broadcasts.py` (list),
`da_services/services/notifications.py`, `da_services/services/broadcast_delivery.py`.
Postman: `postman/Broadcast/`. Approvals: [workflow-actions-integration.md](workflow-actions-integration.md).

## Roles

| Role | Create | Approve / Reject | Send after Approve |
| --- | --- | --- | --- |
| Development Agent | Yes → `Pending` | No | Own Approved row |
| Supervisor | Yes → immediate `Approved` + Queued | Yes (Workflow only) | Respective DA's Approved row (hierarchy boss, else woreda UP) |
| Communications Officer | Yes → immediate Queued | No | N/A (already queued) |
| Executive | Yes → immediate Queued | No | N/A (already queued) |
| OAN Administrator / System Manager | Yes → immediate Queued | No (not on Workflow) | Any Approved row not yet sent |

A user who holds Development Agent **and** a privileged role (Supervisor / Comms / Executive / Admin / System Manager) is treated as privileged (create-and-send).

**Respective Supervisor** for Send: the owner's DA Hierarchy parent (`parent_da_hierarchy`). If the owner has no hierarchy boss, a Supervisor with a User Permission on the broadcast's `woreda` (or the owner's hierarchy woreda).

When Supervisor or Admin Sends (not the owner), the owning DA gets an in-app notification: title “Your broadcast is live”, `kind=Broadcast`, `event=broadcast_live`.

## State machine

`approval_status` is separate from `delivery_status`.

```
DA create          → approval_status=Pending, delivery_status empty
Supervisor Approve → Approved (notify DA: broadcast_approved); still no delivery
Supervisor Reject  → Rejected (notify DA: broadcast_rejected); no delivery
Send (owner / respective Supervisor / Admin)
                   → delivery_status=Queued (once) → Sending → Completed / Failed
                     if sender ≠ owner → notify DA: broadcast_live

Privileged create  → Approved + Queued → jobs immediately
```

Further Send after `delivery_status` is set is refused (400) for everyone.

## HTTP contract

Base path: `/api/v1/da-services`.

### Create — `POST /notifications/broadcast`

JSON or multipart (`file` / `files` evidence, at most 5). Fields: `title` (required), `body`, `href`,
`source`, `region`, `zone`, `woreda`, `kebele`, `recipient_group`, `channels[]`.

Response `data`:

```json
{
  "broadcast_id": "DA-BCT-2026-0000001",
  "region": "ET04",
  "zone": "ET04-Z01",
  "woreda": "ET04-W01",
  "kebele": null,
  "recipients": 1,
  "approval_status": "Pending",
  "delivery_status": null,
  "can_send": false,
  "evidence": []
}
```

Privileged create returns `approval_status=Approved`, `delivery_status=Queued`.

### Decide — existing Approvals API

- Inbox: `GET /approvals?reference_doctype=DA Broadcast`
- Detail: `GET /approvals/DA%20Broadcast/{broadcast_id}`
- Decide: `POST /approvals/action` with `update_action=approve|reject`, `reference_doctype=DA Broadcast`, `reference_name`

No separate broadcast approve endpoint. **Supervisor only** on the site Workflow (Admin is not on Approve/Reject).

### Send — `POST /notifications/broadcast/{broadcast_id}/send`

Owner, respective Supervisor, or Admin / System Manager. Requires `approval_status=Approved` and empty
`delivery_status`. Sets Queued once and enqueues delivery jobs. Same response shape as create
(`can_send=false`). Duplicate Send → 400.

### List — `GET /broadcasts?limit&start`

Adds `approval_status` and `can_send` (caller may Send: Approved && !delivery_status &&
owner / respective Supervisor / Admin).

## Site Workflow

Patch `create_approval_workflows` creates **DA Broadcast Approval**:

- DocType: `DA Broadcast`
- `workflow_state_field`: `approval_status`
- States: `Pending`, `Approved`, `Rejected`
- Transitions from Pending: **Approve** → Approved, **Reject** → Rejected
- A Development Agent's broadcast: **Supervisor only**
- A broadcast of a Supervisor, OAN Administrator, Communications Officer or Executive: approved on
  create (`services/workflow_levels.py`).
- `send_email_alert` can stay off; in-app uses `DA Notification`

Without this Workflow, DA Pending rows exist but do not appear in `/approvals`.

## Delivery jobs

Unchanged after Queued: `build_recipient_logs` then optional `queue_broadcast_sms`. Jobs refuse
non-Approved rows. Evidence: Garage via DA Storage Settings; open with
`GET /documents/{document_id}?registry=da-services`.
