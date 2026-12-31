# Surveys API guide for the frontend

The Surveys screens under `/surveys` and `/surveys/[id]` should call DA Services. Today they still use seed data (`SURVEY_TASKS`) and an in-memory Zustand store (`useSurveyTemplatesStore`). Replace that with the routes below.

Prefix every path with `/api/v1/da-services`. Send `Authorization: Bearer <access_token>` and `Accept: application/json`. POST/PATCH bodies are JSON. No staff CSRF pair is required (surveys are native DocTypes, same as Visits).

Success envelope:

```json
{
  "status": "success",
  "message": "...",
  "data": {},
  "meta": { "api_version": "v1" },
  "request_id": "..."
}
```

## Screens

| Route | Component | Role |
| --- | --- | --- |
| `/surveys` | `SurveyTasks` + `CreateTemplateModal` | DA lists; Supervisor/Admin also **Create template** |
| `/surveys/[id]` | `SurveyCapture` | Capture one farmer response |

Frontend sources (mock until wired):

- `src/features/surveys/data.ts` — `SurveyTask`, `Parameter`, `ResponseStatus`
- `src/features/surveys/templates.ts` — `TemplateInput`, `templateErrors`, `surveyFromTemplate`
- `src/features/surveys/store.ts` — session-only created surveys (remove once API lands)
- `src/app/(dashboard)/surveys/...`

Nav: the backend `GET /me` menu exposes `/surveys` for **DA, Supervisor, Executive and Admin**. Communications Officer must not receive it.

## What to stop using

| Current mock | Replace with |
| --- | --- |
| `SURVEY_TASKS` seed list | `GET /surveys` |
| `getSurveyTask(id)` / Zustand `created` | `GET /surveys/{id}` |
| `surveyFromTemplate` + `useSurveyTemplatesStore.add` | `POST /surveys/templates` → use returned `SurveyTask` |
| Local `answered` Set on submit | Server `answered[]` and `declined[]` on the task (blocked before the form); 409 on duplicate |
| Hardcoded kebele `"Bako 01"` for auto prefill | Prefill from the selected farmer (`GET /farmers`), not a constant |

Results analysis copy on the page (“Part 2 preview”) stays a UI note. Basic aggregates are available at `GET /surveys/{id}/results` when you wire a supervisor results view.

## Field map — Create template → API

| Modal field (`TemplateInput`) | API body |
| --- | --- |
| Template name | `name` |
| Survey type | `type` (`Satisfaction` \| `Service quality` \| `Needs assessment`) |
| Opens / Closes | `open`, `close` as `yyyy-mm-dd` |
| Farmers per DA | `targetFarmers` |
| Languages checkboxes | `languages: string[]` |
| Question prompt / type / choices / required | `questions[{ prompt, type, options, required }]` — `options` may stay comma-separated string |
| Translations (Amharic / Afaan Oromoo) | `questions[].translations` — e.g. `{ "Amharic": "...", "Afaan Oromoo": "..." }`; English stays in `prompt` |
| Assignment mode | `assignmentMode`: `Woreda` (default, every DA in the Woreda) or `Selected` |
| Selected DAs | `assignedUsers: string[]` — required when `assignmentMode = Selected`; Frappe User Link emails from FE |

Do not send consent / Farmer ID / Kebele questions: the template holds only the written questions (`p1`, `p2`, …). The capture form takes consent as its own first step and sends it as the response's `consent`; Farmer ID and Kebele come from the picked farmer. Only custom question prompts accept `translations`; language keys are normalised to `Amharic` / `Afaan Oromoo` (aliases such as `am` / `om` are accepted). English is not duplicated in `translations`.

Client validation in `templateErrors` matches the API. On success, drop Zustand; append or refetch `GET /surveys`.

Supervisor publish resolves the target Woreda from `DA Woreda` (geo masters) and checks it against the Supervisor's **active** assignment. The Woreda may be omitted only when the Supervisor has exactly one active Woreda; otherwise send `woreda`. Region-only and Zone-only grants cover Woredas beneath them. Admin must include `woreda`; `region` / `zone` are optional consistency checks and are rejected if they do not match the hierarchy. Do not invent or cache geographic scope in the browser: the server response is authoritative.

## Field map — SurveyTask ← API

