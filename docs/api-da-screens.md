# DA Services API contract from the UI prototype

Source: `DA-registry-frontend` (Next.js 16, commit `7bd6a14`, local clone `C:\Users\shail\DA-registry-frontend`,
served on the staging URL `da-registry-development.oanstaging.com`). Read in full on 6 Oct 2026: `src/lib/rbac.ts`
(roles, navigation), every `src/features/*` types and mock data file, and the route components under
`src/app/(dashboard)/`. The prototype makes **zero network calls**: all data is mock constants, form drafts live
in `sessionStorage`, sign-in matches five demo accounts in the browser.

This document maps every screen a Development Agent can reach to the API it needs, the field names the
frontend already uses, the doctype behind it (names from `data-model.md`) and the owning system. Field names
below are the frontend's TypeScript names; the API returns `snake_case` versions of the same names unless a
column says otherwise.

Legend for **Source**: `ours` = DA Services doctype; `Registry` = DA Registry (OpenG2P, via adapter);
`Farmer Registry`, `Grievance`, `ODK`, `Agrilearn`, `Credit`, `Land Registry`, `SMS` = external systems;
`derived` = computed at read time; `device` = stays on the device.

## 1. Cross-cutting contracts

### 1.1 Roles, session and navigation

Frontend role enum (`lib/rbac.ts`): `DA | Supervisor | Executive | Admin | CommsOfficer`, with labels
"Development Agent", "Supervisor (Woreda)", "Executive (Regional)", "OAN / ATI Administrator",
"Communications Officer". Our Frappe roles map 1:1 (Development Agent, Supervisor, Executive, OAN
Administrator, Communications Officer). The auth store keeps `user {id, name, email}` plus one `role`.

`GET /api/v1/da-services/me` therefore needs, in addition to what it returns today:

| Field | Type | Why |
|---|---|---|
| `role` | one of the five codes above; with several roles, the first in `Admin`, `Executive`, `Supervisor`, `CommsOfficer`, `DA` | the frontend switches dashboards and nav on a single role |
| `agent.da_id`, `agent.full_name`, `agent.kebele`, `agent.woreda`, `agent.region`, `agent.phone`, `agent.specialisation`, `agent.education_tier`, `agent.joined_at`, `agent.farmer_count`, `agent.active_status` | from Registry projection | header, footer, My Teams, Assignments |
| `designation`, `designation_code` | DA Position name (e.g. `Development agent`) and code (e.g. `DEVELOPMENT_AGENT`) of the user's DA Hierarchy node; null without one | show the name, compare the code |
| `reports_to` | `{id, name, email, mobile_number}`, as `user`, of the person the user reports to: their parent DA Hierarchy node; null without a node or at the top | show who to contact |
| `menu` | list of nav hrefs | must use the frontend's hrefs (next table), not our current section names |

Frontend nav (`NAV_GROUPS`), DA items in bold:

| Group | href | Roles |
|---|---|---|
| | **/dashboard** | all |
| Farmer Management | **/farmers**, **/beneficiaries**, **/grievances** | DA, Supervisor (+Executive on /farmers, +Admin on the other two) |
| Agent Registry | **/my-teams** | every role (team by DA Hierarchy) |
| | /agents, /visits, /assignments, /approvals, /registry-sync | officers (Supervisor sees /visits and /assignments) |
| | **/feedback** | DA, Supervisor, Admin |
| Communication | **/knowledge**, **/broadcast** | all / DA, Comms, Admin |
| | /alerts | Comms, Admin, Supervisor |
| Performance | **/performance**, **/surveys** | DA, Supervisor, Executive (+ Admin on /surveys) |
| Administration | /admin/users, /admin/reports, /admin/settings | Admin (reports: officers) |

Approvals inbox (`/approvals`): `GET /approvals?status&reference_doctype&workflow_state&limit&start` lists the Open Frappe Workflow Actions of the caller's roles on documents they may read (User Permissions), and with `status=Completed` / `all` also the ones the caller completed (Administrator: every action) (Workflow Action fields, plus `owner_full_name`), for any doctype with a Workflow; the detail is `GET /approvals/{reference_doctype}/{reference_name}` (the document, the caller's available actions and its Workflow / remark history); Approve / Reject (one, or the checked ones) are `POST /approvals/action {update_action, reference_doctype, reference_name, remark}` and `POST /approvals/bulk_action {update_action, documents[], remark}` (Frappe `apply_workflow`) (see [workflow-actions-integration.md](workflow-actions-integration.md)).

Routes without a nav item that the DA still uses: `/farmers/new`, `/farmers/{id}`, `/farmers/{id}/services`,
`/visits` and `/visits/{id}` (planner, reached from the dashboard), `/visits/{id}/outcome`, `/assignments`
(tab on My Farmers), `/sync`, `/profile`, `/knowledge/{id}`, `/surveys/{id}`.

**Finding:** every nav item is tagged `part: 1` in the prototype and nothing is tagged `part: 2`, although
visits, performance, leave, surveys, feedback and sync are Part 2 (DA Services) functions. The tag only
disables items in the UI, but the frontend team should know these screens call DA Services, not the Registry.

### 1.2 Login

The prototype matches `DEMO_ACCOUNTS` in the browser. Real flow:
`POST /api/v1/da-services/sso/login` with `username`, `password`, `key` (IAM login key) and the
`X-Client` header →
`access_token` (+ `csrf_token` for staff/registry routes) →
`GET /api/v1/da-services/me` (or auth whoami with `profiles.da_services`).
Logout clears drafts client-side. Fayda sign-in is not in the prototype.

`X-Client` names the app and is required. Its value must match an **enabled DA Clients** row (Desk →
DA Settings → DA Clients; case and surrounding spaces are ignored). Every site starts with two rows
(patch `create_default_da_clients`, also run on install); admins can add, disable or change them
without a code change:

