# DA Services to Grievance Service

The frontend calls DA Services. DA Services is a thin proxy: it does not hard-code roles, permissions, or geography scope. Authz is owned by the Grievance Service (via the forwarded FE bearer) and by Frappe session login. DA Services does not store grievance cases.

**Responses are not remapped.** Every grievance route returns the Grievance Service's `data` payload as it arrives, inside the DA success envelope (`status`/`data`/…). No field is renamed, dropped, nested, or synthesized. FE consumes the Grievance Service's own field names (for example `submitter_name`, `creation`, `attachment`, `submitter.farmer_id`).

## Authentication

Calls forward the frontend's `Authorization: Bearer {token}` to the Grievance Service. There is no CSRF header and no site-config service-account login. A missing bearer is an error. Upstream refusals (4xx/5xx) are wrapped and returned to the FE.

Officer actions (resolve, reopen, close, reassign) are not exposed on the DA routes.

## Calls

| DA route | Upstream |
|---|---|
| `POST /api/v1/da-services/grievances` | `POST /v1/grievances` |
| `GET /api/v1/da-services/grievances/{ticket}` | `GET /v1/grievances/{ticket_number}/timeline` |
| `GET /api/v1/da-services/grievances/{ticket}/timeline` | `GET /v1/grievances/{ticket_number}/timeline` |
| `GET /api/v1/da-services/grievances` | `GET /v1/grievances` |
| `GET /api/v1/da-services/grievances/summary` | `GET /v1/grievances/summary` |
| `GET /api/v1/da-services/grievances/options` | `GET /v1/submitters/options` (no bearer), then `GET /v1/grievances/options` |
| `POST /api/v1/da-services/grievances/{ticket}/attachments` | `POST /v1/grievances/{ticket_number}/attachments` (multipart) |
| `GET /api/v1/da-services/grievances/{ticket}/attachments` | `GET /v1/grievances/{ticket_number}/attachments` |
| `GET /api/v1/da-services/grievances/{ticket}/attachments/{attachment_id}/view` | `GET /v1/grievances/{ticket_number}/attachments`, then `GET /v1/attachments/{attachment_id}/view` |
| `GET /api/v1/da-services/farmers/{farmer_id}/documents` | `GET /v1/farmers/{farmer_id}/documents` |
| `GET /api/v1/da-services/farmers/{farmer_id}/documents/{attachment_id}/view` | Farmer documents list for the caller's page (membership check), then `GET /v1/attachments/{attachment_id}/view` |
| `POST /api/v1/da-services/grievances/sync/retry` | Offline retry (not finalized yet). |

A successful submit returns HTTP 201 with the upstream response `data` as sent. There is no `GET /v1/grievances/{ticket_number}`. The case is `GET /v1/grievances/{ticket_number}/timeline`: description, category, type, submitter (including `submitter.farmer_id`), SLA, and timeline — returned exactly as the service sends it, so the detail and timeline DA routes return the same upstream payload.

List returns the upstream `data` exactly (`{items, pagination}`). Requests send `page`, `page_size`, and `sort_order=desc`. Optional filters are `status`, `category`, `location`, `from_date`, `to_date`, `search`, and `farmer_id` (exact match, STG-530; `farmer_id` on each row is null when the grievance was filed without one or the submitter is hidden). Row visibility is decided upstream from the FE bearer; DA Services does not narrow by role or geography.

#### Sorting

The FE picks the order with the Grievance Service's own `sort_by` and `sort_order`. DA Services forwards both as sent, without checking them; the Grievance Service owns the allowed values and does the ordering, and DA Services never reorders rows.

Values the Grievance Service accepts (for reference; the Grievance Service is the source):

| `sort_by` | Label |
|---|---|
| `creation` | Date submitted (default) |
| `modified` | Last updated |
| `ticket_number` | Ticket number |
| `status` | Status |
| `sla_due_date` | SLA due date |
| `service_category` | Category |
| `grievance_type` | Grievance type |
| `escalated` | Escalated or not |