The list and detail payloads use the same camelCase names the UI already types:

| UI (`SurveyTask`) | API |
| --- | --- |
| `id` | `id` |
| `name` | `name` |
| `templateVersion` | `templateVersion` |
| `type` | `type` |
| `window.open` / `window.close` | display strings (`08 Sep 2026`) |
| — | also `window_open` / `window_close` ISO for edits |
| `languages` | `languages` |
| `targetFarmers` | `targetFarmers` |
| `collected`, `queued`, `answered` | same |
| `status` | `Open` \| `Closing soon` \| `Closed` |
| `estMinutes` | `estMinutes` |
| `assignmentMode` | `Woreda` \| `Selected` |
| `assignedUsers` | Active User Links from assignment marker Tasks; present on template list/detail |
| `assignedDaIds` | Echo of marker Task `da_id` when `fetch_from: user.username` filled it (may be empty) |
| `parameters[]` | `id`, `order`, `prompt`, `type`, `required`, `options?`, `helper?`, `prefill?`, `translations?`, `condition?`. `translations` maps `Amharic` / `Afaan Oromoo` to text; `prompt` is English. |

Filters on the list: `status`, `type`, `language`, `woreda`, `q`. List/detail scope is Role DocPerm + User Permissions (Woreda); a DA sees a Selected-mode survey only when they are one of its `assignedUsers` (Supervisors and above see all). Agent rows (`GET /agents`, `GET /agents/my-team`) carry `user`, the DA's portal User, to send as `assignedUsers`.

## Farmer picker and prefill

Use the existing farmer list; do **not** add a survey-specific farmer endpoint:

```http
GET /api/v1/da-services/farmers?current_page=1&page_size=50
```

The list is the Farmer Registry search (see [da-farmer-registry.md](da-farmer-registry.md)); the backend fills `woreda_code`
/ `kebele_code` etc. from the caller's User Permissions. Use the row's `farmer_id` (canonical internal
id) as the capture value, and show `reg_id` / name for the user.

On selection, prefill the standard questions locally:

| Parameter | Prefill |
| --- | --- |
| `p2` Farmer ID | selected farmer's `reg_id` (`FR-…`) |
| `p3` Kebele | selected farmer's `kebele` |

Send `p2` / `p3` in `answers` with the selected farmer's values, and the farmer's Kebele as
`kebele`; the server stores what it is sent.

## Field map — Capture → API

| Capture UI | `POST /surveys/{id}/responses` |
| --- | --- |
| Selected farmer | `farmer_id` |
| Selected farmer's name | `farmer_name` (optional; stored and returned by `GET /surveys/{id}/responses`, and in the XLSX export) |
| Farmer's Kebele | `kebele` |
| Consent granted / declined | `consent`: `granted` \| `declined` |
| Answers by parameter id | `answers`: `{ [parameterId]: string \| string[] }` |
| Submit online | omit `sync_state` or send `Synced` |
| Submit offline | `sync_state`: `Queued` |
| Declined consent | `consent: "declined"` with `sync_state: "Declined"` |
| Collector (Supervisor / Admin on behalf of a DA) | `da_id` |

The endpoint only saves: the response is `{ "message": "Survey response saved" }` with no
data. Region / Zone / Woreda are copied from the survey; `da_id` defaults to the signed-in
DA. A farmer responds to a survey once: a second response for the same survey + `farmer_id`
(any collector, declined included) is **409 `DUPLICATE_ENTRY`**; disable the farmer in the picker
once they are in `answered[]`. There is no farmer scope check, survey-window check, idempotent
replay or answer validation in the API; the UI keeps the capture screen read-only outside the window
and refreshes `answered[]` after a save.

### Status codes to handle

| Status | Meaning | UI |
| --- | --- | --- |
| 201 | Response stored | Show success / next farmer |
| 400 | A DocType rule failed (missing farmer, bad `consent` / `sync_state`) | Show the validation message |
| 403 | Not allowed by DocPerm / scope: a DA saving for another DA or outside their area, a Supervisor outside theirs | Show the server message |
| 404 | Unknown survey | Ask the user to reload |

## Excel export (Supervisor / Executive / Admin)

```http
GET /api/v1/da-services/surveys/{id}/responses/export
Authorization: Bearer <access_token>
```

