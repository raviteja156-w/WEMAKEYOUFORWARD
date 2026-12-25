# Admin control: payments, plans, jobs, applications, prices, website texts

## Before this version goes live

### 1. Database (once)

1. Open **Supabase** and choose the JOBFLEX project.
2. Click **SQL Editor**, then **New query**.
3. Open `supabase/migration_008_admin_control.sql`, copy everything, paste it, click **Run**.
4. Do the same with `supabase/migration_008_messages_alerts.sql` if you have not run it yet. The order does not matter.
5. The result of the first file must show `price_plans = 1` and `live_until = 1`.

It adds things only. Every job ad that is online at that moment gets 30 more days.
If the website goes live first, it keeps working, but payments cannot be listed and prices cannot be saved until the file is run.

### 2. Stripe messages (once)

1. Open **Stripe**, click **Developers**, then **Webhooks**.
2. Open the entry that ends with `/stripe/webhook` and edit its events.
3. Tick these five and save:
   - `checkout.session.completed`
   - `checkout.session.async_payment_succeeded`
   - `checkout.session.async_payment_failed`
   - `payment_intent.payment_failed`
   - `charge.refunded`

## What each page does

| Page | What you can do | Permission | Passkey asked |
|---|---|---|---|
| Payments | See who paid, how much, for what, and the status | `payments.view` | no |
| Plans | See end dates, "Due soon" (7 days or less), "Overdue" | `payments.view` | no |
| Jobs | Add, edit, change status | `jobs.edit` | no |
| Jobs: delete | Remove the job and its applications | `jobs.delete` | yes |
| Applications | Add, change stage | `applications.manage` | no |
| Applications: delete | Remove one application | `applications.manage` | yes |
| Prices | Create, edit, switch on or off, delete | `prices.manage` | yes |
| Website texts | Home, contact and footer, announcement, privacy, terms | `content.manage` | yes |
| Reviews | Read, publish, hide company reviews | `reviews.manage` | no |
| Reviews: delete | Remove a review | `reviews.manage` | yes |

The main admin has every permission. Other admins need the new ones ticked on the Administrators page.

## Rules

- **Paid** is shown only after Stripe's signed message. The page a customer returns to never makes a payment "Paid".
- Nothing renews by itself. One payment is one job ad for the days in its price.
- An employer can choose an earlier closing date. The ad then ends on that day.
- After the last day a job ad leaves the public website. The employer still sees it and can pay again.
- A price change counts for the next purchase. An open checkout keeps the price the customer saw.
- There is always at least one price for posting a job.
- **Paid, but the job is not online** means Stripe took the money but publishing failed. Stripe keeps trying for about 3 days.
- A refund made in Stripe appears on the Payments page. It does not take the job ad offline.
- Website texts are plain text. HTML and code are shown as text and never run.

- Company reviews (`supabase/migration_009_questions_reviews.sql` needed): only people who applied to the company can write
  one. It is shown after an admin publishes it, without the writer's name. A changed review waits for the admin again.
  When someone reports a review, it appears under the reports on the dashboard.
- Questions for applicants: change them on the job's edit page. Answers already given keep the old wording.

## For developers

- `price_plans.py` is the only source of prices. `JOB_POST_PRICE` counts only until that price is first saved on
  the Prices page. JOBFLEX is free for job seekers.
- `payments.fulfill()` records a sale; `source="webhook"` confirms it. A failed webhook answers 500 so Stripe sends it again.
- `site_content.py` holds the list of editable texts; changes are stored in `app_settings` as `content:<group>`.
- A new admin API must be listed in `admin_manage.API_RULES`, and in `CALLS` in `tests/test_control_records.py`.
