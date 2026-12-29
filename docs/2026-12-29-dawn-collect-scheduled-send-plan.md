# 새벽 정시 수집 + 09:00 발송 분리 — 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 화~토 05:30 KST에 정시 수집하고, monitor가 만든 텔레그램 메시지는 DB 대기열에 쌓았다가 매일 09:00 KST에 만든 순서대로 보낸다.

**Architecture:** Supabase pg_cron이 정한 시각에 DB 함수 `dispatch_workflow`를 부르고, 이 함수가 pg_net으로 GitHub `workflow_dispatch`를 호출한다(토큰은 Vault). collector는 `send_telegram` 대신 `outbox` 테이블에 INSERT하고, 새 `send.yml`이 `scripts/send_outbox.py`로 대기열을 비운다. healthcheck는 GitHub schedule에 남아 monitor·send의 `trigger=cron` run을 감시한다(pg_cron·토큰과 다른 고장 경로).

**Tech Stack:** Python 3.14(CI) · supabase-py · PostgreSQL(pg_cron 1.6.4, pg_net 0.20.0, Vault) · GitHub Actions workflow_dispatch · Telegram Bot API · pytest

**Spec:** `docs/2026-12-29-dawn-collect-scheduled-send-design.md`

## Global Constraints

- 수집 화~토 05:30 KST = pg_cron `30 20 * * 1-5`(UTC). 발송 매일 09:00 KST = `0 0 * * *`(UTC). Task 1에서 `cron.timezone`이 UTC/GMT임을 확인한다
- 디스패치 대상 `POST https://api.github.com/repos/cryholy/realestate-monitor/actions/workflows/{wf}/dispatches`, 본문 `{"ref":"main","inputs":{"trigger":"cron"}}`, 허용 워크플로 `monitor.yml`·`send.yml`만
- Vault secret 이름 `github_dispatch_token`. 토큰 값은 사용자만 다룬다. 대화·코드·repo·로그 어디에도 넣지 않는다
- `monitor.yml`·`send.yml`은 concurrency `group: rem-db` + `queue: max`
- `outbox.kind` ∈ `summary` · `price` · `geupmae` · `jeonse`
- 수집 누락 경고 문구(정확히): `⚠️ 오늘 05:30 수집 결과가 없습니다 — Actions 확인`
- 밤 무음은 healthcheck 경보만, 22:00~08:00 KST. 09:00 발송은 소리 있음
- 알림 판정·문구는 바꾸지 않는다(일정 관련 문구만). rem-trend·recollect·backfill 일정 불변
- migration은 `mcp__plugin_supabase_supabase__apply_migration`으로만. 새 의존성 없음
- 주석은 why만 한 줄. 커밋에 회사 식별자 금지. push는 Task 4·8에서 사용자 확인 후에만

## Review Focus

1. 09:00 KST 발송은 UTC로 00:00이다. '오늘 05:00 KST'를 UTC 날짜로 잡으면 하루 어긋난다 → Task 3 `test_today_cutoff_uses_kst_date_at_utc_midnight`
2. 어제 실패분이 대기열에 남은 채 오늘 수집도 빠짐 → 남은 것을 보내고 누락 경고도 보낸다 → Task 3 `test_warns_when_today_summary_missing_even_with_leftover_queue`
3. 텔레그램은 나갔는데 `sent_at` 기록 실패 → 그 자리에서 멈추고 종료 코드 1, 같은 run에서 다음 메시지는 보내지 않는다 → Task 3 `test_mark_failure_stops_before_next_message`
4. 수동 `/rem-run`(`monitor (manual)`)이 자동 run으로 집계되면 pg_cron 고장이 가려진다 → Task 6 `test_fetch_ignores_manual_runs`
5. 텔레그램 429 같은 일시 실패 → 한 번 재시도해 성공하면 계속, 또 실패하면 멈춘다(다음 09:00에 이어서) → Task 3 `test_send_retries_once_then_stops`

## 설계에서 빌더가 정한 것

- `outbox` 본문 컬럼명은 `body`. 보낸 행은 지우지 않는다(연 수천 행).
- 발송 간격 1초, 실패 시 10초 뒤 1회 재시도.
- 수집 누락 경고는 대기열이 비었을 때만이 아니라 `trigger=cron` 발송마다 확인한다(Review Focus 2). 수동 발송은 확인하지 않는다(새벽 수동 실행의 오경보 방지).
- collector는 텔레그램을 더 이상 쓰지 않으므로 `TELEGRAM_*` 필수 환경변수와 monitor.yml의 해당 secret 주입을 뺀다.
- healthcheck 창(`RUNS_WINDOW`)은 10 → 30이다. 수동 run이 섞여도 자동 run이 창에서 밀려나지 않게 한다. 허용 나이 공식(36h + 쉬는 날 보정)은 그대로이고 쉬는 요일만 바뀐다.
- 전환 직후 '실행 기록 없음' 오경보를 막으려고 전환일에 `dispatch_workflow`로 monitor·send를 한 번씩 돌린다(Task 8).

