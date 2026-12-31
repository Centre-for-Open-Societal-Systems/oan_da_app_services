# Password reset (forgot and change password)

Portal users sign in through Keycloak (OAN IAM), so their password lives only in Keycloak. DA Services
offers two flows. Both send a one-time code (OTP) to the user's mobile number and, once the OTP is right,
set the new password in Keycloak through its admin API.

- **Forgot password**: signed out, from the login page.
- **Change password**: signed in, from the profile menu.

Code: `api/v1/password_reset.py` (routes), `services/password_reset.py` (flows),
`integrations/keycloak_admin.py` (Keycloak admin API), `integrations/sso` (`check_password`).
Postman: `postman/PasswordReset/`.

## Endpoints

Base path `/api/v1/da-services`. All are `POST` with a JSON body.

| Path | Auth | Body | Success (200) |
|------|------|------|---------------|
| `/password/forgot` | none | `username` (sign-in name or login email) | `data.destination`: masked mobile number |
| `/password/verify` | none | `username`, `otp`, `new_password` | password set in Keycloak |
| `/password/change` | Bearer | `old_password`, `new_password` | `data.destination`: masked mobile number |
| `/password/change/verify` | Bearer | `otp` | the password from `/password/change` set in Keycloak |

For change password, the new password is given **only** to `/password/change`. It is kept encrypted on
the OTP row until the OTP is used, expires or is blocked. A second `/password/change` inside the resend
window keeps the same OTP but replaces the kept password with the one just checked.

The Keycloak realm is set only in DA Services Settings. The request carries no login key.

## Errors

| HTTP | `code` | When |
|------|--------|------|
| 400 | `VALIDATION_ERROR` | a required field is missing |
| 404 | `USER_NOT_FOUND` | forgot: no enabled Keycloak user has this username or login email |
| 400 | `NO_MOBILE` | the user has no mobile number |
| 400 | `INVALID_OTP` | the OTP is wrong, expired, already used or blocked, or was issued for the other flow |
| 400 | `PASSWORD_REJECTED` | Keycloak's password policy refused the new password; the OTP stays usable |
| 400 | `WRONG_PASSWORD` | change: the old password is wrong |
| 400 | `SAME_PASSWORD` | change: the new password equals the old one |
| 401 | | change: not signed in |
| 403 | `NOT_ALLOWED` | change: the caller is a local account (for example Administrator), not a Keycloak user |
| 429 | `TOO_MANY_OTPS` | forgot / change: the user was already sent **OTP Max Per Hour** OTPs in the last hour |
| 429 | | rate limit (per user or IP, per hour): forgot 20, change 10, each verify 30 |
| 503 | `SERVICE_UNAVAILABLE` | no OTP can be sent (OAN Messaging disabled or not configured, and Use Fixed OTP off), or the Keycloak admin client is missing, misconfigured or down. Configuration and outage details go to the Error Log, not the response. |

## OTP rules

All of these are set in DA Services Settings > Password Reset.

- **Validity:** an OTP is valid for **OTP Valid Minutes** (default 5, at most 30).
- **Wrong tries:** it allows **OTP Max Attempts** wrong tries (default 5), then it is blocked.
- **Resend:** a new OTP cannot be sent within **OTP Resend Seconds** (default 60); a request inside the window keeps the open OTP.
- **Per user:** a user is sent at most **OTP Max Per Hour** OTPs (default 5, both flows together); further requests get `429 TOO_MANY_OTPS` and the open OTP keeps working. The request rate limits count per IP, so this is what stops guessing with new OTPs from many IPs.
- **New OTP:** issuing one expires every open OTP of the user.
- **Username:** matched ignoring case (Keycloak stores usernames in lower case; users may type a DA-ID in upper case).
- **Purposes:** a forgot OTP (purpose `Reset`) never works for change (purpose `Change`), and the other way round.
- **Storage:** only an HMAC-SHA256 of the OTP is stored (`DA Password Reset OTP.otp_hash`), keyed with the site encryption key.
- **Cleanup:** an hourly job expires lapsed OTPs, deletes rows older than a day, and drops kept passwords of rows that are no longer Pending.

### Fixed OTP and SMS

OTPs are sent by SMS through **OAN Messaging**, using the `oan_messaging_service` app (a
`required_apps` entry of DA Services):

- With **Use Fixed OTP** off (the default), each OTP is a random 6-digit code. `_new_otp` enqueues
  `send_otp_sms` on the `short` queue **after the OTP row commits**. The job calls OAN Messaging's
  `sms_hook.send_sms` directly with the user's mobile number; OTPs never go through the outbox, since it
  stores the text.
