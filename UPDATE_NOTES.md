# JOBFLEX update - setup steps (do these in order)

1. **Copy the files** in this zip over your project (same folder paths). Nothing else is removed.
2. `pip install -r requirements.txt`  (adds `cryptography`).
3. **Supabase -> SQL Editor:** run `supabase/migration_004_security_visibility_deletion.sql` once
   (if you never ran 002 / 003, run those first). Existing data is not touched.
4. **Environment variables** (Render -> Environment, or your local `.env` - see `.env.example`):
   - `DATA_ENCRYPTION_KEY`  - encrypts personal data. `render.yaml` generates one for you.
     **Copy it somewhere safe. If it is lost, encrypted data cannot be recovered.**
   - `ADMIN_EMAIL`, `ADMIN_PASSWORD` - the admin console now needs a real login at `/admin/login`.
     (Testing only: `JOBFLEX_DEMO_MODE=1` re-enables the passwordless demo admin switch.)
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
   - optional: `STRIPE_CURRENCY` (default aud), `SEEKER_PREMIUM_PRICE` (default 19), `PUBLIC_BASE_URL`
   - Without `STRIPE_SECRET_KEY` the app stays in demo mode (no payment taken).
4. **Stripe Dashboard -> Developers -> Webhooks -> Add endpoint:** `https://<your-domain>/stripe/webhook`,
   events `checkout.session.completed` and `checkout.session.async_payment_succeeded`. Copy its signing secret into `STRIPE_WEBHOOK_SECRET`.
5. Test card: 4242 4242 4242 4242, any future date, any CVC (test mode only).

## How payments are secured
- Hosted Stripe Checkout: card details never reach JOBFLEX. Fake card fields removed from the UI.
- Prices come only from the server; the browser sends a package id, never an amount.
- A job goes live / Premium is unlocked only after the server confirms the payment with Stripe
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
