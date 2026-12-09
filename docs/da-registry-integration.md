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
  else Profile change request sent (Supervisor)
    DA->>MD: POST /attributes/get_attribute_values (once per code list in the request)
  else Profile change, second approval (Administrator's token)
    DA->>MD: POST /geo/get_all_geo_levels, /geo/get_geo_level_values (location only)
    DA->>Reg: POST /register-data/search_in_a_register
    DA->>Reg: POST /change-requests/create_change_request
    Reg-->>DA: change_request_id, PENDING
    DA-->>User: Sent to registry (no wait)
  else The request is opened again, or the DA's profile is viewed (once a minute per request)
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
| `GET /profile/my_profile` | The signed-in DA's own record, read directly by the registry's record id (`User.da_registry_id`, the `da_id` claim of IAM): one `get_tab_records`, no search. That is the only registry call of this route: the record comes with its education records and family members, the photo's link is on the record, the person the DA reports to is their DA-ID only, and no document link is asked for (`GET /profile/documents/{document_id}` gives one when the DA opens a certificate). A DA-ID in that field (`DA-…`) is searched first, as for `GET /me`. 404 when the User has no id or the registry does not know it. The answer is `profile`, `pending_requests` and `validation`; what a DA may ask to change is not part of it |
| `GET /profile/agents/{da_id}` (Supervisor, Administrator) | The DA's record (one `get_tab_records` once the DA-ID's record id is known), plus the read-back of the DA's changes at `Sent to registry`, each asked about at most once a minute (`last_checked_at`). No Master Data call and no second DA lookup: `reports_to_name` and `reports_to_position` come from the DA Hierarchy node of the user bound to that DA-ID |
| `POST /profile/change-requests` | Reads only: the DA's record, one Master Data call per code list among the changed fields, the geo chain for a location change. A `DA Profile Change Request` row in DA Services |
| `GET …`, `GET …/{id}`, `POST …/{id}/cancel` | DA Services only; `GET …/{id}` always asks the registry about a change at `Sent to registry` and records the answer (this is the call the screen makes after an approval) |
| `POST /profile/change-requests/{id}/decide`, level 1 (Supervisor) | DA Services only |
| `POST /profile/change-requests/{id}/decide`, level 2 `Approve` (Administrator) | `create_change_request` on one section, with the Administrator's token. The answer comes at once: `Sent to registry` or `Registry failed`. Nothing waits for the registry's decision |
| `GET /profile/change-requests?status=a,b&woreda=a,b&section=` | DA Services only. Approvals screen: Supervisor `Pending Supervisor`; Administrator `Pending Administrator,Registry failed`. Rows carry `da_name` (the registry's name when the request was sent) |
| `POST /profile/change-requests/bulk-decide` `{ids, decision, note}` (at most 20) | As `decide` for each request; one that cannot be decided is reported, the rest go on. Approved requests answer `Sent to registry`, as `decide` |
| `POST /profile/change-requests/{id}/retry` (Administrator) | Reads the DA's record first: if it already holds the requested values (the earlier answer was lost), the request is marked Applied and nothing is created. Otherwise `create_change_request` again, with the Administrator's token |
| `POST /profile/change-requests/{id}/sync-local` (Administrator) | DA Services only: repeats the move of the DA's DA RBAC grant after an applied location change (`local_sync_state = Failed`) |
| `POST /profile/change-requests/{id}/close` (Administrator) | DA Services only |
| `GET /profile/documents/{document_id}?da_id=` (a DA: own, without `da_id`) | Reads only: `documents/get_documents` for a short-lived link. Only a document on that DA's record (the photo, a certificate) opens |
| `POST /profile/qualifications` `{action: add/update/delete, record_id, values, reason, da_id}` | Reads only, then a `DA Profile Change Request` (section `Education records`). `values`: `education_level` (a `DA_EDUCATION_LEVEL` code; its label is accepted too) and `passout_year` (EC year, 1950 to now), both needed to add; nothing else (position, specialisation and joining date are Position and reporting fields). A Development Agent or Senior DA keeps at least one record |
| `POST /profile/family-members` `{action, member_id, values, reason, da_id}` | As above (section `Family members`). `values`: `name`, `relationship` (`DA_RELATIONSHIP`), `date_of_birth` |
| `POST /profile/certificates` (multipart: `file`, `record_id`, `title`, `issuer`, `issued_on`, `expires_on`, `replaces`, `reason`, `da_id`) | Reads only. The file is kept in DA Services, private, on a request of section `Certificates`. PDF, JPG, PNG or WebP, up to 2 MB, at most 3 on a record; `replaces` is the `document_id` it takes the place of |
| `POST /profile/certificates/remove` `{record_id, document_id, reason, da_id}` | Reads only, then a request of section `Certificates` |
| `GET /profile/certificates?da_id=` | DA Services only: each certificate's title, issuer and dates with `status` (`Pending verification`, `Verified`, `Rejected`); the registry keeps the file and its name only |
| `POST /profile/photo` (multipart: `file`, `reason`, `da_id`), `POST /profile/photo/remove` | Reads only, then a request of section `Photo`. JPG, PNG or WebP, up to 2 MB (as the registry portal allows) |
| `GET /profile/change-requests/{id}/file` | DA Services only: the file a `Certificates` or `Photo` request carries, to look at before deciding |
| `decide`, level 2 `Approve`, on one of these four sections | `documents/upload_documents` for the request's file (once; a retry reuses the id), then `create_change_request` on the list section (`edit_action` ADD / UPDATE / DELETE; a record's `certificates` as its whole list) or, for the photo, `record_image_document_id` on the identity section. `documents/delete_documents` is never called |

