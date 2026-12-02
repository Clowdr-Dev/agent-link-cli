-- Applied after device.sql in the setup transaction, using the same database owner.

create table if not exists mb_private.agents (
    address text primary key,
    machine text not null references mb_private.machines(machine),
    tool text not null check (tool collate "C" ~ '^[a-z][a-z0-9_-]{0,31}$'),
    session_id text not null check (session_id collate "C" ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$'),
    label text,
    delivery text not null check (delivery in ('self','pull','cursor-resume','codex-queue','antigravity-send')),
    registered_at timestamptz not null default now(),
    last_seen timestamptz not null default now(),
    check (address = machine || '/' || tool || '/' || session_id),
    -- Cursor stores per-chat configuration in a file named after the session.
    check (lower(session_id) !~ '^(con|prn|aux|nul|com[1-9]|lpt[1-9])$')
);
create index if not exists agents_machine_idx on mb_private.agents(machine);

create table if not exists mb_private.messages (
    id bigint generated always as identity primary key,
    thread_id text not null,
    reply_to bigint references mb_private.messages(id),
    sender text not null references mb_private.agents(address),
    recipient text not null references mb_private.agents(address),
    body text not null,
    created_at timestamptz not null default now(),
    read_at timestamptz,
    delivered_at timestamptz,
    delivery_attempts integer not null default 0,
    delivery_error text,
    next_attempt_at timestamptz,
    claim_token uuid,
    lease_until timestamptz,
    claimed_cursor text,
    delivery_stopped boolean not null default false
);
create index if not exists messages_recipient_idx on mb_private.messages(recipient,id);
create index if not exists messages_sender_idx on mb_private.messages(sender,id);
create index if not exists messages_thread_idx on mb_private.messages(thread_id,id);

revoke all on mb_private.agents, mb_private.messages from public, anon, authenticated;
alter table mb_private.agents enable row level security;
alter table mb_private.messages enable row level security;

create or replace function mb_private.message_json(m mb_private.messages)
returns jsonb language sql stable set search_path = pg_catalog, pg_temp as $$
    select jsonb_build_object(
        'id', m.id, 'thread_id', m.thread_id, 'reply_to', m.reply_to,
        'from', m.sender, 'to', m.recipient, 'body', m.body, 'created_at', m.created_at,
        'read_at', m.read_at, 'delivered_at', m.delivered_at, 'delivery_error', m.delivery_error
    )
$$;

-- An approved machine can discover the directory, and can see only messages
-- for which it owns an endpoint. Viewer and directory counters use that scope.
create or replace function mb_private.directory(owner_machine text, active_minutes numeric)
returns jsonb language sql stable set search_path = pg_catalog, pg_temp as $$
    select coalesce(jsonb_agg(to_jsonb(a) || jsonb_build_object(
        'sent', (select count(*) from mb_private.messages m where m.sender = a.address
                 and (a.machine = owner_machine or split_part(m.recipient,'/',1) = owner_machine)),
        'received', (select count(*) from mb_private.messages m where m.recipient = a.address
                     and (a.machine = owner_machine or split_part(m.sender,'/',1) = owner_machine)),
        'unread', (select count(*) from mb_private.messages m where m.recipient = a.address and m.read_at is null
                   and (a.machine = owner_machine or split_part(m.sender,'/',1) = owner_machine))
    ) order by a.last_seen desc, a.address), '[]')
    from mb_private.agents a
    where active_minutes is null or a.last_seen >= now() - active_minutes * interval '1 minute'
$$;

create or replace function public.mailbox_action(op text, p jsonb)
returns jsonb language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
declare
    device text := mb_private.active_machine();
    addr text;
    a mb_private.agents;
    msg mb_private.messages;
    result jsonb;
    thread_key text;
    recipients jsonb;
    dest text;
    entry record;
    acked jsonb := '[]';
    skipped jsonb := '[]';
    affected bigint;
begin
    if device is null then
        raise exception 'Approved device required. Use setup for the first device or join and status for another.' using errcode = '42501';
    end if;
    -- Session identities are owned by the machine in the verified credential.
    if op in ('set-delivery','send','inbox','ack') then
        addr := case op when 'set-delivery' then p->>'address' when 'send' then p->>'sender' else p->>'me' end;
        select * into a from mb_private.agents where machine = device and address = addr;
        if not found then
            raise exception 'registered local session required' using errcode = '42501';
        end if;
    end if;

    case op
    when 'register' then
        addr := device || '/' || (p->>'tool') || '/' || (p->>'session_id');
        insert into mb_private.agents as prev (address,machine,tool,session_id,label,delivery)
        values (addr,device,p->>'tool',p->>'session_id',p->>'label',coalesce(p->>'delivery',p->>'default_delivery','pull'))
        on conflict (address) do update set label = coalesce(excluded.label,prev.label),
            last_seen = now(), delivery = coalesce(p->>'delivery',prev.delivery)
        returning * into a;
        return to_jsonb(a);
    when 'agents' then
        return mb_private.directory(device, (p->>'active')::numeric);
    when 'set-delivery' then
        update mb_private.agents set delivery = p->>'mode' where address = addr;
        return jsonb_build_object('address',addr,'delivery',p->>'mode');
    when 'send' then
        if jsonb_typeof(p->'body') is distinct from 'string' or (p->>'body') !~ '[^[:space:]]' then
            raise exception 'message body required';
        end if;
        recipients := coalesce(p->'to', '[]'::jsonb);
        thread_key := nullif(p->>'thread','');
        if p->>'reply_to' is not null then
            select * into msg from mb_private.messages m where m.id = (p->>'reply_to')::bigint
                and addr in (m.sender,m.recipient);
            if not found then raise exception 'reply parent unavailable'; end if;
            thread_key := coalesce(thread_key, msg.thread_id);
            if recipients = '[]' then recipients := jsonb_build_array(msg.sender); end if;
        end if;
        if jsonb_typeof(recipients) <> 'array' or jsonb_array_length(recipients) = 0 then
            raise exception 'at least one recipient required';
        end if;
        -- Watch resumes after the last observed ID. Sequence allocation alone
        -- does not guarantee commit order across concurrent senders.
        perform pg_advisory_xact_lock(571741101,2);
        thread_key := coalesce(thread_key,gen_random_uuid()::text);
        result := '[]';
        for dest in select value from jsonb_array_elements_text(recipients) with ordinality
                    group by value order by min(ordinality) loop
            if not exists (select from mb_private.agents where address = dest) then
                raise exception 'unregistered recipient: %',dest;
            end if;
            insert into mb_private.messages(thread_id,reply_to,sender,recipient,body)
                values(thread_key,(p->>'reply_to')::bigint,addr,dest,p->>'body') returning * into msg;
            result := result || jsonb_build_array(jsonb_build_object('sent',msg.id,'thread_id',thread_key,'to',dest));
        end loop;
        update mb_private.agents set last_seen = now() where address = addr;
        return result;
    when 'show' then
        select mb_private.message_json(m) into result from mb_private.messages m
            where m.id = (p->>'id')::bigint and device in (split_part(m.sender,'/',1),split_part(m.recipient,'/',1));
        if not found then raise exception 'message unavailable'; end if;
        return result;
    when 'thread' then
        select coalesce(jsonb_agg(mb_private.message_json(m) order by m.id),'[]') into result
            from mb_private.messages m where m.thread_id = p->>'thread_id'
            and device in (split_part(m.sender,'/',1),split_part(m.recipient,'/',1));
        return result;
    when 'inbox' then
        update mb_private.agents set last_seen = now() where address = addr;
        select coalesce(jsonb_agg(mb_private.message_json(q.m) order by (q.m).id),'[]') into result from (
            select m from mb_private.messages m where m.recipient = addr
            and (coalesce((p->>'all')::boolean,false) or m.read_at is null)
            and m.id > coalesce((p->>'after_id')::bigint,0)
            order by m.id limit (p->>'limit')::integer
        ) q;
        return result;
    when 'ack' then
        update mb_private.agents set last_seen = now() where address = addr;
        if coalesce((p->>'all')::boolean,false) then
            update mb_private.messages set read_at = now() where recipient = addr and read_at is null;
            get diagnostics affected = row_count;
            return jsonb_build_object('acked',affected);
        end if;
        for entry in select value::bigint as id from jsonb_array_elements_text(p->'ids') loop
            update mb_private.messages set read_at = coalesce(read_at,now()) where recipient = addr and id = entry.id;
            if found then acked := acked || to_jsonb(entry.id); else skipped := skipped || to_jsonb(entry.id); end if;
        end loop;
        return jsonb_build_object('acked',acked,'not_yours_or_missing',skipped);
    when 'viewer' then
        with visible as (
            select m from mb_private.messages m where device in (split_part(m.sender,'/',1),split_part(m.recipient,'/',1))
        ), recent as (
            select m from visible order by (m).id desc limit 2000
        )
        select jsonb_build_object('db','Supabase', 'agents',mb_private.directory(device,null),
            'total',(select count(*) from visible),
            'messages',coalesce((select jsonb_agg((mb_private.message_json(m) - 'from' - 'to') ||
                jsonb_build_object('sender',(m).sender,'recipient',(m).recipient,'delivery_attempts',(m).delivery_attempts)
                order by (m).id) from recent),'[]')) into result;
        return result;
    when 'dispatch-busy' then
        select coalesce(jsonb_agg(ag.address order by ag.address), '[]'::jsonb) into result
            from mb_private.agents ag
            where ag.machine = device and exists (
                select from mb_private.messages m
                where m.recipient = ag.address and m.read_at is null
                and (m.delivered_at >= clock_timestamp() - interval '10 minutes'
                  or m.lease_until > clock_timestamp()
                  or (m.delivery_stopped and m.created_at >= clock_timestamp() - interval '10 minutes'))
            );
        return result;
    when 'claim' then
        -- Serialize the brief scheduling transaction per machine. Multiple dispatchers
        -- must not start separate Cursor turns for the same chat at the same time.
        perform pg_advisory_xact_lock(hashtextextended('mailbox claim/' || device,0));
        update mb_private.messages m set claim_token = null, lease_until = null, claimed_cursor = null,
            delivery_stopped = true, delivery_error = 'Dispatcher lease expired; handoff uncertain. Check the session and inbox.'
            from mb_private.agents ag where ag.address = m.recipient and ag.machine = device
            and m.claim_token is not null and m.lease_until <= clock_timestamp();
        select m.* into msg from mb_private.messages m join mb_private.agents ag on ag.address = m.recipient
            where ag.machine = device and ag.delivery in ('cursor-resume','codex-queue','antigravity-send')
            and m.claim_token is null and not m.delivery_stopped and m.read_at is null and m.delivered_at is null
            and not (coalesce(p->'busy_addresses', '[]'::jsonb) ? ag.address)
            and (m.next_attempt_at is null or m.next_attempt_at <= clock_timestamp())
            and (ag.delivery <> 'cursor-resume' or (
                not (coalesce(p->'busy','[]') ? ag.session_id)
                and not exists (select from mb_private.messages other join mb_private.agents oa on oa.address = other.recipient
                    where oa.machine = device and other.claimed_cursor = ag.session_id)
            ))
            order by m.id limit 1 for update of m,ag skip locked;
        if not found then return null; end if;
        select * into strict a from mb_private.agents where address = msg.recipient;
        update mb_private.messages set claim_token = gen_random_uuid(),
            lease_until = clock_timestamp() + greatest(1,least(coalesce((p->>'lease_seconds')::integer,7200),86400)) * interval '1 second',
            claimed_cursor = case when a.delivery = 'cursor-resume' then a.session_id end,
            delivery_attempts = delivery_attempts + 1, next_attempt_at = null
            where id = msg.id returning * into msg;
        return to_jsonb(msg) || jsonb_build_object('delivery',a.delivery,'session_id',a.session_id);
    when 'finish' then
        if coalesce(p->>'status','') not in ('delivered','retry','failed') then raise exception 'invalid finish status'; end if;
        update mb_private.messages m set
            delivered_at = case when p->>'status' = 'delivered' then clock_timestamp() end,
            delivery_error = case when p->>'status' <> 'delivered' then coalesce(p->>'error','delivery failed') end,
            delivery_stopped = p->>'status' = 'failed' or (p->>'status' = 'retry' and m.delivery_attempts >= 3),
            next_attempt_at = case when p->>'status' = 'retry' and m.delivery_attempts < 3 then
                clock_timestamp() + greatest(0,coalesce((p->>'delay_seconds')::integer,0)) * interval '1 second' end,
            claim_token = null, claimed_cursor = null, lease_until = null
            where m.id = (p->>'id')::bigint and m.claim_token = (p->>'claim_token')::uuid
            and m.lease_until > clock_timestamp() and split_part(m.recipient,'/',1) = device;
        return jsonb_build_object('updated',found);
    else raise exception 'unknown mailbox operation: %',op;
    end case;
end
$$;

revoke all on function mb_private.message_json(mb_private.messages), mb_private.directory(text,numeric)
    from public, anon, authenticated;
revoke all on function public.mailbox_action(text,jsonb) from public;
grant execute on function public.mailbox_action(text,jsonb) to anon, authenticated;
