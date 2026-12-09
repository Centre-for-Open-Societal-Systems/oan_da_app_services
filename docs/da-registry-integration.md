# DA Registry integration

DA Services does not own the DA register. A DA's own profile, the agent lists, profile changes and the bulk import go through the DA Registry staff host. Unlike Farmer and Crop Sown, the DA Registry is called **with the signed-in user's own staff IAM token**: DA Services checks its RBAC first, then forwards the user's bearer and CSRF value. The registry's own roles and audit apply to the real user.

Code: `da_services/integrations/da_registry/` (`client.py` interface, `http.py`, `mapper.py` for every registry field name). Config: DA Services Settings only (the table under Identity). The envelope sender is `da-services` on every site (`constants.SENDER_APP`).

## Identity

Where the registry is, and which register holds the DAs, is read from **DA Services Settings**: "DA Registry Domain" (a host name or a full URL), "DA Registry Form Register ID", and "DA Registry Tab ID" (the `tab_id` of `register-data/get_tab_records`: `da_details_tab`). All three are required: while one is empty every DA Registry call fails and names what to set ("DA Services Settings: set DA Registry Tab ID"). They are not read from `site_config.json`.

Everything else the client needs is in DA Services Settings too. `site_config.json` holds no DA Registry key.

| DA Services Settings field | Used for | When empty |
| --- | --- | --- |
| DA Registry Domain, DA Registry Form Register ID, DA Registry Tab ID | every registry call | every DA Registry call fails and names the field |
| Master Data Domain (`master_data_domain`, the field `GET /get_master_data` and the geo sync already use) | the code list a change request is checked against; the geo chain of a location change | those two calls fail with "DA Services Settings: set Master Data Domain"; reading DAs is not affected |
| DA Registry Timeout (seconds) | the timeout of each call to the registry and to Master Data | 10 |
| DA Registry Intake Form ID, DA Registry Import Data Model ID | `POST /agent-imports` (`enqueue_import_file`) | the import is refused before any upload and names the field |

A site always calls that registry, and always with the signed-in user's own token. There is no setting that selects a mock or another identity.

