# JOBFLEX Admin Authentication

Passkeys (WebAuthn / FIDO2) + mandatory authenticator-app TOTP, a one-time main admin setup that closes
permanently, link-only administrators, role-based permissions, device management, recovery codes and an
audit log.

**Storage: Supabase.** All admin data lives in ONE new, dedicated table, `public.admin_auth_entities`, created by
`supabase/migration_006_admin_auth.sql`. No existing JOBFLEX table, column, row or policy is read or written by the
admin system, and seeker / employer authentication is unchanged. TOTP secrets are encrypted with a separate key
(`ADMIN_ENCRYPTION_KEYS`) that lives in the hosting environment, **never** in the database.

---

## 1. Architecture

```
Browser (admin's own device)                        Flask / Gunicorn (Render, App Service, ...)
 ┌──────────────────────────────┐   HTTPS only       ┌──────────────────────────────────────────────┐
 │ static/js/admin-auth.js      │ ─────────────────▶ │ admin_routes.py   pages + JSON APIs           │
 │  navigator.credentials       │   signed WebAuthn  │ admin_auth.py     WebAuthn (py_webauthn),     │
 │  (fingerprint / face / PIN   │   responses only   │                   TOTP (pyotp), sessions,     │
 │   checked ON the device)     │                    │                   roles, invites, audit       │
 └──────────────────────────────┘                    │ admin_crypto.py   Fernet key from env var     │
                                                     │ admin_store.py    SupabaseStore (own client)  │
                                                     └──────────┬───────────────────────────────────┘
                                                                │ service-role key (server only)
                                        ┌───────────────────────▼──────────────────────────────────┐
                                        │ Supabase Postgres                                         │
                                        │  public.admin_auth_entities   <- admin system ONLY        │
                                        │  seekers, employers, jobs, payments ... <- untouched       │
                                        └───────────────────────────────────────────────────────────┘
```

### Storage: `public.admin_auth_entities`

Columns: `tbl, pk, rk` (primary key), `data jsonb`, `etag`, `updated_at`.
- RLS is enabled with **no policies**, and `anon` / `authenticated` privileges are revoked, so the browser keys can
  never read it. Only the server's service-role key can.
- A database trigger makes the one-time setup lock (`System/system/init`) **impossible to update or delete**, even
  for application code. Only a human running SQL as the database owner could remove it.

Logical tables (the `tbl` column):

| tbl | Contents |
|---|---|
| `System` | `init` lock: written once with an atomic insert when the first main admin finishes |
| `Admins` | name, email, role, permissions, status, **encrypted** TOTP secret, last TOTP step, scrypt-hashed recovery codes, lockout state, session epoch |
| `Emails` | unique-email index (atomic insert) |
| `Credentials` | one row per passkey: public key, sign counter, device type, synced flag, name, timestamps |
| `Challenges` | single-use WebAuthn challenges and pending 2FA logins (expire in 3–5 min) |
| `Invites` | SHA-256 of the link token, expiry (or none), browser-claim hash, 2FA setup deadline |
| `Sessions` | SHA-256 of the session id, idle/absolute expiry, re-auth time, user-agent hash |
| `Audit` | admin audit events (partitioned by month) |

Every write that must be single-use is a **compare-and-swap** (`UPDATE ... WHERE etag = <old>`; Postgres re-checks
the condition under the row lock): challenge consumption, invitation consumption, recovery-code use, the TOTP
time-step and sign counters. Replay is impossible across all Gunicorn workers and instances.

If the table is missing or Supabase is unreachable, the admin area **fails closed (503)** - it never shows setup
as "open".

Other back ends (same code, same semantics): `ADMIN_STORE_BACKEND=azure` (Azure Table Storage, see section 10) and
`ADMIN_STORE_BACKEND=local` (SQLite, development/tests only, refused in production).

### Factors

1. **Passkey.**
   - A discoverable WebAuthn credential, created with `residentKey=required` and `userVerification=required`.
   - The device unlocks it with fingerprint, Face ID / face unlock or the device PIN. These are alternative local
     unlock methods for **one** passkey, not three separate server credentials.
   - The server verifies the challenge, origin, RP ID, signature, the user-verified flag and the sign counter.
   - No biometric data ever leaves the device.
2. **TOTP** (RFC 6238, 6 digits, 30 s, ±1 step clock drift). Works with Google Authenticator, Microsoft Authenticator
   and any compatible app. Each time-step can be used once.

There is **no password login**. Both factors are required for every new admin session.

### Sessions

