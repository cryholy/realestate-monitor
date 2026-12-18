# 관심단지 급매 알림 + 일일 요약 새 거래 — 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 관심단지 신규 매매를 자기 시세와 비교해 급매(−8% 이하)는 별도 메시지로, 전부는 일일 요약 끝에 한 줄씩 보낸다.

**Architecture:** DB 함수 `watch_reference`가 거래 하나의 기준 통계(180·365일 정상매물 중위·표본, 직전 거래일)를 돌려주고, `lib/triggers.py`가 기준가 선택·라벨 판정을 순수 함수로 한다. `lib/notifier.py`가 문구를 만들고 `collector.py`가 기존 가격 알림과 같은 dedup→발송 흐름으로 연결한다.

**Tech Stack:** Python 3.14(CI) · supabase-py RPC · PostgreSQL SQL 함수 · pytest

**Spec:** `docs/2026-12-19-watchlist-alert-design.md`

## Global Constraints

- 정상매물 = `floor >= 3 AND dealing_type = '중개거래' AND cancel_type IS DISTINCT FROM 'O'`
- 기준 그룹 = 같은 `apt_seq` · 같은 `size_label`, mid·other는 추가로 `ROUND(area)` 일치(반올림은 SQL에서만) — 구현 중 59.39/59.9㎡ 분리 발견으로 변경
- 기준가 = 계약일 직전 180일 중위(표본 ≥ 3) → 365일 중위(표본 ≥ 3) → 없음
- 급매: 정상매물 AND `price * 100 <= ref * 92` / 고가: 정상매물 AND `price * 100 >= ref * 103` (정수 비교, 경계 포함)
- 공백 태그: 직전 거래(취소 제외, 정상 여부 무관)와 90일 이상
- 요약 최대 15줄 + `… 외 N건`, 0건이면 섹션 생략
- `alert_type='geupmae'`, `dedup_key='geupmae:<sale id>'`, 한 거래 = 1통
- 기존 `median_sale_price` RPC·전세가율 경로·rem-trend는 건드리지 않는다
- 주석은 why만 한 줄. 커밋에 회사 식별자 금지. 커밋·푸시는 사용자 확인 후

## Review Focus

1. 한 거래의 기준 조회 RPC가 실패 → 그 거래만 ⬜ `기준 조회 실패`로 남고 나머지·요약은 정상 (Task 2 테스트)
2. 밀린 신고로 신규 관심 거래가 20건 → 15줄 + `… 외 5건`, 요약 4,096자 미만 (Task 3 테스트)
3. 한 거래가 `any`와 평형 룰 둘에 매칭 → 한 줄·급매 1통 (Task 2 테스트)
4. 취소(`cancel_type='O'`)·가격 0 이하 신규 거래 → 제외 (Task 2 테스트)
5. 짝수 표본 중위의 .5 → SQL에서 `::integer`, 판정은 정수 비교라 −8% 정확히 일치도 급매 (Task 2 테스트)

---

### Task 1: 기준 통계 DB 함수 + 조회 래퍼

**Files:**
- Create: `sql/008_watch_reference.sql`
- Modify: `lib/db.py` (함수 추가)
- Test: `tests/test_db.py`

**Interfaces:**
- Produces: SQL `watch_reference(p_apt_seq text, p_size_label text, p_area numeric, p_before date) RETURNS TABLE(med_180 integer, n_180 integer, med_365 integer, n_365 integer, last_deal_date date)` — `LANGUAGE sql STABLE`, `SET search_path = pg_catalog, public`
- Produces: `query_watch_reference(client, *, apt_seq: str, size_label: str, area: float, before: str) -> dict` — 키 `med_180, n_180, med_365, n_365, last_deal_date`; RPC 빈 응답이면 `{med_*: None, n_*: 0, last_deal_date: None}`

- [ ] **Step 1: 실패 테스트** — `test_query_watch_reference_calls_rpc`: `client.rpc("watch_reference", {"p_apt_seq": "A", "p_size_label": "84", "p_area": 84.8, "p_before": "2026-12-01"})` 호출, 응답 행을 그대로 dict로 반환. `test_query_watch_reference_empty`: `data=[]` → `n_180 == 0 and med_180 is None and last_deal_date is None`
- [ ] **Step 2:** `python3 -m pytest tests/test_db.py -q` → ImportError로 FAIL
- [ ] **Step 3:** `lib/db.py`에 `query_watch_reference` 구현(`query_median_sale_price`와 같은 형태)
- [ ] **Step 4:** 같은 명령 → PASS
- [ ] **Step 5:** `sql/008_watch_reference.sql` 작성(헤더에 007과 같은 형식으로 목적·적용 기록). 중위는 `PERCENTILE_CONT(0.5) ... FILTER (WHERE 정상 AND deal_date >= p_before - 180)::integer`, `deal_date < p_before`, `last_deal_date`는 365일 제한 없이 취소 제외 직전 거래 MAX
- [ ] **Step 6:** `apply_migration`(name `watch_reference_by_size_label`)로 프로덕션 적용 후 백테스트 사례로 검증: `SELECT * FROM watch_reference('11215-4', '84', 84.6, '2026-08-11')` → `med_180 = 247500, n_180 = 6`

