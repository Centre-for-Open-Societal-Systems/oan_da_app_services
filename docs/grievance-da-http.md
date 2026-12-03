# DA Services to Grievance Service

The frontend calls DA Services. DA Services is a thin proxy: it does not hard-code roles, permissions, or geography scope. Authz is owned by the Grievance Service (via the forwarded FE bearer) and by Frappe session login. DA Services does not store grievance cases.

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
| `POST /api/v1/da-services/grievances/sync/retry` | Offline retry (not finalized yet). |

A successful submit returns `data.ticket_number` as both `ticket_id` and `ticket_number`. There is no `GET /v1/grievances/{ticket_number}`. The case is `GET /v1/grievances/{ticket_number}/timeline`: description, category, type, submitter, SLA, and timeline. Timeline rows map `created_on`, `entry_type`, `author_name`, and `body` to `timestamp`, `action`, `actor`, and `detail`. `sla_consumed_percent` is not on that SLA object.

List requests send `page`, `page_size`, and `sort_order=desc`. Rows are `data.grievances`. `creation` and `modified` become `created_at` and `updated_at`. A row has no `description`, so `subject` is `grievance_type_name` or `grievance_type`. `location` is the display string or hierarchy when the service sends one, otherwise `administrative_unit`, otherwise the `administrative_area` id. Optional filters are `status`, `category`, `location`, `from_date`, `to_date`, and `search`. Row visibility is decided upstream from the FE bearer; DA Services does not narrow by role or geography.

Options call public `GET /v1/submitters/options` for categories, types, submitter types, and channels, then `GET /v1/grievances/options` for queue `statuses`, `departments`, and `submission_channels`. Category and type rows are `{value, label, code}`. A type is listed under a category only when that row names `service_category`. The DA route forwards `service_category`, `category`, `department`, `administrative_area`, `search_country`, `country`, and `include_phone_extensions`.

Summary returns the upstream `data` object unchanged: `cards` of `status`, `label`, `order`, `is_open`, `is_terminal`, and `count`. An HTTP error, or a `200` body whose `status` is `error`, is not returned as a summary.

### Evidence

Evidence files are forwarded to the Grievance Service and are not stored in DA Services. Allowed types (upstream-owned): JPG, PNG, PDF, MP3 (voice notes). Limits: 10 MB a file, 10 files a case. Magic-byte MIME checks and virus scan happen upstream.

**On create.** `POST /api/v1/da-services/grievances` accepts JSON (no files) or `multipart/form-data` with the same scalar field names plus one or more binaries under `files` (the key `file` is accepted too). A multipart request with no usable file part is a plain create. Attaching files requires `client_op_id`; reuse the same value when retrying so a timeout cannot file a second ticket. DA Services bounds the request locally before reading it in full — files per request (`grievance_max_files`) and MB per file (`grievance_max_file_size_mb`) on DA Services Settings, both defaulting to 10 — and refuses excess with `400`. MIME type stays upstream-owned. Upstream validates files **before** inserting the case, so a refused file means no ticket. A successful create returns `201` with `data.attachments` (mapped rows; empty when none were sent). Each row uses the same shape as post-create upload: `attachment_id`, `file_name`, `mime_type`, `size_bytes`, `document_type`, `scan_status`, `scanned_at`, `uploaded_at`, `timeline_entry`. New files start as `scan_status: "Pending"`.

**After filing.** Upload more evidence with `POST .../attachments` (`multipart/form-data`, optional `document_type`). List with `GET .../attachments` (Pending and Infected included, oldest first). Open or download with `GET .../attachments/{attachment_id}/view` (inline by default; `?download=1` for Save As). DA Services checks the attachment belongs to the ticket in the path (`404` otherwise). Upstream refuses a file that is not Clean (`400` with its message).

When the Grievance Service is down the caller gets `503 SERVICE_UNAVAILABLE` and sends the request again. Evidence routes forward the FE bearer and pass upstream errors through; they do not apply DA Services role or scope checks. The whole request must also fit the site's upload limit (Frappe's `max_file_size`, 25 MB unless raised).

### Submit body

| Upstream field | Source |
|---|---|
| `submission_channel` | Always `Development Agent Assisted` |
| `client_submission_uuid` | `client_op_id` (required when files are attached; reuse the same value on retry), or a generated UUID for plain JSON creates |
| `submitter_type` | `submitter_type` (required on the DA route; the FE must send it) |
| `submitter_name` | `submitter_name`, otherwise the caller's name |
| `contact_mobile` | `contact_mobile` |
| `administrative_area` | `administrative_area` |
| `administrative_unit` | `administrative_unit` |
| `service_category` | `service_category`, otherwise `category` |
| `grievance_type` | `grievance_type`, otherwise `subcategory` |
| `description` | `description`. `subject` is prepended when it is not already in the text. The upstream service requires at least 20 characters. |
| `desired_outcome` | `desired_outcome` |
| `is_anonymous` | `0` unless the request sets it |
| `consent_given` | `1` unless the request sets it to false |
| multipart `files` / `file` | Optional create-time evidence binaries (not JSON fields) |

`priority`, `raised_for`, `farmer_id`, and `complainant_id` are not sent upstream. `subject` and `submitter_type` are required on the DA route. `farmer_id` is required locally when `raised_for` is `Farmer`.

A repeated `client_submission_uuid` does not create a second case. The service answers `This submission has already been filed as {ticket_number}`, and the wrapper returns that ticket with `sync_state: synced`. When the repeated submit carried files, the wrapper also lists the original ticket's attachments and returns them in `data.attachments`, so the caller can tell the evidence is already filed instead of uploading it again.

On submit, a timeout, connection error, or HTTP 5xx returns HTTP 503 (`SERVICE_UNAVAILABLE`). An upstream 4xx is returned to the caller. Other upstream faults return HTTP 502. Offline queue / retry is not finalized yet.

## Settings

Set **Grievance Base URL** (`grievance_base_url`) on **DA Services Settings** — same pattern as Master Data Domain. If it is blank, the client raises a configuration error (same idea as an unset master domain).

Also on the same Settings page: **Grievance Max Files Per Request** (`grievance_max_files`, default 10) and **Grievance Max File Size (MB)** (`grievance_max_file_size_mb`, default 10), which bound grievance create and attachment upload requests locally (over-limit requests get `400` before anything is sent upstream, enforced in the DA API layer); and **Grievance Timeout (Seconds)** (`grievance_timeout_seconds`, default 20) and **Grievance Transfer Timeout (Seconds)** (`grievance_transfer_timeout_seconds`, default 120, for calls that upload or download evidence), which `get_client()` reads when it builds the HTTP client. None of these come from `site_config.json`.

Example value: `https://grievance-service.development.oanstaging.com` or bare host `grievance-service.development.oanstaging.com`.

`grievance_base_url` is the Grievance **APISIX gateway** host. Public paths are `/v1/...` (no `/api`). The gateway rewrites to Frappe as `/api/v1/...`. Do not put `/api` on the base URL: `{base}/api/v1/...` through the gateway returns 404.