## 파일 구조

| 파일 | 책임 | Task |
|---|---|---|
| `sql/011_outbox_and_dispatch.sql` (신규) | 확장, `outbox`, `dispatch_workflow` | 1 |
| `sql/012_cron_jobs.sql` (신규) | pg_cron 잡 2개. 일정의 단일 원천(테스트가 읽음), 적용은 전환일 | 1 |
| `tests/_cron.py`, `tests/test_cron_jobs.py` (신규) | sql/012 일정 파서 | 1 |
| `lib/db.py` | outbox 읽기·쓰기 함수 | 2 |
| `scripts/send_outbox.py`, `.github/workflows/send.yml`, `tests/test_send_outbox.py` (신규) | 09:00 발송 | 3 |
| `collector.py` | 즉시 발송 → 대기열 INSERT | 5 |
| `lib/notifier.py`, `scripts/healthcheck.py`, `.github/workflows/healthcheck.yml` | 무음 옵션, 두 워크플로 감시 | 6 |
| `.github/workflows/monitor.yml`, `README.md`, `~/personal-labs/.claude/commands/rem-run.md`, `~/personal-labs/.claude/CLAUDE.md` | schedule 삭제, 문서 | 7 |

---

### Task 1: migration 011 적용 + 잡 정의 012 작성

**Files:** Create `sql/011_outbox_and_dispatch.sql`, `sql/012_cron_jobs.sql`, `tests/_cron.py`, `tests/test_cron_jobs.py`

**Interfaces:**
- Produces: 테이블 `public.outbox(id bigint identity pk, kind text not null check(kind in ('summary','price','geupmae','jeonse')), body text not null, created_at timestamptz not null default now(), sent_at timestamptz, last_error text)`, RLS + `service_role_all_outbox`(006 패턴)
- Produces: `public.dispatch_workflow(p_workflow text) returns bigint`(pg_net request id)
- Produces: `tests/_cron.py` — `job_schedule(name: str, sql: str | None = None) -> str`(sql/012에서 `cron.schedule('<name>', '<expr>', …)`의 expr, `--` 주석 줄 무시), `cron_weekdays(expr: str) -> set[int]`(`tests/test_healthcheck.py::_cron_weekdays`를 그대로 옮김, 일=0 → 월=0)

- [ ] **Step 1: 설계 문서와 이 계획을 먼저 커밋**

```bash
git add docs/2026-12-29-dawn-collect-scheduled-send-design.md docs/2026-12-29-dawn-collect-scheduled-send-plan.md
git commit -m "docs: 새벽 정시 수집·09:00 발송 분리 설계와 구현 계획"
```

- [ ] **Step 2: 실패하는 테스트 작성** — `tests/test_cron_jobs.py`

```python
from tests._cron import cron_weekdays, job_schedule

def test_job_schedule_ignores_commented_lines():
    sql = ("-- select cron.schedule('rem-monitor', '0 0 * * *', $$x$$);\n"
           "select cron.schedule('rem-monitor', '30 20 * * 1-5', $$x$$);\n")
    assert job_schedule("rem-monitor", sql) == "30 20 * * 1-5"

def test_cron_weekdays_maps_sunday_zero_to_python_weekday():
    assert cron_weekdays("30 20 * * 1-5") == {0, 1, 2, 3, 4}
    assert cron_weekdays("0 0 * * *") == set(range(7))
```

- [ ] **Step 3:** `python3 -m pytest tests/test_cron_jobs.py -q` → FAIL(`ModuleNotFoundError: tests._cron`)

- [ ] **Step 4: `tests/_cron.py` 구현, `sql/011`·`sql/012` 작성**

`sql/011_outbox_and_dispatch.sql`의 함수 부분(보안 경계라 본문을 고정한다):

```sql
create extension if not exists pg_cron with schema pg_catalog;
grant usage on schema cron to postgres;
grant all privileges on all tables in schema cron to postgres;
create extension if not exists pg_net with schema extensions;

-- (outbox 테이블·RLS·정책은 Interfaces 그대로)

create or replace function public.dispatch_workflow(p_workflow text)
returns bigint language plpgsql security definer set search_path = '' as $$
declare v_token text;
begin
  if p_workflow not in ('monitor.yml', 'send.yml') then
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
      'Authorization', 'Bearer ' || v_token, 'Accept', 'application/vnd.github+json',
      'X-GitHub-Api-Version', '2022-11-28', 'User-Agent', 'rem-pg-cron', 'Content-Type', 'application/json'),
    timeout_milliseconds := 10000);
end $$;
revoke execute on function public.dispatch_workflow(text) from public, anon, authenticated, service_role;
```

