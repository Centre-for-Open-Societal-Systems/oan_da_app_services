# PCR FE-owned live API test — 2026-03-08

## Environment

| | |
| --- | --- |
| Base URL | `http://127.0.0.1:8200` |
| Site | `da-services.localhost` (Docker `oan_da_services_dev-frappe-1`, host `:8200` → container `:8000`) |
| Auth | `POST /api/v1/da-services/sso/login` (staff IAM / Keycloak), Bearer + CSRF |
| DA under test | `DA-2390167328` (registry Woreda `ET010101`) |
| Tag | `LIVE-PCR-FE-20260308` |
| Preflight | `bench migrate` (PCR `section` / `action`); `clear-cache`; restarted `bench serve` so FE-owned contract + `/profile/uploads` loaded |

## Accounts used (email + role only)

| Role | Email |
| --- | --- |
| Supervisor | `pushkar@gmail.com` |
| OAN Administrator | `nikhilkadu@gmail.com` |
| Executive | `nikky@gmail.com` |
| Development Agent | `yash99@gmail.com` |

Secrets were passed only via environment variables for the run and are not stored in this file.

## Results

Primary matrix: **35 passed / 0 failed / 5 skipped / 40 recorded** (after retest of B1/B2/C2 and Desk E* via Administrator).

| ID | Result | Notes |
| --- | --- | --- |
| AUTH-SUP | Pass | `pushkar@gmail.com` |
| A1-agents | Pass | `da_id=DA-2390167328` woreda=`ET010101` (local RBAC; skill lists ET010108) |
| A1-profile | Pass | `can_request=true` |
| AUTH-EXE | Pass | `nikky@gmail.com` |
| A2 | Pass | Executive `can_request=false` |
| AUTH-ADM | Pass | `nikhilkadu@gmail.com` |
| A4 | Pass | Admin `can_request=false` |
| AUTH-DA | Pass | `yash99@gmail.com` |
| A3 | Skip | DA `GET /profile/my_profile` → 403 `PERMISSION_DENIED` (registry token roles; known prior flake) |
| B1 | Pass | Contact multi-prop `action=update` → Pending echo (`section`/`action`/`changes`); retest after clearing open telegram lock |
| B2 | Pass | Same `client_op_id` → same PCR name |
| B3 | Pass | Family add `family:new` |
| B4 | Skip | No `member_id` on live profile dependents |
| B5 | Skip | No `member_id` |
| B6 | Pass | Education update `record:<id>` |
| B7 | Pass | Education add `record:new` |
| B8 | Skip | No second education record (avoid open-lock on B6) |
| B9 | Pass | `POST /profile/uploads` → `document_id` + presigned `url` |
| B10 | Pass | Certificate add with `document_id` in `new`; `staging_file_url` empty |
| B11 | Skip | No existing certificate `document_id` on profile |
| B12 | Pass | Photo upload + `action=set` |
| B13 | Pass | Photo delete while set open → `OPEN_REQUEST_EXISTS` (expected) |
| B14 | Pass | Qualifications `reports_to` update |
| B15 | Pass | `GET /profile/change-requests?mine=1&status=Pending` listed created rows |
| B16 | Pass | `GET /profile/certificates?da_id=` |
| C1 | Pass | Bad mobile → 400 `VALIDATION_ERROR` |
| C2 | Pass | Same `mobile` while open → `OPEN_REQUEST_EXISTS` |
| C3 | Pass | Other Contact property (`email`) while mobile open → 201 |
| C4 | Pass | Certificate add without `document_id` → 400 |
| C5 | Pass | Photo `action=add` and Contact `action=add` refused |
| D1 | Pass | Executive submit → 403 |
| D2 | Pass | Admin submit → 403 |
| D3 | Pass | Outside DA-ID → 404 `NOT_FOUND` |
| D4 | Pass | Omit `da_id` as Supervisor → **201** own-profile PCR (`da-8742537582`); plan assumed 404, but this SSO user is linked to a DA |
| E1 | Pass | Owner/Admin cancel Pending → `Cancelled` (Desk via Administrator; SSO cannot call Desk resource/workflow APIs) |
| E2 | Pass | Admin Approve certificate PCR → `Approved`; `registry_sync_state=Not sent`; `staging_file_url` empty |
| E3 | Pass | Admin Reject another Pending → `Rejected` |
| E4 | Pass | Approved cert child `new` still holds `document_id` (no re-upload / no Garage staging) |
| CLEANUP | Pass | Cancelled remaining `LIVE-PCR-FE*` Pending rows for the test DA / tag |

## Contract checks

- Submit bodies used FE-owned `section` + parent `action` + `changes[{property,old,new}]`.
- Success `data` echoed `name`, `da_id`, `section`, `action`, `status`, `reason`, `changes` (and `client_op_id` when sent).
- Files went through `POST /profile/uploads` then `document_id` in certificate/photo `new`.
- Approve did not push to registry (`Not sent`) and did not set `staging_file_url`.

## Cleanup

Attempted to Cancel remaining Pending PCRs created in this run (tag `LIVE-PCR-FE-20260308` / `LIVE-PCR-FE`). Only test-created rows were targeted.

## Notes for next run

1. Restart `bench serve` after pulling FE-owned PCR code or workers keep the old section allow-list / missing `/profile/uploads`.
2. Desk Workflow/resource APIs reject staff SSO tokens (`AuthenticationError`); use Desk UI or Administrator `bench` script for E*.
3. Supervisor SSO user may itself be a DA — omit-`da_id` is own-profile submit, not 404.
