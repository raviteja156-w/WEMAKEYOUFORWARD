-- =====================================================================
-- JOBFLEX migration 006: storage for the ADMIN authentication system.
-- Run ONCE in Supabase -> SQL Editor (safe to run again: everything is "if not exists").
--
-- Adds ONE new table. No existing table, column, row, policy or relationship is changed,
-- and seeker / employer authentication is not touched.
--
-- What is stored here (all written by the Flask server with the service-role key only):
--   admins, their roles/permissions, passkey PUBLIC keys + sign counters, ENCRYPTED TOTP secrets
--   (Fernet, key lives in the hosting environment - never in this database), HASHED recovery codes,
--   hashed invitation / session / challenge ids, the one-time "system initialized" lock, audit events.
--   No biometric data, no private keys, no plaintext secrets.
-- =====================================================================

create table if not exists public.admin_auth_entities (
  tbl        text        not null,                -- logical table: System, Admins, Credentials, Sessions, ...
  pk         text        not null,                -- partition key
  rk         text        not null,                -- row key
  data       jsonb       not null default '{}'::jsonb,
  etag       text        not null,                -- changes on every write -> compare-and-swap (single-use tokens)
  updated_at timestamptz not null default now(),
  primary key (tbl, pk, rk)                       -- atomic insert: the "initialized" lock can only be created once
);

-- Server-only: RLS on and NO policies -> the anon / authenticated (browser) roles can never read or write it.
alter table public.admin_auth_entities enable row level security;
revoke all on table public.admin_auth_entities from anon, authenticated;

-- The one-time setup lock must survive anything the application does: block deleting or rewriting it.
create or replace function public.admin_auth_protect_init() returns trigger
language plpgsql set search_path = '' as $$
begin
  if old.tbl = 'System' and old.pk = 'system' and old.rk = 'init' then
    raise exception 'admin initialization record is permanent' using errcode = '42501';
  end if;
  return case when tg_op = 'DELETE' then old else new end;
end $$;

drop trigger if exists admin_auth_protect_init on public.admin_auth_entities;
create trigger admin_auth_protect_init
  before update or delete on public.admin_auth_entities
  for each row execute function public.admin_auth_protect_init();

revoke all on function public.admin_auth_protect_init() from public, anon, authenticated;

-- Emergency recovery (break-glass) does NOT need SQL: use  flask --app app admin-emergency-reset --email you@...
-- To uninstall the admin system completely (destroys all admin accounts):
--   drop table public.admin_auth_entities; drop function public.admin_auth_protect_init();