`sql/012_cron_jobs.sql`: `select cron.schedule('rem-monitor', '30 20 * * 1-5', $$select public.dispatch_workflow('monitor.yml')$$);`와 `select cron.schedule('rem-send', '0 0 * * *', $$select public.dispatch_workflow('send.yml')$$);`를 둔다. 각 줄 위에는 why 주석 한 줄(05:30 = 국토부 04시대 공개 이후, 09:00 = 사용자 결정)을 단다. 파일 머리에는 "전환일(Task 8)에만 적용"을 적는다.

- [ ] **Step 5:** `python3 -m pytest -q` → 전부 PASS

- [ ] **Step 6: 011 적용과 확인** — `apply_migration(name="outbox_and_dispatch", query=<sql/011 전문>)` 뒤 `execute_sql`로 확인한다.
  - `select extname, extversion from pg_extension where extname in ('pg_cron','pg_net')` → 2행
  - `show cron.timezone` → `GMT` 또는 `UTC`. 아니면 012의 두 식을 그 시간대로 환산해 고치고 Step 5를 다시 돈다
  - `select has_function_privilege(r, 'public.dispatch_workflow(text)', 'execute') from unnest(array['anon','authenticated','service_role']) r` → 모두 false
  - `select public.dispatch_workflow('backfill.yml')` → `workflow not allowed` 오류
  - `select public.dispatch_workflow('send.yml')` → `vault secret github_dispatch_token missing` 오류(토큰 등록 전이라 HTTP 호출 없음)
  - `select proowner::regrole from pg_proc where proname = 'dispatch_workflow'` → `postgres`(pg_cron 잡도 postgres로 돈다)
  - `get_advisors(type="security")` → outbox·dispatch_workflow 관련 새 경고 없음

- [ ] **Step 7: 커밋**

```bash
git add sql/011_outbox_and_dispatch.sql sql/012_cron_jobs.sql tests/_cron.py tests/test_cron_jobs.py
git commit -m "feat: outbox 대기열과 workflow 디스패치 함수, pg_cron 잡 정의"
```

---

### Task 2: outbox DB 함수

**Files:** Modify `lib/db.py`, Test `tests/test_db.py`

**Interfaces (Produces, 모두 `lib/db.py`):**
- `enqueue_message(client, *, kind: str, text: str) -> None` — `outbox`에 `{"kind": kind, "body": text}` INSERT
- `fetch_pending_messages(client) -> list[dict]` — `sent_at is null`, `created_at`, `id` 오름차순, 각 행 `{"id", "kind", "body"}`
- `mark_message_sent(client, message_id: int) -> None` — `sent_at`에 현재 UTC ISO 시각
- `record_send_error(client, message_id: int, error: str) -> None` — `last_error`에 앞 500자
- `has_summary_since(client, since: datetime) -> bool` — `kind='summary'`이고 `created_at >= since.isoformat()`인 행이 있는가(`limit 1`)

- [ ] **Step 1: 실패하는 테스트** — 기존 `mock_supabase`(MagicMock) 패턴으로 쓴다.
  - `test_enqueue_message_inserts_kind_and_body`: `table("outbox")`, insert payload == `{"kind": "summary", "body": "hi"}`
  - `test_fetch_pending_orders_by_created_then_id`: `is_("sent_at", "null")`, `order("created_at")`, `order("id")` 호출. `.execute().data = None`이면 `[]`
  - `test_mark_message_sent_sets_sent_at_on_that_id`: update payload의 키가 `sent_at`이고, `eq("id", 7)`
  - `test_has_summary_since_filters_kind_and_time`: `eq("kind","summary")`, `gte("created_at", since.isoformat())`. data `[{"id":1}]` → True, `[]` → False
- [ ] **Step 2:** `python3 -m pytest tests/test_db.py -q` → FAIL(ImportError)
- [ ] **Step 3:** 다섯 함수를 구현한다(supabase-py 체인: `table().insert/select/update().eq/is_/gte/order/limit().execute()`)
- [ ] **Step 4:** `python3 -m pytest -q` → PASS
- [ ] **Step 5:** `git commit -am "feat: outbox 대기열 읽기·쓰기 함수"` (test_db.py 포함 확인)

---

### Task 3: 발송 스크립트 + send.yml

**Files:** Create `scripts/send_outbox.py`, `.github/workflows/send.yml`, `tests/test_send_outbox.py`

