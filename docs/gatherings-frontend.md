# Gatherings frontend mapping

Backend contract: [gatherings-integration.md](gatherings-integration.md).
Screen map: [api-da-screens.md](api-da-screens.md) §2.Gatherings.

The FE portal is expected under `DA-registry-frontend`. This doc maps UI → API.
Do not hardcode fixture farmers or invent kebele codes in the page.

## Sequence

1. SSO login → Bearer token.
2. Farmer picker: `GET /api/v1/da-services/farmers` (Farmer Registry search, geo filters from the DA's User Permissions;
   see [da-farmer-registry.md](da-farmer-registry.md)). Select **1–20** farmers and keep each row's **name** and **phone**.
3. DA enters **Venue** (required), optional landmark + map pin. Do **not** collect
   free-text address or region/zone/woreda/kebele — server stamps those from the
   DA's Effective Kebele Assignment as `Venue, Kebele, Woreda, Zone, Region`.
4. `POST /api/v1/da-services/gatherings` with required `user` and `farmers[]`
   (`farmer_id`, `farmer_name`, `phone` each required). No session fallback.
5. List / detail / cancel as needed.

## UI → API field map

| UI field | API field | Notes |
| --- | --- | --- |
| Assigned DA | `user` | **Required.** Frappe User Link. |
| Title | `title` | Required |
| Purpose / notes | `purpose` | Optional |
| Date + time | `scheduled_date` + `scheduled_time` | Both required, site-local |
| Venue | `location.name` | **Required.** Editable. |
| Landmark | `location.landmark` | Optional |
| Map pin | `location.lat`, `location.lng` | Optional; included in SMS only when both are set |
| Selected farmers | `farmers[]` | 1–20; each needs `farmer_id`, `farmer_name`, `phone` |
| Notify by SMS | `notify_farmers_sms` | **Required** true/false (no silent default) |
| Idempotency | `client_op_id` | Optional UUID per create |
| Address / Region / Zone / Woreda / Kebele | — | **Do not send.** Read-only on response after stamp. |

## What the page must stop hardcoding

- Farmer ids / names from fixtures — use `GET /farmers` and send name + phone from that list.
- Collecting free-text address or editable geo — only venue + landmark + lat/lng.
- Omitting `user` / `farmer_name` / `phone` — server fails closed.

## Response fields the UI can show

| API | UI use |
| --- | --- |
| `name` | Gathering id |
| `status` | Planned / Completed / Cancelled chip |
| `scheduled_date`, `scheduled_time` (`HH:MM:SS`) | Calendar / detail |
| `completed_at` | Set by `POST /gatherings/{id}/complete` ("Mark completed" on a Planned gathering) |
| `visit_type` (`Gathering`), `physical_status`, `ui_status`, `planner_status` | Visit Planner card next to the visits: `scheduled` / `completed` / `overdue` dot, hide `Cancelled`. Use `title` as the card name |
| `location` | Venue card |
| `attendees[].farmer_id/name/phone/sms_status` | Invitee list + SMS state |
| `sms_logs[]` | Ops / debug (optional) |

## Open gaps

- Portal route for gatherings is not confirmed in the FE repo yet.
- Live SMS delivery is not available; show Queued from `sms_status`.
- Attendance / check-in is out of v1.