- The number, for both `/password/forgot` and `/password/change`: the user's DA Hierarchy `mobile_number`
  (from the DA Registry record) when set, else `User.mobile_no`. **OTP Valid Minutes** is at most 30. The SMS text is one part:
  "Your OpenAgriNet password code is 123456. It expires in 5 minutes. Do not share it."
- The code is never stored: it exists only in the job's arguments. A failed send is written to the Error
  Log with the delivery id, never the number or the code; the user asks for a new code.
- A success response means the SMS job was queued, not that the SMS was delivered.
- If OAN Messaging is disabled or its SMS credentials are not set on the site (**OAN Messaging
  Settings**: Enabled, client secret, certificate and key), every endpoint answers
  `503 SERVICE_UNAVAILABLE`.
- A `mobile_no` that is not an Ethiopian mobile number (`09…`, `07…`, `+2519…`, `+2517…`) is refused with
  `400 NO_MOBILE`, since OAN Messaging would not accept it.
- A request inside **OTP Resend Seconds** keeps the open OTP and sends no new SMS.
- With **Use Fixed OTP** on, every OTP is the **Fixed OTP** (default `000000`) and nothing is sent.
- Turning **Use Fixed OTP** off also stops OTPs already issued with the fixed code: they are refused (`INVALID_OTP`) and expired.

Use the fixed OTP for development only. **Never enable it on staging or production**: anyone who knows a
username could reset that user's password.

Open follow-up: `/password/forgot` still answers unknown users (`404`) and users without a mobile number
(`400`) differently from a success, so it reveals which usernames exist. Now that SMS is live it should
answer all three the same way.

### Users who have never signed in

The local `User` (`<hash>@iam.internal`, with `username` and `mobile_no`) is created by oan_auth_service
at the user's **first** Keycloak sign-in. Until then `/password/forgot` answers `404 USER_NOT_FOUND`, so a
DA who forgets their initial password before ever signing in cannot use forgot password: an administrator
resets it in Keycloak instead. (Looking the user up in Keycloak by username when there is no local User
is a possible later change; it would also need the mobile number from Keycloak.)

## What happens on success

1. Keycloak `PUT /admin/realms/{realm}/users/{id}/reset-password` (`temporary: false`).
2. Keycloak `POST /admin/realms/{realm}/users/{id}/logout`, which ends the user's Keycloak sessions.
3. Frappe `clear_sessions(user, force=True)` and oan_auth `revoke_all_for_user(user)`, which end the
   portal sessions and refresh tokens.

**Checking the old password (change password):** the old password goes to Keycloak's login form through
IAM (`integrations.sso.check_password`). The flow stops before the IAM callback, so no portal session,
access token or refresh token is created. The Keycloak session that the check opens is then ended through
the admin API (`DELETE /admin/realms/{realm}/sessions/{id}`).

**Keycloak calls:** every Keycloak admin call needs https (http only to a loopback host), as
oan_auth_service's `keycloak_roles` does, and none follows redirects.

## Setup

1. `bench migrate`. This adds the `DA Password Reset OTP` doctype and the Password Reset section of DA Services Settings.
2. **oan_auth_service:** deploy oan_auth_service `develop` first. It adds `admin_client_id` and `admin_client_secret` to `OAN IAM Service`.
3. **OAN IAM Service (the portal users' login option):**
   - set **Admin Client ID** and **Admin Client Secret**;
   - in Keycloak, give that client's service account the realm-management roles `view-users` and `manage-users`.
4. **Keycloak portal client:** add a User Attribute mapper `phone_number`, so the number reaches the token and oan_auth_service fills `User.mobile_no` at sign-in.
5. **DA Services Settings > Password Reset:**

   | Field | Default | Notes |
   |-------|---------|-------|
   | Login Key | | the OAN IAM Service row from step 3, e.g. `agent` |
   | Use Fixed OTP | off | development only |
   | Fixed OTP | `000000` | 4 to 8 digits |
   | OTP Valid Minutes | 5 | at most 30 (OAN Messaging limit for OTP SMS) |
   | OTP Max Attempts | 5 | |
   | OTP Resend Seconds | 60 | |
   | OTP Max Per Hour | 5 | OTPs one user can be sent per hour |
   | Keycloak Admin Timeout Seconds | 15 | |
   | SSO Return URL | this site's URL | IAM return URL of the old-password check |
   | SSO Timeout Seconds | 20 | |
