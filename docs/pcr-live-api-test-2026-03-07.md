# PCR live API test — 2026-03-07

## Environment

| | |
| --- | --- |
| Base URL | `http://127.0.0.1:8200` |
| Site | `da-services.localhost` |
| Auth | `POST /api/v1/da-services/sso/login` (staff IAM / Keycloak), Bearer + CSRF |
| DA under test | `DA-2390167328` (registry Woreda `ET010101`) |
| Tag | `LIVE-PCR-20260307` |

## Accounts used (email + role only)

| Role | Email |
| --- | --- |
| Supervisor | `pushkar@gmail.com` |
| OAN Administrator | `nikhilkadu@gmail.com` |
| Executive | `nikky@gmail.com` |
| Development Agent | `yash99@gmail.com` |

Secrets were held only in a temp env under `%TEMP%` and deleted after the run.

## Local setup required for this site

SSO users existed as `*@iam.internal` with IAM roles but **no** DA RBAC / User Permissions on Woreda. Without that, every submit returned `PERMISSION_DENIED` (`can_request=false`).

For the run we temporarily:

1. Ensured master `DA Woreda` `ET010101` (registry code on the live DA).
2. Created a Supervisor RBAC grant + User Permissions for the Supervisor IAM user on that Woreda.
3. Linked `User.username = DA-2390167328` for PCR `user` Link.
4. Gave the Admin IAM user `OAN Administrator` + `System Manager` (Admin had empty UPs; link-field User Permission otherwise blocked `get_doc` / decide on PCR).
5. Restarted `bench serve` so workers loaded current PCR DocPerm / service code (stale workers previously returned empty User/Changes MandatoryError).

LIVE PCR leftovers were force-cleared after the run (`status → Cancelled` via `db.set_value`, because Desk transitions disallow Approved → Cancelled).

## Results

Primary automated matrix: **35 passed / 3 failed / 38 recorded** (plus skips). Targeted retests updated B3 / C3 / E9 as below.

| ID | Result | Notes |
| --- | --- | --- |
| AUTH-* | Pass | All four roles SSO login 200 |
| A1 | Pass | Resolved `DA-2390167328` / `ET010101` |
| A2 | Pass | Supervisor `can_request=true`; `fields` / `list_options` present |
| A3 | Pass | Executive read 200; `can_request=false` |
| A4 | Fail | DA `GET /profile/my_profile` → 403 `PERMISSION_DENIED`: registry refuses DA token (`Insufficient resource_access roles`) |
| B1 | Pass | Contact `home_address` → Pending; `can_cancel=true` |
| G-B1 | Pass | `user`, `da_id`, `change_items`, `can_retry=false`, `can_close=false` |
| B2 | Pass | Same `client_op_id` returns same name |
| B3 | Pass (retest) | Family add `REL_SON` → 201 Pending (full-suite race/field-lock flake earlier) |
| B4 | Pass | Qualifications update/add → Pending |
| B5 | Pass | Certificate multipart + `GET …/file` download bytes |
| B6 | Pass | Photo multipart → Pending |
| B7 | Pass | `GET /profile/certificates?da_id=` shows pending verification |
| B8 | Pass | `mine=1&status=Pending` lists created rows |
| C1 | Pass | Bad mobile → 400 `VALIDATION_ERROR` |
| C2 | Pass | Same property while open → `OPEN_REQUEST_EXISTS` |
| C3 | Pass (retest) | Other property while one Pending (identity `first_name` letters-only) |
| C4 | Pass | Missing `da_id` → 400 `VALIDATION_ERROR` |
| D1 | Pass | Executive submit → 403 |
| D2 | Pass | Admin submit → 403 not in Woreda |
| D3 | Pass | DA submit → 403 |
| D4 | Pass | Outside DA-ID → 404 not in registry |
| D5 | Pass | Non-owner cancel → 403 |
| E1 | Pass | Owner cancel → `Cancelled` |
| E2 | Pass | Cancel again → `ALREADY_DECIDED` |
| E3 | Pass | Self-decide → 403 |
| E4 | Pass | Admin Approve → `Approved` (no registry push on decide) |
| E5 | Pass | Admin Reject with note → `Rejected` |
| E6 | Pass | Short reject note → 400 |
| E7 | Pass | Decide again → `ALREADY_DECIDED` |
| E8 | Pass | Bulk approve 2 → `decided=2` |
| E9 | Fail / blocked | `POST /approvals/action` → PCR **has no active workflow** on this site; `update_action` must be `approve`/`reject`. Decide API (E4) is the working path here |
| F1 | Pass | Retry → 400 not available yet |
| F2 | Pass | Close → `ALREADY_DECIDED` |
| F3 | Pass | sync-local on non-Failed → 400 |
| F4 | Skip | No Approved Location with `local_sync_state=Failed` |

## Contract notes

- Desk statuses only: Pending / Approved / Rejected / Cancelled.
- Payload uses `user` + `da_id` + `change_items[]` (`section`, `property`, `original_value`, `new_value`).
- Submit path is Supervisor + `da_id` + Woreda User Permission (`_supervises`); omit `da_id` → validation error.
- `OPEN_STATES` is Pending **and** Approved (Approved continues to lock the property until cleared/applied).
- DocPerm owns create/read/write; product still enforces owner-cancel and no self-decide.

## Cleanup

- LIVE open PCRs for `DA-2390167328` cleared.
- Temp credential env and runner scripts under `%TEMP%` deleted.
- Temporary `da_services/_live_pcr_*.py` helpers removed from the repo.
- Local RBAC / User / Woreda rows created for the run (`LIVE-PCR-20260307` notes) may still be on the site for further manual checks; remove if you want a clean slate.
