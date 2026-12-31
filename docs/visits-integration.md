# Visits integration (DA Services)

Backend contract for plan / list / summary / detail / reschedule / cancel / start / submit /
attachments and the weekly activity report. Screen map: [api-da-screens.md](api-da-screens.md)
§2.6–2.8. Past-due **Planned** visits become **Missed** when an existing visit is saved
still as Planned (validate does not override start/complete/cancel/supersede) and via an
hourly scheduler job for rows that are not re-saved; new inserts keep Planned so a
just-planned past slot can still be started. There is no derived “overdue” planner status.

## Auth and scope

1. Login via `POST /api/v1/da-services/sso/login` with `username`, `password`,
   `key` and the `X-Client` header (an enabled DA Clients row such as `DA Web` or `DA App`, see [api-da-screens.md §1.2](api-da-screens.md#12-login)). Send `Authorization: Bearer <access_token>` on every visits call.
   Visits do not require `X-CSRF-Token` (native DocTypes, not staff registry).
2. `oan_auth_service` verifies the Bearer token and sets the session user.
3. **Access and row visibility** are Frappe DocType Role permissions + User
   Permissions via `frappe.get_list` / DocType `insert`. There are **no** custom
   DA Visit `permission_query_conditions` / `has_permission` hooks. Handlers and
   the visits service do **not** use `require_roles`, `ScopeContext`, or
   service-side permission/DA resolve helpers.

Optional list filters (`date` / `from`+`to`, `status`, `farmer_id`, `da_id`, `region`,
`zone`, `woreda`, `kebele`) only narrow the already-permitted set.

## `POST /visits` — plan (single or batch)

### Single (flat body)

Required from the frontend:

| Field | Notes |
| --- | --- |
| `user` | Frappe User Link for the assigned DA. **No** `ctx.user` / session fallback. `da_id` is `fetch_from: user.username`. |
| `farmer_id` | Farmer id |
| `farmer_name` | Farmer display name snapshot from the FE (required DocType field; no registry lookup) |
| `scheduled_date` | `YYYY-MM-DD`, site-local |
| `scheduled_time` | `HH:MM` or `HH:MM:SS`, site-local. An invalid time → 400. |
| `visit_type` | DA Visit Type (no default — omit → 400) |
| `duration_min` | Positive whole number of minutes (no default — omit / `0` → 400) |
| `plot_ref` | Farmer plot id the visit is for (used by the conflict check) |
| `region_code`, `zone_code`, `woreda_code`, `kebele_code` | DA Region / Zone / Woreda / Kebele codes forming one chain (the kebele must sit in that woreda, zone and region). Stored on `region` / `zone` / `woreda` / `kebele`. Checked with the shared `apply_geo_user_permissions`: a code outside the caller's User Permissions on that level → 403; missing, unknown or mismatched → 400. |
| `notify_farmer_sms` | **Required** boolean (`true` / `false`). Omit → 400. |

`scheduled_at`, `date` and `time` are no longer accepted. DA Visit stores the schedule as two
fields, `scheduled_date` (Date) and `scheduled_time` (Time).

When `notify_farmer_sms` is `true`, `farmer_mobile` is **required** (FE snapshot). After a
successful insert the service calls `queue_sms` in the create request; messaging owns
outbox dispatch (no DA delivery job). The HTTP request never blocks on gateway send.
SMS text:

`Dear Farmer, your DA {User.full_name} will visit you on {date} at {time}.`

Optional: `plot_name` (display name of the plot, stored as sent), `purpose`, `priority`
(`Low` / `Medium` / `High`; omitted → `null`, no default), `priority_reason`,
`location {lat,lng}`, `farmer_mobile` (required only when SMS is on), `advisory_qa[]`,
`client_op_id`, `da_id` (legacy/envelope only — row `da_id` always comes from
`user.username`).
Frappe sets document `owner` to the session user who creates the visit (no separate
`assigned_by` / `created_by_user` DocType fields).

Response: one serialized visit (`physical_status: Planned`), including
`notify_farmer_sms`, `farmer_mobile`, `scheduled_date`, `scheduled_time` (`HH:MM:SS`),
`plot_ref`, `plot_name`, `region` / `zone` / `woreda` / `kebele`, and `latitude` /
`longitude` (from `location_lat` / `location_lng`; both `null` when no location was
captured, i.e. the stored pair is `(0, 0)`). Idempotent on `client_op_id`.

### Plot conflict (HTTP 409)

A visit cannot be planned when another **open** visit (Planned, Confirmed or In progress)
exists for the **same `farmer_id` + same `plot_ref`** with **at least one overlapping
specialization** (derived from the visit type and the DA's specializations). A different
plot, a non-overlapping specialization, or a closed visit (Complete, Cancelled, Missed,
Superseded) does not block. Any DA counts — the check is not limited to the caller.

Single plan → **409**:

```json
{ "status": "error", "code": "DUPLICATE_ENTRY",
  "message": "A Crop Survey visit is already planned for plot PLOT-1 (Crop Production)." }
```

A follow-up visit created from a submitted outcome runs the same check; on a conflict the
follow-up Task is still created, the follow-up visit is skipped (logged in Error Log), and
the submit response carries the conflict in `follow_up_skipped`.

Open visits planned before `plot_ref` was required have no `plot_ref` and do not block a
new plan.

### Batch (same route)

Body:

```json
{
  "user": "<da-user@example.com>",
  "da_id": null,
  "visits": [
    {
      "farmer_id": "FR-…",
      "farmer_name": "Abebe Kebede",
      "scheduled_date": "2026-11-10",
      "scheduled_time": "09:00",
      "visit_type": "Crop Survey",
      "duration_min": 45,
      "plot_ref": "PLOT-1",
      "plot_name": "Near the river",
      "region_code": "ET04",
      "zone_code": "ET04-Z01",
      "woreda_code": "ET04-W01",
      "kebele_code": "ET04-W01-K03",
      "notify_farmer_sms": false,
      "purpose": "…",
      "client_op_id": "…"
    }
  ]
}
```

Rules:

- `visits` length **1–5**, unique non-empty `farmer_id`.
- Each item uses the same fields as single plan. Envelope `user` applies when an item
  omits `user`; still no session fallback.
- Server plans sequentially in one request. Partial success:
  `data = { created[], failed[{ status, error, code, request }], summary }`.
- `code` is `conflict` | `validation` | `error`. `failed[].request` echoes that item.
- HTTP **201** if any created; **400** if the envelope is invalid or zero created.
- There is no `/visits/batch` path.

A plot conflict (same farmer + plot + overlapping specialization, see above) fails only
that item with `code: "conflict"` (others may succeed).

## `GET /visits`

Query: `date` or `from`+`to`, `status`, `farmer_id`, `da_id`, `region`, `zone`,
`woreda`, `kebele`, `limit`, `start`. Meta: `{ total, limit, start }` (`total` is the
returned page length unless a cross-page total is added later).

Rows are ordered by `scheduled_date`, then `scheduled_time`. `date` / `from` / `to` filter
on `scheduled_date`. Each row carries `scheduled_date`, `scheduled_time`, `plot_ref`,
`plot_name`, `latitude` and `longitude` (same rules as plan).

Each list row includes derived `assigned_by` from document `owner`:
`"you"` when `owner` is the logged-in user, otherwise that user's `User.full_name`.
Raw `owner` is not returned. Plan / get detail responses do not include `assigned_by`;
detail `timeline[0].by` (Planned) uses the same `"you"` / full-name rule.

Derived on detail serialize: `ui_status`, `planner_status` (`scheduled` | `completed` only —
past Planned becomes Missed on validate / hourly job). List rows include Check `is_missed`
(same pattern as `is_reschedule`).

## `GET /visits/summary`

Same filter semantics as list, but date range query params are **`from_date`** / **`to_date`**
(not `from`/`to`). Optional: `date`, `status`, `farmer_id`, `da_id`, `region`, `zone`,
`woreda`, `kebele`. No pagination.

Permission-aware `get_list` aggregates (`COUNT` + `group_by physical_status`, plus
`is_reschedule = 1`, plus missed OR). Response `data`:

```json
{
  "total": 40,
  "planned": 12,
  "completed": 18,
  "missed": 5,
  "cancelled": 2,
  "rescheduled": 3,
  "in_progress": 1,
  "superseded": 3
}
```

- `planned` — open statuses Planned + Confirmed + In progress
- `completed` — Physical Visit Complete
- `missed` — `physical_status == Missed` **OR** Check `is_missed` (stamped when a Missed
  visit is rescheduled to Superseded; sets are disjoint by design)
- `rescheduled` — rows with Check `is_reschedule` (replacement visits), not a status
- `superseded` — old visits closed by a reschedule

## Other routes

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/visits/<id>` | Detail + `timeline[]` from visit timestamps |
| POST | `/visits/<id>/reschedule` | `{ scheduled_date, scheduled_time, reason }` (both required) — from Planned / Confirmed / Missed; new visit `is_reschedule=1` + `rescheduled_from`, copies plot and geo; old → **Superseded**; if old was Missed, old also gets `is_missed=1` |
| POST | `/visits/<id>/cancel` | `{ reason }` |
| POST | `/visits/<id>/start` | Check-in |
| POST | `/visits/<id>/submit` | Outcome. `next_action {type, note, date, time}`: for type `Task` or `Follow-up visit`, `date` and `time` (`HH:MM[:SS]`, site-local) are both required (no server default; missing or invalid → 400). The Task `due_at` and the follow-up visit's `scheduled_date` / `scheduled_time` use them. Stored as `next_action_date` / `next_action_time` (returned as `HH:MM:SS`). The rule is checked at submit only, so older visits saved without a time stay editable. Response adds `follow_up_skipped`: `null`, or `{conflicting_visit_id, conflicting_visit_type, conflicting_visit_status, blocked_specializations, plot_ref}` when the follow-up visit was skipped for a plot conflict (the Task is still created; submit stays 200). |
| POST | `/visits/<id>/attachments` | Multipart evidence → Garage `s3://` + `{id, name, file, view_url, …}` |
| GET | `/visits/<id>/attachments` | List evidence (`id` for view URL, `name` = file name, `file` = `s3://…`) |
| GET | `/visits/<id>/attachments/<attachment_id>/view` | Stream evidence from Garage (`?download=1` forces download) |
| GET | `/reports/activity` | Weekly report (`week`, optional `da_id`) |

### Evidence storage

Visit evidence is **Garage (S3) only** via `da_services.services.storage` and **DA Storage Settings**:

- *Use External S3 Storage* must be on and endpoint, bucket, region, and keys filled. Incomplete or off Settings fail closed (`ValidationError`) — there is no Frappe `File` fallback for new evidence.
- The child `file` field holds `s3://bucket/key`. Display `name` is derived from the object key (`evidence_file_name`); list/view never look up the File table.
- Clients open evidence through `view_url` (or the view route above). The API never returns Garage credentials or a browser-facing Garage URL.
- Accepted types: JPG/JPEG/PNG/WEBP, PDF, MP3 (voice notes).
- Max size: DA Storage Settings `da_evidence_max_mb` (default 10).

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/farmers/<farmer_id>/advisory` | A farmer's Advisory questions and answers (below) |
| GET | `/farmers/<farmer_id>/attachments` | All visit documents of a farmer, any scope (below) |
| GET | `/farmers/<farmer_id>/attachments/<attachment_id>/view` | Open one of those documents inline from Garage |

## `GET /farmers/<farmer_id>/advisory`

Farmer profile, Advisory tab. One row per question of the farmer's Advisory visits, newest
first, in the order the questions were saved:

```json
{ "question": "Which fertiliser for teff?", "answer": "",
  "creation": "2026-11-17 15:29:29.432267", "modified": "2026-11-18 10:02:11.120345" }
```

`creation` and `modified` are the Q&A row's own Frappe timestamps (a row takes the visit's
creation when it is first saved, and the visit's modified on every save of the visit).

Query: `limit` (default 50, max 500), `start`. Meta: `{ total, limit, start }` (`total` is
the returned page length). Every Advisory Q&A of the farmer is returned, whoever planned the
visit and whatever the caller's kebele or role: this endpoint applies no DA Visit Role DocPerm,
User Permissions or role check. Rows are found by the parent `DA Visit.farmer_id`. An Advisory
visit with no questions gives no row. A blank `farmer_id` is a validation error.
`GET /visits` does not carry the questions; `GET /visits/<id>` does (`advisory_qa[]`).

## `GET /farmers/<farmer_id>/attachments`

Farmer profile: **all** documents attached to any visit of this farmer — not only the
caller's visits, and not only visits in the caller's scope. This is the farmer-wide
evidence list; the per-visit list (`GET /visits/<id>/attachments`) stays visit-scoped.
Rows are newest first and carry the same fields as a visit attachment plus `visit_id`
and `farmer_id`. `file` is always an `s3://` Garage pointer; view streams via
`storage.read_bytes` (no Frappe File lookup):

```json
{ "id": "a1b2c3d4e5", "name": "plot.png", "file": "s3://bucket/key-plot.png", "kind": "Crop",
  "content_hash": "...", "captured_at": "2026-11-19T09:15:00", "gps": {"lat": 9.1, "lng": 37.5},
  "sync_state": "Accepted", "view_url": "/api/v1/da-services/visits/.../attachments/.../view",
  "visit_id": "DA-VIS-2026-0000001", "farmer_id": "FRM-000101" }
```

Query: `limit` (default 50, max 500), `start`. Meta: `{ total, limit, start }` (`total` is
the returned page length). Like Advisory, this endpoint applies no DA Visit Role DocPerm,
User Permissions or role check; rows are found by the parent `DA Visit.farmer_id`. A blank
`farmer_id` is a validation error; a farmer with no visit documents gives an empty list.

Open one inline: `GET /farmers/<farmer_id>/attachments/<attachment_id>/view` (`id` from the
list; the id must belong to a visit of this farmer, otherwise 404). Content-Disposition is
always `inline` — there is no download query. Bytes come from Garage only.

## Related

- Frontend sequence: [visits-frontend.md](visits-frontend.md)
- Postman: `postman/Visits/OAN-DA-Visits.postman_collection.json`
