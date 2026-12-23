# RBAC in DA Services

Deny by default, enforced in the backend on every call. A Frappe **Role** (its DocPerms in
Role Permission Manager) says which actions a user may take; **User Permissions** on the
geo masters say over which Region, Zone, Woreda or Kebele. Both are required (HLD 3: "RBAC
is necessary but not sufficient"). Both are Frappe's own mechanisms: DA Services has no
custom scope layer, it only generates the User Permissions from its assignment records.

## Roles (FSD Appendix B)

| Role | Scope | Desk |
|---|---|---|
| Development Agent | own DA-ID | no (mobile app and API) |
| Supervisor | own Woreda | yes |
| Executive | own Region, read-only | yes |
| OAN Administrator | all | yes |
| Communications Officer | broadcast domain, no DA identity | yes |

"Woreda Officer" and "Senior DA" are titles, not roles: they get approval authority only
through a Supervisor assignment (HLD 3, 10.1). Roles are seeded by
`setup/install.py` on install and on every migrate.

## Assignment model

`DA RBAC Assignment`: `user`, `role`, `active`, `da_id`, `region_scope`, `zone_scope`,
`woreda_scope`, `effective_from`, `effective_to`, `assigned_by`, `notes`.

Validation: Supervisor needs a Woreda; Executive needs a Region; Development Agent needs
a DA-ID; a Woreda needs its Region; `effective_to >= effective_from`. Saving an active
grant adds the role to the User; revocation deactivates the row and closes the window
but never deletes it.

`region_scope`, `zone_scope` and `woreda_scope` are Links to `DA Region`, `DA Zone` and
`DA Woreda` (the geo masters, synced from Master Data by `geo_master_sync`). Zone is
optional; a Zone needs its Region.

## Scope rule: Frappe User Permissions on the geo masters

Geography scope is enforced **only** by Frappe User Permissions on `DA Region`, `DA Zone`,
`DA Woreda` and `DA Kebele`. Frappe applies a User Permission to every DocType with a Link
field to that master: `get_list`, `get_doc`, reports, list views and `/api/resource` all
return only the rows whose geo Links fall inside the user's permissions. A geo-scoped
DocType therefore carries Link fields to the geo masters (for example DA Visit, DA Task,
DA Farmer Reference, DA Kebele Assignment), stamped from authoritative data on insert.

### Where the User Permissions come from

They are generated, never edited by hand. Each sync service recomputes the user's set
from the source records and adds or removes rows to match
(`utils/user_permission_sync.reconcile`). It runs from the source DocType's controller on
save or delete, and daily from the scheduler (`hooks.py` `daily`), which starts a grant on
its start date and ends it the day after its end date.

| Source record | Service | User Permissions granted |
|---|---|---|
| `DA RBAC Assignment`, live (`active`, `effective_from` <= today <= `effective_to` or open) | `services/rbac_user_permissions.py` | `DA Region` / `DA Zone` / `DA Woreda` from `region_scope` / `zone_scope` / `woreda_scope`. Also the `Not Assigned` DA Kebele for a Development Agent with no Kebele, when `GRANT_NOT_ASSIGNED` is enabled (disabled today). |
| `DA Kebele Assignment` with `state` Effective and `effective_date` reached | `services/kebele_user_permissions.py` | `DA Kebele` for the assigned Kebele |
| `DA Hierarchy` node | `services/hierarchy_user_permissions.py` | `User` for the user and every user below their node, so a manager sees their team and a DA only themselves |

A user with several grants sees the union. A level with no User Permission is not
restricted at that level: a Region-only grant covers the whole Region. A user with no geo
User Permissions at all (for example an OAN Administrator with an unscoped grant) is not
restricted by geography; Administrator is never restricted.

### People scope: DA Hierarchy → User Permissions on `User`

Which **people** a user may see is the third row of the table above. `DA Hierarchy` is a
tree of users (NestedSet, `parent_da_hierarchy`, `lft` / `rgt`, root `All DA Hierarchy`).
`hierarchy_user_permissions` gives each user with a node a User Permission on `User`
(`apply_to_all_doctypes`) for themselves and for every user whose node is below theirs.
Frappe then restricts every DocType with a Link field to `User` (`DA Hierarchy.user`,
`DA Kebele Assignment.user`, `DA Profile Change Request.user`, ...) to those users. So a
manager sees their whole team, a DA only themselves, and moving a node in the tree moves
its subtree's visibility. The sync runs for the node's user and every user above its old
and new parent when a node is saved or deleted, and daily. A user with no node has no User
Permission on `User` and is not restricted by person. A user whose node is Inactive (from the
DA Registry record's `record_status`) has a User Permission for themselves only; the users above
them keep seeing them and their reports. `owner` is not a Link field, so a
domain that scopes by owner (Knowledge Base drafts) checks it against these User
Permissions itself.

### Using it in code

- Lists: permission-aware `frappe.get_list` (filters only narrow). `get_all`,
  `db.get_value` and `db.count` ignore User Permissions and are for trusted internal reads.
- One record or action: `utils.permissions.require_permission(doctype, ptype, doc=...)`,
  which wraps `frappe.has_permission` and writes the denial to the audit log.
- External registries cannot apply Frappe permissions: `services.utils.apply_geo_user_permissions`
  fills or checks the geo codes of a registry `filter_by` from the user's User Permissions
  and sends them as display names (GET /farmers, broadcast recipients).
- `utils.permissions.granted_areas()` returns the user's granted Region / Zone / Woreda
  codes as data (for `/me` and default filters); it restricts nothing.
- Caller-supplied Region / Zone / Woreda / Kebele values are filters, never authority.

Not to be added: `permission_query_conditions` / `has_permission` hooks for geography,
`ScopeContext` / `get_scope_context`, `require_roles`, `require_da_access`, or
`ignore_user_permissions` on geo Link fields. The earlier custom scope layer
(`get_scope_context`, `_officer_scope_clause`, registry-based `require_da_access`) was
removed in favour of this model.

Admin list endpoints clamp `limit` to 1..500 and `start` to >= 0 (`rbac_service.clamp_page`).

## Authentication

Login, refresh, logout and password reset come from the shared `oan_auth_service` app
(same as the Grievance service). Its JWT middleware protects two namespaces for us:

- `/api/v1/da-services/*` (REST routes declared with `@route` in `api/router.py`)
- `/api/method/da_services.*` (the RPC form of the same functions)

On each request the token's `sub` becomes the session user; Frappe then applies that
user's DocPerms and User Permissions. `GET /api/v1/auth/me` (auth app) includes our profile
under `data.profiles.da_services`; `GET /api/v1/da-services/me` returns the full profile with the
DA record and the permitted menu. Its `user.mobile_number` is the DA Registry number on the user's
DA Hierarchy node, else the account's own `mobile_no` (from IAM), else null.

Fayda sign-in and central OAN IAM are open decisions; the auth layer is isolated so
either can replace the interim login without touching the scope rule.

## Audit log

`DA Audit Event` is append-only (edits and deletes are refused in the controller, and no
role holds create/write/delete). `utils/audit.py` writes:

- `access.denied` for every refused `require_permission` call, with the reason
  (`missing permission`), the DocType, the record and the permission type.
- `rbac.assignment.created` / `updated` / `revoked` from the doctype controller, with a
  field-level diff.

Denials happen inside a request that is about to fail, and the API layer rolls that
transaction back. Denial rows are therefore queued on `frappe.local` and written by the
`after_request` hook in their own commit (`audit.flush`). Allowed actions are written in
the same transaction as the change. Each row carries user, roles at the time, source
(`api` / `system`), request id and timestamp (HLD 10.3).

## Frappe permission hooks

None for geography: `hooks.py` registers no `permission_query_conditions` or
`has_permission` for scope, because User Permissions already cover list views, reports and
`/api/resource`. A new geo-scoped DocType needs only Link fields to the geo masters and the
right DocPerms. A domain with a documented exception (for example Surveys) records it in
its own integration doc.

## Testing (FSD Appendix D)

Roles are verified by what they **cannot** do. `tests/test_rbac.py` and
`tests/test_api_auth.py` cover: Supervisor outside own Woreda, Executive outside own
Region, DA reading another DA, Communications Officer touching DA identity, expired
grant, Guest, token without any assignment. `tests/test_role_matrix.py` is the per-role negative matrix (one user per role; every
forbidden action in Appendix D that exists in the backend today, plus the positive case
so a test cannot pass by denying everyone). `tests/test_audit.py` covers denial and
assignment audit rows, immutability and the deferred write. The User Permission syncs are
covered by `tests/test_rbac_user_permissions.py` and `tests/test_kebele_user_permissions.py`,
and the registry filter by `tests/test_geo_user_permission_filter.py`.

## Open points

- Zone codes: confirm the master list and whether Zone is mandatory.
- Role names vs the approved OAN RBAC model.
- Mapping of these roles to OpenG2P groups and Woreda scoping in registry views (with Yash).
- User provisioning: Registry approval → Services user + assignment.