- `sort_order` is `asc` or `desc` (default `desc`).
- The Grievance Service matches `sort_by` exactly (lowercase). An unknown `sort_by` is not an error: it sorts by `creation`. `sort_order` is case-insensitive; anything other than `asc` is treated as `desc`. Send the values exactly as listed.
- Blank or absent means the default. With neither sent, the upstream call is unchanged: `sort_order=desc` and no `sort_by`.
- The Grievance Service always lists escalated grievances first (`escalated desc`, then `sort_by`), unless `sort_by=escalated`. So with the default order a newly raised grievance can land on page 2 or 3; `sort_by=escalated&sort_order=asc` lists non-escalated grievances first, newest first, which puts a newly raised grievance on top.

Options merges two upstream payloads as sent: public `GET /v1/submitters/options` (categories, types, submitter types, channels) plus `statuses`, `departments`, `submission_channels`, and `officers` from `GET /v1/grievances/options`. No category tree is built and no field is renamed. The DA route forwards `service_category`, `category`, `department`, `administrative_area`, `search_country`, `country`, and `include_phone_extensions`.

Summary returns the upstream `data` object unchanged: `cards` of `status`, `label`, `order`, `is_open`, `is_terminal`, and `count`. An HTTP error, or a `200` body whose `status` is `error`, is not returned as a summary.

### Evidence

Evidence files are forwarded to the Grievance Service and are not stored in DA Services. Allowed types (upstream-owned): JPG, PNG, PDF, MP3 (voice notes). Limits: 10 MB a file, 10 files a case. Magic-byte MIME checks and virus scan happen upstream.

**On create.** `POST /api/v1/da-services/grievances` accepts JSON (no files) or `multipart/form-data` with the same scalar field names plus one or more binaries under `files` (the key `file` is accepted too). A multipart request with no usable file part is a plain create. Attaching files requires `client_op_id`; reuse the same value when retrying so a timeout cannot file a second ticket. DA Services bounds the request locally before reading it in full — files per request (`grievance_max_files`) and MB per file (`grievance_max_file_size_mb`) on DA Services Settings, both defaulting to 10 — and refuses excess with `400`. MIME type stays upstream-owned. Upstream validates files **before** inserting the case, so a refused file means no ticket. A successful create returns the upstream `data` as sent, including its `attachments` rows when files were sent.

**Rows are passed through as sent.** Upload (201) and list responses are the service's rows unchanged: the upload names the row id `attachment`, the ticket list names it `name`; timestamps, `scan_status` (a new file is `"Pending"` until the service's virus scan finishes, then `Clean` or `Infected`), and uploader fields are passed on untouched.

**After filing.** Upload more evidence with `POST .../attachments` (`multipart/form-data`, optional `document_type`). List with `GET .../attachments` (Pending and Infected included, oldest first). Open or download with `GET .../attachments/{attachment_id}/view` (inline by default; `?download=1` for Save As).

View returns the file itself, not JSON. The service reads an attachment by its id alone, so DA Services first checks the attachment is on the ticket in the path (`404` otherwise). The service refuses a file that is not Clean; that comes back as `400` with its message.

When the Grievance Service is down the caller gets `503 SERVICE_UNAVAILABLE` and sends the files again. Evidence routes forward the FE bearer and pass upstream errors through; they do not apply DA Services role or scope checks. The whole request must also fit the site's upload limit (Frappe's `max_file_size`, 25 MB unless raised).

### Farmer documents (STG-530)

The Farmer Profile Documents tab lists every document attached to any grievance filed with a given `farmer_id`, newest first.

`GET /api/v1/da-services/farmers/{farmer_id}/documents` forwards only `page` (default 1), `page_size` (default 20, upstream range 1–100), `document_type`, `scan_status` (Pending/Clean/Infected/Failed), `from_date`, and `to_date`. The upstream `{items, pagination}` payload is returned as sent: each item has `attachment`, `ticket_number`, `file_name`, `mime_type`, `size_bytes`, `document_type`, `timeline_entry`, `scan_status`, `scanned_at`, `uploaded_by_user`, `uploaded_by_submitter`, `uploaded_on`, and `view_url`. `view_url` is null until the scan is Clean — show those files as not yet available. A farmer with no documents the caller may see returns `200` with an empty `items` list. Visibility is decided upstream from the FE bearer (the caller sees only documents from grievances they can already open).