**Interfaces:**
- Consumes: Task 2 `fetch_pending_messages`, `mark_message_sent`, `record_send_error`, `has_summary_since`, `get_client`. 그리고 `lib.notifier.send_telegram`. 모두 모듈 이름공간으로 import해 테스트가 monkeypatch한다
- Produces (`scripts/send_outbox.py`, healthcheck와 같은 `sys.path.insert` 패턴):
  - `MONITOR_KST_WEEKDAYS = frozenset({1, 2, 3, 4, 5})`(화~토, `date.weekday()`)
  - `MISSING_SUMMARY_TEXT = "⚠️ 오늘 05:30 수집 결과가 없습니다 — Actions 확인"`
  - `SEND_GAP_S = 1`, `SEND_RETRY_DELAY_S = 10`
  - `send_pending(client, *, send: Callable[[str], None], sleep=time.sleep) -> bool` — 순서대로 보내고 행마다 `mark_message_sent`. 메시지 사이 `SEND_GAP_S`. 한 통이 2회(사이 `SEND_RETRY_DELAY_S`) 모두 실패하면 `record_send_error`(실패해도 삼킴)를 부르고 False. `mark_message_sent`가 실패하면 "보냈으나 기록 실패 — 다음 발송 때 중복 1통 가능"을 로그로 남기고 False. 전부 성공하면 True
  - `today_cutoff(now: datetime) -> datetime` — now의 **KST 날짜** 05:00 KST(tz-aware)
  - `summary_missing(client, now: datetime) -> bool` — KST 요일이 `MONITOR_KST_WEEKDAYS`에 있고 `has_summary_since(client, today_cutoff(now))`가 False
  - `main(argv: list[str] | None = None) -> int` — 인자 `--check-today`. 환경변수 `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`(빠지면 2). `send_pending`이 False면 1(경고 확인 안 함). `--check-today`이고 `summary_missing(client, datetime.now(timezone.utc))`이면 `MISSING_SUMMARY_TEXT`를 대기열 없이 직접 보낸다. 0
- Produces: `send.yml` — `name: realestate_monitor send`, `run-name: send (${{ inputs.trigger }})`, `on: workflow_dispatch`(입력 `trigger`: choice `[manual, cron]`, default `manual`), `permissions: contents: read`, concurrency `rem-db`/`queue: max`(monitor.yml의 why 주석과 같은 이유), `timeout-minutes: 10`, checkout·setup-python 3.14·`pip install -r requirements.txt`는 monitor.yml과 같다. 실행 단계 env는 위 4개 secret + `TRIGGER: ${{ inputs.trigger }}`. 셸에서 `TRIGGER=cron`일 때만 `--check-today`를 붙인다(monitor의 DRY_RUN 패턴)

- [ ] **Step 1: 실패하는 테스트** — `tests/test_send_outbox.py`. DB 함수는 리스트로 기록하는 가짜로 바꾸고, `SEND_GAP_S`·`SEND_RETRY_DELAY_S`는 0으로 둔다.
  - `test_sends_pending_in_order_and_marks_each`: 행 `[{"id":1,"kind":"summary","body":"a"}, {"id":2,…,"body":"b"}]` → 보낸 순서 `["a","b"]`, 기록 `[1,2]`, True
  - `test_send_retries_once_then_stops`: 1번 행은 첫 시도만 실패, 2번 행은 두 번 다 실패 → 보낸 성공 `["a"]`, 기록 `[1]`, `record_send_error`는 id 2로 호출, False, 2번 행 시도 횟수 == 2
  - `test_mark_failure_stops_before_next_message`: `mark_message_sent`가 id 1에서 예외 → 보낸 것 `["a"]`만, False
  - `test_today_cutoff_uses_kst_date_at_utc_midnight`: `today_cutoff(datetime(2026,12,30,0,0,30,tzinfo=UTC)) == datetime(2026,12,29,20,0,tzinfo=UTC)`
  - `test_summary_missing_only_on_collection_days`: 월 09:00 KST(`2026-12-28 00:00Z`) → False(조회 안 함). 화 09:00 KST(`2026-12-29 00:00Z`) → `has_summary_since`가 False면 True, True면 False
  - `test_warns_when_today_summary_missing_even_with_leftover_queue`: `main(["--check-today"])`, 대기 `[{"id":9,…,"body":"어제 요약"}]`, `summary_missing`을 True로 패치 → 보낸 것 `["어제 요약", MISSING_SUMMARY_TEXT]`, rc 0
  - `test_manual_send_does_not_warn`: `main([])`, 대기열 비고 `summary_missing`이 True여도 보낸 것 없음, rc 0
  - `test_main_exits_nonzero_without_warning_when_a_message_fails`: 송신이 항상 실패 → rc 1, `MISSING_SUMMARY_TEXT` 미발송
  - `test_check_days_are_the_day_after_monitor_job_utc_days`: `expr = job_schedule("rem-monitor")`. 단언은 두 가지다. `int(expr.split()[1]) + 9 >= 24`이고 `{(d + 1) % 7 for d in cron_weekdays(expr)} == send_outbox.MONITOR_KST_WEEKDAYS`
  - `test_send_waits_for_collection_in_the_same_queue`: monitor.yml·send.yml 텍스트 모두에 `group: rem-db`와 `queue: max`