- The server stores a 256-bit random session id. The cookie holds only that id:
  - production: `__Host-jf_admin`, HttpOnly, Secure, SameSite=Strict, browser-session only
  - the database holds only its SHA-256 hash
- **Main admins:** idle timeout 30 min; absolute lifetime 8 h; the cookie ends with the browser.
- **Guest admins:** signed in for the time they were given (12 h, 24 h, or permanent), counted from the moment they
  finish 2FA setup. Signing in again never extends it. After that, every request and every new sign-in is refused.
  A permanent guest is signed out after 7 days without use and then signs in again with both factors.
- Every session is bound to the user-agent.
- Logout deletes the server record, so a copied cookie stops working.
- Deactivation, reset, passkey revocation by the main admin, recovery and "sign out everywhere" all bump the
  admin's `epoch`, which ends every existing session immediately.
- **Re-authentication.** Critical actions need a passkey check within the last 5 minutes. The browser prompts for
  it automatically and retries. Critical actions are:
  - deleting users, resumes, jobs or applications
  - platform settings
  - every admin-management action
  - adding or revoking passkeys
  - regenerating recovery codes

### Roles and permissions (enforced on the backend for every request)

| Permission | Allows |
|---|---|
| `dashboard.view` | the dashboard (every admin) |
| `jobs.moderate` | approve / reject / review / suspend jobs, resolve reports |
| `jobs.delete` | delete jobs *(re-auth)* |
| `applications.manage` | see / delete applications *(re-auth)* |
| `users.manage` | see / delete seekers, employers, resumes *(re-auth)* |
| `payments.view` | revenue figures |
| `settings.manage` | location scope *(re-auth)* |
| `audit.view` | audit log |
| `admins.manage` | create access links and manage admins: **main admins only**, it can never be given to a guest |

The main admin has everything. Any `/api/admin/*` endpoint that is not listed in `ADMIN_API_RULES` (in `app.py`)
is Super-Admin-only by default. That makes a newly added endpoint fail safe.

---

## 2. Environment variables

| Variable | Required | Example / notes |
|---|---|---|
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | yes | already set for the app; the admin store uses them with its own client |
| `ADMIN_SUPABASE_URL` / `ADMIN_SUPABASE_SERVICE_ROLE_KEY` | no | override, if you ever want admin data in a different project |
| `ADMIN_STORE_BACKEND` | no | `supabase` (default when Supabase is configured), `azure`, `local` |
| `ADMIN_URL_PATH` | prod | `ops-<32 random chars>`. Secret prefix for every admin page/API. |
| `ADMIN_SETUP_TOKEN` | first deploy only | `flask --app app admin-setup-token`. **Delete after setup.** |
| `ADMIN_ENCRYPTION_KEYS` | prod | Fernet key(s), comma-separated, newest first. Generate with `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"`. Must differ from `DATA_ENCRYPTION_KEY` and `SECRET_KEY`. Keep a copy in your password manager: losing it means every admin must re-enroll TOTP. |
| `ADMIN_WEBAUTHN_RP_ID` | prod | `jobflex.com.au`, the registrable domain (no scheme/port) |
| `ADMIN_WEBAUTHN_ORIGINS` | prod | `https://jobflex.com.au` (comma-separate e.g. `https://www.jobflex.com.au`) |
| `ADMIN_WEBAUTHN_RP_NAME` | no | `JOBFLEX Admin` |
| `ADMIN_ALLOWED_IPS` | no | comma-separated IP allow-list for the whole admin area |
| `PUBLIC_BASE_URL` | yes | `https://jobflex.com.au`, used in invitation links |
| `SESSION_COOKIE_SECURE` | prod | `1` |
| `ADMIN_ENV` | prod (non-Azure hosts) | `production` |
| `SMTP_*`, `MAIL_FROM` | recommended | invitation emails and security alerts (otherwise links are shown once on screen) |

Why the encryption key is NOT in Supabase: if the database (or a backup) leaks, encrypted TOTP secrets are useless
without the key, which only exists in the hosting environment's secret settings.

"Production" is detected on Azure App Service (`WEBSITE_SITE_NAME`), or with `ADMIN_ENV=production` or
`SESSION_COOKIE_SECURE=1`. In production:
- the local SQLite store and the development encryption key file are **refused**
- WebAuthn origins must be `https://`
- every admin page needs HTTPS
- any missing configuration makes the admin area **fail closed (503)**.

## 3. Python dependencies (added to `requirements.txt`)

