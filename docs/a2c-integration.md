# A2C (Access to Credit) integration

Thin DA Services pass-through to the A2C loan APIs (DA-345).

## Config

Desk **DA Services Settings** → **A2C API Domain** (`a2c_api_domain`).

Examples: `a2c-service.development.oanstaging.com` or a full `https://…` URL. Resolved with `base_url_from_domain`. Blank → config error (fail closed). Host is not read from `site_config`.

Use the **service** host (e.g. `a2c-service.development.oanstaging.com`), not the portal host (`a2c.development…/api/proxy/…`). DA calls `{domain}/v1/…` directly.

## Auth

Sign in with `POST /api/v1/da-services/sso/login` (`username`, `password`, `key` — e.g. `agent` — and the `X-Client` header (an enabled DA Clients row such as `DA Web` or `DA App`, see [api-da-screens.md §1.2](api-da-screens.md#12-login))). Forward the same `access_token` as `Authorization: Bearer …`. Local `/api/v1/auth/login` JWTs are rejected by A2C (401).

## Routes

### List applications

```http
GET /api/v1/da-services/farmers/{farmer_id}/credit-applications?page=&page_size=
Authorization: Bearer <SSO access token>
```

`farmer_id` is whatever A2C expects (shared Farmer Registry id, typically `FR-…`). DA does **not** resolve or rewrite it. Optional `page` / `page_size` are forwarded.

Upstream:

```http
GET {a2c_api_domain}/v1/loan-applications?farmer_id={farmer_id}&page=&page_size=
Authorization: Bearer <same token>
```

### Full profile

FE takes `application_id` from a list row, then:

```http
GET /api/v1/da-services/farmers/{farmer_id}/credit-applications/{application_id}/full-profile
Authorization: Bearer <SSO access token>
```

`farmer_id` keeps the path under the farmer Credit tab; A2C full-profile is keyed only by `application_id`.

Upstream:

```http
GET {a2c_api_domain}/v1/loan-applications/{application_id}/full-profile
Authorization: Bearer <same token>
```

### Lead credit info

FE takes `lead_id` from a list row, then:

```http
GET /api/v1/da-services/farmers/{farmer_id}/leads/{lead_id}/credit-info
Authorization: Bearer <SSO access token>
```

`farmer_id` is path nesting only; A2C credit-info is keyed only by `lead_id`.

Upstream:

```http
GET {a2c_api_domain}/v1/leads/{lead_id}/credit-info
Authorization: Bearer <same token>
```

All routes return the A2C JSON body unchanged inside the DA success envelope (`data` = full upstream object). Empty loan lists are forwarded as-is.

Errors: blank Settings domain → **503** `SERVICE_UNAVAILABLE` (logged for ops); A2C **401** → auth error; A2C **403** / **404** → permission / not found; other A2C 4xx → same status with `UPSTREAM_REJECTED`; connection / A2C 5xx → **503** (or **502** when status is unknown). Non-JSON gateway error pages keep the upstream HTTP status (not mis-mapped to 503).

## Out of scope

- POST create / consent / OTP
- Documents / Add note / Statement
- Tile field remapping
- Pending-actions “Credit in review” chip (constant reserved; not fed from A2C yet)

## Frontend

Sample payloads and FE sequence: [a2c-frontend.md](a2c-frontend.md).

## Postman

`postman/A2C/OAN-DA-A2C.postman_collection.json` + environment. Run **0. Sign in → SSO Login** first (set `usr` / `pwd` / `sso_key` in the env; keep secrets empty in git), then list and full-profile.
