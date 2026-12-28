# Registry intake form by name

| Call | What it does | Staff call (one per request) |
| --- | --- | --- |
| `GET /api/v1/da-services/get_all_intake_forms?form_name=<name>` | The registry's intake forms, to pick a `form_id` from | `intake-form-metadata/get_all_intake_forms` with the Settings `register_id`, `page_size` 100 |
| `GET /api/v1/da-services/registry_intake_form?form_name=<name>&form_id=<uuid>` | The form, exactly as the staff host renders it | `intake-form-metadata/render_intake_form` |
| `POST /api/v1/da-services/registry_intake_form` | Save one section into a draft | `intake-form-data/save_intake_form_submission` |
| `POST /api/v1/da-services/registry_intake_form/finalize` | Send the draft for approval | `intake-form-data/finalize_intake_form_submission` |
| `GET /api/v1/da-services/registry_intake_form/search?form_name=<name>&search_text=<text>` | Records of the Settings register the text finds (a Farmer ID), first 50 | `register-data/search_in_a_register`, `search_text` in `pagination_request` |
| `GET /api/v1/da-services/registry_intake_form/section_records?form_name=<name>&record_id=<id>&section_register_id=<id>` | One record's rows on a register: its own row (the Settings register), or its rows of a list section | `register-data/get_section_records` with `subject_register_id` = the Settings `register_id` |

The registry is picked by `form_name`; its host and `register_id` come
from **DA Services Settings**. The caller sends the intake form's `form_id`
with each render and save (it is not a Setting). Supported today: `livestock` and `cropsown`.

## Flow

1. The frontend lists the registry's forms with `GET /get_all_intake_forms?form_name=<name>`
   and takes the `form_id` of the form to fill.
2. The frontend sends `form_name` and `form_id` with the SSO session it already holds:
   `Authorization: Bearer <access_token>` and `X-CSRF-Token: <csrf_token>`
   (both from `POST /sso/login`).
2. DA Services reads that form's Settings fields (below). A blank field → 500 (the Error Log names it).
3. One staff call, no `get_all_registers` / `get_all_intake_forms` discovery:

   ```
   POST https://<domain>/intake-form-metadata/render_intake_form
   Authorization: <caller's bearer>
   X-CSRF-Token: <caller's csrf>          (also sent as cookie X-CSRF-Token)
   body.request_body.request_payload = {"form_id": "<form_id the caller sent>"}
   ```

4. The staff `response_payload` is returned as `data.intake_form`, with two changes:
   every code-list source (`"service": "attributes"`) and every place-list source
   (`"service": "master-data"` with `params.level_id`) is pointed at `get_master_data`.

   ```
   registry sends                                   data.intake_form carries
   "service": "attributes"                          "service": "get_master_data"
   "params": {"page_size": 500,                     "params": {"page_size": 500,
              "attribute_id": "LIVESTOCK_SEX"}                 "data_type": "attribute",
                                                               "attribute_id": "LIVESTOCK_SEX"}
   "valueKey": "value_code" or "value_id"           "valueKey": "value_id"
   ```

   `type`, `method`, `endpoint` and `labelKey` are left as sent.

   ```
   registry sends                                   data.intake_form carries
   "service": "master-data"                         "service": "get_master_data"
   "params": {"level_id": "l3"}                     "params": {"data_type": "geo",
   (column "oan-parent-column": "cluster_zone")                "field_name": "woreda",
                                                               "parent": "cluster_zone"}
   "labelKey": "level_value_mnemonic"               "labelKey": "name"
   "valueKey": "level_value_id"                     "valueKey": "id"
   ```

   `level_id` gives `field_name`: `l1` region, `l2` zone, `l3` woreda, `l4` kebele.
   `parent` is the `oan-parent-column` of the widget or column that owns the data source:
   the column whose chosen value the frontend sends as the `parent` of `get_master_data`.
   Without an `oan-parent-column`, a region gets `"parent": "ET"` and the other levels get
   no `parent`. `type`, `method`, `endpoint` and other keys such as `dependsOn` are left as sent.

   A `master-data` source without a `level_id` (the place picker and map widgets) and
   static options are not changed.

Dropdown values are not part of the form: each select widget names a Master Data
attribute (`widget-data-source.params.attribute_id`). The rewritten `params` are the
body of `POST /get_master_data` (`{"page_size", "data_type": "attribute", "attribute_id"}`);
`GET /get_master_data?data_type=attribute&field_name=<attribute_id>` reads the same list.
The place picker reads `GET /get_master_data?data_type=geo`. See `docs/master-data-api.md`.

## Settings (Desk → DA Services Settings)

| form_name | Field | Label | Development value |
| --- | --- | --- | --- |
| `livestock` | `livestock_registry_domain` | Livestock Registry Domain | `staff-livestock.development.oanstaging.com` |
| `livestock` | `livestock_registry_register_id` | Livestock Registry Register ID | `997676d3-7008-59f9-b23e-613ad79bbb08` |
| `cropsown` | `crop_registry_domain` | Crop Registry Domain | `staff-crop.development.oanstaging.com` |
| `cropsown` | `crop_registry_register_id` | Crop Registry Register ID | the Crop Sown register UUID |