- [ ] **Step 2:** `python3 -m pytest tests/test_send_outbox.py -q` → FAIL(ImportError)
- [ ] **Step 3:** `scripts/send_outbox.py`와 `send.yml`을 구현한다(Interfaces 그대로)
- [ ] **Step 4:** `python3 -m pytest -q` → 전부 PASS
- [ ] **Step 5:** `git add scripts/send_outbox.py .github/workflows/send.yml tests/test_send_outbox.py && git commit -m "feat: 09:00 대기열 발송 스크립트와 send 워크플로"`

---

### Task 4: 1차 배포 — send만 올리고 토큰 경로 검증

collector는 아직 즉시 발송이라 대기열은 비어 있다. healthcheck도 그대로라 오탐이 없다.

- [ ] **Step 1:** `python3 -m pytest -q` → 전부 PASS. `git log --oneline origin/main..main`로 Task 1~3 커밋만 있는지 확인한다
- [ ] **Step 2: 사용자 확인 후** `git push origin main`
- [ ] **Step 3: 사용자 작업(Claude는 값을 보지 않는다)**
  - GitHub → Settings → Developer settings → Fine-grained tokens → 새 토큰을 만든다. Repository access는 `cryholy/realestate-monitor`만, Repository permissions는 Actions: Read and write. 만료일은 사용자가 정해 알려 준다
  - Supabase 대시보드의 Vault 화면에서 secret을 추가한다. 이름 `github_dispatch_token`, 값은 토큰. SQL editor에 토큰을 붙여 넣지 않는다(쿼리 기록에 남는다)
- [ ] **Step 4: 등록 확인(값 비조회)** — `select name, created_at from vault.secrets where name = 'github_dispatch_token'` → 1행
- [ ] **Step 5: 디스패치 시험** — 먼저 사용자에게 알린다: 화~토에는 대기열이 비어 `⚠️ 오늘 05:30 수집 결과가 없습니다` 한 통이 온다(경고 경로까지 확인하는 것). 그다음 `select public.dispatch_workflow('send.yml')`을 실행하고 15초 기다린다.
  - `select status_code, timed_out, error_msg from net._http_response order by created desc limit 1` → 204
  - `gh run list -R cryholy/realestate-monitor --workflow=send.yml --limit 1 --json displayTitle,status,conclusion` → `send (cron)`, success
  - 401·403이면 토큰 권한·대상 repo를 다시 확인한다. 404이면 send.yml이 main에 있는지 확인한다
- [ ] **Step 6:** 토큰 만료일을 메모리 `rem-dawn-collect-scheduled-send.md`에 적는다(README는 Task 7)

---

### Task 5: collector 대기열 전환

**Files:** Modify `collector.py`, Test `tests/test_collector.py`, `tests/test_deep_review_fixes.py`

**Interfaces:**
- Consumes: Task 2 `enqueue_message(client, *, kind, text)`
- Produces (시그니처에서 `bot_token`, `chat_id` 제거):
  - `_deliver(client, msg: str, *, kind: str, rule_id, dedup_key: str, alert_type: str, label: str) -> tuple[int, int]` — enqueue가 실패하면 `(0, 1)`. 성공하면 `mark_alert_sent`(실패는 지금처럼 로그만) 후 `(1, 0)`
  - `process_price_alerts(client, new_sales, rules, dry_run)` kind `"price"` · `process_geupmae_alerts(client, deals, dry_run)` kind `"geupmae"` · `process_jeonse_alerts(client, rules, today, dry_run)` kind `"jeonse"`
  - `main()`: 요약은 `enqueue_message(client, kind="summary", text=summary)`. 실패하면 `summary_failed` → 1. `TELEGRAM_*` 읽기·필수 검사·`send_telegram` import를 지운다. 모듈 docstring의 "GitHub Actions cron이 호출"은 pg_cron 디스패치 + outbox 설명으로 고친다. 요약 머리 경고 문구는 그대로(지금 일정에서도 맞다)

- [ ] **Step 1: 테스트 수정·추가(먼저)**
  - `_patch_io`·`_run_main`: `send_telegram` 패치를 `enqueue_message`(`lambda client, *, kind, text: queued.append((kind, text))`)로 바꾸고 `TELEGRAM_*` setenv를 지운다. `_run_main`은 `(code, texts)`를 돌려준다
  - `process_geupmae_alerts(None, "T", "C", …)` 호출 4곳 → `process_geupmae_alerts(None, _geup_deals(), dry_run=…)`. `test_geupmae_alerts_sends_only_geupmae`는 `queued == [("geupmae", <급매 문구>)]`
  - `test_main_reports_geupmae_send_failure`·`test_main_summary_send_failure_exits_nonzero`: override를 `enqueue_message=`로 바꾸고 kind로 실패를 고른다(`"geupmae"` / `"summary"`). 단언은 그대로
  - `test_mark_failure_after_send_counts_as_sent` → `test_mark_failure_after_enqueue_counts_as_queued`
  - 추가 `test_main_runs_without_telegram_credentials`: `TELEGRAM_*`를 delenv하고 `_run_main` → rc 0
  - `tests/test_deep_review_fixes.py`: `patch.object(C, "send_telegram", …)`을 `patch.object(C, "enqueue_message") as enq`로 바꾸고, dry-run 경로에서 `enq.call_count == 0`을 단언한다
