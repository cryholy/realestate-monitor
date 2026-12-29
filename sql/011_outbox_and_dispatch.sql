-- 새벽 정시 수집 + 09:00 발송 분리 (docs/2026-12-29-dawn-collect-scheduled-send-design.md)
-- GitHub schedule은 3~17시간 밀려 pg_cron이 workflow_dispatch로 정시 실행을 대신한다.
-- 잡 등록은 전환일에만 하는 sql/012_cron_jobs.sql에 따로 둔다.

create extension if not exists pg_cron with schema pg_catalog;
grant usage on schema cron to postgres;
grant all privileges on all tables in schema cron to postgres;
create extension if not exists pg_net with schema extensions;

-- 한 행 = 텔레그램 메시지 한 통. collector가 쌓고 send.yml이 09:00에 만든 순서대로 보낸다.
-- shortcut: 보낸 행을 지우지 않는다(연 수천 행), 1만 행을 넘으면 정리 잡을 추가한다.
create table public.outbox (
  id         bigint generated always as identity primary key,
  kind       text not null check (kind in ('summary', 'price', 'geupmae', 'jeonse')),
  body       text not null,
  created_at timestamptz not null default now(),
  sent_at    timestamptz,
  last_error text
);

alter table public.outbox enable row level security;
create policy service_role_all_outbox on public.outbox
  as permissive for all to service_role using (true) with check (true);

create or replace function public.dispatch_workflow(p_workflow text)
returns bigint
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_token text;
begin
  -- 토큰이 Actions 쓰기 권한이라 임의 워크플로 실행 통로가 되지 않게 묶는다.
  -- NULL NOT IN (...)은 NULL이라 IF를 그냥 지나친다.
  if p_workflow is null or p_workflow not in ('monitor.yml', 'send.yml') then
    raise exception 'workflow not allowed: %', p_workflow;
  end if;
  select decrypted_secret into v_token from vault.decrypted_secrets where name = 'github_dispatch_token';
  if v_token is null then
    raise exception 'vault secret github_dispatch_token missing';
  end if;
  return net.http_post(
    url := format('https://api.github.com/repos/cryholy/realestate-monitor/actions/workflows/%s/dispatches', p_workflow),
    body := jsonb_build_object('ref', 'main', 'inputs', jsonb_build_object('trigger', 'cron')),
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || v_token,
      'Accept', 'application/vnd.github+json',
      'X-GitHub-Api-Version', '2022-11-28',
      'User-Agent', 'rem-pg-cron',
      'Content-Type', 'application/json'),
    timeout_milliseconds := 10000);
end
$$;

-- pg_cron 잡(소유자 postgres)만 부른다 — API 키로 RPC 호출되지 않게 막는다.
revoke execute on function public.dispatch_workflow(text) from public, anon, authenticated, service_role;