The response is a binary XLSX download (not the JSON envelope). Use `response.blob()`,
read `Content-Disposition` for the filename, and trigger a browser download. Do **not**
build the survey workbook in the browser.

- 200 → `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`,
  filename `survey-{id}-responses.xlsx`
- 403 → survey outside the caller's scope
- 404 → unknown survey

The workbook holds the responses the caller may read (permission query): an officer gets
their scope, a DA only the rows they collected. It contains farmer identifiers and location.

Columns are listed in [surveys-integration.md](surveys-integration.md#excel-export-get-surveysidresponsesexport).

## Confirmed behaviour (do not build removed flows)

1. Direct submission only: send `Queued` or `Synced`; `Draft` is 400. Historical drafts
   remain read-only for display/export.
2. Create equals publish; there is no Woreda approval or separate publish step.
3. Surveys are Woreda-wide by default or individually assigned to selected DAs.
4. Custom prompts support Amharic / Afaan Oromoo `translations`; no skip logic, lookup or
   other advanced questionnaire authoring is being added.
5. One response per farmer per survey, declined responses included; submitted responses are
   immutable and there is no correction workflow.
6. Export is complete (all base columns + all parameters); no extra filtering/column picker.

Remaining open items are engineering follow-ups only: richer field validation, clock-skew
handling, and paged/async export for large surveys.

## Sequence

```mermaid
sequenceDiagram
  actor User
  participant Page as Surveys UI
  participant DA as DA Services

  User->>Page: Open /surveys
  Page->>DA: GET /surveys?status&type&language&woreda&q
  DA-->>Page: SurveyTask[]
  User->>Page: Create template (Supervisor)
  Page->>DA: POST /surveys/templates
  DA-->>Page: { id }
  User->>Page: Collect response
  Page->>DA: GET /surveys/{id}
  DA-->>Page: parameters + answered
  User->>Page: Submit
  Page->>DA: POST /surveys/{id}/responses
  DA-->>Page: message only
```

## Optional supervisor APIs (no UI yet)

| Need | Route |
| --- | --- |
| Edit window / close survey | `PATCH /surveys/templates/{id}` |
| Change questions with no collected responses | `PATCH` with `questions`; updates the existing template and bumps its version |
| Change questions after responses exist | `PATCH` with `questions`; creates a new template version with the submitted questions and zero responses. The original template, its questions and existing responses remain unchanged |
| Change Woreda-wide / selected-DA assignment | `PATCH` with `assignmentMode` / `assignedUsers` |
| Response list | `GET /surveys/{id}/responses?farmer_id&da_id&region&zone&woreda&kebele` |
| Basic results | `GET /surveys/{id}/results` |

## Auth and roles

| Role | List / capture | Create template | Results | XLSX export |
| --- | --- | --- | --- | --- |
| DA | yes | no | no | no |
| Supervisor | yes | yes | yes | yes |
| Admin | yes (nav + create) | yes (+ `woreda`) | yes | yes |
| Executive | list / detail / results read | no | yes | yes |
| Communications Officer | no | no | no | no |

Dual role: a user with DA plus Supervisor/Executive is treated as the officer for response
listing and export only while the officer assignment is active; otherwise they fall back to
their own DA rows and cannot export. The UI must not infer officer visibility from the role
string alone.

## Frontend repository and files for the separate PR

This repository is backend-only. The UI changes belong in the separate Next.js portal
repository (`src/features/surveys/*`, `src/app/(dashboard)/surveys/*`, `lib/rbac.ts`,
`lib/export.ts`). Required follow-up there:

1. Wire `features/surveys` to these routes; remove the `SURVEY_TASKS` seed data and Zustand store.
2. Farmer picker calls `GET /farmers`; remove `FARMERS` mock slugs.
3. Prefill `p2` / `p3` from the selected farmer, not a hardcoded Kebele.
4. Handle 400 / 403 / 404 as described above.
5. Add the server XLSX download button for Supervisor / Executive / Admin.
6. Add `/surveys` to the Executive nav in `lib/rbac.ts` if it is hard-coded there; the backend
   `GET /me` menu already includes it.
7. Sync queue entity `"Survey response"` can later POST with `sync_state: Queued` then retry as `Synced`.
8. Create modal cannot author `condition` or `lookup` questions; seed templates may still expose them on GET.
