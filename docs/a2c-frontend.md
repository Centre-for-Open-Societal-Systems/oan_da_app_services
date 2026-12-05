# A2C Credit tab — frontend guide

Maps the farmer Services → Credit tab to the DA Services pass-through.
Backend contract: [a2c-integration.md](a2c-integration.md). Screen map: [api-da-screens.md](api-da-screens.md) §2.5.

Verified against A2C staging (`a2c-service.development.oanstaging.com`) via Postman `OAN DA A2C` (SSO → GET credit-applications).

## Sequence

1. Sign in with SSO (same flow as Crop Sown / Visits).
2. Open farmer Services → Credit.
3. `GET /api/v1/da-services/farmers/{farmer_id}/credit-applications` with the **same Farmer-ID A2C stores** (`FR-…`).
4. Render from the upstream object in `response.data` (A2C list under `data.data`, paging under `data.pagination`).

No CSRF header is required for this route. Re-run SSO login on 401 (tokens expire ~5 minutes on staging).

## Auth — request

```http
POST /api/v1/da-services/sso/login
Content-Type: application/json
```

```json
{
  "username": "da-agent@services.com",
  "password": "<secret>",
  "key": "agent"
}
```

## Auth — response (trimmed)

```json
{
  "status": "success",
  "message": "Success",
  "data": {
    "access_token": "<Keycloak JWT>",
    "csrf_token": "<csrf>",
    "user": {
      "user": "…@iam.internal",
      "first_name": "DA",
      "last_name": "Agent",
      "login_option": "agent",
      "roles": ["Development Agent"]
    }
  },
  "meta": { "api_version": "v1" },
  "request_id": "…"
}
```

Use `data.access_token` as `Authorization: Bearer …` on every Credit call. Do **not** use `POST /api/v1/auth/login` for this tab — A2C rejects local DA JWTs with 401.

## Credit list — request

```http
GET /api/v1/da-services/farmers/{farmer_id}/credit-applications?page=1&page_size=20
Authorization: Bearer <SSO access_token>
Accept: application/json
```

| Param | Required | Notes |
| --- | --- | --- |
| `farmer_id` (path) | yes | Shared Farmer Registry id (`FR-…`). DA does not rewrite it. |
| `page` | no | Default `1`; forwarded to A2C. |
| `page_size` | no | Default `20`; forwarded to A2C. |

## Credit list — live response (empty)

Captured from staging for `FR-851263989531` (DA agent SSO):

```json
{
  "status": "success",
  "message": "Success",
  "data": {
    "status": "success",
    "message": "Loan applications retrieved successfully",
    "data": [],
    "pagination": {
      "page": 1,
      "limit": 20,
      "total": 0,
      "total_pages": 0,
      "has_next": false
    },
    "meta": {},
    "request_id": "1991996a-9e0b-459f-8aeb-ba365b7fcd66"
  },
  "meta": { "api_version": "v1" },
  "request_id": "e8294268-36f5-473e-b4ce-6666cc21282d"
}
```

How to read it:

| Path | Meaning |
| --- | --- |
| `response.data` | Full A2C body (pass-through). |
| `response.data.data` | Loan application array (empty = no applications). |
| `response.data.pagination` | A2C paging (`page`, `limit`, `total`, `total_pages`, `has_next`). |
| `response.data.message` | A2C message string. |

When the array is non-empty, each row is whatever A2C returns (screen contract expects fields such as `application_id`, `status`, `stage_label`, `loan_amount`, `bank`, `farmer_id`). Bind labels from those fields — do not hardcode stage names.

## Errors FE should handle

| HTTP | When | FE action |
| --- | --- | --- |
| 400 | Blank `farmer_id`, or A2C API Domain not set on Settings | Fix caller / ask ops to set **A2C API Domain**. |
| 401 | Missing/expired SSO token, or A2C auth failure | Re-run SSO login; show sign-in again. |
| 403 | A2C refused this farmer for the caller | Show not allowed; do not retry as an outage. |
| 404 | A2C reported not found | Show empty / not found for that farmer. |
| 4xx (other) | A2C client error (`UPSTREAM_REJECTED`) | Show A2C message; do not treat as downtime. |
| 502 / 503 | A2C unreachable or upstream 5xx | Show “Access to Credit is unavailable. Try again shortly.” |

## Do not

- Call `a2c-service…` from the browser; use the DA route only.
- Expect DA to map phone → farmer or invent `active` / `match` wrappers.
- Use local `/api/v1/auth/login` Bearer for Credit.
- Assume POST create / documents / notes exist yet (not implemented).

## Config (ops)

Desk **DA Services Settings** → **A2C API Domain** (e.g. `a2c-service.development.oanstaging.com`).

## Postman

`postman/A2C/OAN-DA-A2C.postman_collection.json` + `OAN-DA-A2C.postman_environment.json`. Set `pwd` in the env, run **0. Sign in → SSO Login**, then **GET credit-applications**.
