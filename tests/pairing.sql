-- Test on an empty disposable database after applying device.sql. Rolls back.
begin;
do $test$
declare
    admin_secret text := repeat('a',64);
    device_secret text := repeat('b',64);
    other_secret text := repeat('c',64);
    first_code text;
    new_code text;
    second_code text;
    response jsonb;
begin
    assert not exists (select 1 from mb_private.machines), 'use an empty test database';
    assert not has_schema_privilege('anon', 'mb_private', 'USAGE');
    assert not has_function_privilege('anon', 'mb_private.bootstrap(text,text)', 'EXECUTE');
    assert not has_table_privilege('authenticated', 'mb_private.pairings', 'SELECT');
    perform set_config('request.headers', jsonb_build_object('x-mailbox-device',device_secret)::text, true);
    assert public.mailbox_device('status','{}')->>'status' = 'unregistered';
    response := public.mailbox_device('join','{"machine":"laptop"}');
    assert response->>'status' = 'pending';
    first_code := response->>'code';
    assert first_code ~ '^[A-F0-9]{12}$';
    assert public.mailbox_device('join','{"machine":"laptop"}') = response;
    begin
        perform public.mailbox_device('approve',jsonb_build_object('code', first_code));
        assert false, 'pending machine approved itself';
    exception when insufficient_privilege then null;
    end;
    begin
        perform mb_private.active_machine();
        assert false, 'pending machine authenticated';
    exception when insufficient_privilege then null;
    end;
    perform mb_private.bootstrap('desktop', encode(sha256(convert_to(admin_secret,'UTF8')),'hex'));
    perform mb_private.bootstrap('desktop', encode(sha256(convert_to(admin_secret,'UTF8')),'hex'));
    begin
        perform mb_private.bootstrap('different', encode(sha256(convert_to(other_secret,'UTF8')),'hex'));
        assert false, 'second bootstrap succeeded';
    exception when raise_exception then
        assert sqlerrm like 'First machine already exists%';
    end;
    update mb_private.pairings set expires_at = now() - interval '5 minutes' where code = first_code;
    assert public.mailbox_device('status','{}')->>'status' = 'expired';
    perform set_config('request.headers', jsonb_build_object('x-mailbox-device',admin_secret)::text, true);
    begin
        perform public.mailbox_device('approve',jsonb_build_object('code', first_code));
        assert false, 'expired code approved';
    exception when raise_exception then
        assert sqlerrm = 'Unknown or expired pairing code';
    end;
    perform set_config('request.headers', jsonb_build_object('x-mailbox-device',device_secret)::text, true);
    new_code := public.mailbox_device('join','{"machine":"laptop"}')->>'code';
    assert new_code <> first_code;
    perform set_config('request.headers', jsonb_build_object('x-mailbox-device',other_secret)::text, true);
    second_code := public.mailbox_device('join','{"machine":"laptop"}')->>'code';
    perform set_config('request.headers', jsonb_build_object('x-mailbox-device',admin_secret)::text, true);
    assert public.mailbox_device('approve',jsonb_build_object('code', lower(new_code))) =
        '{"status":"active","machine":"laptop"}'::jsonb;
    begin
        perform public.mailbox_device('approve',jsonb_build_object('code', second_code));
        assert false, 'duplicate alias approved';
    exception when raise_exception then
        assert sqlerrm like 'Machine alias already in use%';
    end;
    perform set_config('request.headers', jsonb_build_object('x-mailbox-device',device_secret)::text, true);
    assert public.mailbox_device('join','{"machine":"laptop"}')->>'status' = 'active';
    assert mb_private.active_machine() = 'laptop';
    perform set_config('request.headers', jsonb_build_object('x-mailbox-device',other_secret)::text, true);
    assert public.mailbox_device('join','{"machine":"spare"}')->>'code' <> second_code;
end
$test$;
set local role anon;
select public.mailbox_device('status','{}');
rollback;