`Authorization: Bearer …` and `X-CSRF-Token` (header or cookie) are read once per request and sent on as header plus cookie with the same value (the IAM's double-submit pair). A DA Services-issued JWT (`iss` = `jwt_issuer`) or a missing token is refused with 401 before any registry call. A registry 401 or 403 is answered with that status and the registry's message; `GET /me` still returns roles, scope and menu with `agent_error`. DA Services does not refresh the IAM token (5 minutes on dev); the frontend signs the user in again.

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
| `POST /profile/change-requests` | One section per request. JSON `{section, action, changes[{property, old, new}], reason?, client_op_id?, user_id?}`. `user_id` is the Frappe **User.name** of the DA (DA-ID comes from `User.username`); omit for own-profile. FE supplies `old`/`new` (BE does not `get_da` to derive current values). Parent `action`: `update` (Contact / Qualifications / Identity / Location), `add`/`update`/`delete` (Education / Family / Certificates), `set`/`delete` (Photo). Certificate/photo `new` carries `document_id` from `/profile/uploads`. Inserts `DA Profile Change Request` with `user`, fetched `da_id`, parent `section`/`action`, child `change_items` (`original_value`←`old`, `new_value`←`new`). Status starts `Pending`. Success `data` echoes `{name, da_id, section, action, status, reason, client_op_id?, changes}` |
| `GET /profile/change-requests?status=&user_id=&mine=&limit=&start=` | DA Services only (DocPerm + User Permissions on `user`). Filters: `status` (Pending / Approved / Rejected / Cancelled; one or comma-separated), `user_id` (Frappe User.name of the DA), `mine`, `limit`, `start`. Rows carry `user`, `da_id`, `section`, `action`, `changes` (FE shape), `registry_sync_state` |
| Site Workflow / Approvals | Status moves on Desk (`Approve` → `Approved`; `Reject` → `Rejected`). Registry sync is **not** done on approve (deferred). HTTP decide / cancel / retry / close / bulk-decide / sync-local are removed |
| `GET /profile/documents/{document_id}?da_id=` (a DA: own, without `da_id`) | Reads only: `documents/get_documents` for a short-lived link. Only a document on that DA's record (the photo, a certificate) opens |
| `GET /profile/certificates?da_id=` | DA Services only: each certificate's title, issuer and dates with `status` (`Pending verification`, `Verified`, `Rejected`); the registry keeps the file and its name only |
| `GET /profile/change-requests/{id}/file` | Legacy only: Garage/File staged bytes on older certificate/photo rows. New path uses `GET /profile/documents/{document_id}` |
| Registry push of Certificates / Photo / list sections after `Approved` | Deferred (not done on approve). When wired: reuse `document_id` already stored in child `new` (no second upload / no Garage), then `create_change_request` on the list section (`edit_action` ADD / UPDATE / DELETE; a record's `certificates` as its whole list) or, for the photo, `record_image_document_id` on the identity section. `documents/delete_documents` is never called |

What the portal gets with these answers, so it repeats none of the rules:

- **The DA record's lists** (DA Registry #66): `profile.photo` (a link that lives
  about an hour; made from the photo's document when the record carries no link),
  `profile.qualifications[]` (`id`, `education_level` (a `DA_EDUCATION_LEVEL` code), `passout_year`,
  `certificates[] {document_id, name}`, `is_main`; the main record first: the latest passout year,
  which the registry copies onto the DA record as `profile.education_tier` and `profile.passout_year`) and `profile.family_members[]` (`id`, `name`, `relationship` (a `DA_RELATIONSHIP` code),
  `date_of_birth`; also under its earlier name `profile.dependents[]`). A certificate opens through `GET /profile/documents/{document_id}`;
  `GET /profile/my_profile` adds `validation {record_found, record_status, is_active}` and the profile carries
  `internal_record_id`, `record_status`, `last_approved_at`, `last_approved_by` and `source` of the record.
  List/file edits use the same `POST /profile/change-requests` with parent `section` +
  `action` and FE-owned `changes[{property,old,new}]` (upload files via `POST /profile/uploads`
  first); decide on Desk Workflow / Approvals. Registry sync after `Approved` is deferred.
  `profile.home_address` (the registry's `address_line_1`, where the DA lives) is one
  line of up to 100 characters and changes with the Contact section (`home_address`).

- **`fields`** (both profile calls): per field `section`, `kind`, `note_required`, `profile_key` (the
  key of the same value in `profile`), `current` (the DA's value as a change would send it: the code of
  a coded field) and, for a location level and `reports_to`, `current_label` (the name). A coded field
  names its list in `master_data_list` and carries no `options`: the screen reads the list from Master
  Data (see Codes and labels). The value is checked against the list when the request is sent.
- **`list_options`** (`GET /profile/agents/{da_id}`): the fixed limits of the list and file forms only:
  `passout_year {min, max}`, `certificate {extensions, max_bytes, max_per_record}`, `photo {extensions,
  max_bytes}`. The `education_level` and `relationship` code lists are no longer in it.
- **Every change request**: parent `user`, `da_id`, `section`, `action`; child rows store
  `original_value` / `new_value` (API `old` / `new`). Submit success echoes
  `{name, da_id, section, action, status, reason, client_op_id?, changes[{property,old,new}]}`.
  List rows also carry decision flags (`can_decide`, …) and `owner_name`. Registry outcome fields
  remain on the row (`registry_sync_state`, `registry_reference`, `registry_approval`,
  `registry_error*`, `push_attempts`, `last_push_at`, `applied_at`) for when sync has already
  written them. Date-times are ISO 8601 in the site's time zone, without an offset.
- **`GET /profile/change-requests?mine=1`**: the requests the caller sent (`owner` = session user).
- **Error codes** (all HTTP 400): `OPEN_REQUEST_EXISTS` and `VALIDATION_ERROR`, with
  `details {field: message}` when one field's value is not acceptable.
| `GET /agents`, `GET /agents/{da_id}`, `GET /experts`, `GET /assignments` | Search filtered by `woreda_code` / `region_code`, then one `get_tab_records` per DA (8 workers, records cached 5 minutes; a single DA is always read live). No Master Data call: `education_tier`, `specialisation` and `position` are codes, the `education_tier` and `specialisation` filters and facets take and give codes, and `by_specialisation` of `GET /experts` is keyed by code |
| `GET /agent-imports/template`, `POST /agent-imports/validate` | DA Services only |
| `POST /agent-imports` | `upload_documents`, then `enqueue_import_file` with the intake form id and the data model id of DA Services Settings |
| `GET /agent-imports` | DA Services only (`DA Integration Event`, type `Agent Import`) |
| `GET /agent-imports/exceptions` | `search_exceptions` |

Scope is checked against the registry's own Region / Zone / Woreda codes on the record, never against anything the caller sent. The DA-ID of a Development Agent comes from their DA RBAC Assignment only.

## Profile changes

Nobody edits the register from DA Services directly. A change to an existing DA is approved in DA Services via site **Workflow / Approvals** (`docs/workflow-actions-integration.md`). Registry sync after `Approved` is **deferred** (not run on approve). Registering a new DA is unchanged.

1. **Upload (certificates / photo only).** `POST /profile/uploads` stores the file in the registry document store and returns `document_id` (+ optional URL). Nothing is attached to the DA record yet.
2. **Request.** The signed-in DA asks for their own profile (`POST /profile/change-requests` without `user_id`), or the Woreda Supervisor asks for a DA of their Woreda (`user_id` = Frappe User.name → DA-ID from `User.username`). Body: `section`, parent `action`, and FE-owned `changes[{property, old, new}]`. BE validates shape/format of `new` only (no registry read to derive `old`). The row stores `user`, fetched `da_id`, parent `section`/`action`, and child `DA Profile Change Item` rows.
3. **Pending.** Status starts `Pending`. Workflow / Approvals moves it to `Approved` or `Rejected`. Nobody decides a request they sent. Approve does **not** call the DA Registry or attach documents.
4. **Approved.** Status stays `Approved`. Deferred sync reuses `document_id` from child `new` (no re-upload).
5. **Read-back.** When a row already has `registry_sync_state = Accepted` and a `registry_reference`, the registry's decision is read (`approval_status`) when the DA's profile is viewed by an officer (at most once a minute per request: `last_checked_at`). On registry APPROVED, `registry_approval` and `applied_at` are set; status remains `Approved`.

| Status | Meaning |
| --- | --- |
| `Pending` | Waiting for a decision |
| `Approved` | Final approval in DA Services; registry sync deferred |
| `Rejected`, `Cancelled` | Final |

A field can be in one open request at a time (`Pending`, or `Approved` until `applied_at` / registry approval): a second request may change other fields of the same section, not the same field; the four location levels travel together. Every step is in the audit log (`profile_change_requested`, `profile_change_decided`, `profile_change_registry_result`, `profile_change_cancelled`), and the DA is told what really happened.

### Fields (`services/profile_fields.py`)

| Section | Request fields | Registry fields | Checks in DA Services |
| --- | --- | --- | --- |
| Contact, `da_contact_section_04` | `mobile`, `telegram`, `alternate_mobile`, `email`, `home_address` | `mobile_number`, `telegram_number`, `alternate_number`, `email`, `address_line_1` | Ethiopian phone as the registry takes it, landlines too (`^(\+251\|0)?[1-9][0-9]{8}$`), email, address one line of 100 |
| Qualifications, `da_service_section_02` ("Position and reporting" in the registry) | `position`, `specialisation`, `joined_date`, `reports_to` | `position`, `specialisation`, `joined_date`, `reports_to` | Master Data lists `DA_POSITION`, `DA_SPECIALISATION`; date `YYYY-MM-DD`, not in the future. `specialisation` for `DEVELOPMENT_AGENT` and `SENIOR_DA` only. `reports_to`: a DA-ID (`DA-…`) of an active person, not the DA, posted in the DA's Woreda or Zone; asked by the DA's Supervisor only, never in a DA's own request; not for `ADMIN`. The education level is not here: the registry refuses `education_level` on this section and copies it from the main education record |
| Identity, `da_identity_section_01` | `prefix`, `first_name`, `father_name`, `grandfather_name`, `fayda_id`, `gender`, `marital_status`, `birth_month_ec`, `birth_year_ec` | `prefix`, `first_name`, `middle_name`, `last_name`, `foundational_id`, `gender`, `marital_status`, `birth_month_ec`, `birth_year_ec` | Lists `PREFIX`, `GENDER`, `MARITAL_STATUS`; Fayda ID 16 digits; names Latin or Ethiopic letters, spaces, apostrophes and hyphens, 100 at most (the registry's rule); month 1-13. A change of a name or the Fayda ID needs a reason of at least 10 characters |
| Location, `da_location_section_03` | `region`, `zone`, `woreda`, `kebele` (Master Data codes, all four) | `geo_lowest_level_value_id`, `geo_code_hierarchy_json` | Each level a child of the one above in Master Data |

### List and file sections (`services/profile_lists.py`)

Same `POST /profile/change-requests` shape for every section (`section` + parent `action` + `changes[]`):

| Section | Parent `action` | `changes[].property` / `new` | Checks on submit |
| --- | --- | --- | --- |
| Education records | `add` / `update` / `delete` | `record:new` or `record:<id>`; object or `null` on delete | Required keys (`education_level`, `passout_year` on add); structural only |
| Family members | `add` / `update` / `delete` | `family:new` (add); `family` with matching `record_id` in old/new (update); `family` with `old.record_id` and `new: null` (delete). Legacy `family:<id>` is rejected | Required keys (`name`, `relationship` on add); `record_id` on update/delete; structural only |
| Certificates | `add` / `update` / `delete` | `certificates:<record_id>`; `new.document_id` (+ title/…) from `/profile/uploads` | `document_id` + `title` on add; file size/type checked at upload |
| Photo | `set` / `delete` | `photo`; `new.document_id` from upload, or `null` on delete | `document_id` on set; file size/type checked at upload |

Contact / Qualifications / Identity / Location use parent `action: update` and one or more scalar properties in `changes` (Location must include all four geo levels). Format/code checks apply to `new` only. Master Data / registry refusals for list codes stay at sync (or when FE already validated).

### Location changes

The chain is built from Master Data with the sender's token, never hard-coded: one entry per level from the country down (`level`, `level_id`, `level_mnemonic`, `level_value_id`, `level_value_mnemonic`) plus `lowest_level_value_id`; it is rebuilt when a registry push runs. The registry derives the names and flat codes itself. After the registry has applied a location change, the new Woreda's Supervisors are notified; DA Services ends the DA's DA RBAC Assignment (kept as history) and starts a new one with the new Region / Zone / Woreda codes. Kebele Assignments are not changed: the Administrator who approved is notified to review them. The move of the grant is all or nothing; if it fails the request stays `Approved` with `local_sync_state = Failed` and `local_sync_error`, and the Administrator is told. Until the registry re-derives the flat columns on Dev, the profile reads the location from `geo_code_hierarchy_json` first.

## Bulk import

An OAN Administrator uploads a CSV or XLSX in the registry's DA import template v3 (21 columns). DA Services checks the columns and every row first (required fields, 16-digit Fayda ID, duplicates, phone, email, EC birth month and year, joining date; row numbers follow the file). A clean file is uploaded and queued with the admin's token; the registry processes it in the background, each valid row becoming a submission on its two-stage approval. Rows it refuses appear in `GET /agent-imports/exceptions`.

## Codes and labels

Region / Zone / Woreda / Kebele are Master Data P-codes (`ET04`, `ET0403`, `ET040301`, `ET04030101`); their names come with the record.

Coded fields are returned as **codes**, on every DA read (`GET /me`, `GET /profile/my_profile`, `GET /profile/agents/{da_id}`, `GET /agents`, `GET /agents/my-team`, `POST /da-agents`, `GET /experts`, `GET /assignments`). DA Services reads no label for them.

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

## Deployment

This change needs these steps on each environment, and the UI change that resolves the labels deployed with it (until then the screens show codes):

1. Run `bench migrate` (PCR parent `section` / `action` Select fields; DA Services Settings as needed).
2. In DA Services Settings fill DA Registry Domain, DA Registry Form Register ID, DA Registry Tab ID, Master Data Domain, and for the bulk import DA Registry Intake Form ID and DA Registry Import Data Model ID. Set DA Registry Timeout only when 10 seconds is not right.
3. Remove from `site_config.json`: `da_registry_backend`, `da_registry_auth`, `da_registry_keycloak`, `da_registry_master_data_url`, `da_registry_timeout_seconds`, `da_registry_sender_app`, `da_registry_intake_form_id`, `da_registry_import_data_model_id`, `da_registry_cr_readback_seconds`. None of them is read any more.
4. Deploy APISIX from this repo (`apisix/adc.yaml` / `apisix/k8s/templates/apisix-route.yaml`): include `POST /profile/uploads` and `GET/POST /profile/change-requests` (plus legacy `GET …/file` and `GET /profile/certificates`).
5. Ensure an **active Desk Workflow** on `DA Profile Change Request` with state field `status`, states `Pending` / `Approved` / `Rejected` / `Cancelled`, and transitions **Approve** / **Reject** / **Cancel** from `Pending` for **OAN Administrator** (Cancel may also be allowed for the submitter’s role if product wants owner cancel). Without it, Approvals lists no PCR rows and `POST /approvals/action` cannot decide. Workflow is site data, not shipped as an app fixture.
6. Confirm DA Users bind the registry DA-ID in **User.username** (own-profile and PCR `user_id` → username resolution).

## Roles

| Who | DA Services role (from the IAM token: `oan-client` client roles plus the login option's default) | DA RBAC Assignment | DA Registry (`da-registry-staff-portal`) |
| --- | --- | --- | --- |
| Development Agent | Development Agent (default) | role + own `da_id` + region / zone / woreda | Data Supervisor (read only; planned, Dev still Data Editor) |
| Supervisor / Executive | Supervisor / Executive | role + woreda or region / zone | Data Supervisor (read only; planned) |
| OAN Administrator | OAN Administrator | role, no scope | Data Editor (the only token that creates a change request), Intake Officer (import), Integration Manager (exceptions) |

Roles added by hand in DA Services are reset at the user's next IAM sign-in; they must come from Keycloak.

## Errors

| Registry answer | DA Services |
| --- | --- |
| timeout, connection error, 5xx | 503, retry later |
| 4xx, including non-JSON (gateway 413, HTML 404) | the same class of error, not retried |
| 401 / 403 on the user's token | 401 / 403 with the registry's message |
| record not found | 404 |

## Testing

`postman/DA-Registry/` holds the collection and environment: folder 0 signs in through Keycloak and the staff IAM and saves `access_token` and `csrf_token`; folders 1 to 3 cover the DA, officer and administrator calls, every request with both headers. Unit tests stub `requests.post` with a fake registry shaped like the real envelopes (`tests/test_da_registry_http.py`); every other test is answered by the suite's own in-memory registry (`tests/da_registry_mock.py`, put in place by `setup.install.before_tests`); the app has no mock backend.
