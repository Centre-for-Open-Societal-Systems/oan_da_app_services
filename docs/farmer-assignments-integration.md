# Farmer Assignments: the Assign Farmer form

A Supervisor (or OAN Administrator) assigns a farmer to a Development Agent posted to the
farmer's Kebele. The record is the DocType **Farmer Assignment** (`FA-{YYYY}-{#######}`).

## Endpoints

Base path `/api/v1/da-services`. Standard envelope (`status`, `message`, `data` / `code`).

### `POST /farmer-assignments` (201)

```json
{
  "region": "ET04",
  "zone": "ET04-Z01",
  "woreda": "ET04-W01",
  "kebele": "ET04-W01-K03",
  "da_id": "DA-000001",
  "farmer_id": "38ef1bcb-a359-45b4-b813-dd0d2b05c864",
  "farmer_name": "Aster Mulugeta Assefa"
}
```

- The geo values are master codes (`GET /master/regions` …). The form fills Region, Zone and
  Woreda from the caller's account.
- The agent can be sent as `da_id` (the DA-ID from the agent list, `User.username`) or as
  `agent` (the User id).
- `farmer_id` is the Farmer Registry `internal_record_id` (`GET /farmers`). `farmer_name` is
  optional and is stored as given.

Response `data`:

```json
{
  "id": "FA-2026-0000001",
  "region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": "ET04-W01-K03",
  "agent": "da1@example.org", "da_id": "DA-000001", "agent_name": "Abebe Kebede",
  "farmer_id": "38ef1bcb-...", "farmer_name": "Aster Mulugeta Assefa",
  "assigned_by": "sup@example.org", "assigned_at": "2026-12-03 15:00:00"
}
```

### `GET /farmer-assignments`

The assignments the caller may read, newest first.

| Query | Meaning |
|---|---|
| `region`, `zone`, `woreda`, `kebele`, `agent`, `da_id`, `farmer_id` | Exact match |
| `search` | Partial match on farmer name, farmer ID, agent name or DA-ID |
| `limit`, `start` | Page size (default 50, at most 500) and offset (default 0) |

Response `data`: `{"assignments": [ ...as POST... ], "total": 12, "page": {"limit": 50, "start": 0}}`.

## Rules

| Rule | Where | Error |
|---|---|---|
| Region, Zone, Woreda, Kebele, farmer and agent are required | service | 400 `VALIDATION_ERROR` |
| Zone is in the Region, Woreda in the Zone, Kebele in the Woreda | DocType `validate` | 400 |
| The agent has an **Effective** DA Kebele Assignment on the Kebele | DocType `validate` | 400 |
| A farmer is assigned to the same agent once | DocType `validate` | 409 `DUPLICATE_ENTRY` |
| Create: DocPerm `create` (Supervisor, OAN Administrator, System Manager) and the caller's User Permissions on the geo Links | Frappe (`doc.insert()`) | 403 `PERMISSION_DENIED` |
| List: DocPerm `read` and User Permissions (`frappe.get_list`) | Frappe | rows outside scope are not returned |

## Notification

After insert (API or Desk) the agent gets one **DA Notification**: kind `Assignment`, event
`farmer.assigned`, title "New farmer assigned: <farmer name or ID>", `href` `/farmers/{farmer_id}`,
`reference_doctype` Farmer Assignment / `reference_name` the assignment, `da_id` the agent's DA-ID,
source `Farmer Assignment`. It shows in `GET /notifications`. A failure to create it is logged
("Farmer Assignment … notification failed") and does not undo the assignment.

Read access: OAN Administrator, System Manager, Supervisor, Executive, Development Agent. Write and delete:
OAN Administrator and System Manager (Desk).

## Code

| Path | Contents |
|---|---|
| `da_services/da_services/doctype/farmer_assignment/` | DocType and controller (geo chain, posting, duplicate) |
| `da_services/services/farmer_assignments.py` | Create and list |
| `da_services/api/v1/farmer_assignments.py` | Endpoints |
| `da_services/tests/test_farmer_assignments.py` | Tests |
| `postman/FarmerAssignments/` | Collection and environment |