`webauthn==2.7.1`, `pyotp==2.9.0`, `qrcode==8.2`. The Supabase client is already a dependency.
(`azure-data-tables`, `azure-identity`, `azure-keyvault-secrets` are only imported if you choose the Azure back end
or Key Vault; they can stay installed or be removed.)

---

## 4. Supabase setup (one time)

1. Supabase dashboard → **SQL Editor** → paste and run `supabase/migration_006_admin_auth.sql`.
   It only creates `admin_auth_entities` (+ its protect trigger). Safe to run again.
2. Check: **Table Editor** shows `admin_auth_entities` with RLS **enabled** and no policies.
3. Set the environment variables from section 2 in your host (Render → Environment, or App Service → Configuration).
   Secrets (`ADMIN_ENCRYPTION_KEYS`, `ADMIN_SETUP_TOKEN`, `SUPABASE_SERVICE_ROLE_KEY`) go only in the host's
   secret settings - never in git, never in chat.
4. Run in the server shell:

```bash
flask --app app admin-status     # must print "Configuration : OK", backend "supabase", "Initial setup : OPEN"
```

### WebAuthn domain configuration

- `ADMIN_WEBAUTHN_RP_ID` must equal your domain, or a registrable parent of it.
  - Example: RP ID `jobflex.com.au` works for `https://jobflex.com.au` and `https://admin.jobflex.com.au`.
- `ADMIN_WEBAUTHN_ORIGINS` must list the **exact** origins the admin pages are served from, scheme included.
- Passkeys are bound to the RP ID. If you change the domain later, every admin must register a new passkey
  (main admin → Reset enrollment).
- Do not use a temporary host name (`*.onrender.com`, `*.azurewebsites.net`) as the RP ID if you plan to move to a
  custom domain.

### Cost

No new service: one small table in your existing Supabase project (a few hundred KB at admin scale).
WebAuthn, TOTP and Google / Microsoft Authenticator are free.

---

## 5. First-time main admin registration (you, once)

1. Deploy, then confirm with `flask --app app admin-status` that configuration is OK and setup is OPEN.
2. On **your own device** (laptop with Windows Hello / Touch ID, or your phone), open
   `https://<domain>/<ADMIN_URL_PATH>/setup`.