### Task 2: 기준가 선택·라벨 판정

**Files:**
- Modify: `lib/triggers.py`
- Test: `tests/test_triggers.py`

**Interfaces:**
- Consumes: Task 1의 `reference_fn(apt_seq=, size_label=, area=, before=) -> dict` 형태
- Produces: `pick_reference(stats: dict) -> tuple[int | None, int, int | None]` — (기준가, 표본, 창일수)
- Produces: `@dataclass WatchedDeal` 필드 `rule: dict, record: dict, ref_price: int | None, ref_n: int, ref_window: int | None, dev_pct: float | None, gap_days: int | None, last_deal_date: str | None, normal: bool, label: str, dedup_key: str, ref_failed: bool = False, alert_type: str = "geupmae"`. `label ∈ {"geupmae", "high", "avg", "noref"}`, `dev_pct`는 소수 1자리에서 0 쪽으로 자른 값(표시용 — 반올림하면 표시가 🔴·🔵 경계를 넘어 보임)
- Produces: `evaluate_watched_deals(new_sale_records: list[dict], rules: list[dict], reference_fn) -> list[WatchedDeal]` — 거래당 룰 1개(평형 지정 룰 우선, 다음 id 순 — 룰 조회 순서 무관), 입력 순서 유지

- [ ] **Step 1: 실패 테스트** (`reference_fn`은 고정 dict를 돌려주는 람다)
  - `test_pick_reference_prefers_180`: `{med_180: 100000, n_180: 3, med_365: 90000, n_365: 9}` → `(100000, 3, 180)`
  - `test_pick_reference_falls_back_365`: `n_180: 2, med_365: 90000, n_365: 3` → `(90000, 3, 365)`
  - `test_pick_reference_none`: `n_180: 2, n_365: 2` → `(None, 2, None)`
  - `test_geupmae_boundary_inclusive`: ref 100000, 정상, price 92000 → `label == "geupmae"`, `dev_pct == -8.0`, `dedup_key == "geupmae:<id>"`; price 92001 → `"avg"`
  - `test_high_boundary`: price 103000 → `"high"`
  - `test_low_floor_and_direct_never_flagged`: floor 2 price 80000 → `"avg"`, `normal is False`; `dealing_type="직거래"` 동일
  - `test_noref_when_samples_short`: `n_180: 1, n_365: 2` → `"noref"`, `dev_pct is None`
  - `test_reference_failure_isolated`: 첫 거래에서 `reference_fn`이 예외 → 그 거래 `label == "noref" and ref_failed`, 두 번째 거래는 정상 판정
  - `test_one_deal_two_rules_single_entry`: 같은 apt_seq에 `any`·`84` 룰 → 결과 1건
  - `test_cancelled_and_zero_price_excluded`: `cancel_type="O"`, `price_만원=0` → 결과 0건
  - `test_gap_days`: `deal_date="2026-12-01"`, `last_deal_date="2026-08-01"` → `gap_days == 122`; `last_deal_date=None` → `gap_days is None`
  - `test_unwatched_ignored`: 룰 없는 apt_seq → 0건
- [ ] **Step 2:** `python3 -m pytest tests/test_triggers.py -q` → FAIL
- [ ] **Step 3:** `lib/triggers.py`에 상수 `GEUPMAE_PCT = 92`, `HIGH_PCT = 103`, `MIN_REF_SAMPLES = 3`, `GAP_DAYS = 90`과 위 세 가지 구현. 매칭은 기존 `match_alert_rules` 재사용. `last_deal_date`는 str/date 모두 `date.fromisoformat(str(x))`로 처리
- [ ] **Step 4:** 같은 명령 → PASS, 전체 `python3 -m pytest -q` PASS

### Task 3: 문구 — 급매 메시지·요약 섹션·가격 알림 라벨

**Files:**
- Modify: `lib/notifier.py`
- Test: `tests/test_notifier.py`

**Interfaces:**
- Consumes: Task 2의 `WatchedDeal`, `GAP_DAYS`
- Produces: `format_geupmae_message(deal: WatchedDeal) -> str`, `format_watched_section(deals: list[WatchedDeal], *, max_lines: int = 15) -> str`
- Produces: `format_summary_message(..., geupmae_alerts_sent: int = 0, watched_section: str = "")` — 기존 인자·호출부 호환