What the portal gets with these answers, so it repeats none of the rules:

- **The DA record's lists** (DA Registry #66): `profile.photo` (a link that lives
  about an hour; made from the photo's document when the record carries no link),
  `profile.qualifications[]` (`id`, `education_level` (a `DA_EDUCATION_LEVEL` code), `passout_year`,
  `certificates[] {document_id, name}`, `is_main`; the main record first: the latest passout year,
  which the registry copies onto the DA record as `profile.education_tier` and `profile.passout_year`) and `profile.family_members[]` (`id`, `name`, `relationship` (a `DA_RELATIONSHIP` code),
  `date_of_birth`; also under its earlier name `profile.dependents[]`). A certificate opens through `GET /profile/documents/{document_id}`;
  `GET /profile/my_profile` adds `validation {record_found, record_status, is_active}` and the profile carries
  `internal_record_id`, `record_status`, `last_approved_at`, `last_approved_by` and `source` of the record.
  They change through the list and file requests in the table above, approved like every other
  profile change. `profile.home_address` (the registry's `address_line_1`, where the DA lives) is one
  line of up to 100 characters and changes with the Contact section (`home_address`).

- **`fields`** (both profile calls): per field `section`, `kind`, `note_required`, `profile_key` (the
  key of the same value in `profile`), `current` (the DA's value as a change would send it: the code of
  a coded field) and, for a location level and `reports_to`, `current_label` (the name). A coded field
  names its list in `master_data_list` and carries no `options`: the screen reads the list from Master
  Data (see Codes and labels). The value is checked against the list when the request is sent.
- **`list_options`** (`GET /profile/agents/{da_id}`): the fixed limits of the list and file forms only:
  `passout_year {min, max}`, `certificate {extensions, max_bytes, max_per_record}`, `photo {extensions,
  max_bytes}`. The `education_level` and `relationship` code lists are no longer in it.
- **Every change request**: `can_decide`, `allowed_decisions`, `can_cancel`, `can_retry`, `can_close`,
  `can_sync_local` for the caller; `requested_by_name`, `l1_by_name`, `l2_by_name`, `closed_by_name`;
  `region_name`, `zone_name`, `woreda_name` as the registry gave them when the request was sent (empty
  on older rows). `changes` is `{field: {from, to}}` (codes for a coded field), with `from_label` and `to_label` for coded and
  location fields: the labels Master Data gave when the request was sent, so the Approvals screen needs no
  lookup. `last_checked_at` is when the registry was last asked about a sent change. Date-times are ISO 8601 in the site's time zone, without an offset.
- **`GET /profile/change-requests?mine=1`**: the requests the caller sent. A Supervisor's own requests
  wait for an Administrator, so they are in no queue of the Supervisor's.
- **`GET /profile/change-requests?no_supervisor_found=1`**: the requests still at `Pending Supervisor`
  in a Woreda that had no Supervisor when they were sent. They are in no queue; the Administrator's
  screen lists them as a warning, and the remedy is to assign a Supervisor.
- **Bulk results**: each item has `ok`, `status`, `status_label`, `code` and `message`.
- **Error codes** (all HTTP 400): `ALREADY_DECIDED` (the request left the state the action needs:
  reload it), `OPEN_REQUEST_EXISTS`, `NOTHING_TO_CHANGE`, and `VALIDATION_ERROR`, with
  `details {field: message}` when one field's value is not acceptable.
| `GET /agents`, `GET /agents/{da_id}`, `GET /experts`, `GET /assignments` | Search filtered by `woreda_code` / `region_code`, then one `get_tab_records` per DA (8 workers, records cached 5 minutes; a single DA is always read live). No Master Data call: `education_tier`, `specialisation` and `position` are codes, the `education_tier` and `specialisation` filters and facets take and give codes, and `by_specialisation` of `GET /experts` is keyed by code |
| `GET /agent-imports/template`, `POST /agent-imports/validate` | DA Services only |
| `POST /agent-imports` | `upload_documents`, then `enqueue_import_file` with the intake form id and the data model id of DA Services Settings |
| `GET /agent-imports` | DA Services only (`DA Integration Event`, type `Agent Import`) |
| `GET /agent-imports/exceptions` | `search_exceptions` |

Scope is checked against the registry's own Region / Zone / Woreda codes on the record, never against anything the caller sent. The DA-ID of a Development Agent comes from their DA RBAC Assignment only.

## Profile changes

Nobody edits the register from DA Services directly. Decided 12 Nov 2026: a change to an existing DA is approved in DA Services at two levels; the registry no longer runs its own approval for change requests (registry branch `feat/change-request-no-registry-approval`, not yet on Dev). Registering a new DA is unchanged.

1. **Request.** The DA asks for a change to their own profile, or the Woreda Supervisor asks for one on a DA of their Woreda (`da_id`). One section per request, only the fields that change. An Administrator does not send requests.
2. **Level 1.** A Supervisor whose grant is on the DA's Woreda approves, rejects or asks for changes. Every Supervisor of that Woreda sees the request and is notified; the first decision wins (the row is locked while it is decided). A Supervisor's own request starts at level 2, with that Supervisor recorded as level 1.
3. **Level 2.** An OAN Administrator approves or rejects. Never the person who gave level 1, and nobody decides a request for their own DA record or one they sent.
4. **Registry.** On the level-2 approval, in the Administrator's request, DA Services creates one change request with the Administrator's token. No registry write is made in a DA's or a Supervisor's request (with the planned registry roles their tokens read only). The approval answers at once with `Sent to registry`; nothing sleeps inside the request. The registry's decision is read back (`approval_status` only; `awe_request_status_summary` is not reliable) when the request is opened (`GET /profile/change-requests/{id}`, always) and when the DA's profile is viewed by an officer (`GET /profile/agents/{da_id}`, at most once a minute per request: `last_checked_at`). The screen that approved reads the request again after a few seconds. The approval and the registry's answer to the create are committed as soon as the create has been tried (the registry write cannot be rolled back). A read-back commits what it records too (it mostly runs inside GET requests, whose writes Frappe discards) and takes the request's lock without waiting, so several calls reading the same answer at once record it, and notify the DA, once.

| Status | Meaning |
| --- | --- |
| `Pending Supervisor` | Waits for level 1 |
| `Pending Administrator` | Level 1 given, waits for level 2 |
| `Sent to registry` | Approved here and created in the registry; its decision has not been read back yet (seconds once the registry's own approval is off) |
| `Applied` | The registry says APPROVED: the register holds the new values |
| `Registry failed` | Approved here, but the registry refused it (`registry_sync_state = Refused`, with `registry_error_code` and `registry_error`), rejected it later, or was down (`Unavailable`). The Administrator retries or closes it |
| `Rejected`, `Changes requested`, `Cancelled`, `Closed` | Final |

A field can be in one open request at a time (`Pending …`, `Sent to registry`, `Registry failed`): a second request may change other fields of the same section (the mobile number while an email change waits), not the same field; the four location levels travel together. Closing a failed request frees its fields. The registry takes one pending change per DA and section: once its own approval is off that lasts seconds, and a second request it refuses meanwhile (`REQ-VAL-000`) goes to `Registry failed` for the Administrator to retry. Every step is in the audit log (`profile_change_requested`, `profile_change_level1_decided`, `profile_change_level2_decided`, `profile_change_registry_result`, `profile_change_retried`, `profile_change_closed`, `profile_change_cancelled`), and the DA is told what really happened. A request for a Woreda that has no Supervisor grant is flagged `no_supervisor_found` and logged; it still waits for a Supervisor.

### Fields (`services/profile_fields.py`)

| Section | Request fields | Registry fields | Checks in DA Services |
| --- | --- | --- | --- |
| Contact, `da_contact_section_04` | `mobile`, `telegram`, `alternate_mobile`, `email`, `home_address` | `mobile_number`, `telegram_number`, `alternate_number`, `email`, `address_line_1` | Ethiopian phone as the registry takes it, landlines too (`^(\+251\|0)?[1-9][0-9]{8}$`), email, address one line of 100 |
| Qualifications, `da_service_section_02` ("Position and reporting" in the registry) | `position`, `specialisation`, `joined_date`, `reports_to` | `position`, `specialisation`, `joined_date`, `reports_to` | Master Data lists `DA_POSITION`, `DA_SPECIALISATION`; date `YYYY-MM-DD`, not in the future. `specialisation` for `DEVELOPMENT_AGENT` and `SENIOR_DA` only. `reports_to`: a DA-ID (`DA-…`) of an active person, not the DA, posted in the DA's Woreda or Zone; asked by the DA's Supervisor only, never in a DA's own request; not for `ADMIN`. The education level is not here: the registry refuses `education_level` on this section and copies it from the main education record |
| Identity, `da_identity_section_01` | `prefix`, `first_name`, `father_name`, `grandfather_name`, `fayda_id`, `gender`, `marital_status`, `birth_month_ec`, `birth_year_ec` | `prefix`, `first_name`, `middle_name`, `last_name`, `foundational_id`, `gender`, `marital_status`, `birth_month_ec`, `birth_year_ec` | Lists `PREFIX`, `GENDER`, `MARITAL_STATUS`; Fayda ID 16 digits; names Latin or Ethiopic letters, spaces, apostrophes and hyphens, 100 at most (the registry's rule); month 1-13. A change of a name or the Fayda ID needs a reason of at least 10 characters |
| Location, `da_location_section_03` | `region`, `zone`, `woreda`, `kebele` (Master Data codes, all four) | `geo_lowest_level_value_id`, `geo_code_hierarchy_json` | Each level a child of the one above in Master Data |

Anything else is refused before a row is stored. Coded values are stored and sent as codes. The registry still checks formats, codes and duplicate Fayda IDs; its refusal (HTTP 200, `response_status` ERROR) is logged with `response_error_code` and shown to the Administrator.

### Location changes

The chain is built from Master Data with the sender's token, never hard-coded: one entry per level from the country down (`level`, `level_id`, `level_mnemonic`, `level_value_id`, `level_value_mnemonic`) plus `lowest_level_value_id`; it is rebuilt when the change is sent. The registry derives the names and flat codes itself. Level 1 is given by the Supervisor of the DA's current Woreda; the new Woreda's Supervisors are notified once the registry has applied the change. Then DA Services ends the DA's DA RBAC Assignment (kept as history) and starts a new one with the new Region / Zone / Woreda codes. Kebele Assignments are not changed: the Administrator who approved is notified to review them. The move of the grant is all or nothing; if it fails the request stays `Applied` with `local_sync_state = Failed` and `local_sync_error`, the Administrator is told, and `…/sync-local` repeats it. Until the registry re-derives the flat columns on Dev, the profile reads the location from `geo_code_hierarchy_json` first.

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

1. Run `bench migrate` (new DA Services Settings fields; `last_checked_at` on DA Profile Change Request).
2. In DA Services Settings fill DA Registry Domain, DA Registry Form Register ID, DA Registry Tab ID, Master Data Domain, and for the bulk import DA Registry Intake Form ID and DA Registry Import Data Model ID. Set DA Registry Timeout only when 10 seconds is not right.
3. Remove from `site_config.json`: `da_registry_backend`, `da_registry_auth`, `da_registry_keycloak`, `da_registry_master_data_url`, `da_registry_timeout_seconds`, `da_registry_sender_app`, `da_registry_intake_form_id`, `da_registry_import_data_model_id`, `da_registry_cr_readback_seconds`. None of them is read any more.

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