`GET /api/v1/da-services/farmers/{farmer_id}/documents/{attachment_id}/view` opens one of those documents in the DA panel. Because the service reads an attachment by its id alone, DA Services first checks the attachment appears in that farmer's documents for this caller (`404` otherwise, including when it belongs to a different farmer), then streams `GET /v1/attachments/{attachment_id}/view`. The check runs on one list page only — the FE passes the same `page` / `page_size` it used for the list call the document was opened from (defaults 1 and 20), and there is no scan across pages, so a document that is not on that page is a `404`. Inline by default, `?download=1` for Save As; the service's not-Clean refusal comes back as `400`.

The `farmer_id` is passed exactly as given (trimmed only, case-sensitive, never translated to a Farmer Registry internal id and never checked against the registry). It must be the same id that was sent when the grievance was raised; any other id simply matches no grievances.

### Submit body

Request-side translation is unchanged (DA inbound names are mapped once, here):

| Upstream field | Source |
|---|---|
| `submission_channel` | Always `Development Agent Assisted` |
| `client_submission_uuid` | `client_op_id` (required when files are attached; reuse the same value on retry), or a generated UUID for plain JSON creates |
| `submitter_type` | `submitter_type` (required on the DA route; the FE must send it) |
| `submitter_name` | `submitter_name` (the farmer's name when raising for a farmer, sent by the FE), otherwise the caller's name |
| `farmer_id` | `farmer_id` — sent whenever the DA request carries one (STG-530, optional upstream; omitted when blank). Upstream stores it exactly and validates its shape; an invalid value is refused upstream and no grievance is filed |
| `contact_mobile` | `contact_mobile` |
| `contact_email` | `contact_email` |
| `administrative_area` | `administrative_area` |
| `administrative_unit` | `administrative_unit` |
| `service_category` | `service_category`, otherwise `category` |
| `grievance_type` | `grievance_type`, otherwise `subcategory` |
| `description` | `description`. `subject` is prepended when it is not already in the text. The upstream service requires at least 20 characters. |
| `desired_outcome` | `desired_outcome` |
| `is_anonymous` | `0` unless the request sets it |
| `consent_given` | `1` unless the request sets it to false |
| `skip_duplicate_check` | Optional, for voice filings. `1`, `true`, `yes` or `on` sends `1`; absent or false omits the field. The Grievance Service honours it only when the filing includes at least one `audio/*` attachment and otherwise ignores it; DA Services forwards the flag either way |
| multipart `files` / `file` | Optional create-time evidence binaries (not JSON fields) |

`priority`, `raised_for`, and `complainant_id` are not sent upstream. `subject` and `submitter_type` are required on the DA route. `farmer_id` is required locally when `raised_for` is `Farmer`.

A repeated `client_submission_uuid` does not create a second case. The service answers `This submission has already been filed as {ticket_number}`; upstream replies with an error body rather than a success payload, so this replay is the one response DA Services synthesizes: `data` is `{"ticket_number": "<original ticket>"}` with HTTP 201. When the repeated submit carried files, the wrapper also lists the original ticket's attachments and returns them in `data.attachments`, so the caller can tell the evidence is already filed instead of uploading it again.

On submit, a timeout, connection error, or HTTP 5xx returns HTTP 503 (`SERVICE_UNAVAILABLE`). An upstream 4xx is returned to the caller. Other upstream faults return HTTP 502. Offline queue / retry is not finalized yet.

## Settings

Set **Grievance Base URL** (`grievance_base_url`) on **DA Services Settings** — same pattern as Master Data Domain. If it is blank, the client raises a configuration error (same idea as an unset master domain).

Also on the same Settings page: **Grievance Max Files Per Request** (`grievance_max_files`, default 10) and **Grievance Max File Size (MB)** (`grievance_max_file_size_mb`, default 10), which bound grievance create and attachment upload requests locally (over-limit requests get `400` before anything is sent upstream, enforced in the DA API layer); and **Grievance Timeout (Seconds)** (`grievance_timeout_seconds`, default 20) and **Grievance Transfer Timeout (Seconds)** (`grievance_transfer_timeout_seconds`, default 120, for calls that upload or download evidence), which `get_client()` reads when it builds the HTTP client. None of these come from `site_config.json`.

Example value: `https://grievance-service.development.oanstaging.com` or bare host `grievance-service.development.oanstaging.com`.

`grievance_base_url` is the Grievance **APISIX gateway** host. Public paths are `/v1/...` (no `/api`). The gateway rewrites to Frappe as `/api/v1/...`. Do not put `/api` on the base URL: `{base}/api/v1/...` through the gateway returns 404.
