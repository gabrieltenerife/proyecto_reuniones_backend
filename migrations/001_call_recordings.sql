-- Apply explicitly in the Supabase SQL editor, after reviewing the target project.
-- calls.doc_id is the existing primary key and references "Docs". No call is copied.
begin;

create table public.call_recordings (
    id uuid primary key,
    doc_id bigint not null references public.calls(doc_id),
    room_name text not null, -- snapshot used to reconcile an ambiguous start
    bucket text not null,
    object_path text not null unique,
    egress_id text unique,
    status text not null default 'reserved' check (status in (
        'reserved', 'preparing', 'submitting', 'starting', 'active', 'ending',
        'verifying', 'unknown', 'complete', 'failed', 'cancelled'
    )),
    stop_requested boolean not null default false,
    lease_owner uuid,
    lease_until timestamptz,
    last_egress_update bigint not null default 0,
    duration_ns bigint,
    size_bytes bigint,
    started_at_ns bigint,
    ended_at_ns bigint,
    error_code integer,
    error_message text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create unique index one_unfinished_recording_per_call on public.call_recordings(doc_id)
    where status not in ('complete', 'failed', 'cancelled');

create table public.livekit_webhook_events (
    event_id text primary key,
    recording_id uuid not null references public.call_recordings(id),
    event_status text not null,
    received_at timestamptz not null default now()
);

create table public.egress_instance_state (
    singleton boolean primary key default true check (singleton),
    stop_after timestamptz,
    stop_token uuid,
    stop_phase text check (stop_phase in ('checking', 'issued')),
    lease_until timestamptz
);
insert into public.egress_instance_state(singleton) values (true);

alter table public.call_recordings enable row level security;
alter table public.livekit_webhook_events enable row level security;
alter table public.egress_instance_state enable row level security;
revoke all on public.call_recordings, public.livekit_webhook_events,
    public.egress_instance_state from public, anon, authenticated;
grant all on public.call_recordings, public.livekit_webhook_events,
    public.egress_instance_state to service_role;

-- Every function takes the singleton lock before changing reservation/stop state.
create function public.recording_reserve(p_id uuid, p_doc_id bigint, p_room text,
    p_bucket text, p_path text) returns setof public.call_recordings
language plpgsql security definer set search_path = pg_catalog, public as $$
begin
    perform 1 from public.egress_instance_state where singleton for update;
    update public.egress_instance_state set stop_after = null where singleton;
    if not exists (select 1 from public.call_recordings where doc_id = p_doc_id
        and status not in ('complete', 'failed', 'cancelled')) then
        insert into public.call_recordings(id, doc_id, room_name, bucket, object_path)
        values (p_id, p_doc_id, p_room, p_bucket, p_path);
    end if;
    return query select * from public.call_recordings where doc_id = p_doc_id
        and status not in ('complete', 'failed', 'cancelled');
end $$;

create function public.recording_claim(p_id uuid, p_owner uuid, p_lease_seconds integer)
returns setof public.call_recordings language plpgsql security definer
set search_path = pg_catalog, public as $$
begin
    return query update public.call_recordings set lease_owner = p_owner,
        lease_until = now() + make_interval(secs => p_lease_seconds), updated_at = now(),
        status = case when status = 'reserved' then 'preparing' else status end
    where id = p_id and status not in ('complete', 'failed', 'cancelled')
        and (lease_until is null or lease_until < now() or lease_owner = p_owner)
    returning *;
end $$;

create function public.recording_release(p_id uuid, p_owner uuid) returns void
language sql security definer set search_path = pg_catalog, public as $$
    update public.call_recordings set lease_owner = null, lease_until = null
    where id = p_id and lease_owner = p_owner;
$$;

-- A submitting marker is durable BEFORE the non-idempotent remote request.
-- Once written, no worker is allowed to submit the request a second time.
create function public.recording_begin_submit(p_id uuid, p_owner uuid)
returns setof public.call_recordings language plpgsql security definer
set search_path = pg_catalog, public as $$
begin
    perform 1 from public.egress_instance_state where singleton for update;
    return query update public.call_recordings set status = 'submitting', updated_at = now()
    where id = p_id and status = 'preparing' and not stop_requested
        and lease_owner = p_owner and lease_until > now()
        and not exists (select 1 from public.egress_instance_state
                        where singleton and stop_phase is not null)
    returning *;
end $$;

create function public.recording_request_stop(p_doc_id bigint)
returns setof public.call_recordings language plpgsql security definer
set search_path = pg_catalog, public as $$
begin
    perform 1 from public.egress_instance_state where singleton for update;
    return query update public.call_recordings set stop_requested = true,
        status = case when status in ('reserved', 'preparing') then 'cancelled'
                      when status in ('starting', 'active') then 'ending' else status end,
        updated_at = now()
    where doc_id = p_doc_id and status not in ('complete', 'failed', 'cancelled')
    returning *;
end $$;

-- Upsert of authenticated metadata and event deduplication are one transaction.
-- The client supplies only whitelisted scalar values, never credentials or raw JSON.
create function public.recording_apply_event(p_id uuid, p_event_id text, p_egress_id text,
    p_status text, p_updated_ns bigint, p_started_ns bigint, p_ended_ns bigint,
    p_duration_ns bigint, p_size bigint, p_error_code integer, p_error text)
returns boolean language plpgsql security definer set search_path = pg_catalog, public as $$
declare r public.call_recordings%rowtype;
begin
    select * into r from public.call_recordings where id = p_id for update;
    if not found or (r.egress_id is not null and r.egress_id <> p_egress_id) then
        raise exception 'recording not found or egress mismatch';
    end if;
    if p_event_id is not null then
        insert into public.livekit_webhook_events(event_id, recording_id, event_status)
        values (p_event_id, p_id, p_status)
        on conflict do nothing;
        if not found then return false; end if;
    end if;
    if r.status in ('complete', 'failed', 'cancelled') then return true; end if;
    if r.egress_id is null then
        update public.call_recordings set egress_id = p_egress_id where id = p_id;
    end if;
    if r.last_egress_update > 0 and coalesce(p_updated_ns, 0) < r.last_egress_update then
        return true;
    end if;
    update public.call_recordings set
        status = case when r.status = 'verifying' and p_status in ('starting','active','ending')
                      then r.status
                      when r.status = 'ending' and p_status in ('starting','active') then r.status
                      when r.status = 'active' and p_status = 'starting' then r.status
                      when r.stop_requested and p_status in ('starting','active') then 'ending'
                      else p_status end,
        last_egress_update = greatest(last_egress_update, coalesce(p_updated_ns, 0)),
        started_at_ns = coalesce(nullif(p_started_ns, 0), started_at_ns),
        ended_at_ns = coalesce(nullif(p_ended_ns, 0), ended_at_ns),
        duration_ns = coalesce(nullif(p_duration_ns, 0), duration_ns),
        size_bytes = coalesce(nullif(p_size, 0), size_bytes),
        error_code = coalesce(nullif(p_error_code, 0), error_code),
        error_message = coalesce(nullif(p_error, ''), error_message), updated_at = now()
    where id = p_id;
    return true;
end $$;

create function public.recording_finish(p_id uuid, p_owner uuid, p_status text, p_error text default null)
returns boolean language plpgsql security definer set search_path = pg_catalog, public as $$
begin
    if p_status not in ('complete', 'failed') then raise exception 'invalid status'; end if;
    update public.call_recordings set status = p_status, error_message = p_error,
        lease_owner = null, lease_until = null, updated_at = now()
    where id = p_id and lease_owner = p_owner and lease_until > now()
        and ((p_status = 'complete' and status = 'verifying')
             or (p_status = 'failed' and status = 'preparing'));
    return found;
end $$;

-- Only use for a definitive 4xx rejection, never for timeouts or 5xx.
create function public.recording_reject_submit(p_id uuid, p_owner uuid, p_error text)
returns boolean language plpgsql security definer set search_path = pg_catalog, public as $$
begin
    update public.call_recordings set status = 'failed', error_message = p_error,
        lease_owner = null, lease_until = null, updated_at = now()
    where id = p_id and status = 'submitting' and egress_id is null
        and lease_owner = p_owner and lease_until > now();
    return found;
end $$;

create function public.egress_schedule_idle(p_delay_seconds integer) returns void
language plpgsql security definer set search_path = pg_catalog, public as $$
begin
    perform 1 from public.egress_instance_state where singleton for update;
    if not exists (select 1 from public.call_recordings
        where status not in ('complete', 'failed', 'cancelled')) then
        update public.egress_instance_state set stop_after = coalesce(stop_after,
            now() + make_interval(secs => p_delay_seconds)) where singleton;
    else
        update public.egress_instance_state set stop_after = null where singleton;
    end if;
end $$;

create function public.egress_claim_stop(p_token uuid, p_lease_seconds integer)
returns boolean language plpgsql security definer set search_path = pg_catalog, public as $$
begin
    perform 1 from public.egress_instance_state where singleton for update;
    update public.egress_instance_state set stop_token = p_token, stop_phase = 'checking',
        lease_until = now() + make_interval(secs => p_lease_seconds)
    where singleton and stop_after <= now()
        and (stop_phase is null or (stop_phase = 'checking' and lease_until < now()))
        and not exists (select 1 from public.call_recordings
                        where status not in ('complete', 'failed', 'cancelled'));
    return found;
end $$;

create function public.egress_issue_stop(p_token uuid) returns boolean
language plpgsql security definer set search_path = pg_catalog, public as $$
begin
    perform 1 from public.egress_instance_state where singleton for update;
    update public.egress_instance_state set stop_phase = 'issued', lease_until = null
    where singleton and stop_phase = 'checking' and stop_token = p_token
        and lease_until > now() and stop_after <= now()
        and not exists (select 1 from public.call_recordings
                        where status not in ('complete', 'failed', 'cancelled'));
    return found;
end $$;

-- issued is cleared only after observing EC2 stopped, never merely by lease expiry.
create function public.egress_release_stop(p_token uuid, p_stopped boolean) returns boolean
language plpgsql security definer set search_path = pg_catalog, public as $$
begin
    update public.egress_instance_state set stop_phase = null, stop_token = null,
        lease_until = null, stop_after = null where singleton and stop_token = p_token
        and (stop_phase = 'checking' or (stop_phase = 'issued' and p_stopped));
    return found;
end $$;

revoke execute on function public.recording_reserve(uuid,bigint,text,text,text),
 public.recording_claim(uuid,uuid,integer), public.recording_release(uuid,uuid), public.recording_begin_submit(uuid,uuid),
 public.recording_request_stop(bigint),
 public.recording_apply_event(uuid,text,text,text,bigint,bigint,bigint,bigint,bigint,integer,text),
 public.recording_finish(uuid,uuid,text,text), public.recording_reject_submit(uuid,uuid,text), public.egress_schedule_idle(integer),
 public.egress_claim_stop(uuid,integer), public.egress_issue_stop(uuid),
 public.egress_release_stop(uuid,boolean) from public, anon, authenticated;
grant execute on function public.recording_reserve(uuid,bigint,text,text,text),
 public.recording_claim(uuid,uuid,integer), public.recording_release(uuid,uuid), public.recording_begin_submit(uuid,uuid),
 public.recording_request_stop(bigint),
 public.recording_apply_event(uuid,text,text,text,bigint,bigint,bigint,bigint,bigint,integer,text),
 public.recording_finish(uuid,uuid,text,text), public.recording_reject_submit(uuid,uuid,text), public.egress_schedule_idle(integer),
 public.egress_claim_stop(uuid,integer), public.egress_issue_stop(uuid),
 public.egress_release_stop(uuid,boolean) to service_role;
commit;