- [ ] **Step 2:** `python3 -m pytest tests/test_collector.py tests/test_deep_review_fixes.py -q` → FAIL
- [ ] **Step 3:** collector를 고친다(Interfaces 그대로)
- [ ] **Step 4:** `python3 -m pytest -q` → 전부 PASS. `grep -n "send_telegram\|TELEGRAM" collector.py` → 없음
- [ ] **Step 5:** `git commit -am "feat: collector가 알림을 outbox 대기열에 쌓는다"` (push는 Task 8)

---

### Task 6: healthcheck — 두 워크플로 감시와 밤 무음

**Files:** Modify `lib/notifier.py`, `scripts/healthcheck.py`, `.github/workflows/healthcheck.yml`, Test `tests/test_notifier.py`, `tests/test_healthcheck.py`

**Interfaces:**
- `send_telegram(*, token: str, chat_id: str, text: str, silent: bool = False) -> None` — JSON에 `"disable_notification": silent`
- `scripts/healthcheck.py`:
  - `MONITOR_OFF_WEEKDAYS = frozenset({5, 6})`(UTC 토·일 = KST 일·월 무수집)
  - `WATCHED = {"monitor.yml": MONITOR_OFF_WEEKDAYS, "send.yml": frozenset()}`(순서 유지), `RUNS_WINDOW = 30`
  - `cron_run_title(workflow: str) -> str` → `"monitor (cron)"` / `"send (cron)"`
  - `stale_threshold_hours(now, off_weekdays=MONITOR_OFF_WEEKDAYS) -> int`(공식 불변)
  - `fetch_latest_cron_run(*, repo, token, workflow) -> dict | None` — `?event=workflow_dispatch&per_page={RUNS_WINDOW}`, `display_title == cron_run_title(workflow)`인 run만 대상(기존 `fetch_latest_scheduled_run`을 대체). 파싱 격리·창 로그는 유지
  - `assess_health(*, repo, token, workflow="monitor.yml", fetch=fetch_latest_cron_run, now_fn=None, sleep=time.sleep)` — `fetch(repo=, token=, workflow=)`, 허용 나이는 `WATCHED[workflow]`
  - `build_alert_text(verdict, latest, delta_h, *, now, repo, workflow="monitor.yml") -> str` — 워크플로별로 `무엇`(monitor "수집" / send "알림 발송")과 `언제`(monitor "화~토 05:30" / send "매일 09:00")를 쓴다. never·stale 점검 안내에 "Supabase cron 잡·Vault 토큰(github_dispatch_token) 만료 여부"를 넣는다. 수동 명령은 `gh workflow run {workflow} --repo {repo}`. "실행이 없는 일·월 포함"은 쉬는 요일이 있는 워크플로에만 붙인다. failed 문구는 monitor는 지금 그대로, send는 "대기열에 남은 메시지는 다음 발송 때 이어서 나갑니다"
  - `is_quiet_hours(now: datetime) -> bool` — KST 시각이 22시 이상이거나 8시 미만
  - `main()` — `now`를 한 번 읽어 `WATCHED`를 차례로 판정한다. 나쁜 판정마다 `send_telegram(..., silent=is_quiet_hours(now))`. 하나라도 경보하면 1