The Livestock `form_id` (development: `e92e8be1-207f-518e-99c2-8bc21cc1f112`) and the Crop Sown
one are sent by the frontend. `crop_registry_form_register_id` stays in Settings for the
`/crop-sown/...` routes, which read it as the Crop Sown `register_id`.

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
  "form_id": "e92e8be1-207f-518e-99c2-8bc21cc1f112",
  "submission_id": null,
  "section_id": "livestock_farmer_lookup",
  "section_register_id": "997676d3-7008-59f9-b23e-613ad79bbb08",
  "section_payload": [{"farmer_id": "FR-0000000000", "fayda_id": "123456789012"}]
}
```

- `form_id` is required in the body; `register_id` is added from Settings.
- The first save sends `submission_id: null`. The response carries the draft's
  `submission_id`; every later section sends it.
- `section_id` and `section_register_id` come from the rendered form
  (`tabs[].sections[]`). `section_payload` is the section's rows, keyed by the
  field names of its widgets.
- A list section (`is_list`) belongs to another register. Each of its rows sends
  `link_internal_record_id`: the `internal_record_id` of the form's own register
  row, read from the newest save's `section_payloads[].records[]` (the entry whose
  `section_register_id` is the form's `register_id`).
- The sections of the form's own register (same `section_register_id` as the
  form's `register_id`) are one registry row: each save of one sends the whole
  row so far plus that row's `internal_record_id`.
- `data` is the staff save payload unchanged. The registry validates the rows
  (required fields, patterns, catalog values); its refusal comes back as 502 with
  the registry's message.

## Finalize

```http
POST /api/v1/da-services/registry_intake_form/finalize
{"form_name": "livestock", "submission_id": "<submission_id>"}
```

Marks the draft FINAL and pending approval. `data` is the staff payload unchanged.

## A form is a new record

Every submission is a new intake record for the farmer picked: the farmer is picked from the Farmer
Registry list (`GET /farmers`), and the animal pickers of the later sections offer the animals entered
in the same form.

## Reading earlier records back

A later form of a survey can start from what an earlier one recorded: a crop cultivation from the
farmer's approved plan of the season (the form's `oan-plan-pick` column). The frontend:

1. `GET /registry_intake_form/search?form_name=cropsown&search_text=FR-…`: the farmer's crop records.
2. For each, `GET /registry_intake_form/section_records?…&record_id=<internal_record_id>&section_register_id=<Settings register_id>`:
   its own row, kept when its `farmer_id`, `crop_year` and `production_season` are the ones asked and
   it is `ACTIVE`.
3. For those, `…/section_records?…&section_register_id=<planning register>`: the plans to offer.

Both are reads with the caller's session; `data` is the staff payload as a list (`[]` when it is not one).

## Errors

| HTTP | `error_code` | When |
| --- | --- | --- |
| 400 | — | `form_name` missing or not supported; search without `search_text`; section records without `record_id` or `section_register_id`; render or save without `form_id`; save without `section_id`, `section_register_id` or a non-empty list of row objects; finalize without `submission_id` (no registry call) |
| 403 | `REGISTRY_ACCESS_DENIED` | `Authorization` or `X-CSRF-Token` missing, or the staff host refused them (401/403). It is 403, not 401: the user has no access to that registry, the portal session itself is not over. |
| 500 | `REGISTRY_NOT_CONFIGURED` | A Settings field for that form is blank |
| 502 | `BAD_GATEWAY` | Staff answered another 4xx, something that is not JSON, or a non-SUCCESS envelope, or a save/finalize returned no `submission_id` |
| 503 | `SERVICE_UNAVAILABLE` | Staff unreachable or 5xx |

The `message` of these four is written for the user. It names the registry ("Livestock
Registry", "Crop Sown Registry"), says what could not be done (open this survey form, save this
step of the survey, send the survey for approval, ...) and what to do next. Examples:

| Status | Example `message` |
| --- | --- |
| 403 | Your account does not have access to the Livestock Registry, so we could not save this step of the survey. Please contact your administrator. |
| 500 | The Livestock Registry is not set up in DA Services yet, so we could not open this survey form. Please contact your administrator. |
| 502, registry gave a reason | The Livestock Registry did not accept this step: Ear tag ET1 is already registered. Please correct it and submit again. |
| 502, finalize, with a reason | The Livestock Registry did not accept the survey for approval: <reason>. Please correct it and submit again. |
| 502, no reason | The Livestock Registry could not send the survey for approval and did not say why. Please try again; if it keeps failing, contact support. |
| 503 | The Livestock Registry could not be reached, so we could not save this step of the survey. Please try again in a few minutes. |

When the registry refused and gave a reason (its `response_error_message`), that reason, as
plain text of at most 300 characters, is also returned as `details.registry_message`.
Anything else that went wrong (the host, the blank Settings field, the staff answer) is
written once to the Error Log as "Registry intake form failed" and is not returned.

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
