-- =====================================================================
-- JOBFLEX migration 008: payments from the Stripe webhook, prices the admin can edit, end dates for job ads.
-- Run ONCE in Supabase -> SQL Editor -> New query -> paste -> Run.  Safe to run again.
-- Run it BEFORE the matching version of the website goes live.
--
-- ADDS 1 table (price_plans) and some empty columns on payments, jobs and seekers.
-- Does NOT delete or rename any table, column or row.
-- One data change, made only the first time: every job ad that is online now gets 30 more days from today.
-- =====================================================================

-- 1) Payments: remember what Stripe reported (paid, failed, refunded) and who confirmed it.
alter table public.payments drop constraint if exists payments_kind_check;
alter table public.payments add constraint payments_kind_check
  check (kind in ('job_package', 'job_bulk', 'seeker_premium'));
alter table public.payments add column if not exists payment_intent  text;
alter table public.payments add column if not exists confirmed_by    text;      -- 'webhook' | 'return_page' | null = older record
alter table public.payments add column if not exists description     text;      -- what was bought, no personal data
alter table public.payments add column if not exists quantity        integer       not null default 1;
alter table public.payments add column if not exists refunded_amount numeric(10,2) not null default 0;
alter table public.payments add column if not exists updated_at      timestamptz   not null default now();
create index if not exists payments_created_idx on public.payments (created_at desc);
create index if not exists payments_intent_idx  on public.payments (payment_intent);

-- 2) Prices / plans the admin creates and edits. An empty table means: use the built-in prices.
create table if not exists public.price_plans (
  id         text primary key,
  audience   text          not null check (audience in ('employer', 'seeker')),
  name       text          not null,
  tagline    text          not null default '',
  price      numeric(10,2) not null check (price >= 0.50 and price <= 10000),
  days       integer       check (days is null or (days >= 1 and days <= 3650)),   -- null = no end date
  features   jsonb         not null default '[]'::jsonb,
  featured   boolean       not null default false,
  active     boolean       not null default true,
  sort       integer       not null default 100,
  deleted_at timestamptz,
  created_at timestamptz   not null default now(),
  updated_at timestamptz   not null default now()
);

-- 3) Job ads: when the paid time started and when it ends (null = no end date).
alter table public.jobs add column if not exists live_from timestamptz;
do $$
begin
  if not exists (select 1 from information_schema.columns
                 where table_schema = 'public' and table_name = 'jobs' and column_name = 'live_until') then
    alter table public.jobs add column live_until timestamptz;
    update public.jobs set live_from = now(), live_until = now() + interval '30 days'
      where status = 'Approved' and is_demo = false;
  end if;
end $$;
create index if not exists jobs_live_until_idx on public.jobs (live_until);

-- 4) Job seekers: which plan, since when, until when (null = no end date). Existing Premium members keep Premium.
alter table public.seekers add column if not exists plan_name  text;
alter table public.seekers add column if not exists plan_from  timestamptz;
alter table public.seekers add column if not exists plan_until timestamptz;

-- 5) Same lock-down as every other table: only the Flask server (service role) has access.
alter table public.price_plans enable row level security;
revoke all on table public.price_plans from anon, authenticated;
grant select, insert, update, delete on table public.price_plans to service_role;

notify pgrst, 'reload schema';

-- Check (should show: price_plans = 1, live_until = 1):
select (select count(*) from information_schema.tables  where table_schema = 'public' and table_name = 'price_plans') as price_plans,
       (select count(*) from information_schema.columns where table_schema = 'public' and table_name = 'jobs' and column_name = 'live_until') as live_until;
