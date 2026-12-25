# Settings and keys

Names only. Real values never go in this file, in GitHub, in a chat or in an email.

**Where each value belongs**
- **Local `.env`**: your own computer, with a Supabase *test* project. Copy `.env.example`. It is git-ignored.
- **App Settings**: Azure App Service -> Settings -> Environment variables. For values that are not secret.
- **Key Vault**: secret values. App Settings then holds only a reference:
  `@Microsoft.KeyVault(SecretUri=https://<vault>.vault.azure.net/secrets/<SECRET-NAME>/)`.
  Key Vault names cannot contain `_`, so use `-` there (`SECRET-KEY`); the App Settings name keeps the `_`.
  If a reference cannot be read, JOBFLEX refuses to start and names the setting.

## Keys you must obtain

| # | Setting | Purpose | Where to get it | Needed? | Production home |
|---|---|---|---|---|---|
| 1 | `SUPABASE_URL` | Database, sign-in and file storage address | Supabase -> Project Settings -> API | **Yes** | App Settings |
| 2 | `SUPABASE_SERVICE_ROLE_KEY` | Server's full access to the database and files | Supabase -> Project Settings -> API keys (secret / service_role) | **Yes** | **Key Vault** |
| 3 | `SUPABASE_ANON_KEY` | Email/password and Google sign-in, password reset | Same page (publishable / anon) | **Yes** | App Settings |
| 4 | `SECRET_KEY` | Signs login cookies | Generate: `python -c "import secrets;print(secrets.token_urlsafe(48))"` | **Yes**, the site will not start without it | **Key Vault** |
| 5 | `DATA_ENCRYPTION_KEY` | Encrypts names, phones, resumes in the database | If the database already has encrypted data: **the existing key**. New database: `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"` | **Yes**. Back it up: without it the data is lost | **Key Vault** |
| 6 | `ADMIN_URL_PATH` | Secret part of the admin address | Generate: `python -c "import secrets;print('ops-'+secrets.token_hex(16))"` | **Yes** | **Key Vault** |
| 7 | `ADMIN_ENCRYPTION_KEYS` | Encrypts admin sign-in secrets | Same command as 5, but a **different** value | **Yes** | **Key Vault** |
| 8 | `ADMIN_SETUP_TOKEN` | Creates the first admin, once | See `docs/ADMIN_AUTH.md` | Until the first admin exists, then delete | **Key Vault** |
| 9 | `STRIPE_SECRET_KEY` | Takes payments | Stripe -> Developers -> API keys | **Yes for paid jobs**: without it employers can't publish jobs (only demo mode publishes for free) | **Key Vault** |
| 10 | `STRIPE_WEBHOOK_SECRET` | Proves a payment message came from Stripe | Stripe -> Developers -> Webhooks -> `https://<domain>/stripe/webhook` | Yes when 9 is set | **Key Vault** |
| 11 | `APPLICATIONINSIGHTS_CONNECTION_STRING` | Monitoring | Azure -> Application Insights -> Overview | Recommended | **Key Vault** |
| 12 | `GROQ_API_KEY` | AI resume, interview and chat help | console.groq.com -> API Keys | Optional: built-in basic answers without it | **Key Vault** |
| 13 | `SMTP_PASSWORD` (with `SMTP_HOST`, `SMTP_USER`, `MAIL_FROM`) | Sends emails: notifications (new applicant, message, application news), job alerts, admin security alerts | Your email provider | Recommended: without it nobody gets an email, only the bell | **Key Vault** (the others: App Settings) |

Google sign-in has no key here: the Google client id and secret are entered in Supabase -> Authentication -> Providers.
Sign-up and password emails are sent by Supabase. Its built-in sender is only for testing: before launch set your own
SMTP under Supabase -> Authentication -> Emails.

## Values you only choose (App Settings)

| Setting | Production value | Needed? |
|---|---|---|
| `SESSION_COOKIE_SECURE` | `1` (locally `0`) | **Yes** |
| `PUBLIC_BASE_URL` | `https://www.your-domain.com`, no `/` at the end | **Yes** |
| `ALLOWED_HOSTS` | `www.your-domain.com,your-domain.com,<app>.azurewebsites.net` | **Yes** |
| `ADMIN_ENV` | `production` | **Yes** |
| `ADMIN_WEBAUTHN_RP_ID` / `ADMIN_WEBAUTHN_ORIGINS` | `www.your-domain.com` / `https://www.your-domain.com` | **Yes** |
| `WEB_CONCURRENCY` | `2` per CPU + 1 at most; `2` on a 1-CPU plan (default 4) | Recommended |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `true` (Azure installs `requirements.txt`) | **Yes on Azure** |
| `JOBFLEX_DEMO_MODE` | empty. Never `1` on the live site | - |
| `JOB_POST_PRICE` | default `29` (AUD). Counts only until the price is saved on the admin Prices page ([ADMIN_CONTROL.md](ADMIN_CONTROL.md)) | Optional |
| `LOCATION_SCOPE` | `AU` or `WORLD`; an admin can change it later | Optional |
| `ADMIN_ALLOWED_IPS` | only these addresses can open the admin pages | Optional |
| `AUTH_RATE_LIMIT_PER_MINUTE`, `JOBS_CACHE_SECONDS`, `STATIC_MAX_AGE` | defaults `20`, `10`, `3600` | Optional |
| `SMTP_PORT` | `587`; VentraIP email uses `465` | Optional |
| `SMTP_SECURITY` | `ssl` or `starttls`; empty picks `ssl` for port 465, otherwise `starttls` | Optional |
| `SUPABASE_PASSWORD_RESET_REDIRECT_URL`, `SUPABASE_EMPLOYER_CONFIRM_REDIRECT_URL` | leave empty | Optional |

Other names still accepted: `SUPABASE_SECRET_KEY` (2), `SUPABASE_PUBLISHABLE_KEY` (3), `DATA_ENCRYPTION_KEYS` (several keys,
newest first, for changing key 5 without losing data). More admin settings: `docs/ADMIN_AUTH.md`.

## GitHub (repository -> Settings -> Secrets and variables -> Actions -> **Variables**)

No secrets. `AZURE_DEPLOY_ENABLED` (`true` switches deployment on), `AZURE_WEBAPP_NAME`, `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `SITE_URL`.

## One-time settings inside Supabase

1. SQL Editor: run `supabase/migration_007_storage_and_shared_state.sql`, then `supabase/migration_008_messages_alerts.sql`,
   then `supabase/migration_008_admin_control.sql`. The site starts without the 008 files, but messages, notifications, job
   alerts, interview times (messages_alerts), editable prices and full payment details (admin_control) need them.
   Then `supabase/migration_009_questions_reviews.sql` (questions for applicants, company reviews).
2. Authentication -> URL Configuration: Site URL = `PUBLIC_BASE_URL`; Redirect URLs:
   `/seeker/reset`, `/employer/reset`, `/seeker/google/callback`, `/employer/google/callback` on that domain.
3. Optional, safer against email scanners that open links: Authentication -> Emails -> Reset password, use
   `<a href="{{ .RedirectTo }}?token_hash={{ .TokenHash }}">Choose a new password</a>`.
