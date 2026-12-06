# Registry intake form by name

| Call | What it does | Staff call (one per request) |
| --- | --- | --- |
| `GET /api/v1/da-services/registry_intake_form?form_name=<name>` | The form, exactly as the staff host renders it | `intake-form-metadata/render_intake_form` |
| `POST /api/v1/da-services/registry_intake_form` | Save one section into a draft | `intake-form-data/save_intake_form_submission` |
| `POST /api/v1/da-services/registry_intake_form/finalize` | Send the draft for approval | `intake-form-data/finalize_intake_form_submission` |
| `GET /api/v1/da-services/registry_intake_form/search?form_name=&search_text=` | Search the form's own register | `register-data/search_in_a_register` |
| `GET /api/v1/da-services/registry_intake_form/section_records?form_name=&subject_record_id=&section_register_id=` | The rows one register record has on a register of the form | `register-data/get_section_records` |

The form is picked by `form_name`; its host, `register_id` and `form_id` come
from **DA Services Settings**. Supported today: `livestock`.

## Flow

1. The frontend sends `form_name` with the SSO session it already holds:
   `Authorization: Bearer <access_token>` and `X-CSRF-Token: <csrf_token>`
   (both from `POST /sso/login`).
2. DA Services reads that form's Settings fields (below). A blank field → 500.
3. One staff call, no `get_all_registers` / `get_all_intake_forms` discovery:

   ```
   POST https://<domain>/intake-form-metadata/render_intake_form
   Authorization: <caller's bearer>
   X-CSRF-Token: <caller's csrf>          (also sent as cookie X-CSRF-Token)
   body.request_body.request_payload = {"form_id": "<form id from Settings>"}
   ```

4. The staff `response_payload` is returned unchanged as `data.intake_form`.

Dropdown values are not part of the form: each select widget names a Master Data
attribute (`widget-data-source.params.attribute_id`), read with
`GET /get_master_data?data_type=attribute&field_name=<attribute_id>`. The place
picker reads `GET /get_master_data?data_type=geo`. See `docs/master-data-api.md`.

## Settings (Desk → DA Services Settings)

| form_name | Field | Label | Development value |
| --- | --- | --- | --- |
| `livestock` | `livestock_registry_domain` | Livestock Registry Domain | `staff-livestock.development.oanstaging.com` |
| `livestock` | `livestock_registry_register_id` | Livestock Registry Register ID | `997676d3-7008-59f9-b23e-613ad79bbb08` |
| `livestock` | `livestock_registry_form_register_id` | Livestock Registry Form Register ID (the `form_id`) | `e92e8be1-207f-518e-99c2-8bc21cc1f112` |

## Render response

```json
{
  "status": "success",
  "data": {
    "form_name": "livestock",
    "register_id": "997676d3-7008-59f9-b23e-613ad79bbb08",
    "form_id": "e92e8be1-207f-518e-99c2-8bc21cc1f112",
    "intake_form": { "...": "staff render_intake_form response_payload (tabs, sections, widgets)" }
  }
}
```

## Save one section

```http
POST /api/v1/da-services/registry_intake_form
{
  "form_name": "livestock",
  "submission_id": null,
  "section_id": "livestock_farmer_lookup",
  "section_register_id": "997676d3-7008-59f9-b23e-613ad79bbb08",
  "section_payload": [{"farmer_id": "FR-0000000000", "fayda_id": "123456789012"}]
}
```

- `form_id` and `register_id` are added from Settings; the body does not send them.
- The first save sends `submission_id: null`. The response carries the draft's
  `submission_id`; every later section sends it.
- `section_id` and `section_register_id` come from the rendered form
  (`tabs[].sections[]`). `section_payload` is the section's rows, keyed by the
  field names of its widgets.
- A list section (`is_list`) belongs to another register. Each of its rows sends
  `link_internal_record_id`: the `internal_record_id` of the form's own register
  row, read from the first save's `section_payloads[].records[]` (the entry whose
  `section_register_id` is the form's `register_id`).
- `data` is the staff save payload unchanged. The registry validates the rows
  (required fields, patterns, catalog values); its refusal comes back as 502 with
  the registry's message.

## Finalize

```http
POST /api/v1/da-services/registry_intake_form/finalize
{"form_name": "livestock", "submission_id": "<submission_id>"}
```

Marks the draft FINAL and pending approval. `data` is the staff payload unchanged.

## Read what the register already holds

A form about one subject (a farmer) starts from their records. Two reads, both with the Settings `register_id`:

```http
GET /api/v1/da-services/registry_intake_form/search?form_name=livestock&search_text=FR-0000000000
```

The first 100 hits of the form's own register for the text; `data` is the staff payload unchanged. A hit
carries `internal_record_id` and `display_fields`, not the full row. The staff search is a text search, so the
caller keeps only the hits it meant (the frontend also checks the id on the row it reads back).

```http
GET /api/v1/da-services/registry_intake_form/section_records
    ?form_name=livestock&subject_record_id=<internal_record_id>&section_register_id=<register id>
```

The rows that record has on one register of the form. `section_register_id` is a section's
`section_register_id` from the rendered form: the form's own register gives the record itself, a list
section's register gives the rows linked to it (a farmer's animals). `data` is the staff payload unchanged.

Submissions that are not approved yet are not read by these routes.

## Errors

| HTTP | `error_code` | When |
| --- | --- | --- |
| 400 | — | `form_name` missing or not supported; save without `section_id`, `section_register_id` or a non-empty list of row objects; finalize without `submission_id`; search without `search_text`; section records without `subject_record_id` or `section_register_id` (no registry call) |
| 401 | `UNAUTHORIZED` | `Authorization` or `X-CSRF-Token` missing, or the staff host refused them (401/403, e.g. "CSRF token missing or invalid"). Sign in again with `POST /sso/login`. |
| 500 | `REGISTRY_NOT_CONFIGURED` | A Settings field for that form is blank; the message names it |
| 502 | `BAD_GATEWAY` | Staff answered another 4xx or a non-SUCCESS envelope, or a save/finalize returned no `submission_id` |
| 503 | `SERVICE_UNAVAILABLE` | Staff unreachable, 5xx, or not JSON |

## Adding another registry

Add one entry to `FORMS` in `da_services/integrations/registry_intake_form/client.py`
and the three matching Settings fields (domain, register id, form id). The
endpoints, the frontend calls and the error mapping stay the same.

## Relation to the `/livestock/...` routes

`GET /livestock/intake-form`, `GET` / `POST /farmers/{id}/livestock` and its `/finalize`
still work unchanged. They discover the form through `get_all_registers` +
`get_all_intake_forms` (site_config mnemonics), reshape the form, validate rows
in DA Services and check that a draft belongs to the farmer in the URL. The
routes here use the Settings ids and pass the staff payloads through as they are:
the staff host authorizes the caller and validates the rows.

Postman: `postman/RegistryIntakeForm/OAN-DA-RegistryIntakeForm.postman_collection.json`.
Code: `da_services/api/v1/registry_intake_form.py`, `da_services/integrations/registry_intake_form/`.
Tests: `da_services/tests/test_registry_intake_form.py`.
