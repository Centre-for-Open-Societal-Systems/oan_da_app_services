# Beneficiary Segments (Model Farmer packages)

Backend contract for the Beneficiary Segment list / create / update API. Screen
map: [api-da-screens.md](api-da-screens.md) §2.11. Postman:
`postman/Beneficiary/OAN-DA-Beneficiary.postman_collection.json`.

Base path: `/api/v1/da-services`. Send `Authorization: Bearer <access_token>`.

## Access and validation

Both are Frappe's. Who may create and update is the `Beneficiary Segment`
DocType's role permission (Role Permission Manager); a role without it gets
`403 PERMISSION_DENIED`. The handlers hold no role list of their own.

The fields are validated by the DocType on insert / save: `title` is required
and unique, and the text fields follow their field length. A refused value is a
`400 VALIDATION_ERROR` with Frappe's message (for example `Title must be unique`).

## DocType

| Field | Type | Notes |
| --- | --- | --- |
| `name` | id | `BS-00001`, set by the backend |
| `title` | Data | Required, unique |
| `short_desc` | Data | Optional |
| `long_desc` | Long Text | Optional |
| `is_active` | Check | Default `1` |

## `GET /beneficiary-segments`

Query: `search` (title or short description), `limit` (1-500, default 100),
`start`, `get_count`, `include_inactive`.

Returns the active segments, newest first. `get_count=true` adds
`farmer_beneficiary_count` to each row.

`include_inactive=true` also returns the switched-off segments and adds
`is_active` to each row. It is honoured for a caller with write permission on the
DocType and ignored for everyone else (`meta.include_inactive` says which).

## `POST /beneficiary-segments`

Body:

| Field | Required | Notes |
| --- | --- | --- |
| `title` | yes | Unique |
| `short_desc` | no | |
| `long_desc` | no | |
| `is_active` | no | Default `true` |

Response `201`:

```json
{
  "status": "success",
  "data": { "name": "BS-00001", "title": "…", "short_desc": "…", "long_desc": "…", "is_active": 1 }
}
```

## `PATCH /beneficiary-segments/{id}`

Body: any of `title`, `short_desc`, `long_desc`, `is_active`. Only what is sent
changes. A description sent as `""` is cleared. `{"is_active": false}` switches
the segment off: it leaves the active list and its Farmer Beneficiaries stay as
they are. The response is the same row shape as create.

There is no delete.

## Farmer Beneficiary: one row per farmer and segment

A farmer is in a Beneficiary Segment at most once. The DocType's `validate` refuses a second
Farmer Beneficiary with the same `farmer_id` (trimmed) and `beneficiary_segment`, from any path
(API, Desk, import), and refuses moving a row into a segment the farmer is already in:
`DuplicateEntryError` (409 `DUPLICATE_ENTRY` through the API). The same farmer may be in several
segments. `POST /farmer-beneficiaries` checks first and lists such farmers in `skipped` instead of
failing.

## Errors

| Case | Answer |
| --- | --- |
| Role without create / write on the DocType | 403 `PERMISSION_DENIED` |
| Missing or blank `title` | 400 `VALIDATION_ERROR` |
| `title` already used by another segment | 400 `VALIDATION_ERROR` |
| Text longer than the field allows | 400 `VALIDATION_ERROR` |
| Unknown id on PATCH | 404 `NOT_FOUND` |
