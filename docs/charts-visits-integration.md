# Visits chart feeder (central dashboard)

DA Services exposes one Visit aggregate feeder that matches the Confluence **Dashboard APIs: how to use** contract used by Farmer / Crop / Livestock dashboard-apis. The central BFF calls this feeder; we do **not** rebuild the BFF envelope.

## Endpoint

| Method | Path | Body |
|--------|------|------|
| `GET` | `/api/v1/da-services/charts/visits` | **Raw JSON array** (no `{status,data}` envelope) |

Chart id for BFF mapping: **`visits`**.

Portal `GET /api/v1/da-services/dashboard/*` is unchanged (DA/Supervisor session JWT).

Health stays open: `GET /api/v1/da-services/health` (no token).

## Auth

The same as the A2C and Grievance chart APIs: a bearer token whose user may **read `DA Visit`**,
which the DocType's permissions give the role **`DA Dashboard Viewer`** (read only) among others. That role can
therefore also read visit records through the other DA APIs that read `DA Visit`, not only this chart.
No token is answered 401; a user without the permission, 403.

| Rule | Detail |
|------|--------|
| Who calls | A dashboard service account (`oan-reports-central`, `oan-dashboards`), not a DA or Supervisor |
| Grant | Keycloak client-credentials in the **staff** realm |
| Role | Client role `DA Dashboard Viewer` on the `application` client of the staff login option (`oan-client`) |
| Verification | `oan_auth_service`: the IAM of the login option whose issuer signed the token; its client roles become Frappe roles |

The client role has to exist in Keycloak and be granted to the service account; DA services creates only the
Frappe role of the same name. `oan_auth_service` maps one to the other by name at sign-in.

## Filters

| Param | Notes |
|-------|--------|
| `region`, `zone`, `woreda`, `kebele` | Empty / `all` = no filter |
| `from`, `to` | Inclusive calendar days on `scheduled_date`. Both omitted → **current month** |
| `da_id`, `visit_type`, `status` | Optional equality filters (`status` → `physical_status`) |
| `groupBy` | Omit → one KPI object. Else `visit_type` \| `woreda` \| `da_id` \| `month` |

Unknown params are ignored. `farmingType` / `recordState` are N/A (not required).

**Scope:** filter-only. Empty filters = all visits visible to the service account. No User Permissions / portal geography for this route.

## Row contract

Ungrouped (including zero matches — keeps BFF tiles stable):

```json
[{
  "planned": 12,
  "completed": 8,
  "missed": 1,
  "rescheduled": 2,
  "in_progress": 1,
  "cancelled": 0,
  "total": 24,
  "farmers_reached": 7
}]
```

Grouped with no matches → `[]`. Grouped rows also include the group key field (e.g. `"woreda": "ET04-W01"`).

Counting rules (same ideas as portal `dashboard_counts`):

- `planned` — statuses in Planned / Confirmed / In progress / Physical Visit Complete / Missed
- `completed` / `in_progress` / `cancelled` — exclusive status buckets
- `missed` — `physical_status == Missed` **OR** Check `is_missed` (superseded former Missed)
- `rescheduled` — visits with Check `is_reschedule` (not a `physical_status` value)
- `total` — all matching visits
- `farmers_reached` — distinct `farmer_id` values

Aggregates only — no PII, GPS, or visit ids.

## BFF handoff

1. Client role `DA Dashboard Viewer` granted to the caller's service account
2. BFF config: add DA Services base URL (today registries + a2c only)
3. Map `charts=visits` → `GET {da_base}/api/v1/da-services/charts/visits`
4. Forward geo / date query params

After wiring, `GET /api/charts?charts=visits` on the BFF should wrap our array in the usual envelope.

## Postman

`postman/Charts/` — client-credentials placeholders + token pre-request. Leave `charts_client_id` empty for local auth-off.
