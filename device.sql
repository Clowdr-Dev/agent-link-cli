-- Run together with messages.sql and bootstrap in one administrator transaction.
create schema if not exists mb_private;
revoke all on schema mb_private from public, anon, authenticated;

create table if not exists mb_private.machines (
    machine text primary key check (machine ~ '^[a-z][a-z0-9_-]{0,31}$'),
    credential_hash text unique not null check (credential_hash ~ '^[0-9a-f]{64}$'),
    approved_at timestamptz not null default now()
);

create table if not exists mb_private.pairings (
    credential_hash text primary key check (credential_hash ~ '^[0-9a-f]{64}$'),
    machine text not null check (machine ~ '^[a-z][a-z0-9_-]{0,31}$'),
    code text not null unique,
    expires_at timestamptz not null
);
create index if not exists mailbox_pairings_expiry on mb_private.pairings(expires_at);
alter table mb_private.machines enable row level security;
alter table mb_private.pairings enable row level security;
revoke all on mb_private.machines, mb_private.pairings from public, anon, authenticated;

create or replace function mb_private.device_hash() returns text
language plpgsql stable set search_path = '' as $$
declare
    secret text := nullif(current_setting('request.headers', true), '')::jsonb ->> 'x-mailbox-device';
begin
    if secret is null or secret !~ '^[a-f0-9]{64}$' then
        raise exception 'Missing or invalid device credential' using errcode = '42501';
    end if;
    return encode(sha256(convert_to(secret, 'UTF8')), 'hex');
end
$$;

create or replace function mb_private.active_machine() returns text
language plpgsql stable set search_path = '' as $$
declare
    name text;
begin
    select machine into name from mb_private.machines
        where credential_hash = mb_private.device_hash();
    if name is null then
        raise exception 'Device needs approval; use join and status' using errcode = '42501';
    end if;
    return name;
end
$$;

-- Only the database administrator can bootstrap the first machine. A retry
-- from that same installation is harmless, including after losing the reply.
create or replace function mb_private.bootstrap(name text, device_hash text) returns void
language plpgsql set search_path = '' as $$
begin
    perform pg_advisory_xact_lock(571741101, 1);
    if exists (select 1 from mb_private.machines where machine = name and credential_hash = device_hash) then
        return;
    end if;
    if exists (select 1 from mb_private.machines) then
        raise exception 'First machine already exists; join and approve this machine';
    end if;
    insert into mb_private.machines(machine, credential_hash) values (name, device_hash);
    delete from mb_private.pairings where credential_hash = device_hash;
end
$$;

create or replace function public.mailbox_device(op text, p jsonb) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
    digest text := mb_private.device_hash();
    name text := p ->> 'machine';
    active text;
    pending mb_private.pairings%rowtype;
begin
    -- Serialize enrollment state transitions, including two approvals racing
    -- for the same machine alias. Status and messages never take this lock.
    if op in ('join', 'approve') then
        perform pg_advisory_xact_lock(571741101, 1);
    end if;
    select machine into active from mb_private.machines where credential_hash = digest;
    if op = 'approve' then
        if active is null then
            raise exception 'An approved machine is required to approve a pairing' using errcode = '42501';
        end if;
        select * into pending from mb_private.pairings
            where code = upper(p ->> 'code') and expires_at > clock_timestamp();
        if not found then
            raise exception 'Unknown or expired pairing code';
        end if;
        if exists (select 1 from mb_private.machines where machine = pending.machine) then
            raise exception 'Machine alias already in use; join again with another alias';
        end if;
        insert into mb_private.machines(machine, credential_hash) values (pending.machine, pending.credential_hash);
        delete from mb_private.pairings where credential_hash = pending.credential_hash;
        return jsonb_build_object('status', 'active', 'machine', pending.machine);
    end if;
    if op is null or op not in ('status', 'join') then
        raise exception 'Unknown device operation';
    end if;
    if op = 'join' and (name is null or name !~ '^[a-z][a-z0-9_-]{0,31}$') then
        raise exception 'Machine alias must start with a lowercase letter and contain 1-32 lowercase letters, digits, hyphens or underscores';
    end if;
    if active is not null then
        if op = 'join' and name <> active then
            raise exception 'This device is already enrolled as %', active;
        end if;
        return jsonb_build_object('status', 'active', 'machine', active);
    end if;
    select * into pending from mb_private.pairings where credential_hash = digest;
    if op = 'join' then
        if exists (select 1 from mb_private.machines where machine = name) then
            raise exception 'Machine alias already in use; join with another alias';
        end if;
        if pending.machine is distinct from name or pending.expires_at <= clock_timestamp() then
            delete from mb_private.pairings where expires_at <= clock_timestamp();
            insert into mb_private.pairings(credential_hash, machine, code, expires_at)
                values (digest, name, upper(left(replace(gen_random_uuid()::text, '-', ''), 12)),
                        clock_timestamp() + interval '15 minutes')
                on conflict (credential_hash) do update set machine = excluded.machine,
                    code = excluded.code, expires_at = excluded.expires_at
                returning * into pending;
        end if;
    end if;
    if pending.code is null then
        return jsonb_build_object('status', 'unregistered', 'machine', null);
    elsif pending.expires_at <= clock_timestamp() then
        return jsonb_build_object('status', 'expired', 'machine', pending.machine);
    end if;
    return jsonb_build_object('status', 'pending', 'machine', pending.machine,
                              'code', pending.code, 'expires_at', pending.expires_at);
end
$$;

revoke all on function mb_private.bootstrap(text,text), mb_private.device_hash(),
    mb_private.active_machine() from public, anon, authenticated;
revoke all on function public.mailbox_device(text,jsonb) from public, anon, authenticated;
grant execute on function public.mailbox_device(text,jsonb) to anon, authenticated;
