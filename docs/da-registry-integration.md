# DA Registry integration

DA Services does not own the DA register. A DA's own profile, the agent lists, profile changes and the bulk import go through the DA Registry staff host. Unlike Farmer and Crop Sown, the DA Registry is called **with the signed-in user's own staff IAM token**: DA Services checks its RBAC first, then forwards the user's bearer and CSRF value. The registry's own roles and audit apply to the real user.

Code: `da_services/integrations/da_registry/` (`client.py` interface, `http.py`, `mapper.py` for every registry field name). Host / register / tab / timeout: Desk **DA Services Settings**. Document/import buckets and section ids: Desk **DA Registry Config**. Intake/import and Master Data: **DA Services Settings**. The envelope sender is `da-services` on every site (`constants.SENDER_APP`).

## Identity

Where the registry is, and which register holds the DAs, is read from Desk **DA Services Settings**: DA Registry Domain, Form Register ID, Tab ID (`da_details_tab`), Timeout. Document Bucket, Import Bucket, and a **Sections** child table (`section_key`, `section_id`, optional `section_register_id`) come from Desk **DA Registry Config**. Required section keys today: `identity`, `service`, `contact`, `qualification`, `dependent` (operators may add further keys from Desk). They are not read from `site_config.json`.

| Desk field | Used for | When empty |
| --- | --- | --- |
| DA Services Settings: Domain, Form Register ID, Tab ID | every registry call | every DA Registry call fails and names the field |
| DA Registry Config: Document Bucket | `upload_documents` `bucket` for photos / certificates | upload refused and names the field |
| DA Registry Config: Import Bucket | `upload_documents` `bucket` for agent import files | import refused and names the field |
| DA Registry Config: Sections table | `create_change_request` section / list register ids | fail closed if a required `section_key` is missing |
| DA Services Settings: Master Data Domain | code lists; geo chain of a location change | those calls fail with "DA Services Settings: set Master Data Domain"; reading DAs is not affected |
| DA Services Settings: Timeout | timeout of each call | 10 |
| DA Services Settings: Intake Form ID, Import Data Model ID | `POST /agent-imports` | the import is refused before any upload and names the field |

A site always calls that registry, and always with the signed-in user's own token (on Approve: the approving admin’s Bearer + CSRF). There is no client-credentials identity for PCR sync and no setting that selects a mock.

`Authorization: Bearer …` and `X-CSRF-Token` (header **and** cookie, same value) are required from the request — never invented. A DA Services-issued JWT (`iss` = `jwt_issuer`) or a missing token/CSRF is refused with 401 before any registry call. A registry 401 or 403 is answered with that status and the registry's message; `GET /me` still returns roles, scope and menu with `agent_error`. DA Services does not refresh the IAM token (5 minutes on dev); the frontend signs the user in again.

A scheduled job has no signed-in user and so no token, so nothing is read back from the registry on a schedule: the answer to a sent change request is read on the DA's, Supervisor's or Administrator's own calls. There is no service account: the client has no other identity than the signed-in user's, and no Keycloak secret is read.

## Flow

```mermaid
sequenceDiagram
  actor User
  participant DA as DA Services
  participant Reg as DA Registry staff host
  participant MD as Master Data

  User->>DA: DA route, staff IAM bearer + X-CSRF-Token
  DA->>DA: Role and scope (DA RBAC Assignment)
  alt Read a DA or a list
    DA->>Reg: POST /register-data/search_in_a_register (a DA-ID's record id is found once, then kept a day)
    DA->>Reg: POST /register-data/get_tab_records (da_details_tab)
    Note over DA,MD: No Master Data call: coded fields are returned as codes
  else Profile change request created
    DA->>MD: POST /attributes/get_attribute_values (once per code list in the request)
    DA->>MD: POST /geo/get_all_geo_levels, /geo/get_geo_level_values (location only)
    DA->>Reg: POST /register-data/search_in_a_register
    Note over DA: Inserts DA Profile Change Request (Pending) with change_items
    Note over DA,Reg: Own profile + flagged DA Position: synced with the caller's token and saved Approved
  else Profile change decided (Desk Approvals / Workflow)
    Note over DA: Approve → Approved; Reject → Rejected. No registry write on decide
  else The request is opened again, or the DA's profile is viewed (once a minute per request)
    Note over DA,Reg: Only when an Approved row already has registry_sync_state Accepted
    DA->>Reg: POST /change-requests/get_change_request
  else Bulk import
    DA->>Reg: POST /documents/upload_documents (multipart)
    DA->>Reg: POST /input-mechanism-data/enqueue_import_file
    DA->>Reg: POST /da/search_exceptions (later)
  end
  Reg-->>User: same token, same roles
```

