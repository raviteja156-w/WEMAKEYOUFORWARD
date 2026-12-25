# JOBFLEX update - setup steps (do these in order)

1. **Copy the files** in this zip over your project (same folder paths). Nothing else is removed.
2. `pip install -r requirements.txt`  (adds `cryptography`).
3. **Supabase -> SQL Editor:** run `supabase/migration_004_security_visibility_deletion.sql` once
   (if you never ran 002 / 003, run those first). Existing data is not touched.
4. **Environment variables** (Render -> Environment, or your local `.env` - see `.env.example`):
   - `DATA_ENCRYPTION_KEY`  - encrypts personal data. `render.yaml` generates one for you.
     **Copy it somewhere safe. If it is lost, encrypted data cannot be recovered.**
   - `ADMIN_EMAIL`, `ADMIN_PASSWORD` - the admin console now needs a real login at `/admin/login`.
     (`JOBFLEX_DEMO_MODE` never gives admin access; see Update 3.)
5. **Encrypt the data that already exists** (new data is encrypted automatically):
   `python tools/encrypt_existing_data.py --dry-run`  then  `python tools/encrypt_existing_data.py`
6. Tests: `python -m pytest tests/test_worldwide_security.py`

## What is encrypted
Seeker: full name, phone, LinkedIn, portfolio, education, experience, resume summary, cover notes.
Employer: contact first/last name, phone, business registration number.
Left readable on purpose: email (login id), headline / skills / location (used for search), company name (public).

## Worldwide locations
Data for 250 countries is in `data/geo` (built by `tools/build_geo_data.py` from open data).
Pickers: Country -> State/Province -> District/County -> City/Area (level names change per country).

---

# Update 2 - Stripe, location scope, fixes (Dec 2026)

## Setup
1. `pip install -r requirements.txt`  (adds `stripe`).
2. **Supabase -> SQL Editor:** run `supabase/migration_005_stripe_and_settings.sql` once (creates `payments` + `app_settings`).
3. **.env** (see `.env.example`):
   - `STRIPE_SECRET_KEY` (sk_test_... first, sk_live_... later), `STRIPE_WEBHOOK_SECRET` (whsec_...)
   - optional: `PUBLIC_BASE_URL`
   - Without `STRIPE_SECRET_KEY` the app stays in demo mode (no payment taken).
4. **Stripe Dashboard -> Developers -> Webhooks -> Add endpoint:** `https://<your-domain>/stripe/webhook`,
   events `checkout.session.completed` and `checkout.session.async_payment_succeeded`. Copy its signing secret into `STRIPE_WEBHOOK_SECRET`.
5. Test card: 4242 4242 4242 4242, any future date, any CVC (test mode only).

## How payments are secured
- Hosted Stripe Checkout: card details never reach JOBFLEX. Fake card fields removed from the UI.
- Prices come only from the server; the browser sends a package id, never an amount.
- A job goes live only after the server confirms the payment with Stripe
  (signed webhook and/or server-side session lookup), checking paid status, amount, currency and owner.
- Each Stripe session is fulfilled once (UNIQUE `payments.stripe_session_id`).
- `/api/checkout` (free demo publish) is refused with 402 once Stripe is configured.
- CSRF token + same-origin check on payment/admin JSON calls; cross-site POSTs to `/api/*` are blocked.

## Location scope (Admin dashboard -> "Location search scope")
- **Australia only** (default): every location dropdown is locked to Australia -> State -> Region -> City/Suburb ("mel" -> Melbourne).
- **Worldwide**: every country with its own labels (India: State -> District -> City/Area; "hyd" -> Hyderabad).
- Default before the admin changes it: env `LOCATION_SCOPE=AU|WORLD`.

## Fixes
- Content-Security-Policy was blocking all inline scripts/styles (site stuck on the splash screen). Fixed.
- Geo data was in `data/data/geo` but read from `data/geo` (dropdowns empty). Moved.
- Account deletion crashed (`url_for("home")`). Fixed. Employer "Delete employer account" added to Company Profile.

---

# Update 3 - Backend clean-up and launch readiness (Dec 2026)

## Action needed on Render
`render.yaml` sets `SESSION_COOKIE_SECURE=1`, so the app treats Render as production. After this update the testing
shortcuts and sample jobs **switch off there**. To keep them on a demo server, set `JOBFLEX_DEMO_MODE=1`.
Leave it empty (or `0`) on the live site. No database migration and no new packages are needed.

