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

Every row also has a mandatory **Farmer Name** (`farmer_name`, Data, trimmed): a row without one,
or with only spaces, is refused from any path (`MandatoryError`, 400 through the API). Rows saved
before the field existed have no name until they are next saved with one.

### `GET /farmer-beneficiaries`

Query: optional exact-match filters `farmer_id`, `beneficiary_segment`, `region`, `zone`, `woreda`,
`kebele`, `user`; `limit` (1-500, default 100) and `start`. Rows come from `frappe.get_list`, so role
permissions and User Permissions decide which ones the caller sees.

```json
{
  "success": true,
  "data": [{"name": "FB-00012", "user": "da@example.org", "farmer_id": "FR-125", "farmer_name": "Abebe Kebede",
            "region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": "ET04-W01-K01",
            "beneficiary_segment": "BS-00001", "creation": "...", "modified": "..."}],
  "meta": {"total": 1, "limit": 100, "start": 0, "filters": {}}
}
```

### `POST /farmer-beneficiaries`

```json
{
  "farmers": [
    {"farmer_id": "FR-125", "farmer_name": "Abebe Kebede"},
    {"farmer_id": "FR-126", "farmer_name": "Almaz Tesfaye"}
  ],
  "region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": "ET04-W01-K01",
  "beneficiary_segment": "BS-00001"
}
```

- `farmers` (required): a list, or a JSON list string, of 1-500 objects. Each needs a non-blank
  `farmer_id` and `farmer_name`; both are trimmed, and a repeated `farmer_id` keeps its first entry.
- `region`, `zone`, `woreda`, `kebele`, `beneficiary_segment` (all required) are shared by every
  row; the segment must be active. `user` is the caller.
- The former `farmer_ids` (ids without names) is refused with 400: send `farmers` instead.
- Answer (201): `{"created": [rows as in GET], "skipped": ["FR-1", ...]}` and
  `meta {requested, created, skipped}`. Any failure other than a farmer already in the segment
  creates nothing.

## Errors

| Case | Answer |
| --- | --- |
| Role without create / write on the DocType | 403 `PERMISSION_DENIED` |
| Missing or blank `title` | 400 `VALIDATION_ERROR` |
| `title` already used by another segment | 400 `VALIDATION_ERROR` |
| Text longer than the field allows | 400 `VALIDATION_ERROR` |
| Unknown id on PATCH | 404 `NOT_FOUND` |
| `POST /farmer-beneficiaries`: `farmers` missing or empty, an item without `farmer_id` or `farmer_name`, or the former `farmer_ids` | 400 `VALIDATION_ERROR` |