| DA Clients row | Restrict to Development Agents | Who can log in |
|----------------|--------------------------------|----------------|
| `DA Web` (the portal, in any browser, desktop or mobile) | no | anyone the IAM lets in |
| `DA App` (the mobile app's native build) | yes | only a user whose DA Hierarchy designation is an active DA Position with **Is Development Agent** ticked |

- Missing header, or one that matches no enabled row → 400 `VALIDATION_ERROR` "Unauthorized
  Application", before Keycloak is called.
- A restricted client and any other user → 403 `ACCOUNT_NOT_ALLOWED` "This app is for Development
  Agents only. Please sign in through the web portal.", no tokens; the session the login opened is
  logged out and the refusal is audited (`sso_login`, denied).

The mobile app sends `DA App` from its native build only (`Platform.OS !== "web"`); its web build and
the portal send `DA Web`. The header is the app's own claim, not proof: it keeps non-DA users out of the
official app, it does not stop someone calling the API directly. The gateway's CORS allows `X-Client`
(`apisix/generate_apisix_config.py`, `EXTRA_CORS_HEADERS`).

Password reset ([password-reset-integration.md](password-reset-integration.md)). Each flow sends an OTP to
the user's mobile, and the new password is set in Keycloak:

| Screen | Call | Body |
|--------|------|------|
| Login → Forgot password | `POST /api/v1/da-services/password/forgot` | `username` |
| | `POST /api/v1/da-services/password/verify` | `username`, `otp`, `new_password` |
| Profile menu → Change password (Bearer) | `POST /api/v1/da-services/password/change` | `old_password`, `new_password` |
| | `POST /api/v1/da-services/password/change/verify` | `otp` |

### 1.3 Lists, filters, search, export

Every table (`DataTable`) filters and searches client-side over the whole mock array, and `FilterDropdown`
shows a **count per option** (e.g. "Teff (482)"). For real data the list endpoints take
`?q=&limit=&start=&sort=` plus one query param per filter column, and return:

```json
{"status": "success", "data": {"items": [...], "total": 1284,
  "facets": {"kebele": [{"value": "Bako 01", "count": 482}], "status": [...]}}}
```

Facets are computed over the user's scope, not the filtered page. CSV/XLSX export is done in the browser
(`lib/export.ts`) from the loaded rows; only the activity report needs a server-rendered PDF.

### 1.4 Dates, ids, offline

- API dates are ISO 8601 (`2026-09-14`, `2026-09-14T09:12:00+03:00`). The mock shows pre-formatted strings
  ("14 Sep 2026, 09:12"); the client formats.
- Ids the frontend expects to be opaque strings: `da_id` (mock `DA-OR-000341`), farmer id (mock slug
  `lelise-gudeta`, registry id `FR-88466` elsewhere), visit id (`v-1001`), ticket id, `ISS-2041`, `q-3301`.
- Every write a device can capture offline carries `client_op_id`; replays go through `POST /sync/operations`
  (§2.16). Drafts (farmer registration, issue, KPI entry, visit outcome) stay in `sessionStorage`; there is no
  server-side draft API and none is proposed.

### 1.5 Language

- The portal offers English and Amharic. The client sends the chosen one on every call as
  `Accept-Language: en` or `Accept-Language: am`; without the header, or with any other language, messages
  are English.
- Only the messages the backend writes (`message` of an error or success envelope) follow the header.
  Codes (`error.code`), field names and data values do not change.
- The Amharic texts are in `da_services/translations/am.csv` (English source, Amharic). A message that has
  no row there stays English.

## 2. Screens

### 2.1 Dashboard (`/dashboard`, DA view)

| Element | API | Source |
|---|---|---|
| Date range (Last 7/30/90 days, This quarter, This year, Custom) | `from`, `to` on the summary call | – |
| Tile Farm visits "4 of 6 planned" + bar; links to `/visits` | `GET /dashboard/summary?from&to` → `visits {completed, planned}` | ours: DA Visit |
| Tile Tasks "4 open · 3 done", chips `1 URGENT`, `2 DUE TODAY` | same → `tasks {open, done, urgent, due_today}` | ours: DA Task |
| Tile Sync status "All data synced · 5 min ago" | same → `sync {server_pending, failed, conflicts, last_received_at}`; the device merges its own queue count | ours + device |
| Today's Plan rows `{time, title, desc, status UPCOMING/DUE TODAY/…, href}` | `GET /dashboard/today?date=` → `items[] {kind visit/task/gathering, id, time, title, subtitle, status, href}`; row set from scoped `get_list` (DocPerm + User Permissions); no query `da_id` | ours: DA Visit + DA Gathering + DA Task |
| "View calendar" → `/visits/{id}` | link | – |
| Quick actions: Register Farmer, Submit Crop Report, Start Farm Visit, Sync Queue | links | – |
| Notifications bell | §2.19 | ours |
| "Search portal..." | `GET /search?q=` (farmers, visits, grievances, articles); phase 2 | ours |

### 2.1b Supervisor Programme Health (`/dashboard`, Supervisor view) — DA-373

Frontend `WoredaHealth` / `KebeleRow` (`features/dashboard/supervisor.ts`): heading `{woreda} - Programme Health`,
KPI tiles (farmers, active agents, avg data quality /100, open grievances), kebele table with Visit %, Last sync,
status (`On track` | `Watch` | `At risk`), search + advanced filters (Kebele / Status / Agents) and date range.

**Same route as the DA home:** `GET /dashboard/summary`. Role/scope come from the access token.

| Caller | Behaviour |
|---|---|
| Development Agent | `view: "agent"` — visits / tasks / sync (unchanged) |
| Supervisor / Admin, no `da_id` | `view: "woreda"` — woreda KPIs + kebele breakdown |
| Officer with `da_id` | `view: "agent"` for that DA (scope-checked) |

| Element | API | Source |
|---|---|---|
| Woreda heading + KPI tiles + kebele table | `GET /dashboard/summary?from&to[&woreda&kebele&status&agents&q&limit&start]` | ours: scope + geo masters + Farmer Reference + agents + DA Visit + Grievance client |
| Status thresholds | server: `visit_pct >= 80` On track · `60–79` Watch · `< 60` At risk (same as FE `statusFor`) | derived from visit completion in range |
| Avg data quality (interim) | `stats.data_quality` = round(mean of kebele `visit_pct`) | no dedicated quality DocType yet |
| Filters | `kebele`, `status`, `agents` (exact count), `q`; apply to **kebeles only**; stats stay full-woreda | – |
| Scope | `woreda=` is required for the woreda view; foreign kebele → 400 | – |

`GET /dashboard/today` stays DA/agent day plan only: visits, gatherings (Planned / Completed /
Cancelled), and tasks for `date` (default today) via scoped `get_list` (no query `da_id`).
Executive / Admin / Comms roll-up dashboards (`WOREDA_ROLLUPS`, `REGION_SUMMARY`, `ADMIN_STATS`, …)
remain out of scope here.

### 2.1c Geography breakdown (`/dashboard`) — codes-only area counts

Fixed UI tables (not Programme Health). Contract: [dashboard-comparison.md](dashboard-comparison.md).
FE sends required `level=woreda|kebele`; API returns geo **codes only** (client resolves names).
Scope: DocPerm + User Permissions via `frappe.get_list` on geography / hierarchy (page + COUNT;
no role→view branching). Page size is FE `limit` (route default 50). No visits/status/dates.

| `level` | Rows |
|---|---|
| `woreda` | `woreda`, `zone`, farmers, kebeles, agents, grievances |
| `kebele` | `kebele`, `woreda`, farmers, agents, grievances |

| Element | API | Source |
|---|---|---|
| Woreda / Kebele comparison table | `GET /dashboard/geography-breakdown?level=woreda\|kebele[&region&zone&woreda&search&sort_by&sort_order&limit&start]` | DA Kebele.farmer_count + DA Kebele.grievance_count (`get_list`; grievances = stored daily charts sync, not live), DA Hierarchy (`list_hierarchy_da_geo`) |

### 2.2 My Farmers (`/farmers`, tabs My Farmers · Visits · Assignments)

Frontend `Farmer`: `id, name, email, phone, avatar?, kebele, woreda, region, crop, landHa, registeredAt,
registeredTime, status (Verified | Pending | Flagged), statusReason?, totalPlots, visits, lastVisit`.
Filters: kebele, crop, status (`Verified, Pending, Enrolling, Inactive, Flagged`), education
(`None, Primary, Secondary, Tertiary`). Header shows `TOTAL_FARMERS`.

| Element | API | Source |
|---|---|---|
| Table + filters + facets + total | `GET /farmers?current_page&page_size&filter_by&search_text` → the registry's rows and page, unchanged; geo filters filled in or checked from User Permissions (see [da-farmer-registry.md](da-farmer-registry.md)) | Farmer Registry `search_in_a_register` |
| Status hover reason | `status_reason` | Farmer Registry (verification state) |
| Row → profile | `/farmers/{id}` | – |
| Assign Farmer (modal: Region, Zone, Woreda, Kebele, Agent, Farmer) | `POST /farmer-assignments {region, zone, woreda, kebele, da_id \| agent, farmer_id, farmer_name?}`; list `GET /farmer-assignments?region&zone&woreda&kebele&agent&da_id&farmer_id&search&limit&start` (see [farmer-assignments-integration.md](farmer-assignments-integration.md)) | ours: Farmer Assignment |
| Bulk "Add to segment" (shared with Beneficiaries) | §2.9 | ours |
| Export CSV | client | – |

**Finding:** two different farmer status vocabularies exist (`Farmer.status` has 3 values, the filter has 5).
The API returns the Farmer Registry's own state and the UI maps it.

### 2.3 Farmer profile (`/farmers/{id}`, tabs Overview · Holdings · Crop history · Visit history · Documents · Advisory)

| Element | Frontend type | API | Source |
|---|---|---|---|
| Header + stats | `Farmer` | `GET /farmers/{id}` | Farmer Registry via projection |
| Holdings | `Plot {code, crop, areaHa, soil, zone, lat, lng, tenure}` | `GET /farmers/{id}/plots` | Farmer Registry (Land Registry later) |
| Crop history | Crop Sown rows (`source` split); GPS in section/tabs when staff returns it | `GET /farmers/{id}/crops?source=submission\|register` (required; one staff search each); `?submission_id=` for one draft; `?internal_record_id=&tab_id=` for one register tab (one `get_tab_records`); intake via `GET /crop-sown/intake-form?form=` (required). Staff host + CropSown `register_id` from DA Services Settings (`crop_registry_domain`, `crop_registry_form_register_id`) | Crop Sown staff |
| Visit history | `Visit {title, summary, date, time}` | `GET /visits?farmer_id=&status=Completed` | ours: DA Visit |
| Advisory (questions and answers) | one row per question `{question, answer, creation, modified}`, newest first | `GET /farmers/{id}/advisory?limit&start` (all of the farmer's Advisory Q&A, no permission filter; saved by `POST /visits`, answered by `POST /visits/{id}/submit`) | ours: DA Visit + `DA Visit Advisory QA` |
| Visit documents (all visits) | one row per document `{id, name, file s3://, visit_id, kind, captured_at, view_url}`, newest first; open inline from Garage | `GET /farmers/{id}/attachments?limit&start` (all visit evidence of the farmer, no visit scope filter) + `GET /farmers/{id}/attachments/{id}/view` | ours: DA Visit Attachment (Garage only) |
| Documents | Upstream farmer-document rows as sent `{attachment, ticket_number, file_name, mime_type, size_bytes, document_type, scan_status, uploaded_on, view_url}` + open/download | `GET /farmers/{id}/documents?page&page_size&document_type&scan_status&from_date&to_date` → `{items, pagination}`; open via `GET /farmers/{id}/documents/{attachment}/view[?download=1]` (404 if not this farmer's document; not-Clean files unavailable, `view_url` null) | Grievance Service (documents across all grievances filed with this `farmer_id`, STG-530) |
| Advisory notes | `AdvisoryNote {date, author, text}`; Add note modal | `GET/POST /farmers/{id}/advisory-notes` | ours: new child of DA Farmer Link (`DA Advisory Note`, see §3) |
| Action strip: Plan visit | §2.6 | | |
| Action strip: Services | `/farmers/{id}/services` (§2.5) | | |
| Action strip: Raise grievance | §2.10 | | |
| Action strip: Request update `{field (phone/email/kebele/woreda/crop), current, new_value, reason, supporting[]}` | `POST /farmers/{id}/change-requests` → routed to Registry team | ours: `DA Farmer Change Request` (new, §3) → Farmer Registry |
| Action strip: Consent view/withdraw `{consent_id, reason (4 options)}`; consents `{counterparty, categories[], validTo, openTx}` | `GET /farmers/{id}/consents`, `POST /farmers/{id}/consents/{id}/withdraw` | Farmer Registry (consent master); we record actor DA-ID, time, reason |

### 2.4 Register farmer (`/farmers/new`, 5 steps, Save draft, Submit registration)

Exact form field names (`name=` attributes):

| Step | Fields | Options |
|---|---|---|
| 1 Personal details | `photo`, `firstName`*, `lastName`*, `mobile`, `email`, `dob`*, `gender`*, `idType`, `idNumber`, `language` | gender `male/female/other`; idType `national_id/kebele_id/passport/driving_license`; language `en/am/om/ti` |
| 2 Location and kebele | `region`*, `zone`*, `woreda`*, `kebele`*, `landmark`, `gps` ("lat, lng", device geolocation or typed) | cascading from `locationData.ts` |
| 3 ID and documents | `documents[] {type, fileName, description, file}`; PDF/JPG/PNG ≤ 5 MB | sample types "Fayda ID", "Household ID", land certificate |
| 4 Specialization & qualification | `educationTier`*, `specialization`*, `certificates[]` | tiers Certificate / Diploma / Bachelor's degree / Master's degree; 7 specialisations |
| 5 Review and submit | `confirmed` checkbox (consent text) | – |

| Element | API | Source |
|---|---|---|
| Reference lists (gender, id type, language, education tier, specialization, certificate type) | `GET /master/reference-values?type=` | ours: DA Reference Value |
| File uploads | `POST /files` (returns `file_url`, `content_hash`) | Frappe File |
| Submit | `POST /farmers` with the steps as nested objects + `client_op_id` → Farmer Registry create → `DA Farmer Link` (Automatic) → returns `{farmer_id, ticket_number, status}` | Farmer Registry + ours |
| Ticket number shown after submit (mock `AMHA-SD-OCT-12345`) | from the Farmer Registry response | Farmer Registry |
| Duplicate check | `GET /farmers/check-duplicate?phone=&id_number=` | Farmer Registry |

**Findings for the UI/Registry teams:** (a) step 4 (education tier, specialisation, certificates) is a DA
attribute set reused from the DA profile, not a farmer attribute; confirm whether the Farmer Registry has it.
(b) First/Last name + Gregorian DOB vs Shikha's Name/Father/Grandfather + Ethiopian-calendar birth
month/year: the Farmer Registry schema wins. (c) The consent text says "recorded in the master DA Registry";
for a farmer it should say Farmer Registry.

### 2.5 Farmer services (`/farmers/{id}/services`, tabs Credit · Marketplace)

| Element | Fields | API | Source |
|---|---|---|---|
| Active credit application | A2C loan list row fields as returned (`application_id`, `status`, `stage_label`, `loan_amount`, `bank`, `farmer_id`, …) | `GET /farmers/{id}/credit-applications` | A2C pass-through (DA-345); FE sends A2C `farmer_id` (`FR-…`); host = Settings `a2c_api_domain` |
| View credit application (full profile) | A2C full-profile payload as returned (`application_id`, `status`, `farmer_data`, farmland, supporting_documents, …) | `GET /farmers/{id}/credit-applications/{application_id}/full-profile` | A2C pass-through; `application_id` from list row |
| Lead credit info | A2C lead credit-info rows (`name`, `loan_amount`, `loan_type`, `purpose_message`, …) | `GET /farmers/{id}/leads/{lead_id}/credit-info` | A2C pass-through; `lead_id` from list row |
| New credit application | `product (Seasonal input loan / Livestock working capital / Irrigation equipment)`, `amount`, `tenure (6/12/18/24)`, `purpose`, `docs[]`; requires farmer Fayda `Verified` and active consent | `POST /farmers/{id}/credit-applications` (+ `client_op_id`, offline queue) | **not implemented** |
| Documents / Add note / Statement buttons | bank-mirrored record | `GET .../credit-applications/{ref}/documents` | **not implemented** |
| Marketplace: record a service payment `{service (6-item catalogue), category, provider, date, payee, amount, method (Mobile money / Bank transfer / Cash (receipted)), notes}` | `POST /farmers/{id}/service-payments` | ours: `DA Service Payment` (new, §3); gateway WIP, no funds move |

### 2.6 Plan a visit (modal; from profile, planner, priority list)

Frontend state: farmer search (`name, phone, kebele`, quick filters "Registered", "Input voucher redeemed this
season"), selected farmer card (`registryCode FR-xxxxx, kebele, crop + landHa, lastVisit`), `visitType`
(`Crop Survey | Livestock Survey | Services | Follow-up | Advisory`), Advisory Q&A rows `{question, answer}`,
`purpose`*, `date`*, `time`*, `duration (30/45/60/90 min)`, `location` (read-only, from parcel), `priority`
(`High — overdue by 4 days | Medium — due this week | Low — routine`), Save as draft / Plan visit.
Schedule mode (from the priority list) presets `reason`, `visitType`, `level`.

Batch (My Farmers grid, FE pending): select up to **5** farmers, fill schedule fields per farmer, one
`POST /visits` with `visits: [ {...}, ... ]`. Same route as single plan — no `/visits/batch`. Server runs
each item sequentially in that request and returns partial success so the DA can fix failed rows.

| Element | API | Source |
|---|---|---|
| Farmer search + chips | `GET /farmers?search_text=&page_size=10` → registry rows + `flags[]` (`registered`, `voucher_redeemed_season`) | ours projection; voucher flag external (**contract pending**) |
| Plan (single, legacy) | `POST /visits` flat body: `user` (required User Link), `client_op_id, farmer_id, farmer_name` (required FE snapshot), `notify_farmer_sms` (required bool), `farmer_mobile` (required when SMS true), required `scheduled_date, scheduled_time, visit_type, duration_min, plot_ref, region_code, zone_code, woreda_code, kebele_code` (no server defaults; geo codes must be one chain and inside the caller's geo User Permissions (outside → 403), stored on `region/zone/woreda/kebele`), optional `plot_name, purpose, priority (High/Medium/Low; omitted → null), priority_reason, location {lat,lng}`, `advisory_qa[] {question, answer}`, optional `da_id` (Supervisor). No session-user fallback. SMS via `queue_sms` in create request (messaging owns dispatch). → one visit `{name, physical_status: Planned, farmer_name, notify_farmer_sms, farmer_mobile, scheduled_date, scheduled_time, plot_ref, plot_name, latitude, longitude, …}` (`latitude`/`longitude` null when no location). Open visit on the same farmer + plot with an overlapping specialization → **409** `DUPLICATE_ENTRY` | ours: DA Visit (+ `DA Visit Advisory QA` child, §3) |
| Plan (single or batch list) | `POST /visits` body: `{ user?, da_id?, visits: [ { same fields as single plan per farmer }, … ] }` — length **1–5**, unique `farmer_id`, required `farmer_name` per item, per-item schedule allowed. `user` required per item or once on the envelope (not from session). Response `data`: `{ created: [visit…], failed: [ { status, error, code, request } ], summary: { total, created, failed } }`. `failed[].request` echoes that item as received; `code` is `conflict` \| `validation` \| `error`. HTTP **201** if any created; **400** if envelope invalid or zero created. When `visits` is present it is the list path. Row scope stays on Frappe hooks + User Permissions. | ours: loops `plan_visit` (one DA Visit per farmer) |
| Save as draft | device | device |
| "Planned offline" banner | idempotent on per-item `client_op_id` | ours |

### 2.7 Visits list (`/visits`, Supervisor nav item; DA reaches it from the dashboard tile)

Frontend `VisitRecord`: `id, date, time, agent, farmerId, farmerName, farmerEmail, farmerAvatar?, kebele,
purpose, status (Confirmed | Planned | Completed | Missed), plotRef, durationMin, assignedBy?`.
List `assignedBy` comes from document `owner`: `"you"` when the caller owns the visit, else
`User.full_name` of the owner. `VISIT_STATS`: `plannedThisWeek, completed, missed, onTimeRate`.
Filters: agent, kebele, status.
Purposes seen: Crop inspection, Input advisory, Pest follow-up, Registration, Harvest survey, Soil sampling,
Follow-up. Details modal shows `VisitTimelineEntry {label, by, when, done}` (Planned `by` uses the same
owner display rule). Reschedule modal:
`new_date, new_time, reason` (Farmer unavailable / Weather / road access / Agent schedule conflict / Inputs not
yet delivered / Other), farmer notified by SMS.

| Element | API | Source |
|---|---|---|
| Table + stats + facets | `GET /visits?region&zone&woreda&kebele&status&from&to&da_id&farmer_id&limit&start` → visit rows including derived `assigned_by`. Counts: `GET /visits/summary?region&zone&woreda&kebele&status&from_date&to_date&da_id&farmer_id` → `{total, planned, completed, missed, cancelled, rescheduled, in_progress, superseded}`. Row set from Role DocPerm + User Permissions; query args only narrow. Out-of-grant geography yields an empty page, not a service-layer 403 | ours: DA Visit |
| View details | `GET /visits/{id}` → record + `timeline[]` (from DA Visit status history) | ours |
| Reschedule | `POST /visits/{id}/reschedule {scheduled_date, scheduled_time, reason}` → new DA Visit with `is_reschedule`, `rescheduled_from`; old one **Superseded** (from Planned / Confirmed / Missed); if old was Missed, old also gets `is_missed` | ours |
| Supervisor plans a visit for a DA | `POST /visits` with `user` / `da_id` by a Supervisor; list shows that supervisor as `assigned_by` (full name) to other callers | ours |

### 2.8 Visit planner (`/visits/{id}`)

Frontend: `PLANNER_DAYS[] {label, dayOfMonth, isToday, visits[] {time, farmerName, kebele, status
scheduled/completed/overdue}}`, views Week / Day / Month, `PRIORITY_LIST[] {farmerId, name, issue, level
high/medium/low, visitType}`, `TODAYS_VISITS[] {farmerName, plannedArrival, state done/confirmed/tentative,
note, kebele, parcel, lat, lng}`, Start visit modal `{arrivedAt, gps {lat,lng,accuracy} | unavailable → parcel
location, farmerPresent}` → opens outcome form with `?started=&farmer=&gps=1`.

| Element | API | Source |
|---|---|---|
| Calendar | `GET /visits?from&to&da_id=me` → items with `scheduled_date`, `scheduled_time`, `farmer_name`, `kebele`, `planner_status` (derived: scheduled / completed). Past Planned becomes Missed via hourly job | ours |
| Priority list | `GET /farmers/priority?limit=10` → `{farmer_id, name, issue, level, visit_type, source}` | **derived** from open DA Tasks, pest/weather signals, grievances; **open:** alert source |
| Schedule from priority row | `POST /visits` with preset | ours |
| Today's visits with confirmation | `GET /visits?date=today` → `farmer_confirmation (Unknown/Confirmed/Tentative/Declined)`, `confirmation_note`, `parcel`, `lat`, `lng` | ours: DA Visit (**fields to add**) |
| Start visit (check-in) | `POST /visits/{id}/start {arrived_at, gps {lat, lng, accuracy_m} | null, farmer_present: true, client_op_id}` → `physical_status = In progress` | ours |
| View locations | same list, coordinates | ours |

### 2.9 Visit outcome and activity report (`/visits/{id}/outcome`)

Frontend `OutcomeValues`: `purpose, farmerResponse, observed, advice, inputs, nextAction` (all free text;
`nextAction` is "Follow-up visit · 12 Aug 2026"). Evidence rows `{title, badge VERIFIED / AGRILEARN · AUTO /
PENDING VERIFICATION, meta, file, url, isImage}` with upload/replace/view. `ACTIVITY_REPORT {weekLabel,
visitsCompleted "14 / 16", farmersReached, advisoriesIssued, issuesRaised, followUps}` and
`SUBMITTED_OUTCOMES[] {farmerName, kebele, purpose, summary, date}`; Activity Log link; Export Report.

| Element | API | Source |
|---|---|---|
| Header | `GET /visits/{id}` | ours |
| Save draft | device (`visit-outcome:{id}` draft key) | device |
| Submit visit report | `POST /visits/{id}/submit {purpose, farmer_response, observed, advice_given, inputs_actions, next_action {type: Follow-up visit / Task / None, note, date, time}, evidence[] file ids, client_op_id}` (`next_action.date` + `next_action.time` required for Task / Follow-up visit; no server default time) → `physical_status = Physical Visit Complete`; server creates the follow-up `DA Task` and, for a follow-up visit, a Planned `DA Visit`; response `follow_up_skipped` (conflict details or `null`) says when that visit was skipped for a plot conflict | ours |
| Evidence upload (geo-tagged) | `POST /visits/{id}/attachments` (multipart + `lat, lng, captured_at, content_hash, kind`; JPG/PNG/WEBP/PDF/MP3) → `{id, name, file s3://, view_url, …}` | ours: DA Visit Attachment (Garage only via DA Storage Settings) |
| Evidence list | `GET /visits/{id}/attachments` → same rows; also on `GET /visits/{id}` as `attachments[]` with `id` + `name` | ours |
| Open / download evidence | `GET /visits/{id}/attachments/{id}/view[?download=1]` → raw file | ours; Visit DocPerm; streams Garage bytes only |
| Weekly activity report | `GET /reports/activity?week=2026-W26` → `{visits_completed, visits_planned, farmers_reached, advisories_issued, issues_raised, follow_ups, outcomes[]}` | derived from DA Visit, DA Task, DA Grievance Link, DA Internal Issue |
| Export | `GET /reports/activity/export?week=&format=pdf|xlsx` | ours |

**Findings:** (a) `nextAction` is free text in the UI; the API splits it into type + date so the follow-up task
can be created. (b) The evidence list on this screen shows the DA's own certificates (mock reuse of
`EVIDENCE_DOCUMENTS`); visit evidence should be photos of the visit. (c) Mock dates "Jun 24, 2016" in the
submitted list are a mock bug (the data file says 2026).

### 2.Gatherings Plan a gathering (`/gatherings` — portal route TBD)

A DA plans a gathering for **1–20 farmers** (FE picker is kebele-scoped; server requires name snapshots; phone optional). Client location inputs are
**Venue** (`location.name`), optional `landmark` + lat/lng. Composed `address` + region/zone/woreda/kebele
are stamped read-only from the DA's Effective Kebele Assignment. Access mirrors Visits: Role DocPerm + User
Permissions; plan requires FE `user` (no session fallback). `notify_farmers_sms` is required
(true/false). When true, create writes SMS log rows and calls `queue_sms` in-request
(messaging owns dispatch; failures → Skipped, never block create). Farmers with a missing or
invalid phone are `Skipped` with no SMS log row and no SMS attempt.

| Element | API | Source |
|---|---|---|
| Plan | `POST /gatherings` body: `user` (required), `title`, `scheduled_date`, `scheduled_time`, `location {name, landmark?, lat?, lng?}`, `farmers[{farmer_id, farmer_name, phone?}]` (1–20; `farmer_id` + `farmer_name` required, `phone` optional), `notify_farmers_sms` (required bool), `client_op_id` → `{name, status: Planned, attendees[], sms_logs[], location}` (address + geo stamped) | ours: DA Gathering (+ Attendee, SMS Log children) |
| List | `GET /gatherings?date\|from&to&status&da_id&region&zone&woreda&kebele&limit&start`. Rows carry the Visit Planner keys `visit_type: Gathering`, `physical_status`, `ui_status`, `planner_status` (`scheduled` / `completed` / `overdue`) | ours |
| Detail | `GET /gatherings/{id}` | ours |
| Complete | `POST /gatherings/{id}/complete` → `status: Completed`, `completed_at` | ours |
| Cancel | `POST /gatherings/{id}/cancel {reason}` → `status: Cancelled` | ours |
| Farmer picker | `GET /farmers` (Farmer Registry search, geo filters from User Permissions) | Farmer Registry |

Contract docs: [gatherings-integration.md](gatherings-integration.md), [gatherings-frontend.md](gatherings-frontend.md).
Postman: `postman/Gatherings/`.

### 2.10 Grievances (`/grievances`)

Frontend `Grievance`: `ticketId, title, submitter, region, woreda, type, category (Inputs | Schemes | Payments |
Markets | Extension | Land), status (Pending Submit | Submitted | More Info Needed | Assigned | In Progress |
Under Review | Resolved | Rejected | Pending Submitter | Closed), priority (Low | Medium | High | Critical),
submittedAt, attachments, responses, raisedBy (DA | Farmer)`. Stat buckets: All / Pending / In Progress /
Under Review / Resolved / Rejected (`bucketOf`). Tabs by `raisedBy`: All / DA / Farmer. Filters: category,
status bucket, priority, region. Case detail `GrievanceCase {thread[] (submission | dept-response |
status-change | internal-note), submitter {name, kind, faydaId, kebele, channel, submittedOn}, sla
{consumedPct, submittedOn, dueOn}}`. Raise modal: `forWhom (farmer | me), farmer, category, subject (≥3),
description (≥10), attachments[]`; offline → "QUEUED — case ID assigned on sync".
**Contract change (STG-530):** all `/grievances` responses now carry the Grievance Service's field names as sent (`submitter_name`, `creation`, `attachment`, …) inside the DA envelope — FE maps from upstream names, not the former DA renames (`complainant_name`, `created_at`, `attachment_id`).

| Element | API | Source |
|---|---|---|
| Form options | `GET /grievances/options` → upstream types include `is_sensitive` (boolean) as sent; FE uses it for PIN-critical success UI | Grievance Service |
| List + stats + facets | `GET /grievances?…&farmer_id=&sort_by=&sort_order=` → upstream `{items, pagination}` as sent (each row carries `farmer_id`, null when not filed with one). `sort_by` / `sort_order` forwarded as sent; the Grievance Service accepts `sort_by` `creation` (default), `modified`, `ticket_number`, `status`, `sla_due_date`, `service_category`, `grievance_type`, `escalated` and `sort_order` `asc`/`desc` (default `desc`), and silently falls back to the default for anything else. Escalated grievances stay first unless `sort_by=escalated`; `sort_by=escalated&sort_order=asc` puts a newly raised grievance on top | Grievance Service via adapter (does the sorting); DA Grievance Link for raised_by / farmer link |
| Detail + thread + SLA | `GET /grievances/{ticket_id}` → upstream timeline envelope as sent, incl. `submitter {name, submitter_type, farmer_id, is_anonymous}` | Grievance Service |
| Raise | `POST /grievances` JSON **or** multipart with the same fields (`submitter_type` required, `farmer_id` + farmer's name as `submitter_name` when raised for a farmer; optional `contact_mobile`, `contact_email`) + optional `files`/`file` (JPG/PNG/PDF/MP3; `client_op_id` required with files, reused on retry) + optional `skip_duplicate_check` with a voice file (honoured by the Grievance Service only with an `audio/*` attachment) → upstream `data` as sent (201); sensitive types may include `status_pin` (show ticket + PIN like the portal; no pre-submit OTP; guest view is Grievance Service SMS/email, not DA) | Grievance Service via adapter; ours: local Settings limits (default 10 files/request, 10 MB/file) |
| Upload evidence (after filing) | `POST /grievances/{ticket_id}/attachments` multipart `files`, `document_type` → upstream rows as sent `[{attachment, file_name, mime_type, size_bytes, document_type, scan_status, scanned_at, creation, timeline_entry}]` | Grievance Service; ours: same local Settings limits |
| Evidence list in the detail | `GET /grievances/{ticket_id}/attachments` → the same upstream rows (id named `name`); `scan_status` Pending / Clean / Infected | Grievance Service |
| Open / download evidence | `GET /grievances/{ticket_id}/attachments/{attachment_id}/view[?download=1]` → the file | Grievance Service; ours: the attachment must be on that ticket |
| Farmer documents (profile Documents tab) | `GET /farmers/{farmer_id}/documents` → upstream `{items, pagination}` as sent; `GET /farmers/{farmer_id}/documents/{attachment}/view?page&page_size[&download=1]` → the file | Grievance Service; ours: the attachment must be on the passed page of that farmer's documents (same `page`/`page_size` as the list call; no scan across pages) |
| Service status banner | `GET /grievances/sync-status` | ours |
| Retry failed push | `POST /grievances/sync/retry` | ours |

**Finding:** the prototype also contains `GrievanceResponsePanel`, `DeferSlaModal` (nodal officers, 30-day
max) and `GrievanceCaseSidebar` with officer/department pickers. Those are case-handling actions that belong
to the Grievance Service UI, not to DA Services (FSD: triage, response, closure happen there). The DA role
must not see them; confirm with the UI team which roles do.

### 2.11 Beneficiaries (`/beneficiaries`)

Frontend `Segment {id, name, rule, scheme, members, tone, icon}` (rules edited by Supervisor/Admin only),
`Beneficiary {id, name, avatar?, kebele, crop, segmentId, status (Enrolled | Pending verification | Removed),
linkedAt}`; actions `link(farmerIds[], segmentId)` → `{added[], skipped[]}`, `remove(id)`.

| Element | API | Source |
|---|---|---|
| Segment cards | `GET /beneficiaries/segments` → `{code, title, rule, scheme, members}` | ours: DA Beneficiary Segment |
| Table + filters (farmer, kebele, crop, segment, status) | `GET /beneficiaries?segment&status&kebele&crop&q` | ours: DA Beneficiary Classification + farmer projection |
| Link farmers | `POST /beneficiaries/link {farmer_ids[], segment, reason?, evidence[]}` → `{added[], skipped[]}`; rows start `Pending verification` (`review_state = Pending`) | ours |
| Remove | `POST /beneficiaries/{id}/remove {removal_note}` (required; sets `previously_removed`) | ours |
| Rule editing | `PATCH /beneficiaries/segments/{code}` (Supervisor/Admin) | ours |

**Built so far** (Model Farmers > Packages): `GET` / `POST /beneficiary-segments` and
`PATCH /beneficiary-segments/{id}` on the `Beneficiary Segment` DocType, and adding farmers with the
segment's eligibility criteria confirmed (`POST /farmer-beneficiaries`). A segment gives its criteria as text or
as one criteria document (multipart `file` on `POST` / `PATCH`, `criteria_document_name` on every row), opened with
`GET /documents/{segment id}?registry=da-services`. Contract:
[beneficiary-integration.md](beneficiary-integration.md).

### 2.12 My Teams (`/my-teams`)

| Element | API | Source |
|---|---|---|
| Supervisor card `{name, title, woreda, phone, email}` | `GET /my-team` → `supervisor` | Registry (Woreda supervisor) + our RBAC assignment |
| Team table: `fullName, daId, kebele, specialisation, educationTier, farmerCount, activeStatus, phone, joinedAt` (same Woreda, not Separated, me first) | same → `members[]` | Registry projection (DA Agent Reference) |
| Today's attendance per team member | `GET /agents/my-team` → each agent's `check_in` / `check_out` (`HH:MM:SS` or `null`; first Punch In / last Punch Out of the site day, joined on the agent's `user`) | ours: DA Attendance Punch |
| Farmers per team member | `GET /agents/my-team` → each agent's `farmer_count` (the `farmer_count` of the agent's DA Hierarchy node, joined on `user`; `null` with no node or no bound User) | ours: DA Hierarchy, set daily from the Farmer Registry |
| Team grid (every role): `da_id, full_name, fayda_id, specialisation, phone, position, region / zone / woreda / kebele` (+ `_name`), `farmer_count` — Admin: every DA (`team` = `all`); Supervisor: the DAs in their Woreda (`woreda`); a manager: their reports (`reports`); a DA: the DAs under their supervisor, the DA included (`peers`; `self` with no supervisor) | `GET /agents/my-team` → `agents[]` | ours: DA Hierarchy only, for every role (no Registry call). A DA = an Active node with a user and a `designation` whose DA Position is active and has **Is Development Agent** ticked (set in Desk; none → an empty list). An Inactive caller gets `team` = `none`. `da_id` = the node's DA-ID (`User.username`); `fayda_id`, `specialisation` (a DA_SPECIALISATION code) and `phone` (`mobile_number`) = the node's DA Record fields, filled from the DA Registry record by the User sync (`services/da_registry_assignment_sync.py`); `position` = the node's `designation`; area names from the geo masters; `fayda_status` is not on the node (`null`); `farmer_count` as above |
| DA list with filters (any screen that picks DAs) | `POST /da-agents` `{region: [], zone: [], woreda: [], kebele: [], specialisation: [], user: [], da_id: [], search, status, limit, start, include_attendance}` → `data[]` with `meta {count, limit, start, total}`. Each filter is a list of values (`"region": ["ET04", "ET05"]`; a single string is one value), matched exactly; `search` = part of the DA-ID or full name; `status` = `Active` (default), `Inactive` or `all` (the node's status from the DA Registry record's `record_status`; anything else → 400); `limit` default 50, at most 500; `include_attendance: true` adds `check_in` / `check_out` per row (first Punch In / last Punch Out of today on DA Attendance Punch, joined on `user`; `HH:MM:SS` or `null`), as `/agents/my-team`. Row: `name, user, full_name, da_id, designation, region, zone, woreda, kebele, specialisation, fayda_id, mobile_number, farmer_count, parent_da_hierarchy, is_group, status, reports_to`, ordered by full name | ours: DA Hierarchy via `frappe.get_list` (DocPerm and User Permissions), the root `All DA Hierarchy` left out; only Development Agents: a `designation` whose DA Position is active and has **Is Development Agent** ticked (none → an empty list); no Registry call |

Read-only; no row links. Requires the Registry projection to carry `phone`, `specialisation`, `joined_at`,
`farmer_count` (added to `DAReference` in DA-197; mock values until the registry contract lands).

### 2.13 Internal Feedback (`/feedback`, tabs Report an issue · Issue queue)

DA side (`Issue`): `id (ISS-2041), subject, description, category (Operational | Equipment / supplies |
Payment / incentive | Safety | Data / system | HR), severity (Low | Medium | High), relatedTo?, status (Queued
(offline) | Submitted | New | In Review | Assigned | In Progress | Resolved | Closed), submittedLabel, note`.
`NewIssueInput {category, severity, subject, description, relatedTo?}` + attachments; `RELATED_OPTIONS` mix
kebele / farmer / visit / none. Supervisor queue (`QueueIssue`): `ref, subject, category, severity, reporter,
woreda, assignee, slaDue, slaBreached, status (+ Needs more info, Reopened, Rejected), history[] {at, text}`;
actions Assign (`assignee`, note optional), Request info (note), Resolve (note), Reopen (note); stats Open /
Unassigned / Breaching SLA / Resolved (30d).

| Element | API | Source |
|---|---|---|
| My issues | `GET /issues?mine=1&status=` | ours: DA Internal Issue |
| Submit | `POST /issues {category, severity, subject, description, related {type: Kebele/Farmer/Visit/None, id}, attachments[], client_op_id}` | ours |
| Supervisor queue + stats + facets | `GET /issues?woreda=&status&severity&category&assignee&q` | ours (scope: own Woreda) |
| Actions | `POST /issues/{id}/assign {assignee, note}`, `/request-info {note}`, `/resolve {note}`, `/reopen {note}` | ours; reporter notified (SMS/app) |
| Assignee list | `GET /issues/assignees` (Supervisor, desks) | ours: DA Reference Value |

### 2.14 Knowledge Base (`/knowledge-base/...`) and Broadcast (`/broadcast`)

Backend contract: [knowledge-base-integration.md](knowledge-base-integration.md). Postman: `postman/DA-Services/`.

`Article {name, title, category (KB Category category_id), summary, languages[], status, send_count, audience_scopes[], owner, owner_full_name, creation, modified, modified_by, modified_by_full_name}`;
`KnowledgeVideo {name, title, category (category_id), youtube_url, status, audience_scopes[], owner, owner_full_name, creation, modified, modified_by, modified_by_full_name}`;
`KB Category {category_id (KB-CAT-#####), category_name (unique label), category_name_am, color, sort_order, enabled}`.

Broadcast (prototype / later): `Signal`, `Dispatch` — audiences include "My linked farmers" and kebele groups.

| Element | API | Source |
|---|---|---|
| Categories (tabs) | `GET /knowledge-base/categories?enabled=` → rows with `category_id` + `enabled` (optional filter); `POST /knowledge-base/categories` (`category_name` required; optional `enabled`); `PATCH /knowledge-base/categories/{category_id}` | ours: KB Category |
| Articles | `GET/POST /knowledge-base/articles`, `GET/PATCH /knowledge-base/articles/{id}` (`category` = `category_id`) | ours: KB Article |
| Videos | `GET/POST /knowledge-base/videos`, `GET/PATCH /knowledge-base/videos/{id}` | ours: KB Video |
| Send to farmers (live) | `POST /knowledge-base/articles/{id}/send-to-farmers {message, language, channels[], region, zone, woreda, kebele}` → 201 `{send_request_id, article, language, channels[], region, zone, woreda, kebele, delivery_status: "Queued"}`. Saves a KB Send Request; background jobs write one KB Send Log row per farmer of `GET /farmers` in the area and queue their SMS. **Message**: required, must fit **one SMS part** (160 characters, or 70 with Amharic text), so the modal's counter must cap there, not at 459. **Channels**: must include `sms`; `telegram` is recorded but not sent yet. **Language**: one of the article's versions (default its first). **Area**: as the broadcast send (lowest code wins, parents optional but must match, unknown code 400, outside the sender's User Permissions 403). Only a Published article; `send_count` becomes the number of farmers it was sent to. See [knowledge-base-integration.md](knowledge-base-integration.md#send-to-farmers). | ours: KB Send Request + KB Send Log → OAN Messaging |
| Dispatch history + delivery | `GET /broadcasts?source&audience&channel`, `GET /broadcasts/{id}` | ours + gateway callbacks |
| Create a broadcast (live) | `POST /notifications/broadcast` (JSON or multipart) `{title, body, href, source, region, zone, woreda, kebele, recipient_group, channels[]}` → `{broadcast_id, region, zone, woreda, kebele, recipients, approval_status, delivery_status, can_send, evidence}`. **DA-only** creators get `approval_status=Pending` and empty `delivery_status` (no jobs yet). **Comms / Admin / Supervisor** create as `Approved` + `Queued` and jobs start immediately. Multipart may include `file` / `files` evidence (at most 5) → Garage; form `channels` as JSON list / repeated keys / comma-separated. Open evidence with `GET /documents/{document_id}?registry=da-services`. Approve/Reject: `POST /approvals/action` (Supervisor-only site Workflow; see [workflow-actions-integration.md](workflow-actions-integration.md)). Send after Approve: `POST /notifications/broadcast/{broadcast_id}/send` (owner, respective Supervisor, or Admin). Full contract: [broadcast-integration.md](broadcast-integration.md). | ours: DA Broadcast + Approvals + DA Notification |
| Send an approved broadcast | `POST /notifications/broadcast/{broadcast_id}/send` → same create response shape with `delivery_status=Queued`, `can_send=false`. Owner, respective Supervisor, or Admin; requires `Approved` and empty delivery (duplicate Send → 400). Supervisor/Admin Send notifies owner (`broadcast_live`). Then Job 1 (logs) + Job 2 (SMS) as before. | ours: DA Broadcast |
| Broadcast list (live, every role) | `GET /broadcasts?limit&start` → rows `{id, broadcast_id, title, body, href, source, region, zone, woreda, kebele, recipient_group, channels[], recipients, approval_status, delivery_status, can_send, sent_by_me, at, evidence[]}`, meta `{total, limit, start}`. `can_send` is true when the caller may Send an Approved row not yet sent (owner / respective Supervisor / Admin). | ours: DA Broadcast |
| Signals inbox (Comms/Admin/Supervisor) | `GET /signals`, `POST /signals/{id}/dismiss`, `POST /signals/{id}/dispatch` | ours + external feeds (NMA weather, plant health, Grievance) |

**Finding:** FSD gives broadcast to the Communications Officer. The prototype lets a DA dispatch to "My linked
farmers" and kebele groups. Allow it only for the DA's own linked farmers, with the article's approved snippet;
free-text broadcast stays with Comms/Admin. Category write (create/update) is Admin / Comms / System Manager per KB Category DocPerm.

### 2.15 Performance (`/performance`, `/performance/kpi-entry`)

DA view: `PERFORMANCE_STATS` keys `visits ("12", "Target: 10 visits"), farmers, registrations, tasks ("27 / 31"),
grievances, response ("1.8 d"), satisfaction ("4.6 / 5", "From 62 surveys"), fieldDays`; `QUARTERS`; `Goal {id,
title, target, due, progress 0–100, status (On track | Needs attention | At risk)}`; `FARMER_SATISFACTION
{score, outOf, note}`; `UPCOMING_REVIEWS[] {id, title, detail}`; `SUPERVISOR_FEEDBACK` text.
Supervisor view: `SUPERVISOR_PERFORMANCE_STATS` (agents, active today, visits week, pending reviews,
training %), `PERFORMANCE_TIERS` T1–T4 with editable `TierThresholds`, `AgentPerformanceRow {daId, name,
kebele, visits, quality %, training %, status (On track | Needs support | Check in), tier}`, KPI entry
`ManualForm {period, woreda, agent, kebele, visits, farmerCases, needs, supportActions, reviews, training,
quality, notes}` (required: period, woreda, agent, kebele, visits, farmerCases, training, quality) or bulk
xlsx/csv with `TEMPLATE_HEADERS`.

| Element | API | Source |
|---|---|---|
| My stats for a quarter | `GET /performance/me?period=2026-Q3` → `stats {visits {value, target}, farmers, registrations, tasks {done, total}, grievances {resolved, open}, response_days, satisfaction {score, out_of, surveys}, field_days}` | derived: DA Visit, DA Task, DA Grievance Link, survey responses, KPI records |
| Goals | `GET /performance/me/goals`, Supervisor `POST /performance/goals` | ours: DA Goal (data-model 6.4) |
| Satisfaction, upcoming reviews, supervisor feedback | same `/performance/me` → `satisfaction`, `reviews[]`, `feedback` | ours: DA Performance Review |
| Woreda registry + tiers | `GET /performance/agents?period&kebele&status&tier&q`, `GET /performance/tiers`, `PATCH /performance/tiers` (Admin) | ours: DA KPI Record + tier engine |
| KPI entry manual | `POST /performance/kpi-records {period, da_id, kebele, visits, farmer_cases, needs, support_actions, reviews, training_pct, quality_pct, notes}` | ours |
| KPI bulk import | `POST /performance/kpi-records/import` (xlsx/csv ≤ 5 MB) → per-row result; template `GET /performance/kpi-records/template` | ours |

### 2.16 Surveys (`/surveys`, `/surveys/{id}`)

Backend contract: [surveys-integration.md](surveys-integration.md). Frontend wire-up: [surveys-frontend.md](surveys-frontend.md). Postman: `postman/Surveys/`.

`SurveyTask {id, name, templateVersion, type (Satisfaction | Service quality | Needs assessment), window {open,
close}, languages[], targetFarmers, collected, queued, status (Open | Closing soon | Closed), estMinutes,
assignmentMode (Woreda | Selected), assignedUsers[], assignedDaIds[], parameters[], answered[] farmer ids (a response, consent not declined), declined[] farmer ids (declined consent); a farmer in either cannot respond again (409)}`; `Parameter {id, order,
prompt, type (consent | auto | lookup | rating | single | multi | text), required, options?, helper?, prefill?
(Farmer Registry | DA assignment), translations? {Amharic?, Afaan Oromoo?}, condition? {parameterId, equals}}`.
Capture: pick farmer (one response per farmer per survey), consent first (declined ends the response), then submit
directly → `Synced | Queued`. Only `Queued` and `Synced` are client-settable; `Draft` is rejected with 400.
`Declined` is forced when consent is declined, and `Rejected` / `Conflict` are server-only. Supervisor/Admin create
template `TemplateInput {name, type, open, close, languages[], targetFarmers, questions[] {prompt, type, options,
required, translations?}, assignmentMode?, assignedUsers?, woreda?, region?, zone?, client_op_id?}`.
The Woreda is resolved from `DA Woreda`, its Zone/Region are derived, and the target is checked
against the creator's live RBAC assignment; supplied Region/Zone are consistency checks only. Deployments are
Woreda-wide by default; `Selected` opens assignment marker Tasks for the listed User Links (FE supplies `assignedUsers`).

| Element | API | Source |
|---|---|---|
| Assigned surveys | `GET /surveys?status&type&language&woreda&q` → tasks with my `collected`, `queued`, `answered[]`; scope is DocPerm + User Permissions | ours: DA Survey Template + DA Survey Response (data-model §7) |
| Capture | `GET /surveys/{id}` (parameters); `POST /surveys/{id}/responses {farmer_id, da_id?, consent: granted/declined, answers {param_id: value}, started_at, completed_at, sync_state?, client_op_id}`. `da_id` is required when a Supervisor or Admin collects on behalf of a DA. Farmer must be in the collector DA's assigned Kebele and the survey Woreda: unknown → 404, out of scope → 403, duplicate farmer/template → 409 (across all DAs). Before `window_open` / after close, invalid timestamps, or an invalid client `sync_state` (including `Draft`) → 400. Response stores the farmer's location, not the DA's | ours |
| Create template | `POST /surveys/templates` (Supervisor/Admin) → publishes an Open survey into the authoritative Woreda. The Woreda → Zone → Region hierarchy is resolved from master data; forged, unknown, inactive or mismatched areas are rejected and the target must be inside the caller's active assignment. `assignmentMode=Selected` requires non-empty `assignedUsers` (Frappe User Links from FE) | ours |
| Template list / detail | `GET /surveys/templates?status&type&woreda&q`, `GET /surveys/templates/{id}` (Supervisor/Admin/Executive). Search and derived status filters apply before pagination; `meta.total` is the filtered count and `Closed` includes expired Open templates | ours |
| Patch template | `PATCH /surveys/templates/{id}` — window, targetFarmers, languages, status Closed, assignmentMode/assignedUsers; question edits with no collected responses update the template and bump its version, while edits after responses exist create a new template version with the submitted questions and zero responses (original template/questions/responses unchanged); invalid questions → 400 | ours |
| Responses list | `GET /surveys/{id}/responses?farmer_id&da_id&region&zone&woreda&kebele` — DA own rows; a DA + Supervisor/Executive with a **live** officer assignment uses the officer scope. An expired officer grant falls back to DA rows. Explicit area/DA selections are validated; unauthorized values are 403, not silently ignored | ours |
| Excel export | `GET /surveys/{id}/responses/export` → complete XLSX download (all base columns + every parameter; Supervisor/Executive/Admin with a live assignment, survey in scope) | ours |
| Results | `GET /surveys/{id}/results` — counts, rating averages, choice histograms (basic; Part 2 analytics later) | ours |

### 2.17 Sync queue (`/sync`)

`QueueItem {id, entity (Farmer update | Visit outcome | Survey response | Grievance | Internal issue |
Certificate upload | Plot boundary | Credit application), ref, capturedAt, size, status (Awaiting sync | Syncing
| Synced | Failed | Conflict | Resolved — kept mine | Resolved — kept server | Resolved — merged), detail?,
conflicts[] {field, device, server}, version {base, server}}`. Actions: Sync now, Retry (Failed), Needs you —
resolve (Conflict) with per-field Merge choices; merged records flagged for supervisor spot-check.

| Element | API | Source |
|---|---|---|
| Sync now | `POST /sync/operations` batch of `{client_op_id, entity_type, operation, payload, base_version, captured_at, device_id, payload_hash}` → per op `{state Accepted/Rejected/Conflict, entity_name, conflict_id, message}` | ours: DA Device Sync Operation |
| Large attachments | `POST /sync/attachments` (chunked, `content_hash`) | ours |
| Conflict detail | `GET /sync/conflicts/{id}` → `field_diffs[] {field, device, server}`, `base_version`, `server_version` | ours: DA Sync Conflict |
| Resolve | `POST /sync/conflicts/{id}/resolve {resolution: Keep mine / Keep server / Merge, merged_fields {field: device/server}}` → applies to owner system (e.g. Farmer Registry) and sets `flag_for_supervisor` on Merge | ours → owner |
| Retry failed external push | `POST /sync/operations/{client_op_id}/retry` | ours → Grievance / Credit |
| Server view, tiles | `GET /sync/status`, `GET /sync/operations?state&entity_type` | ours |
| Awaiting count, device storage | device | device |

Entity → owner: Farmer update → Farmer Registry; Visit outcome, Internal issue, Certificate upload → ours;
Survey response → ours (+ ODK when the survey is an ODK form); Grievance → Grievance Service; Credit
application → Credit service (**no contract**); Plot boundary → Land Registry (**no contract**, held as evidence).

### 2.18 Profile (`/profile`)

Coded fields of a DA record (`salutation`, `gender`, `marital_status`, `education_tier`, `specialisation`, `position`, `qualifications[].education_level`, `family_members[].relationship`) are Master Data codes in every answer below and in `GET /me`, `GET /agents`, `GET /agents/my-team` and `GET /experts`. The screen reads each list with `GET /get_master_data?data_type=attribute&field_name=<LIST>`, caches it for a day and shows the code when a list cannot be read (`docs/da-registry-integration.md`, Codes and labels).

`AGENT_PROFILE {name, role, agentId, location, email, phone, joinedOn, status}`; `AGENT_STATS {yearsOfService,
serviceSince, kebelesAssigned, kebeles, certifications, certificationsPending}`; `LEARNING_SUMMARY {completed,
assigned, certificationsCurrent, note, agrilearnUrl}` (read-only from Agrilearn). Demographics: locked
(`firstName, lastName, dob, gender, idType, idNumber`, "verified via Fayda"), editable PCR scalars
(`mobile`, `telegram`, `email`, `marital_status`, `specialisation`) plus list/file sections; geo /
`reports_to` are assignment-owned. Dependents `{name, relationship (Spouse |
Son | Daughter | Parent | Sibling | Other), dateOfBirth, status (Verified | Pending approval)}`. Certificates
`{title, status (verified | auto | pending), issuer, fileMeta, url}`; upload `{source external/agrilearn, file,
name, organisation, type (Professional certification | Academic qualification | Training completion | Licence /
permit), issueDate, expiryDate, reference, notes}`. Leave: `LeaveBalance {type (Annual leave | Sick leave |
Other / statutory), entitlement, used}`, `LeaveRecord {id, type, period, days, status (Pending | Approved |
Taken), message}`, request `{type, from, to, reason, coverage}` (working days computed).

| Element | API | Source |
|---|---|---|
| Header, stats, learning summary | `GET /profile/my_profile` | Registry projection + ours (certificates, kebeles) + Agrilearn mirror |
| Photo, Education & Professional records (certificates), family members | `GET /profile/my_profile` (`photo`, `qualifications[]` with the `name` and `document_id` of each certificate, `family_members[]`); the link to a certificate, when the DA opens it: `GET /profile/documents/{document_id}` | DA Registry (#66) |
| Upload certificate / photo file | `POST /profile/uploads` multipart `file` → `{document_id, file_name, url?}` (DA Registry document store; not attached to the DA yet) | DA Registry |
| Change photo, education records, certificates, family members | `POST /profile/change-requests` JSON `{changes: [{section, action, changes[{property,old,new}]}], reason?, user_id}` (`user_id` required; multiple sections allowed). Family update/delete: `property: family` + `record_id` in old/new. Cert/photo: put `document_id` from `/profile/uploads` in `new`. → `Pending` → Desk Workflow/Approvals. Preview: `GET /profile/documents/{document_id}`. Pending/verified list: `GET /profile/certificates` | ours: DA Profile Change Request, DA Certificate |
| Edit profile (Contact: mobile/telegram/email; Qualifications: specialisation; Identity: marital_status) | Same `POST /profile/change-requests` with required `user_id` (DA User.name), grouped `changes[{section, action, changes}]` (legacy single-section body still wraps). Multiple open PCRs may target the same field. → `Pending` → Desk Workflow/Approvals. Approve pushes **each** distinct section to the registry **before** `Approved` (`docs/da-registry-integration.md`). Location / reports_to not editable here (assignments). List: `?status=&user_id=&mine=&limit=&start=` | ours: DA Profile Change Request + DA Profile Change Item |
| Open a registry file by document_id | `GET /documents/{document_id}?registry=da` (common; `registry` required); or `GET /profile/documents/{document_id}` (DA-owned) | DA Registry `get_documents` |
| Open DA Services Garage evidence (e.g. broadcast) | `GET /documents/{document_id}?registry=da-services` → `{document_id, url, registry}` short-lived Garage URL. `document_id` is a broadcast evidence id, or a Beneficiary Segment id for its criteria document | ours: DA Broadcast Attachment, Beneficiary Segment + **DA Storage Settings** |
| Dependents | `GET /profile/dependents`, `POST /profile/dependents {name, relationship, date_of_birth}` → Pending approval | ours: `DA Dependent` (new, §3) |
| Certificates | `GET /profile/certificates`; Agrilearn ones arrive by sync | ours: DA Certificate (data-model 6.5) + Agrilearn |
| Leave | `GET /profile/leave` → balances + history; `POST /profile/leave-requests {leave_type, from_date, to_date, reason, coverage}` | ours: DA Leave Balance, DA Leave Request (6.3) |
| Attendance punch | `GET /attendance-punches/today` → `{next_action, id, punched_date, punched_time}` (`next_action` `null` once the day is complete); `POST /attendance-punches {action, punched_date, punched_time, region?, zone?, woreda?, kebele?, lat?, lng?}` message-only, one Punch In + one Punch Out per day (duplicate → 409, Out without In or before In → 400); `GET /attendance-punches?user=&from_date=&to_date=` → daily rows with `user_name`, `kebele`, `check_in`/`check_out`, `hours_logged` | ours: DA Attendance Punch |

Use Desk **Workflow / Approvals** for profile change decisions (`GET /approvals`,
`POST /approvals/action`, `docs/workflow-actions-integration.md`). PCR statuses are
`Pending` / `Approved` / `Rejected` / `Cancelled` only. HTTP decide / cancel / retry /
close / bulk-decide / sync-local are removed; Approve syncs to the DA Registry before `Approved` (approver staff Bearer + CSRF).

### Attendance punches

DA / Supervisor / Executive punch-in and punch-out. One `DA Attendance Punch` row per action.
GET today returns `next_action` for the button (`Punch In` → `Punch Out` → `null` when the day is complete).
POST (message-only response) allows one Punch In and one Punch Out per user per `punched_date`: a second punch of
either kind → 409 `DUPLICATE_ENTRY`; a Punch Out without that day's Punch In, or earlier than it → 400.
GET list returns one daily row per user with punches (`user_name` + hours; kebele id only); no zero-punch roster.
Contract: [attendance-punches-integration.md](attendance-punches-integration.md),
[attendance-punches-frontend.md](attendance-punches-frontend.md).
Postman: `postman/AttendancePunches/`.

| Element | API | Source |
|---|---|---|
| Today status / button | `GET /attendance-punches/today` → `next_action` (`null` = day complete) | ours |
| Punch In / Punch Out | `POST /attendance-punches {action, punched_date, punched_time, geo?, lat?, lng?}` | ours |
| Team / self attendance list | `GET /attendance-punches?user=` (required) + `from_date`+`to_date` (omit both → today) + optional geo/`da_id` → `{user_name, kebele, status, check_in, check_out, hours_logged}` | ours |
| Export attendance sheet | `GET /attendance-punches?user=` (required, single agent) + `export=xlsx` (only value; `pdf`/`csv` → 400) + same `from_date`+`to_date`/geo/`da_id` filters, `limit`/`start` ignored → Excel download of all filtered daily rows (headers-only when no punches) | ours: DA Attendance Punch |
| My Team daily attendance | `GET /agents/my-team` → each agent's `check_in` / `check_out` for the site day (no date parameter; punch `da_id` is stamped from `User.username`) | ours: DA Attendance Punch |

### 2.19 Notifications

Two different shapes exist in the prototype: `communication.Notification {id, title, body, at, read, kind
(Onboarding | Assignment | Sync | Grievance | Broadcast | Issue)}` and `NotificationsPanel.Notification {id,
type (user | money | warning | plant), title, description, time, isUnread, group (TODAY | YESTERDAY)}`. The API
follows the first and adds `href`:

`GET /notifications?unread=1&limit=` → `{id, kind, title, body, at, read, href, source?, evidence?}`; `POST /notifications/{id}/read`;
`POST /notifications/read-all`. Source: ours (DA Notification, data-model 5.10). The UI team should merge the
two types.

**Broadcast** — `POST /notifications/broadcast` (JSON or multipart). Fields: `title` (required), `body`, `href`, `source`, `region`, `zone`, `woreda`, `kebele`, `recipient_group`, `channels[]`. Response adds `approval_status`, `delivery_status`, `can_send`, `evidence`. DA submissions are Pending until Supervisor Approve (`POST /approvals/action`; Supervisor-only Workflow), then `POST /notifications/broadcast/{id}/send` by owner, respective Supervisor, or Admin (Supervisor/Admin Send → owner `broadcast_live`). Comms/Admin/Supervisor still create-and-queue. See [broadcast-integration.md](broadcast-integration.md).

### 2.20 Agent assignments (`/assignments`, Supervisor / Executive / Admin)

Both endpoints read and write `DA Kebele Assignment` (data-model 5.13) directly. They do not call the DA
Registry. Access is Role DocPerm + User Permissions on Region / Zone / Woreda / Kebele.

**List** — `GET /api/v1/da-services/assignments?region=&zone=&woreda=&kebele=&limit=&start=`

| Param | Notes |
|---|---|
| `region`, `zone`, `woreda`, `kebele` | Optional, multi-select: a list, a JSON array (`["ET04-W01","ET04-W02"]`) or comma-separated (`ET04-W01,ET04-W02`). Each becomes an `in` filter; filters combine with AND. |
| `limit`, `start` | Page size (default 50) and offset. Rows are newest-modified first. |

```json
{
  "data": [
    {
      "da_id": "DA-000001",
      "agent": "Marta Bekele",
      "region": "ET04",
      "woreda": "ET04-W01",
      "kebele": "ET04-W01-K03",
      "farmers": 0,
      "status": "Active",
      "assignment_status": "Effective",
      "assignment_id": "DA-KAS-2026-0000001",
      "effective_date": "2026-12-03",
      "geofence": "Not checked",
      "geofence_reason": null,
      "mode": "Automatic",
      "assigned_by": "Abebe Kebede",
      "flagged": null
    }
  ],
  "meta": { "total": 42 }
}
```

`agent` is the full name of the assignment's `user`, and `assigned_by` is the full name of its `owner`.
`assignment_status` is `state`, and `geofence` is `geofence_result`. `farmers` is the DA Kebele `farmer_count` of the row's
Kebele, else the sum over its Woreda's Kebeles, else its Region's (0 with none; the daily farmer count sync fills
DA Kebele from the Farmer Registry). Three fields are fixed for now: `status` is `Active`, `mode` is `Automatic`, and `geofence_reason` and `flagged` are null. `meta.total` counts every
matching row, not just the current page.

**Assign** — `POST /api/v1/da-services/assignments` → 201, `data` is one row in the list shape above.

| Body field | Notes |
|---|---|
| `user` | Required. The DA's User; `da_id` is fetched from its `username`. |
| `kebele` | Required. A `DA Kebele`. |
| `region`, `zone`, `woreda` | Optional Links, checked to exist. On save they are always re-derived from the Kebele (Kebele → Woreda → Zone → Region). |
| `effective_date` | Optional, defaults to today. |
| `reason` | Optional. |
| `client_op_id` | Optional, unique; a repeat is refused as a duplicate. |

The row is created with `frappe.new_doc` as `state = Proposed` and `mode = Automatic`, with the caller's
permissions; the message is "Assignment proposed". A Proposed row is a decision waiting for review, not a posting
in force: saving it marks only the DA's earlier pending rows (Proposed / Validated / Flagged) `Superseded`, and
the DA's Effective row, their User Permissions and their Kebele stay as they were. The DA is not
notified; each enabled OAN Administrator above the DA in the DA Hierarchy (when there is none,
each one with no DA Hierarchy node) gets a `DA Notification` (kind `Approval`, event `assignment_waiting`,
href `/approvals`), unless the creator is an OAN Administrator, whose own row is approved on create.

The `DA Notification` (kind `Assignment`, event `assignment_created`, title "Assigned to {Kebele name}", body =
`reason`, href `/assignments`) comes from the doctype's `after_insert` for a new **Effective** row, from any path
(Desk, import, the DA Registry sync). A Flagged row sends `assignment_flagged` ("Assignment to {Kebele name}
flagged", body = `geofence_reason`) instead. Other states send the DA nothing.

An **Effective** row also moves its user's DA Hierarchy node to the row's `region`, `zone`, `woreda` and `kebele`
(`on_update` of DA Kebele Assignment: on insert, and when a row is later saved as Effective). A user with no
node is left alone; the node is saved only when its area differs.

Before that, when the row has just become Effective (inserted as Effective, or saved from another state) or its
`kebele` changed, the Kebele is sent to the DA Registry as a profile change: `push_profile_update` with
`changes = {kebele, geo_code_hierarchy_json}` (`build_geo_chain` from Master Data), `approver` = the session user
and `reference` = the row name, using the caller's staff Bearer + CSRF. On success the row gets
`registry_sync_state` Accepted and `registry_reference`. Any failure (a refusal, an unreachable or unconfigured
registry, missing caller tokens, an area Master Data does not hold) is written to the Error Log and stops the save
with 400 `VALIDATION_ERROR` ("The DA Registry could not be updated with Kebele {kebele}, so the assignment was not
saved: {reason}"): the whole save is rolled back, so the row, its supersessions, the hierarchy move and the
notification are not kept. Rows the DA Registry assignment sync creates from the registry record are not sent back.

A row later saved into another state (e.g. Proposed → Effective) supersedes and notifies like a new row in that
state (`on_update`). A save that does not change `state` (an edit, a workflow action) does neither. If the notification fails, the error is logged and the assignment still succeeds. POST does no geofence check and, as it creates Proposed rows, makes no registry push.

Errors: missing `user` / `kebele`, an unknown Link or an inactive Kebele → 400 `VALIDATION_ERROR`; no create
permission or an out-of-scope Link → 403.

## 3. Changes this implies for `data-model.md`

- **DA Visit**: add `farmer_response`, `observed`, `inputs_actions`, `next_action_type` (None / Follow-up visit /
  Task), `next_action_note`, `next_action_date`, `farmer_confirmation` (Unknown / Confirmed / Tentative /
  Declined), `confirmation_note`, `arrived_at`, `farmer_present`, `priority_reason`, `plot_ref`,
  `reschedule_reason`; list API derives `assigned_by` from Frappe `owner` (`"you"` / full name);
  `priority` becomes Low / Medium / High (frontend) instead of
  Normal / High / Urgent; `visit_type` already matches (Crop Survey, Livestock Survey, Services, Advisory,
  Follow-up). Add child **DA Visit Advisory QA** `{question, answer}`.
- **DA Farmer Reference**: add `email`, `avatar`, `region`, `land_ha`, `plots_count` (exists), `visits_count`,
  `last_visit_at`, `status_reason`, `flags` (JSON).
- **DA Agent Reference** (and `DAReference` in `integrations/da_registry/schemas.py`): add `phone`,
  `specialisation`, `joined_at`, `farmer_count`, `supervisor {name, title, phone, email}`.
- **New**: `DA Advisory Note` (farmer, author, text, visit?), `DA Farmer Change Request` (farmer, field,
  current_value, new_value, reason, attachments, state), `DA Credit Application Link` (farmer, product,
  amount, tenure_months, purpose, external_ref, stage, lender, api_sync_state), `DA Service Payment`
  (farmer, service, category, provider, service_date, payee, amount, method, notes, gateway_state),
  `DA Dependent` (name, relationship, date_of_birth, approval_state), `DA Knowledge Article`,
  `DA Broadcast Dispatch`, `DA Signal` (if not already under §7 Communication).
- **DA Internal Issue**: statuses from the frontend (`Submitted, New, In Review, Assigned, In Progress, Needs
  more info, Reopened, Resolved, Closed, Rejected`), `related_type/related_id`, `assignee`, `sla_due_at`,
  `history` child.
- **DA Device Sync Operation**: add `base_version`, `size_bytes`, `external_push_state`; **DA Sync Conflict**
  `resolution` values match the UI (Keep mine / Keep server / Merge).
- **DA Grievance Link**: `category` enum (Inputs, Schemes, Payments, Markets, Extension, Land), `priority`
  enum (Low, Medium, High, Critical); status values mirror the Grievance Service list above.
- **DA Beneficiary Classification**: statuses Enrolled / Pending verification / Removed map to
  `active` + `review_state` + `previously_removed`; no change, document the mapping.
- **Surveys**: parameter `type` enum, `translations`, `prefill`; one-response-per-farmer is enforced by a unique canonical `duplicate_guard_key` (cross-DA, 409). Declined responses do not reserve the farmer; new drafts are rejected (historical Draft rows remain readable/exported). Template scope comes from the geo master hierarchy (`DA Woreda` → `DA Zone` → `DA Region`) and a live RBAC assignment; client `region` / `zone` values are only consistency checks. Woreda-wide is the default; `Selected` opens marker Tasks for FE-supplied `assignedUsers`.
- **KPI**: `DA KPI Record` fields per `ManualForm`; tier thresholds as a single settings doc.

## 4. Consolidated endpoint list (DA screens)

| # | Endpoints | Screen | Owner |
|---|---|---|---|
| 1 | `GET /me` (+ role, menu hrefs, agent fields) | shell | Nikky (small change) |
| 2 | `GET /notifications`, `POST /notifications/{id}/read`, `/read-all` | shell | Nikky |
| 3 | `GET /master/regions|zones|woredas|kebeles`, `GET /master/reference-values` | forms, filters | Pushkar |
| 4 | `GET /dashboard/summary` (role-aware), `GET /dashboard/today`, `GET /dashboard/geography-breakdown?level=` | DA + Supervisor + Admin dashboard | Nikky / DA-373 |
| 5 | `GET /farmers`, `GET /farmers/{id}`, `/plots`, `/crops`, `/documents`, `/check-duplicate`, `GET /farmers/priority` | farmers, planner | Nikky (Farmer Registry adapter) |
| 6 | `POST /farmers` | register farmer | Nikky |
| 7 | `GET/POST /farmers/{id}/advisory-notes`, `POST /farmers/{id}/change-requests`, `GET /farmers/{id}/consents`, `POST .../withdraw` | farmer profile | Nikky |
| 8 | `GET /farmers/{id}/credit-applications`, `GET …/credit-applications/{application_id}/full-profile`, `GET …/leads/{lead_id}/credit-info` (POST credit + service-payments later) | services Credit tile | DA-345 A2C pass-through list + full-profile + lead credit-info; POST still later |
| 9 | `GET /visits`, `GET /visits/{id}`, `POST /visits`, `/reschedule`, `/start`, `/submit`, `/attachments`, `GET .../attachments`, `GET .../attachments/{id}/view` | visits | Nikky |
| 10 | `GET /tasks`, `POST /tasks/{id}/done` | dashboard tasks | Nikky |
| 11 | `GET /reports/activity`, `/export` | outcome page | Nikky |
| 12 | `GET /assignments` (region/zone/woreda/kebele multi-select), `POST /assignments`, `GET /assignments/coverage` | assignments (§2.20) | Nikky |
| 13 | `GET /beneficiaries/segments`, `GET /beneficiaries`, `POST /beneficiaries/link`, `POST /beneficiaries/{id}/remove` | beneficiaries | Nikky |
| 14 | Grievances (list, detail, raise, sync-status, retry) | grievances | Pushkar (ticket written) |
| 15 | `GET /my-team` | my teams | Nikky |
| 16 | `GET /issues`, `POST /issues`, `/assign`, `/request-info`, `/resolve`, `/reopen`, `GET /issues/assignees` | feedback | Pushkar (candidate) |
| 17 | Knowledge articles/videos, `POST /broadcasts`, `GET /broadcasts`, signals | knowledge, broadcast | Pushkar (candidate, after grievance) |
| 18 | `GET /performance/me`, goals, `GET /performance/agents`, tiers, KPI records + import | performance | Nikky |
| 19 | `GET /surveys`, `GET /surveys/{id}`, `POST /surveys/{id}/responses`, `GET /surveys/{id}/responses`, `GET /surveys/{id}/results`, `POST/GET/PATCH /surveys/templates` | surveys | Nikky |
| 20 | `POST /sync/operations`, `/attachments`, `GET /sync/status`, `/operations`, `/conflicts/{id}`, `POST /conflicts/{id}/resolve`, `POST /operations/{id}/retry` | sync | Pushkar |
| 21 | `GET /profile/my_profile`, `POST /profile/uploads`, `POST/GET /profile/change-requests` (grouped changes[{section,action,changes}]), certificates, dependents, leave | profile | Nikky |
| 22 | `GET /approvals`, `POST /approvals/action` (Desk Workflow; PCR + Kebele Assignment + DA Broadcast) | supervisor / admin approvals | Nikky |
| 23 | `POST /files` | uploads | Frappe built-in |
| 24 | `POST /farmer-assignments`, `GET /farmer-assignments` | Assign Farmer (§2.2) | ours |
| 25 | `GET /get_all_intake_forms?form_name=livestock|cropsown` (the registry's forms), `GET /registry_intake_form?form_name=livestock|cropsown&form_id=` (staff `render_intake_form` payload; code-list sources `"service": "attributes"` and place-list sources `"service": "master-data"` with `level_id` are pointed at `get_master_data`), `POST /registry_intake_form` (save one section), `POST /registry_intake_form/finalize`; each form is a new record, the farmer is picked from `GET /farmers`; host and `register_id` from DA Services Settings, `form_id` sent by the caller; dropdowns and places from `GET` or `POST /get_master_data`; see `docs/registry-intake-form-integration.md` | Livestock Survey | Livestock staff |

About 75 endpoints for the DA role's screens plus the Supervisor actions they trigger. Supervisor Programme
Health is `GET /dashboard/summary` with a Supervisor token (DA-373). Executive / Admin / Comms dashboards, Agents registry,
Fayda and DA-ID pipelines, Registry sync, Alerts inbox, Users & Roles, Reports and Settings are not fully
mapped here; Agents/Fayda/DA-ID/Registry sync are Part 1 (Registry) screens, Users & Roles maps to our
existing RBAC admin API.

## 5. Findings for the UI team

1. No API layer exists yet: no fetch, no env, no proxy module (the Grievance data file mentions
   `src/proxy.ts`, which does not exist). A thin `src/lib/api.ts` with the envelope, auth header and
   `client_op_id` helper is the first frontend task once contracts are agreed.
2. Farmer ids are name slugs in the mock; the API uses the Farmer Registry id.
3. Register farmer step 4 reuses DA qualification fields; the consent text names the DA Registry.
4. Visit `priority` is a label with an embedded reason ("High — overdue by 4 days"); the API separates
   `priority` and `priority_reason`.
5. Outcome `nextAction` is free text; the API needs type + date to create the follow-up.
6. Visit evidence list shows DA certificates (mock reuse).
7. Two `Notification` types; two farmer status vocabularies.
8. Grievance case-handling components (respond, defer SLA, assign officer) must be hidden for DA; they
   belong to the Grievance Service.
9. DA broadcast should be limited to own linked farmers with approved snippets.
10. DA-ID format: UI `DA-OR-000341`, profile `DA-00012351`, approvals `DA-4402`, Registry `DA-` + 10 digits.
    The UI should treat it as opaque and the Registry format wins.
11. Mock dates "Jun 24, 2016" on the outcome page are a typo for 2026.
12. Every nav item is tagged Part 1; the DA Services screens should be tagged Part 2 so the UI knows which
    backend serves them.

## 6. Open questions (team)

1. Farmer schema and name/calendar conventions: Farmer Registry contract (Shikha's list vs prototype).
2. Priority list / pest alert source (Agrilearn, ODK, plant-health signals, Supervisor flag).
3. "Input voucher redeemed this season" source.
4. Credit service, Land Registry, payment gateway: no contracts; show the screens as "coming soon" or accept
   and hold?
5. Farmer confirmation of visits: DA-entered or inbound SMS reply (needs a webhook)?
6. Weekly crop report task: ODK crop survey or a DA report form?
7. Which roles may edit beneficiary segment rules and KPI tier thresholds (prototype: Supervisor/Admin for
   segments, Admin for tiers)?
8. Supervisor-planned visits: list `assignedBy` derived from Frappe `owner` (`"you"` / full name).