3. Enter the setup token (from your host's secret settings), your name and your email.
4. **Create passkey.** Your device asks for fingerprint, face or device PIN.
5. Scan the QR code with Google or Microsoft Authenticator. Enter the 6-digit code.
6. **Save the 10 recovery codes** offline (password manager or printed). They are shown once.
7. You land on the Admin Dashboard. Setup is now permanently closed. `/setup` and its APIs return **403** for
   everyone, from any browser, after restarts and redeploys.
8. **Remove `ADMIN_SETUP_TOKEN`** from the host's settings. With no token, setup cannot be started even if the
   admin table were ever emptied.
9. Recommended: in *My security*, add a second passkey (e.g. your phone) so losing one device is not an emergency.

## 6. Second main admin and guest access links

There are at most **two main admins** (`super_admin` in the code). Everyone else is a **guest admin**.

1. Dashboard → **Administrators** → *Give admin access*: name, email, type, times and (for a guest) permissions.
   You confirm with your passkey.
2. Choose the times:

   | Setting | Choices | Default |
   |---|---|---|
   | Link expires after | 5 minutes, 1 day, no time limit (guests only) | 5 minutes |
   | Stay logged in for | 12 hours, 24 hours, until a main admin ends it | 12 hours |

3. The link is shown once, and emailed if SMTP is configured. It works for one browser, once, even without a time
   limit. The token is after `#`, so it never appears in server logs, and chat link previews cannot use it up.
4. The person opens it on their own device within the link's time, then has 30 minutes to create their passkey, scan
   the authenticator QR code and save their recovery codes. Until both factors are set up they have no access.
5. From *Administrators* a main admin can at any time:
   - **Expire link now**: also stops a 2FA setup already started from that link
   - **Log out now**: ends their sessions; they may sign in again while their time lasts
   - **End access now**: ends their sessions and blocks sign-in
   - change permissions, restart the access time, reset sign-in, remove a passkey, or delete the person

Every action needs a passkey check from the last 5 minutes and is audited. The other main admin is emailed when a
link is created. The last active main admin cannot be deactivated or removed.

## 7. Recovery

| Situation | What to do |
|---|---|
| Lost **authenticator app** | Sign in with passkey → "Use a recovery code" → enroll a new authenticator app |
| Lost **passkey device** | Login page → "Lost your passkey device?" → email + current TOTP code + a recovery code → register a new passkey (old passkeys are revoked by default) |
| Lost **both** (normal admin) | A main admin uses *Reset enrollment* and sends the new invitation |
| Lost **both** (only main admin), or locked out entirely | **Break-glass** (below) |

**Break-glass emergency procedure.**
- It requires shell access to the server (Render Shell / App Service SSH), protected by your hosting account's MFA.
- It cannot be triggered by any URL.

```bash
flask --app app admin-emergency-reset --email you@example.com   # type RESET to confirm
```

This removes that admin's passkeys, TOTP and recovery codes and prints a **1-hour single-use re-enrollment link**.
- It is written to the audit log, and alerts are emailed.
- It does **not** reopen the initial registration.

Security alerts are emailed when SMTP is configured: account lockout, new passkey, passkey revoked, recovery code
used, recovery codes regenerated, enrollment reset, access changed, emergency reset.

Protections:
- 5 failed second-factor attempts on an account lock it for 15 minutes, on every instance.
- IPs are rate-limited, and locked after 10 failures in 15 minutes.

---

## 8. Local development and testing

```powershell
pip install -r requirements.txt
$env:ADMIN_URL_PATH = "ops-local-0123456789abcdef"
$env:ADMIN_SETUP_TOKEN = (python -c "import secrets;print(secrets.token_urlsafe(36))")
python app.py   # then open http://localhost:5000/ops-local-0123456789abcdef/setup
```

Notes for local runs:
- If `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY` are in `.env`, local runs use the Supabase table too (run the
  migration first). Set `ADMIN_STORE_BACKEND=local` to use `instance/admin_auth_local.sqlite3` instead.
- A development encryption key is created in `instance/admin_dev_encryption.key`. Both are gitignored, and both
  are refused in production.
- Use `http://localhost:5000`, **not** `127.0.0.1`. WebAuthn needs a domain name, and `localhost` is the only
  permitted non-HTTPS origin.

Run the tests:

```powershell
python -m pytest tests/test_admin_auth_system.py -q
```

By default the tests drive the real `SupabaseStore` code against an in-memory PostgREST stand-in
(`tests/fake_postgrest.py`) that models the table's primary key, compare-and-swap and protect trigger.
`$env:JF_TEST_ADMIN_BACKEND = "local"` runs them on SQLite.

### Verifying on Supabase

After running the migration: `flask --app app admin-status` must show backend `supabase` and no PROBLEM lines; then
complete section 5 on staging (or locally against a non-production Supabase project).

To run the same tests against Azure Table Storage semantics with Microsoft's Azurite emulator:

```powershell
npx azurite-table --tableHost 127.0.0.1 --tablePort 10002 --inMemoryPersistence
$env:JF_TEST_ADMIN_BACKEND = "azure"; python -m pytest tests/test_admin_auth_system.py -q
```

### Manual real-device checklist (run once on staging before production)

- [ ] Windows Hello (fingerprint or PIN) on Chrome/Edge: setup and login
- [ ] macOS Touch ID on Safari/Chrome: add passkey, login
- [ ] iPhone Face ID (Safari): add passkey, login
- [ ] Android fingerprint (Chrome): add passkey, login
- [ ] Cross-device: sign in on a laptop using the phone's passkey (QR / hybrid)
- [ ] Google Authenticator and Microsoft Authenticator both accept the QR code
- [ ] Revoke a device in *My security*, then confirm it can no longer sign in

## 9. Production deployment steps

1. Run `supabase/migration_006_admin_auth.sql` in the Supabase SQL editor (section 4).
2. Set the environment variables (section 2) on the host, deploy; `requirements.txt` installs the new packages.
3. Run `flask --app app admin-status` in the server shell and fix anything listed under PROBLEM.
4. Complete section 5 (first main admin). Then remove `ADMIN_SETUP_TOKEN`.
5. Run the real-device checklist above.

## 10. Optional: Azure Table Storage back end

Set `ADMIN_STORE_BACKEND=azure` and `ADMIN_AZURE_TABLES_ENDPOINT=https://<account>.table.core.windows.net`
(managed identity, role "Storage Table Data Contributor") or `ADMIN_AZURE_TABLES_CONNECTION_STRING`; optional
`ADMIN_TABLE_PREFIX` (default `jfadmin`). The encryption key can then come from Key Vault with
`ADMIN_KEY_VAULT_URL` + `ADMIN_KEY_VAULT_SECRET_NAME`. Data is not migrated automatically between back ends.