- [ ] **Step 1: 실패 테스트**
  - `test_format_geupmae_message`: 광장 극동 2차 84, 201000, 8층, `2026-08-11`, ref 247500, n 6, window 180, dev −18.8 → 세 줄 모두 포함: `"🔴 급매 조사 신호 · 광장 극동 2차 84㎡"`, `"20.1억 (8층, 계약 2026-08-11) · 자기 180일 시세 24.75억 대비 -18.8% (표본 6)"`, `"매수 신호 아님 — 왜 이 단지만 싼지 확인할 것"`
  - `test_watched_section_lines_and_order`: avg(+1.0, 334000, 15층, 12/05) · noref(275000, gap 162) · geupmae(−9.0) → 첫 줄 `"🏠 관심단지 새 거래 3건"`, 순서 🔴 → ⚪ → ⬜, `"⚪ 잠실엘스 84  33.4억 (+1.0%) · 계약 12/05 · 15층"`, ⬜ 줄 끝 `"· 162일 만의 거래"`
  - `test_watched_section_tags`: floor 2 → `"저층"`, `직거래` → `"직거래"`, `ref_failed` → `"기준 조회 실패"`, `last_deal_date=None`이고 실패 아님 → `"직전 거래 없음"`
  - `test_watched_section_other_area_label`: `size_label="other"`, area 136.4 → `"136"` 표기
  - `test_watched_section_caps_at_15`: 20건 → 데이터 줄 15개 + `"… 외 5건"`, 요약 전체 `len < 4096`
  - `test_watched_section_empty`: `[]` → `""`
  - `test_summary_includes_geupmae_and_section`: `geupmae_alerts_sent=1`, `watched_section="🏠 관심단지 새 거래 1건\n…"` → `"급매"`와 섹션 포함, `"특이사항 없음"` 없음
  - `test_format_price_message_includes_all_fields`의 단언에 `"계약 2026-04-28"` 추가, `"신고"` 미포함
- [ ] **Step 2:** `python3 -m pytest tests/test_notifier.py -q` → FAIL
- [ ] **Step 3:** 구현. 억 표기는 `f"{만원/10000:.2f}"`에서 끝 0·점 제거 + `"억"`. 면적 표기는 `size_label in ("59","84")`면 그대로, 아니면 `round(area)`. 이모지 `geupmae 🔴 / high 🔵 / avg ⚪ / noref ⬜`. 정렬 키 `(dev_pct is None, dev_pct or 0)`. `"✅ 특이사항 없음"`은 알림 0건이고 섹션도 비었을 때만
- [ ] **Step 4:** 같은 명령 → PASS, 전체 PASS

### Task 4: collector 연결

**Files:**
- Modify: `collector.py`
- Test: `tests/test_collector.py`

**Interfaces:**
- Consumes: `evaluate_watched_deals`, `query_watch_reference`, `format_geupmae_message`, `format_watched_section`
- Produces: `process_geupmae_alerts(client, bot_token: str, chat_id: str, deals: list[WatchedDeal], dry_run: bool) -> int`

- [ ] **Step 1: 실패 테스트** (`monkeypatch`로 `collector.dedup_check`·`send_telegram`·`mark_alert_sent` 대체)
  - `test_geupmae_alerts_sends_only_geupmae`: geupmae 1 + avg 1 → 발송 1, `mark_alert_sent(..., dedup_key="geupmae:<id>", alert_type="geupmae")`
  - `test_geupmae_alerts_respects_dedup`: `dedup_check`가 빈 리스트 → 발송 0
  - `test_geupmae_alerts_dry_run_sends_nothing`: dry_run → `send_telegram` 미호출, 반환 0
- [ ] **Step 2:** `python3 -m pytest tests/test_collector.py -q` → FAIL
- [ ] **Step 3:** `process_price_alerts`와 같은 흐름으로 구현. `main()`에서 가격 알림 다음에 `deals = evaluate_watched_deals(new_sales, rules, partial(query_watch_reference, client))` → `process_geupmae_alerts` → 요약에 `geupmae_alerts_sent`, `watched_section=format_watched_section(deals)` 전달. "발송 완료" 로그에 geupmae 건수 추가
- [ ] **Step 4:** 전체 `python3 -m pytest -q` PASS
- [ ] **Step 5:** `--skip-fetch --dry-run`은 신규 거래가 없어 섹션 검증이 안 되므로, 최근 관심단지 거래 몇 건을 DB에서 읽어 `evaluate_watched_deals` → `format_watched_section`·`format_geupmae_message` 출력을 눈으로 확인(로컬 Python은 HTTPS가 막혀 RPC 대신 SQL 결과를 dict로 주입)

### Task 5: 문서·데이터 마무리

**Files:**
- Modify: `README.md` (3행 소개, 6절 룰 등록 예시), `docs/2026-12-19-watchlist-alert-design.md` (상태)

- [ ] **Step 1:** README 소개를 "관심단지 급매(자기 시세 −8%) 알림 + 일일 요약 새 거래 + 전세가율 알림"으로, 6절 예시의 `max_price_만원`을 선택값(NULL이면 가격선 알림 없음)으로 수정
- [ ] **Step 2:** 설계 문서 상태를 "승인 2026-12-19 · 구현 완료"로
- [ ] **Step 3:** 사용자 확인 후 커밋. 배포(푸시) 시점에 `UPDATE alert_rules SET max_price_만원 = NULL, updated_at = now() WHERE max_price_만원 IS NOT NULL;` 실행 — 코드 배포 전에 끄면 그 사이 알림 공백
