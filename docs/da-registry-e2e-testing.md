# DA Registry end-to-end testing (Postman + APIs)

Live proof of profile PCR → Approve registry sync, document upload, common documents, Kebele Assignment APIs, and Desk User → registry assignment sync.

Collections:

- [`postman/DA-Registry/OAN-DA-Registry.postman_collection.json`](../postman/DA-Registry/OAN-DA-Registry.postman_collection.json) (+ env)
- [`postman/Workflow/OAN-DA-Workflow.postman_collection.json`](../postman/Workflow/OAN-DA-Workflow.postman_collection.json) (+ env)

**Auth rule:** registry-forwarded calls need staff IAM `Authorization: Bearer` + `X-CSRF-Token` (DA-Registry folder **0**). Password `/auth/login` is not enough for PCR Approve sync. Use local SSO accounts via `--env-var` only — never commit secrets.

## Prerequisites

| Check | Notes |
| --- | --- |
| Desk **DA Services Settings** | DA Registry Domain (reachable host, not `*.test.local`), Form Register ID, Tab ID, Timeout |
| Desk **DA Registry Config** | Document/Import buckets; Sections seeded (`identity`, `service`, `contact`, `qualification`, `dependent`) |
| Active Workflow on `DA Profile Change Request` | Required for Suite D |
| Active Workflow on `DA Kebele Assignment` | Required for Suite E Approve/Reject; list/create still work without it |
| Master Data Domain + Sync account | Required for Suite F assignment sync |
| Gateway | `base_url` `http://127.0.0.1:8200` |
| Bench web | After pulling before_save sync changes, restart `bench start` / web workers so Approve sync is loaded |
| PCR `da_id` | Must exist in the live registry or Approve correctly stays Pending with “Unable to save” |

## Suites (run order)

1. **A — Auth smoke:** folder **0** as DA → **1.1**, **1.2**; re-auth Supervisor → **2.1**, **2.7**
2. **B — PCR create:** **1.3** / **2.8** Contact; **4.14** specialisation; **4.14b** Identity; **4.2–4.3b** education; **4.10–4.11b** family; list **1.4** / **2.5**; duplicate open field → 400
3. **C — Upload + documents:** **4.6a/b** cert; **4.12a/b** photo; **4.15–4.17** common documents; **4.18** profile documents
4. **D — Approve sync:** folder **0** as Admin → folder **5** (`5.1`–`5.5`): list Pending PCRs → detail → Approve (assert `Approved`) → Reject second → bulk Approve. Desk/re-read: `registry_sync_state=Accepted`, real `registry_reference` (never `ALREADY-*`)
5. **E — Kebele Assignment:** **2.3**, **2.3b**; Approvals only if Kebele Workflow is active on the site
6. **F — Assignment sync (Desk):** User with `da_registry_id` save → Hierarchy + RBAC + Kebele; unit module `da_services.tests.test_da_registry_assignment_sync`
7. **G — Negatives:** DA → Approvals 403; bulk > 50 → 400; password JWT on upload refused (**0.6**)

## CLI

```text
postman collection run postman/DA-Registry/OAN-DA-Registry.postman_collection.json ^
  -e postman/DA-Registry/OAN-DA-Registry.postman_environment.json ^
  --env-var "username=<ID>" --env-var "password=<Pwd>" --reporters cli
```

Re-run folder **0** when switching roles or on 401. For Suite D, sign in as an approver, then run folder **5** (or Workflow collection with the same `access_token` + `csrf_token`).

## Pass criteria

- Suites A–C happy paths with staff SSO
- Suite D: Contact and/or Certificate Approve → `Approved` + `Accepted` + real registry reference
- Suite F unit module green; Desk sync does not block User save
- No committed secrets; CSRF never invented

## Local run notes (observed)

- Staff SSO folder **0** works for DA / Supervisor / Admin against `:8200` (skill accounts via `--env-var`).
- PCR **Approve** syncs to live Config domain `staff-da-registry.development.oanstaging.com` with Bearer + CSRF. Unknown `da_id` / registry validation → 400 “Unable to save”, row stays `Pending` (fail-closed).
- Live DA `DA-7485687914`: Contact, Education, Certificates, Family, Photo, Qualifications Approves → `Approved` + `Accepted` + real UUID `registry_reference` (not `ALREADY-*`). Reject path leaves `Rejected` / `Not sent`.
- Identity `marital_status`: Master Data code vs registry choice labels can refuse Approve (`REQ-VAL-001`); leave Pending / Reject — do not force Accepted.
- Fresh certificate add may refuse if registry has no Education & Professional record for that DA.
- Prefer Approving PCRs whose `da_id` exists in the live registry. OAN Administrator User Permissions on `User` must not block reading the PCR subject.
- Kebele Assignment list/create: Suite E API; create may 400 on site data. Approve/Reject need an active Kebele Workflow.
- Suite F: `bench … run-tests --module da_services.tests.test_da_registry_assignment_sync` (28 tests OK).