## DA routes

Prefix: `/api/v1/da-services`

| Route | Staff call |
| --- | --- |
| `GET /me` | The DA's record: search by DA-ID (exact match on top of the partial search; the record id found is kept for a day, so the search runs once per DA-ID), then the `da_details_tab` records |
| `GET /profile/my_profile` | The signed-in DA's own record, keyed by `User.username` (that field holds the DA-ID; IAM may send it lower-cased). That is the only registry call of this route: the record comes with its education records and family members, the photo's link is on the record, the person the DA reports to is their DA-ID only, and no document link is asked for (`GET /profile/documents/{document_id}` gives one when the DA opens a certificate). A `DA-…` username is searched by DA-ID; anything else is treated as a registry record id. 404 when the User has no username or the registry does not know it. The answer is `profile`, `pending_requests` and `validation`; what a DA may ask to change is not part of it |
| `GET /profile/agents/{da_id}` (Supervisor, Administrator) | The DA's record (one `get_tab_records` once the DA-ID's record id is known), plus the read-back of the DA's `Approved` changes with `registry_sync_state = Accepted` and pending registry approval, each asked about at most once a minute (`last_checked_at`). No Master Data call and no second DA lookup: `reports_to_name` and `reports_to_position` come from the DA Hierarchy node of the user bound to that DA-ID |
| `POST /profile/uploads` | multipart `file` → DA Registry `documents/upload_documents` (+ optional `get_documents` for URL). Returns `{document_id, file_name, url?}`. Does **not** attach the file to the DA record |
| `POST /profile/change-requests` | One or more sections per request. Preferred JSON `{changes: [{section, action, changes[{property, old, new}]}], reason?, client_op_id?, user_id}`. **`user_id` required** (Frappe User.name of the DA — never session fallback); `da_id` is DocType `fetch_from: user.username`. Legacy single-section body (`section` + `action` + flat property `changes`) still wraps into one group. FE supplies `old`/`new`; BE does **not** `get_da` (except for auto-approval) and does not re-check Woreda on submit (DocPerm / User Permissions / Workflow). Per-group `action`: `update` (Contact / Qualifications / Identity — PCR scalars only), `add`/`update`/`delete` (Education / Family / Certificates), `set`/`delete` (Photo). Location / `reports_to` rejected. Certificate/photo `new` carries `document_id` from `/profile/uploads`. Inserts one `DA Profile Change Request` with `user`, fetched `da_id`, and child `change_items` (each row holds `section` + `action`). Status starts `Pending`, or is returned `Approved` when auto-approved (see [Auto-approval](#auto-approval)). Success `data` echoes `{name, da_id, status, reason, client_op_id?, changes: [{section, action, changes}]}` |
| `GET /profile/change-requests?status=&user_id=&mine=&limit=&start=` | DA Services only (DocPerm + User Permissions on `user`). Filters: `status` (Pending / Approved / Rejected / Cancelled; one or comma-separated), `user_id` (Frappe User.name of the DA), `mine`, `limit`, `start`. Rows carry `user`, `da_id`, grouped `changes` (FE shape), `registry_sync_state` |
| Site Workflow / Approvals | Status moves on Desk / Approvals (`Approve` → `Approved`; `Reject` → `Rejected`). On Approve, one registry `create_change_request` runs **per distinct PCR section** (same PCR name as reference) **before** `Approved` is saved (approver Bearer + CSRF from the request; reuse `document_id`; no re-upload). All section pushes must accept; failure keeps `Pending`. `registry_reference` stores comma-separated change-request ids. HTTP decide / cancel / retry / close / bulk-decide / sync-local are removed |
| `GET /documents/{document_id}?registry=da` | Common pluggable document link (`get_documents`). ``registry`` query param is **required** (no default). Supported: `da` (DA Registry) and `da-services` (Garage via **DA Storage Settings**, e.g. broadcast evidence child row name). Unknown / missing registry fails closed |
| `GET /profile/documents/{document_id}?da_id=` (a DA: own, without `da_id`) | DA-owned check then delegates to the common documents helper. Only a document on that DA's record (the photo, a certificate) opens |
| `GET /profile/certificates?da_id=` | DA Services only: each certificate's title, issuer and dates with `status` (`Pending verification`, `Verified`, `Rejected`); the registry keeps the file and its name only |
| `GET /profile/change-requests/{id}/file` | Legacy only: Garage/File staged bytes on older certificate/photo rows. New path uses `GET /profile/documents/{document_id}` |

What the portal gets with these answers, so it repeats none of the rules:

- **The DA record's lists** (DA Registry #66): `profile.photo` (a link that lives
  about an hour; made from the photo's document when the record carries no link),
  `profile.qualifications[]` (`id`, `education_level` (a `DA_EDUCATION_LEVEL` code), `passout_year`,
  `certificates[] {document_id, name}`, `is_main`; the main record first: the latest passout year,
  which the registry copies onto the DA record as `profile.education_tier` and `profile.passout_year`) and `profile.family_members[]` (`id`, `name`, `relationship` (a `DA_RELATIONSHIP` code),
  `date_of_birth`; also under its earlier name `profile.dependents[]`). A certificate opens through `GET /profile/documents/{document_id}`;
  `GET /profile/my_profile` adds `validation {record_found, record_status, is_active}` and the profile carries
  `internal_record_id`, `record_status`, `last_approved_at`, `last_approved_by` and `source` of the record.
  List/file edits use the same `POST /profile/change-requests` with grouped
  `changes[{section, action, changes[{property,old,new}]}]` (upload files via `POST /profile/uploads`
  first); decide on Desk Workflow / Approvals. Approve syncs every distinct section to the registry
  before `Approved`. `profile.home_address` is read-only on the profile (not PCR-editable).

- **`fields`** (`GET /profile/agents/{da_id}`): PCR-editable scalars only (`mobile`, `telegram`,
  `email`, `specialisation`, `marital_status`) with `section`, `kind`, `note_required`, `profile_key`,
  `current`. A coded field names its list in `master_data_list` and carries no `options`.
  `editable_fields` / `locked_fields` list what may be submitted vs assignment-owned / locked.
- **`list_options`** (`GET /profile/agents/{da_id}`): the fixed limits of the list and file forms only:
  `passout_year {min, max}`, `certificate {extensions, max_bytes, max_per_record}`, `photo {extensions,
  max_bytes}`. The `education_level` and `relationship` code lists are no longer in it.
- **Every change request**: parent `user`, `da_id` (no parent `section` / `action`); child rows store
  `section`, `action`, `original_value` / `new_value` (API `old` / `new`). Submit success echoes
  `{name, da_id, status, reason, client_op_id?, changes: [{section, action, changes[{property,old,new}]}]}`.
  List rows also carry `can_cancel` and `owner_name`. Registry outcome fields remain on the row
  (`registry_sync_state`, `registry_reference` — comma-separated when multi-section — `registry_approval`,
  `registry_error*`, `push_attempts`, `last_push_at`, `applied_at`) for when sync has already
  written them. Date-times are ISO 8601 in the site's time zone, without an offset.
- **`GET /profile/change-requests?mine=1`**: the requests the caller sent (`owner` = session user).
- **Error codes** (all HTTP 400): `VALIDATION_ERROR`, with
  `details {field: message}` when one field's value is not acceptable.
| `GET /agents`, `GET /agents/{da_id}`, `GET /assignments` | Search filtered by `woreda_code` / `region_code`, then one `get_tab_records` per DA (8 workers, records cached 5 minutes; a single DA is always read live). No Master Data call: `education_tier`, `specialisation` and `position` are codes, the `education_tier` and `specialisation` filters and facets take and give codes, and `by_specialisation` of `GET /experts` is keyed by code |
| `GET /agent-imports/template`, `POST /agent-imports/validate` | DA Services only |
| `POST /agent-imports` | `upload_documents`, then `enqueue_import_file` with the intake form id and the data model id of DA Services Settings |
| `GET /agent-imports` | DA Services only (`DA Integration Event`, type `Agent Import`) |
| `GET /agent-imports/exceptions` | `search_exceptions` |

Scope is checked against the registry's own Region / Zone / Woreda codes on the record, never against anything the caller sent. The DA-ID of a Development Agent comes from their DA RBAC Assignment only.

## Profile changes

Nobody edits the register from DA Services directly. A change to an existing DA is approved in DA Services via site **Workflow / Approvals** (`docs/workflow-actions-integration.md`). On Approve, DA Services **syncs to the registry before** status becomes `Approved` (reuse `document_id`; no re-upload). Registering a new DA is unchanged.

Register / tab / timeout come from Desk **DA Services Settings**; document buckets come from Desk **DA Registry Config** parent fields; section ids live in the Config **Sections** child table (`section_key`, `section_id`, optional `section_register_id` for list sections). Operators can add new section keys from Desk. Required keys today: `identity`, `service`, `contact`, `qualification`, `dependent`. Kebele / geo use the **service** section (e.g. `da_service_section_02`). `document_bucket` and `import_bucket` are sent as the `bucket` form field on `upload_documents` (photos/certs vs agent import). Intake/import ids stay on Settings.

1. **Upload (certificates / photo only).** `POST /profile/uploads` stores the file in the registry document store and returns `document_id` (+ optional URL). Nothing is attached to the DA record yet.
2. **Request.** Caller always sends `user_id` (Frappe User.name of the DA whose profile changes — the DA sends their own User; an officer sends that DA's User). Preferred body: top-level `changes: [{section, action, changes[{property, old, new}]}]`. Legacy single-section (`section` + `action` + flat property `changes`) still wraps into one group. BE validates shape/format of `new` only (no registry read to derive `old`). The row stores `user`, fetched `da_id`, and child `DA Profile Change Item` rows (`section` + `action` per row). Multiple open PCRs may target the same property.
3. **Pending.** Status starts `Pending`. Workflow / Approvals moves it to `Approved` or `Rejected`. Nobody decides a request they sent. A request eligible for [auto-approval](#auto-approval) skips this step.
4. **Approve.** On PCR `before_save` (Pending→Approved), one `create_change_request` runs **per distinct section** (registry still accepts one section per call; same PCR name as reference). All must accept → `Approved` + `registry_sync_state=Accepted` + comma-separated `registry_reference`. Any failure → status stays `Pending`, Error Log entry, user message “Unable to save. Please try again.” (partial registry success is possible if an earlier section push already accepted). Bulk Approve applies each document through the same lifecycle (per-doc savepoint); FE derives mixed outcomes from `summary.succeeded` / `summary.failed`. If the live registry already matches every section (`already_applied`), mark `Accepted` + `applied_at` and do not invent a fake `registry_reference`.
5. **Read-back.** When a row already has `registry_sync_state = Accepted` and a `registry_reference`, each comma-separated id is polled (`approval_status`) when the DA's profile is viewed by an officer (at most once a minute per request: `last_checked_at`). `applied_at` is set only when **all** refs are Approved; any Rejected refuses. Status remains `Approved`. Rows with `applied_at` set (including already-applied) are not polled.

Fresh document links: `GET /documents/{document_id}?registry=da` (DA Registry) or `?registry=da-services` (DA Services Garage / broadcast evidence; uses **DA Storage Settings**, not DA Registry buckets) or `GET /profile/documents/{document_id}` (DA-owned check).

| Status | Meaning |
| --- | --- |
| `Pending` | Waiting for a decision (also when Approve sync failed) |
| `Approved` | Approved in DA Services and accepted by the registry create_change_request |
| `Rejected`, `Cancelled` | Final |

Multiple open PCRs may target the same property (`Pending`, or `Approved` until `applied_at`). The registry may still refuse a second pending change for the same DA + section; Approve then keeps the PCR `Pending` with “Unable to save…”. Every step is in the audit log (`profile_change_requested`, `profile_change_decided`, `profile_change_registry_result`, `profile_change_cancelled`), and the DA is told what really happened.

`POST /profile/change-requests` does **not** call registry `get_da` unless the request is auto-approved: FE supplies `old`/`new` and required `user_id`; `da_id` is DocType `fetch_from`. Create/list scope is DocPerm + User Permissions; Approve / Reject / Cancel are Desk Workflow / Approvals only, apart from auto-approval.

### Auto-approval

A new `Pending` request is approved during its insert (PCR `after_insert`) when both hold:

- The caller changes their own profile (`owner == user`).
- The user's Active `DA Hierarchy` node has a `designation` whose `DA Position` is active and has **Auto Approve Profile Changes** (`auto_approve_profile_changes`) ticked.

Frappe roles do not decide this. Every other request stays `Pending` and follows the Workflow.

The approval is the same Pending→Approved save, so the same registry sync runs, with the **submitter's** Bearer + CSRF. Only that internal save skips the Workflow transition check. On success `POST /profile/change-requests` returns `status: Approved`; no Workflow Action is opened and the "requested" and "waits for your approval" notifications are not sent. On a sync failure the create is rolled back and the 400 message says the change was not saved.

Prerequisites: the user has an Active `DA Hierarchy` node with a designation and a `User.username` linked to a DA Registry record; the DA Registry accepts `create_change_request` with that user's own token; and the user's role may create and save a PCR (OAN Administrator, Executive and Communications Officer can).

### Fields (`services/profile_fields.py`) — PCR-submittable scalars

Only these scalars may be edited via profile change-requests. Geo and `reports_to` are assignment-owned (not PCR-editable); they still appear on profile **read**.

| Section | Request fields | Registry fields | Checks in DA Services |
| --- | --- | --- | --- |
| Contact, `da_contact_section_04` | `mobile`, `telegram`, `email` | `mobile_number`, `telegram_number`, `email` | Ethiopian phone as the registry takes it (`^(\+251\|0)?[1-9][0-9]{8}$`), email |
| Qualifications, `da_service_section_02` | `specialisation` | `specialisation` | Master Data list `DA_SPECIALISATION` |
| Identity, `da_identity_section_01` | `marital_status` | `marital_status` | Master Data list `MARITAL_STATUS` |

Locked on profile edit (assignment / registry-owned; still returned on GET profile): `reports_to`, `region`, `zone`, `woreda`, `kebele`, plus other non-editable contact/identity/qual extras (`alternate_mobile`, `home_address`, `position`, `joined_date`, names, Fayda, gender, birth EC, …).

### List and file sections (`services/profile_lists.py`)

Same grouped `POST /profile/change-requests` shape for every section (each group: `section` + `action` + nested `changes[]`):

| Section | Group `action` | Nested `changes[].property` / `new` | Checks on submit |
| --- | --- | --- | --- |
| Education records | `add` / `update` / `delete` | `record:new` or `record:<id>`; object or `null` on delete | Required keys (`education_level`, `passout_year` on add); structural only |
| Family members | `add` / `update` / `delete` | `family:new` (add); `family` with matching `record_id` in old/new (update); `family` with `old.record_id` and `new: null` (delete). Legacy `family:<id>` is rejected | Required keys (`name`, `relationship` on add); `record_id` on update/delete; structural only |
| Certificates | `add` / `update` / `delete` | `certificates:<record_id>`; `new.document_id` (+ title/…) from `/profile/uploads` | `document_id` + `title` on add; file size/type checked at upload |
| Photo | `set` / `delete` | `photo`; `new.document_id` from upload, or `null` on delete | `document_id` on set; file size/type checked at upload |

Contact / Qualifications / Identity use group `action: update` and one or more of the PCR-submittable scalar properties in that group's nested `changes`. Format/code checks apply to `new` only. Master Data / registry refusals for list codes stay at sync (or when FE already validated).

### Location and reports_to

`Location` and `reports_to` are **not** accepted on `POST /profile/change-requests`. Region / zone / woreda / kebele and reporting line are updated through the assignment / hierarchy flows. Deferred registry helpers for historically Approved Location PCRs may remain in code; new Location PCR submits are rejected.

## Bulk import

An OAN Administrator uploads a CSV or XLSX in the registry's DA import template v3 (21 columns). DA Services checks the columns and every row first (required fields, 16-digit Fayda ID, duplicates, phone, email, EC birth month and year, joining date; row numbers follow the file). A clean file is uploaded and queued with the admin's token; the registry processes it in the background, each valid row becoming a submission on its two-stage approval. Rows it refuses appear in `GET /agent-imports/exceptions`.

## Codes and labels

Region / Zone / Woreda / Kebele are Master Data P-codes (`ET04`, `ET0403`, `ET040301`, `ET04030101`); their names come with the record.

Coded fields are returned as **codes**, on every DA read (`GET /me`, `GET /profile/my_profile`, `GET /profile/agents/{da_id}`, `GET /agents`, `GET /agents/my-team`, `POST /da-agents`, `GET /assignments`). DA Services reads no label for them.

| Field in the answer | Master Data list | Example |
| --- | --- | --- |
| `salutation` (request field `prefix`) | `PREFIX` | `MR` |
| `gender` | `GENDER` | `MALE` |
| `marital_status` | `MARITAL_STATUS` | `MARRIED` |
| `education_tier`, `qualifications[].education_level` | `DA_EDUCATION_LEVEL` | `DIPLOMA` |
| `specialisation` | `DA_SPECIALISATION` | `CROP_PRODUCTION` |
| `position` (and `position_code`, the same value under its earlier name), `reports_to_position` | `DA_POSITION` | `SENIOR_DA` |
| `family_members[].relationship` | `DA_RELATIONSHIP` | `REL_SON` |

The frontend resolves the labels:

- one call per list: `GET /api/v1/da-services/get_master_data?data_type=attribute&field_name=<LIST>` (`docs/master-data-api.md`);
- each list cached on its own, with a TTL (24 hours);
- the code is shown when a list cannot be read, so one missing list (`DA_RELATIONSHIP` is not seeded on every environment) does not affect the others.

Removed from the answers: `qualifications[].education_level_label`, `family_members[].relationship_label`, `fields.<coded>.options`, `fields.<coded>.current_label`, and the `education_level` / `relationship` lists of `list_options`.

A change request still checks each submitted code: one Master Data call per code list in the request, made when the request is sent. A label is accepted in place of its code.

## End-to-end testing

Live Postman / API checklist (SSO, PCR create → Approve sync, uploads, documents, Kebele Assignment, Desk assignment sync): [`docs/da-registry-e2e-testing.md`](da-registry-e2e-testing.md). DA-Registry collection folder **5** runs Approvals with staff Bearer + CSRF.

## Deployment

This change needs these steps on each environment, and the UI change that resolves the labels deployed with it (until then the screens show codes):

1. Run `bench migrate` (PCR child `DA Profile Change Item.action`; parent `section` / `action` removed; DA Registry Config buckets/sections; DA Services Settings as needed).
2. In DA Services Settings fill DA Registry Domain, DA Registry Form Register ID, DA Registry Tab ID, Master Data Domain, and for the bulk import DA Registry Intake Form ID and DA Registry Import Data Model ID. Set DA Registry Timeout only when 10 seconds is not right. In DA Registry Config fill Document Bucket, Import Bucket, and the Sections table.
3. Remove from `site_config.json`: `da_registry_backend`, `da_registry_auth`, `da_registry_keycloak`, `da_registry_master_data_url`, `da_registry_timeout_seconds`, `da_registry_sender_app`, `da_registry_intake_form_id`, `da_registry_import_data_model_id`, `da_registry_cr_readback_seconds`. None of them is read any more.
4. Deploy APISIX from this repo (`apisix/adc.yaml` / `apisix/k8s/templates/apisix-route.yaml`): include `POST /profile/uploads` and `GET/POST /profile/change-requests` (plus legacy `GET …/file` and `GET /profile/certificates`).
5. Ensure an **active Desk Workflow** on `DA Profile Change Request` with state field `status`, states `Pending` / `Approved` / `Rejected` / `Cancelled`, and transitions **Approve** / **Reject** / **Cancel** from `Pending` for **OAN Administrator** (Cancel may also be allowed for the submitter’s role if product wants owner cancel). Without it, Approvals lists no PCR rows and `POST /approvals/action` cannot decide. Workflow is site data, not shipped as an app fixture.
6. Confirm DA Users bind the registry DA-ID in **User.username** (own-profile and PCR `user_id` → username resolution).
7. After `bench migrate`, tick **Auto Approve Profile Changes** in Desk on the Executive, Communications Officer and Admin `DA Position` rows. Nothing is auto-approved until a position is ticked. The Master Data sync leaves this flag alone.

## Roles

| Who | DA Services role (from the IAM token: `oan-client` client roles plus the login option's default) | DA RBAC Assignment | DA Registry (`da-registry-staff-portal`) |
| --- | --- | --- | --- |
| Development Agent | Development Agent (default) | role + own `da_id` + region / zone / woreda | Data Supervisor (read only; planned, Dev still Data Editor) |
| Supervisor / Executive | Supervisor / Executive | role + woreda or region / zone | Data Supervisor (read only; planned) |
| OAN Administrator | OAN Administrator | role, no scope | Data Editor (the only token that creates a change request), Intake Officer (import), Integration Manager (exceptions) |

Roles added by hand in DA Services are reset at the user's next IAM sign-in; they must come from Keycloak.

Auto-approval sends the submitter's own token, so each user of a flagged position also needs a DA Registry role that may create a change request.

## Errors

| Registry answer | DA Services |
| --- | --- |
| timeout, connection error, 5xx | 503, retry later |
| 4xx, including non-JSON (gateway 413, HTML 404) | the same class of error, not retried |
| 401 / 403 on the user's token | 401 / 403 with the registry's message |
| record not found | 404 |

## Testing

`postman/DA-Registry/` holds the collection and environment: folder 0 signs in through Keycloak and the staff IAM and saves `access_token` and `csrf_token`; folders 1 to 3 cover the DA, officer and administrator calls, every request with both headers. Unit tests stub `requests.post` with a fake registry shaped like the real envelopes (`tests/test_da_registry_http.py`); every other test is answered by the suite's own in-memory registry (`tests/da_registry_mock.py`, put in place by `setup.install.before_tests`); the app has no mock backend.
