-- Run in an isolated PostgreSQL database after device.sql and messages.sql.
begin;
set local plpgsql.check_asserts = on;
insert into mb_private.machines(machine,credential_hash)
select machine,encode(sha256(convert_to(repeat(seed,64),'UTF8')),'hex')
from (values ('alpha','a'),('beta','b'),('gamma','c')) fixtures(machine,seed);

create function pg_temp.use_device(seed text) returns void language sql as $$
    select set_config('request.headers',jsonb_build_object('x-mailbox-device',repeat(seed,64))::text,true)::text
$$;

set local role anon;
do $$
declare
    first_id bigint;
    fanout jsonb;
    reply_id bigint;
    work jsonb;
    another jsonb;
    done jsonb;
    snapshot jsonb;
    shared_thread text;
    operation text;
begin
    perform pg_temp.use_device('d');
    perform public.mailbox_device('join','{"machine":"pending"}');
    foreach operation in array array['register','agents','set-delivery','send','inbox','ack',
                                     'show','thread','viewer','claim','dispatch-busy','finish'] loop
        begin
            perform public.mailbox_action(operation,'{}');
            assert false,'pending device could perform ' || operation;
        exception when insufficient_privilege then null;
        end;
    end loop;
    begin
        perform 1 from mb_private.messages;
        assert false,'anon could read private table directly';
    exception when insufficient_privilege then null;
    end;
    perform pg_temp.use_device('a');
    work := public.mailbox_action('register','{"tool":"claude","session_id":"home","default_delivery":"self","label":"Alpha"}');
    assert work->>'address' = 'alpha/claude/home';
    work := public.mailbox_action('register','{"tool":"claude","session_id":"home","default_delivery":"pull"}');
    assert work->>'delivery' = 'self' and work->>'label' = 'Alpha';
    begin
        perform public.mailbox_action('register','{"tool":"cursor","session_id":"../outside"}');
        assert false,'unsafe session registered';
    exception when check_violation then null;
    end;
    perform pg_temp.use_device('b');
    perform public.mailbox_action('register','{"tool":"cursor","session_id":"chat-1","delivery":"cursor-resume"}');
    perform pg_temp.use_device('c');
    perform public.mailbox_action('register','{"tool":"worker","session_id":"c1","delivery":"pull"}');
    perform pg_temp.use_device('a');
    begin
        perform public.mailbox_action('send','{"sender":"beta/cursor/chat-1","to":["alpha/claude/home"],"body":"spoof"}');
        assert false,'spoofed foreign sender';
    exception when insufficient_privilege then null;
    end;
    begin
        perform public.mailbox_action('set-delivery','{"address":"beta/cursor/chat-1","mode":"pull"}');
        assert false,'changed foreign delivery mode';
    exception when insufficient_privilege then null;
    end;
    begin
        perform public.mailbox_action('send','{"sender":"alpha/claude/home","to":["beta/cursor/chat-1","beta/missing/x"],"body":"rollback"}');
        assert false,'partial fanout accepted';
    exception when raise_exception then null;
    end;
    assert (public.mailbox_action('viewer','{}')->>'total')::integer = 0;
    fanout := public.mailbox_action('send','{"sender":"alpha/claude/home","to":["beta/cursor/chat-1","gamma/worker/c1","beta/cursor/chat-1"],"body":"one"}');
    assert jsonb_array_length(fanout) = 2 and fanout->0->>'to' = 'beta/cursor/chat-1';
    first_id := (fanout->0->>'sent')::bigint;
    shared_thread := fanout->0->>'thread_id';
    assert fanout->1->>'thread_id' = shared_thread;
    assert public.mailbox_action('claim','{}') is null;

    perform pg_temp.use_device('b');
    assert public.mailbox_action('claim','{"busy":["chat-1"]}') is null;
    assert public.mailbox_action('claim','{"busy_addresses":["beta/cursor/chat-1"]}') is null;
    work := public.mailbox_action('claim','{}');
    assert (work->>'id')::bigint = first_id and work->>'delivery_attempts' = '1';
    assert public.mailbox_action('dispatch-busy','{}') ? 'beta/cursor/chat-1';
    assert public.mailbox_action('claim','{}') is null;
    perform pg_temp.use_device('c');
    done := public.mailbox_action('finish',jsonb_build_object('id',first_id,'claim_token',work->>'claim_token','status','delivered'));
    assert not (public.mailbox_action('dispatch-busy','{}') ? 'beta/cursor/chat-1');
    assert done = '{"updated":false}';
    begin
        perform public.mailbox_action('show',jsonb_build_object('id',first_id));
        assert false,'third machine read the sibling fanout message';
    exception when raise_exception then null;
    end;
    begin
        perform public.mailbox_action('send',jsonb_build_object('sender','gamma/worker/c1','reply_to',first_id,'body','private','to','[]'::jsonb));
        assert false,'third machine replied to private message';
    exception when raise_exception then null;
    end;
    snapshot := public.mailbox_action('thread',jsonb_build_object('thread_id',shared_thread));
    assert jsonb_array_length(snapshot) = 1 and snapshot->0->>'to' = 'gamma/worker/c1';
    snapshot := public.mailbox_action('viewer','{}');
    assert snapshot->>'total' = '1' and snapshot->'messages'->0->>'recipient' = 'gamma/worker/c1';
    assert (select (e->>'received')::int from jsonb_array_elements(snapshot->'agents') e where e->>'machine' = 'beta') = 0;
    assert public.mailbox_action('claim','{}') is null;

    perform pg_temp.use_device('b');
    done := public.mailbox_action('finish',jsonb_build_object('id',first_id,'claim_token',gen_random_uuid(),'status','delivered'));
    assert done = '{"updated":false}';
    done := public.mailbox_action('finish',jsonb_build_object('id',first_id,'claim_token',work->>'claim_token','status','retry','error','offline','delay_seconds',0));
    assert done = '{"updated":true}';
    another := public.mailbox_action('claim','{}');
    assert another->>'claim_token' <> work->>'claim_token' and another->>'delivery_attempts' = '2';
    done := public.mailbox_action('finish',jsonb_build_object('id',first_id,'claim_token',work->>'claim_token','status','failed'));
    assert done = '{"updated":false}';
    done := public.mailbox_action('finish',jsonb_build_object('id',first_id,'claim_token',another->>'claim_token','status','delivered'));
    assert done = '{"updated":true}';
    snapshot := public.mailbox_action('inbox','{"me":"beta/cursor/chat-1","all":false,"limit":1}');
    assert snapshot->0->>'delivered_at' is not null and snapshot->0->>'read_at' is null;
    snapshot := public.mailbox_action('inbox',jsonb_build_object('me','beta/cursor/chat-1','after_id',first_id));
    assert snapshot = '[]';
    fanout := public.mailbox_action('send',jsonb_build_object('sender','beta/cursor/chat-1','reply_to',first_id,'body','reply','to','[]'::jsonb));
    reply_id := (fanout->0->>'sent')::bigint;
    assert fanout->0->>'to' = 'alpha/claude/home' and fanout->0->>'thread_id' = shared_thread;
    done := public.mailbox_action('ack',jsonb_build_object('me','beta/cursor/chat-1','ids',jsonb_build_array(first_id,reply_id)));
    assert done = jsonb_build_object('acked',jsonb_build_array(first_id),'not_yours_or_missing',jsonb_build_array(reply_id));
    assert public.mailbox_action('inbox','{"me":"beta/cursor/chat-1"}') = '[]';
    perform pg_temp.use_device('a');
    assert public.mailbox_action('ack','{"me":"alpha/claude/home","all":true}') = '{"acked":1}';
    perform public.mailbox_action('send','{"sender":"alpha/claude/home","to":["beta/cursor/chat-1"],"body":"unknown handoff"}');
    perform public.mailbox_action('send','{"sender":"alpha/claude/home","to":["beta/cursor/chat-1"],"body":"second turn"}');
    perform pg_temp.use_device('b');
    work := public.mailbox_action('claim','{}');
    assert work->>'body' = 'unknown handoff';
    assert public.mailbox_action('claim','{}') is null,'two in-flight Cursor turns';
end
$$;
reset role;
update mb_private.messages set lease_until = now() - interval '1 minute' where claim_token is not null;
set local role anon;
do $$
declare
    work jsonb;
    inbox jsonb;
begin
    work := public.mailbox_action('claim','{}');
    assert work->>'body' = 'second turn','expired claim was replayed';
    assert public.mailbox_action('claim','{}') is null;
    inbox := public.mailbox_action('inbox','{"me":"beta/cursor/chat-1"}');
    assert jsonb_array_length(inbox) = 2 and inbox->0->>'delivery_error' like '%uncertain%';
end
$$;
rollback;
