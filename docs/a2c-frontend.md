# A2C Credit tab — frontend guide

Maps the farmer Services → Credit tab to the DA Services pass-through.
Backend contract: [a2c-integration.md](a2c-integration.md). Screen map: [api-da-screens.md](api-da-screens.md) §2.5.

Verified against A2C staging (`a2c-service.development.oanstaging.com`) via Postman `OAN DA A2C` (SSO → list → full-profile).

## Sequence

1. Sign in with SSO (same flow as Crop Sown / Visits).
2. Open farmer Services → Credit.
3. `GET /api/v1/da-services/farmers/{farmer_id}/credit-applications` with the **same Farmer-ID A2C stores** (`FR-…`).
4. Render the list from `response.data` (rows under `data.data`, paging under `data.pagination`).
5. On row open / View: take `application_id` from that row and call  
   `GET /api/v1/da-services/farmers/{farmer_id}/credit-applications/{application_id}/full-profile`.
6. Render detail from `response.data` (A2C full-profile body; profile object under `data.data`).
7. When the screen needs lead credit lines: take `lead_id` from the same list row and call  
   `GET /api/v1/da-services/farmers/{farmer_id}/leads/{lead_id}/credit-info`.

No CSRF header is required for these routes. Re-run SSO login on 401 (tokens expire ~5 minutes on staging).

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

## Credit list — live response (one row)

Captured for `FR-459940330417`:

```json
{
  "status": "success",
  "message": "Success",
  "data": {
    "status": "success",
    "message": "Loan applications retrieved successfully",
    "data": [
      {
        "application_id": "APP-2026-00349",
        "farmer_id": "FR-459940330417",
        "status": "Submitted",
        "stage_label": "Submitted",
        "loan_amount": 78000.0,
        "bank": "PB-0090",
        "loan_product_name": "Livestock Loan",
        "first_name": "Abdi",
        "last_name": "Tolera"
      }
    ],
    "pagination": {
      "page": 1,
      "limit": 5,
      "total": 1,
      "total_pages": 1,
      "has_next": false
    },
    "meta": {},
    "request_id": "…"
  },
  "meta": { "api_version": "v1" },
  "request_id": "…"
}
```

How to read it:

| Path | Meaning |
| --- | --- |
| `response.data` | Full A2C body (pass-through). |
| `response.data.data` | Loan application array. |
| `response.data.data[].application_id` | Id for the full-profile call. |
| `response.data.data[].lead_id` | Id for the lead credit-info call. |
| `response.data.pagination` | A2C paging. |

Bind labels from A2C fields (`status`, `stage_label`, …) — do not hardcode stage names.

## Full profile — request

```http
GET /api/v1/da-services/farmers/{farmer_id}/credit-applications/{application_id}/full-profile
Authorization: Bearer <SSO access_token>
Accept: application/json
```

| Param | Required | Notes |
| --- | --- | --- |
| `farmer_id` (path) | yes | Same farmer as the list screen (path nesting only). |
| `application_id` (path) | yes | From the list row (`application_id`). Forwarded to A2C. |

## Full profile — response (trimmed)

Live shape from A2C (`APP-2026-00349`). DA wraps it as `response.data` = full A2C body:

```json
{
  "status": "success",
  "message": "Success",
  "data": {
    "status": "success",
    "message": "Full profile retrieved successfully",
    "data": {
      "application_id": "APP-2026-00349",
      "farmer_id": "FR-459940330417",
      "status": "Submitted",
      "stage_id": "submitted-642419",
      "loan_amount": 78000.0,
      "first_name": "Abdi",
      "last_name": "Tolera",
      "woreda": "Ada'a",
      "kebele": "Dhankaka",
      "farmer_data": {},
      "supporting_documents": []
    },
    "meta": {},
    "request_id": "…"
  },
  "meta": { "api_version": "v1" },
  "request_id": "…"
}
```

`data.data` is large (registries, farmland, household, …). Render sections from A2C fields as returned — DA does not remap.

## Lead credit info — request

```http
GET /api/v1/da-services/farmers/{farmer_id}/leads/{lead_id}/credit-info
Authorization: Bearer <SSO access_token>
Accept: application/json
```

| Param | Required | Notes |
| --- | --- | --- |
| `farmer_id` (path) | yes | Same farmer as the list screen (path nesting only). |
| `lead_id` (path) | yes | From the list row (`lead_id`). Forwarded to A2C. |

## Lead credit info — live response

Captured for `LD-0345`:

```json
{
  "status": "success",
  "message": "Success",
  "data": {
    "status": "success",
    "message": "Lead credit information retrieved successfully",
    "data": [
      {
        "name": "LCR-2026-00348",
        "loan_amount": 78000.0,
        "loan_type": "Livestock Loan",
        "purpose_message": "Fattening of 10 Arsi oxen for the Easter market",
        "created_by": "tigistalemayehu21@gmail.com",
        "creation": "2026-10-31 04:41:00"
      }
    ],
    "meta": {},
    "request_id": "…"
  },
  "meta": { "api_version": "v1" },
  "request_id": "…"
}
```

## Errors FE should handle

| HTTP | When | FE action |
| --- | --- | --- |
| 400 | Blank `farmer_id` / `application_id` / `lead_id` (caller input) | Fix the request. |
| 401 | Missing/expired SSO token, or A2C auth failure | Re-run SSO login; show sign-in again. |
| 403 | A2C refused this farmer/application for the caller | Show not allowed; do not retry as an outage. |
| 404 | A2C reported not found | Show empty / not found. |
| 4xx (other) | A2C client error (`UPSTREAM_REJECTED`) | Show A2C message; do not treat as downtime. |
| 502 / 503 | Blank **A2C API Domain**, A2C unreachable, or upstream 5xx | Show “Access to Credit is unavailable. Try again shortly.” Ops: set Desk **A2C API Domain**. |

## Do not

- Call `a2c…` or `a2c-service…` from the browser; use the DA routes only.
- Call the portal `/api/proxy/v1/…` path — DA uses the service host `/v1/…`.
- Expect DA to map phone → farmer or invent `active` / `match` wrappers.
- Use local `/api/v1/auth/login` Bearer for Credit.
- Assume POST create / documents / notes exist yet (not implemented).

## Config (ops)

Desk **DA Services Settings** → **A2C API Domain** (e.g. `a2c-service.development.oanstaging.com`).

## Postman

`postman/A2C/OAN-DA-A2C.postman_collection.json` + env. Set `pwd`, run **SSO Login** → **GET credit-applications** → **GET full-profile** / **GET lead credit-info**.