- [ ] **Step 1: 테스트 수정·추가(먼저)**
  - notifier: `test_send_telegram_silent_disables_notification`(silent=True → `json["disable_notification"] is True`, 기본은 False)
  - fetch 3개: 함수명과 `workflow="monitor.yml"` 인자를 바꾸고, payload 각 run에 `"display_title": "monitor (cron)"`를 넣는다. 창 테스트는 `event == ["workflow_dispatch"]`도 단언한다
  - 추가 `test_fetch_ignores_manual_runs`: 더 최근의 `monitor (manual)` + 오래된 `monitor (cron)` → cron 쪽 반환. manual만 있으면 None
  - `fake_fetch(*, repo, token)` 4곳 → `fake_fetch(**_)`. `_assess`의 lambda도 마찬가지
  - main 테스트 2개: urlopen 대역이 `req.full_url`의 워크플로 파일명으로 응답을 고르게 바꾸고(run의 `display_title`도 그에 맞춘다), send 쪽은 정상 응답을 준다. `test_alert_reports_the_threshold…`의 시계는 `2026-12-28 23:59:59Z`(월, 84h) → 다음 틱 `2026-12-29 00:00:01Z`로 바꾸고, 단언 `"허용 지연: 84시간" in sent[0]`은 유지한다
  - 요일 기대값 교체 — `test_stale_threshold_by_weekday`: 일 12-27 72, 월 12-28 84, 화 12-29 36, 수·목·금 36, 토 01-02 48. `test_threshold_day_boundary_is_utc_midnight`: 월 `12-28 16:00Z` 84, `12-28 23:59Z` 84, 화 `12-29 00:00Z` 36, 토 `01-02 16:00Z` 48
  - 시나리오 교체(이름도) — `test_friday_run_is_not_stale_on_monday_before_monitor_starts`(금 `12-25 20:30Z` run, 월 `12-28 20:00Z` → ok). `test_missed_friday_run_is_caught_on_monday`(목 `12-24 20:30Z` run, 월 `12-28 12:00Z` → stale). `test_friday_run_is_still_fresh_late_on_sunday`(금 `12-25 20:30Z`, 일 `12-27 23:59Z` → ok). `test_weekday_threshold_is_not_loosened…`는 그대로
  - `test_stale_alert_states_the_allowance…`: now `12-28 10:00Z`(월), run `12-24 10:00Z` → "허용 지연: 84시간", "일·월" 포함, "매일" 없음
  - 추가 `test_send_alert_names_the_send_workflow`: stale·send.yml → "알림 발송", "매일 09:00", "gh workflow run send.yml" 포함, "일·월" 없음
  - 추가 `test_quiet_hours_are_2200_to_0800_kst`: `12:59Z` False, `13:00Z` True, `22:59Z` True, `23:00Z` False
  - 추가 `test_main_alerts_only_the_missing_workflow_quietly_at_night`: now `14:00Z`(23:00 KST), monitor 정상·send run 없음 → 경보 1통, "알림 발송" 포함, `silent is True`, rc 1
  - `test_rest_days_match_the_monitor_cron` → `test_rest_days_match_the_cron_jobs`: `set(range(7)) - cron_weekdays(job_schedule("rem-monitor")) == MONITOR_OFF_WEEKDAYS`, `cron_weekdays(job_schedule("rem-send")) == set(range(7))`이고 `WATCHED["send.yml"] == frozenset()`
  - 추가 `test_run_names_mark_cron_runs`: 각 `WATCHED` 워크플로 yml의 `run-name:` 값에서 `${{ inputs.trigger }}`를 `cron`으로 바꾸면 `cron_run_title(wf)`와 같다(monitor.yml의 run-name은 Task 7에서 생기므로 이 테스트는 Task 7 Step 1까지 FAIL로 남는다. Task 6 커밋 전에는 `-k "not run_names"`로 돌린다)
  - `_cron_weekdays`·`_scheduled_weekdays`·`test_scheduled_weekdays_ignores…`는 지운다(Task 1의 `tests/_cron.py`로 옮겨 감)
- [ ] **Step 2:** `python3 -m pytest tests/test_healthcheck.py tests/test_notifier.py -q` → FAIL
- [ ] **Step 3:** notifier·healthcheck를 구현한다. 모듈 docstring, `stale_threshold_hours` docstring(토 48 · 일 72 · 월 84 · 화~금 36, 전제는 20:30Z 디스패치·수 분 지연), `MONITOR_OFF_WEEKDAYS` 주석을 새 일정으로 고친다. `healthcheck.yml` 주석도 고친다. 감시 대상은 monitor·send의 `trigger=cron` run이고, GitHub schedule에 일부러 남긴 이유는 pg_cron·Vault 토큰과 고장 경로가 달라서다. "schedule 이벤트만 본다"는 "trigger=cron run만 본다"로 바꾼다
- [ ] **Step 4:** `python3 -m pytest -q -k "not run_names"` → PASS
- [ ] **Step 5:** `git commit -am "feat: healthcheck가 monitor·send 자동 run을 감시하고 밤 경보는 무음"`

---

### Task 7: monitor.yml 전환과 문서

**Files:** Modify `.github/workflows/monitor.yml`, `README.md`, `~/personal-labs/.claude/commands/rem-run.md`, `~/personal-labs/.claude/CLAUDE.md`(둘은 git 밖)

- [ ] **Step 1:** monitor.yml을 고친다.
  - `schedule:` 블록과 그 위 지연 역산 주석을 지운다. 그 자리에 why 한 줄을 단다: 자동 실행은 Supabase pg_cron이 화~토 05:30 KST에 디스패치한다(sql/012). GitHub schedule은 3~17시간 밀린다
  - `run-name: monitor (${{ inputs.trigger }})`를 추가하고, `workflow_dispatch.inputs.trigger`(choice `[manual, cron]`, default `manual`)를 추가한다
  - collector 단계 env에서 `TELEGRAM_BOT_TOKEN`·`TELEGRAM_CHAT_ID`를 뺀다
  - concurrency 주석의 "schedule이 취소되면"은 "자동 run이 취소되면"으로 고친다