## Job seekers use JOBFLEX for free
- Seeker Premium is removed: no plans, upgrade page, locked matches or seeker payments. Everyone sees all their matches.
- No migration is needed. The database keeps the unused `seekers.plan` column.
- `STRIPE_CURRENCY`, `SEEKER_PREMIUM_PRICE` and `JOBFLEX_DEMO_UPGRADE` are no longer used.

## Launch readiness (behaviour changes)
- **One demo switch, `JOBFLEX_DEMO_MODE`:** `1` = on, `0` = off, empty = on locally and off in production.
  It controls skip login, the role switcher, demo accounts and sample jobs. When off, the shortcut URLs answer 404 and their buttons are hidden.
- **No fake data in production:** if the database is unavailable, pages show empty lists / zeros instead of sample data.
- **Real revenue chart:** the admin chart used fixed mock numbers. It now shows job-posting revenue for the last 6 months,
  only to admins with `payments.view`.
- **`/healthz`:** a light health check that does not touch the database. `render.yaml` now uses it instead of `/`.

## Clean-up (no intended behaviour change)
- `seeker_store.py` rewritten for readability, with repeated code moved into small helpers.
- Candidate search reads only the name from `seekers`, not password hashes or contact details.
- Dashboard totals are counted by the database instead of downloading every id.
- Deleting an employer runs one query per table instead of two per job. `/companies` reads the job list once.
- Unused imports removed.

## Tests
- New: `tests/test_launch_readiness.py` (13 tests, all pass).
- Full suite without Supabase keys: 136 passed, 48 failed, 3 skipped. The original code gives 123 passed and the
  **same 48 failures**. Run the suite with Supabase keys before merging; this update has not been tested on the live database.

---

# Update 4 - Production architecture, step 1: the code (Dec 2026)

## Action needed
1. `pip install -r requirements.txt` (adds the Azure monitoring libraries).
2. Supabase -> SQL Editor: run `supabase/migration_007_storage_and_shared_state.sql` once. It only adds things.
   The site also works before that, without CV files and with a separate lockout on each server.
3. Supabase -> Authentication -> URL Configuration: allow `/seeker/reset` and `/employer/reset` on your domain.
4. Production now **refuses to start** without `SECRET_KEY` (32+ characters), `SUPABASE_URL` and the service-role key.
   All settings: `docs/ENVIRONMENT.md`.

## Fixed
- Job seekers without applications were shown invented ones. Now only in demo mode.
- "Forgot password" now works end to end, and a reset signs out other browsers.
- Job lists, application counts and revenue stopped at 1,000 rows.
- Text typed by users or returned by the AI could run as code on the applicants, job details, interview and resume pages.
- Emails with links and addresses were written to the log.
- The interview planner failed when the AI returned too few days.
- Word (.docx) resumes were offered but not read.

## New
- CV file: upload, replace, download, delete. Private storage, checked by content, links expire after 60 seconds.
  Only employers whose jobs the person applied to can download it. Files are not scanned for viruses.
- Login lockout and interview plans are shared by all servers.
- Real visitor address behind Cloudflare and Azure. Changes requested by other websites are refused.
- `/readyz` (database reachable?) next to `/healthz`. Application Insights without emails, codes or visitor addresses.
- GitHub Actions: tests and security checks on every push. Azure deployment stays off until `AZURE_DEPLOY_ENABLED` is `true`.

## Tests
`pip install -r requirements-dev.txt` and `python -m pytest tests`. They need no keys: the database is an offline copy, so
one manual test against a real Supabase test project is still needed before launch.

# Update 5 - Finished features (24 December 2026)

## You must do this once
1. Supabase -> SQL Editor: run `supabase/migration_008_messages_alerts.sql`. It only adds things. Run it BEFORE you
   publish the new code; until then messages, notifications, job alerts and interview times are not available.
2. Set the `SMTP_*` settings and `PUBLIC_BASE_URL` (docs/ENVIRONMENT.md), otherwise no emails are sent.

## New
- Bell, Messages (employer <-> applicant), Billing with an invoice for every job, Account settings, Career Resources.
- Job alerts: saved searches with instant / daily / weekly emails, and a stop link in every email.
- Applicant board: Offer and Not selected, interview date + details, feedback. The applicant is told about each change.
- Jobs end after 30 days and can be renewed. Job seekers can report a job; reports appear in the admin dashboard.
- Interview Practice remembers quiz answers and can put weak topics first.

## Changed
- Job seekers can no longer change the status of their own application; only the employer can. They can withdraw it.
- Employers find a job seeker only if that person saved the "visible to employers" choice in Preferences.
- A company name that another employer already uses is refused.
- An admin can manage only administrators who have no more permissions than they have. Only a Super Admin sees
  new sign-in links on the screen.
- The resume check no longer invents a score or work history.