- [ ] **Step 2:** `python3 -m pytest -q` → `test_run_names_mark_cron_runs` 포함 전부 PASS
- [ ] **Step 3:** 문서를 고친다.
  - README 7행: "Supabase pg_cron이 화~토 05:30 KST에 monitor(수집)를, 매일 09:00 KST에 send(텔레그램 발송, `outbox` 대기열)를 디스패치"로 바꾼다. 운영 줄도 추가한다: `github_dispatch_token`(Vault, fine-grained PAT) 만료일 Task 4 값, 만료되면 수집·발송이 함께 멈춘다, 갱신은 Vault 같은 이름 교체
  - rem-run.md: 실제 실행은 `gh workflow run monitor.yml -R … ` 다음 `gh workflow run send.yml -R …`이다. Step 3의 run 조회는 두 워크플로 모두. dry-run은 monitor만(대기열에 쌓지 않음). description은 "monitor+send 수동 실행"
  - CLAUDE.md의 `/rem-run` 줄도 같은 뜻으로 고친다
  - `grep -rn "18:00\|schedule" README.md .github scripts collector.py`로 남은 옛 일정 문구를 찾아 고친다(recollect·healthcheck 자신의 schedule은 정상)
- [ ] **Step 4:** `git commit -am "feat: monitor를 pg_cron 디스패치 전용으로 바꾸고 문서 갱신"` (rem-run.md·CLAUDE.md는 git 밖이라 커밋 대상 아님)

---

### Task 8: 전환일 배포(하루에 한꺼번에)

- [ ] **Step 1:** `python3 -m pytest -q` → 전부 PASS. 전환은 옛 GitHub schedule run이 없는 일요일 오후~월요일(KST)에 한다 — 지연된 schedule run은 생기기 전에는 목록에 보이지 않아, 다른 날엔 push 뒤 옛 run이 새 코드로 돌 수 있다
- [ ] **Step 2: 사용자 확인 후** `git push origin main`(Task 5~7)
- [ ] **Step 3:** `apply_migration(name="cron_jobs_dispatch", query=<sql/012 전문>)` → `select jobname, schedule, command, username, active from cron.job` → `rem-monitor 30 20 * * 1-5`·command `dispatch_workflow('monitor.yml')`, `rem-send 0 0 * * *`·command `dispatch_workflow('send.yml')`, username `postgres`, 둘 다 active
- [ ] **Step 4: 첫 자동 run 심기(전환 직후 never 오경보 방지 겸 전체 경로 시험)** — `select public.dispatch_workflow('monitor.yml')` → `gh run list --workflow=monitor.yml --limit 1`에 새 `monitor (cron)` run이 생긴 것을 확인한 뒤 `select public.dispatch_workflow('send.yml')`(연달아 보내면 send run이 먼저 생겨 빈 대기열만 보내고, 화~토면 가짜 누락 경고가 나간다)
  - `gh run list` → `monitor (cron)` success, 그 뒤 `send (cron)` success(같은 그룹이라 순서대로)
  - `select kind, sent_at is not null as sent from outbox order by id` → summary 포함 전부 sent
  - 텔레그램에 오늘 요약이 도착했는지 사용자에게 확인한다
- [ ] **Step 5:** `gh workflow run healthcheck.yml -R cryholy/realestate-monitor` → 성공(로그 `OK` 2줄)
- [ ] **Step 6:** push·Step 4 직후 git 밖 문서를 새 구조로 바꾼다(옛 /rem-run은 monitor만 돌려 결과가 다음 09:00까지 묶인다) — `.superpowers/sdd/2026-12-29-dawn-collect-scheduled-send-plan/cutover/rem-run.md`를 `~/personal-labs/.claude/commands/rem-run.md`로, `cutover/CLAUDE.md.rem-run-line.txt`의 줄로 `~/personal-labs/.claude/CLAUDE.md`의 `/rem-run` 줄을 바꾼다(전환 전에 바꾸면 /rem-run의 send 단계가 실패하고 다른 세션이 없는 pg_cron을 점검한다)
- [ ] **Step 7: 다음 수집일 확인** — 다음 화~토 05:30 직후(일·월 새벽엔 잡이 돌지 않는다): `select status, start_time from cron.job_run_details order by start_time desc limit 2`, `net._http_response` 204, `monitor (cron)` run. 다음 09:00 직후: `send (cron)` success, 텔레그램 도착 시각
- [ ] **Step 8:** 메모리를 갱신한다. `rem-dawn-collect-scheduled-send.md`(배포 완료·전환일·만료일), `rem-molit-publication-cycle.md`("저녁 실행" 서술 → 05:30 수집), `MEMORY.md` 인덱스 줄
