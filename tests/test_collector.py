"""collect_records — 외부 API 장애 내성.

cron 타임아웃 취소의 근본 원인: API가 죽어도 36개 fetch를 전부 풀 재시도로 시도해
누적 시간이 10분 job 타임아웃을 넘긴다. 대책:
  ① 서킷 브레이커 — 연속 N개 구가 통째로 실패하면 'API 다운'으로 보고 조기 종료
  ② 점진 저장 — 구 단위로 즉시 persist 해 중간 취소돼도 받은 만큼 보존
"""
import math

from collector import collect_records, DISTRICT_LAWD_CDS, RETRY_PASS_BUDGET, RETRY_PASS_DELAY


def _sale(lawd_cd):
    return {"apt_seq": lawd_cd, "deal_date": "2026-06-01", "price_만원": 1, "area": 1.0}


def _rent(lawd_cd):
    return {"apt_seq": lawd_cd, "contract_date": "2026-06-01",
            "deposit_만원": 1, "monthly_rent_만원": 0, "area": 1.0}


def test_aborts_after_consecutive_district_failures():
    attempted = []

    def failing(*, lawd_cd, ymd, service_key):
        attempted.append(lawd_cd)
        raise RuntimeError("API down")

    sales, rents, aborted, _ = collect_records(
        "KEY", months=1,
        max_consecutive_failures=3,
        fetch_sales=failing, fetch_rents=failing,
        sleep=lambda *_: None,
    )

    assert aborted is True
    assert sales == [] and rents == []
    # 대상 구 전부가 아니라 연속 3개 구에서 멈춰야 한다.
    assert len(set(attempted)) == 3


def test_persists_each_district_incrementally():
    persisted = []

    sales, rents, aborted, _ = collect_records(
        "KEY", months=1,
        persist=lambda table, recs: persisted.append((table, len(recs))),
        fetch_sales=lambda *, lawd_cd, ymd, service_key: [_sale(lawd_cd)],
        fetch_rents=lambda *, lawd_cd, ymd, service_key: [_rent(lawd_cd)],
        sleep=lambda *_: None,
    )

    assert aborted is False
    n = len(DISTRICT_LAWD_CDS)
    # 루프 종료 후 한 번이 아니라, 구마다 sale/rent 각각 즉시 저장돼야 한다.
    assert persisted.count(("sale_records", 1)) == n
    assert persisted.count(("rent_records", 1)) == n
    assert len(sales) == n and len(rents) == n


def test_persist_failure_isolated_per_district():
    # 한 구의 persist가 던져도(upsert 재시도 소진 등) 전체가 죽지 않고 나머지 구는 계속 저장.
    ok_saves = []

    def persist(table, recs):
        if recs[0]["apt_seq"] == DISTRICT_LAWD_CDS[0][0]:
            raise RuntimeError("DB rejected batch (bad row)")
        ok_saves.append((table, recs[0]["apt_seq"]))

    sales, rents, aborted, _ = collect_records(
        "KEY", months=1,
        persist=persist,
        fetch_sales=lambda *, lawd_cd, ymd, service_key: [_sale(lawd_cd)],
        fetch_rents=lambda *, lawd_cd, ymd, service_key: [_rent(lawd_cd)],
        sleep=lambda *_: None,
    )

    assert aborted is False   # 한 배치 실패가 크래시로 번지지 않는다(요약 하트비트 생존)
    # 첫 구(sale·rent 둘 다)만 실패, 나머지 8개 구는 sale/rent 각각 저장됐다.
    n = len(DISTRICT_LAWD_CDS)
    assert len(ok_saves) == (n - 1) * 2
    assert len(sales) == n and len(rents) == n   # 수집 자체(메모리 누적)는 전량


def test_does_not_abort_when_failures_not_consecutive():
    # sale은 항상 성공, rent만 실패 → 구마다 부분 성공이라 연속-실패 카운터가 리셋된다.
    def fail_rent(*, lawd_cd, ymd, service_key):
        raise RuntimeError("rent down")

    sales, rents, aborted, _ = collect_records(
        "KEY", months=1,
        max_consecutive_failures=3,
        fetch_sales=lambda *, lawd_cd, ymd, service_key: [_sale(lawd_cd)],
        fetch_rents=fail_rent,
        sleep=lambda *_: None,
    )

    assert aborted is False
    assert len(sales) == len(DISTRICT_LAWD_CDS)   # 모든 구를 시도했다


def test_log_egress_ip_swallows_failure(monkeypatch):
    """진단용 IP 조회 실패가 수집 본체를 죽이지 않는다.

    log_egress_ip는 main() 최상단에서 돌기 때문에, 여기서 예외가 새면
    수집·알림 전체가 시작조차 못 한다. 부가 진단이 본체보다 중요해질 일은 없다.
    """
    import collector

    def boom(*a, **k):
        raise RuntimeError("network unreachable")

    monkeypatch.setattr(collector.requests, "get", boom)
    collector.log_egress_ip()   # 예외가 새어나오면 테스트 실패


def test_log_egress_ip_logs_the_ip(monkeypatch, caplog):
    """정상 조회 시 IP가 로그에 남는다 (성공/실패 run 대조의 근거)."""
    import logging
    import collector

    class _Resp:
        text = " 20.1.2.3 \n"

    monkeypatch.setattr(collector.requests, "get", lambda *a, **k: _Resp())
    with caplog.at_level(logging.INFO, logger="collector"):
        collector.log_egress_ip()

    assert "20.1.2.3" in caplog.text


# ── 급매 알림 발송 (dedup → 발송 → 기록) ─────────────────────────────────

def _geup_deals():
    from lib.triggers import WatchedDeal

    def wd(id, label):
        return WatchedDeal(
            rule={"id": "r84", "display_name": "단지A", "size_label": "84"},
            record={"id": id, "apt_seq": "A", "size_label": "84", "area": 84.8, "price_만원": 90000, "floor": 10,
                    "deal_date": "2026-12-01", "dealing_type": "중개거래"},
            ref_price=100000, ref_n=5, ref_window=180, dev_pct=-10.0, gap_days=None,
            last_deal_date="2026-11-01", normal=True, label=label, dedup_key=f"geupmae:{id}")
    return [wd("g1", "geupmae"), wd("a1", "avg")]


def _patch_io(monkeypatch, *, existing=()):
    import collector
    queued, marked = [], []
    monkeypatch.setattr(collector, "dedup_check",
                        lambda client, cands: [c for c in cands if c["dedup_key"] not in existing])
    monkeypatch.setattr(collector, "enqueue_message", lambda client, *, kind, text: queued.append((kind, text)))
    monkeypatch.setattr(collector, "mark_alert_sent", lambda client, **kw: marked.append(kw))
    return collector, queued, marked


def test_geupmae_alerts_sends_only_geupmae(monkeypatch):
    collector, queued, marked = _patch_io(monkeypatch)

    assert collector.process_geupmae_alerts(None, _geup_deals(), dry_run=False) == (1, 0)
    assert len(queued) == 1
    kind, text = queued[0]
    assert kind == "geupmae" and "급매 조사 신호" in text
    assert marked == [{"rule_id": "r84", "dedup_key": "geupmae:g1", "alert_type": "geupmae"}]


def test_geupmae_alerts_respects_dedup(monkeypatch):
    collector, queued, marked = _patch_io(monkeypatch, existing={"geupmae:g1"})

    assert collector.process_geupmae_alerts(None, _geup_deals(), dry_run=False) == (0, 0)
    assert queued == [] and marked == []


def test_geupmae_alerts_dry_run_sends_nothing(monkeypatch):
    collector, queued, marked = _patch_io(monkeypatch)

    assert collector.process_geupmae_alerts(None, _geup_deals(), dry_run=True) == (0, 0)
    assert queued == [] and marked == []


def test_find_new_records_collapses_duplicate_ids_keeping_last():
    # API 응답 하나에 같은 id가 두 번 오면 upsert처럼 마지막 것만 남겨야 급매·요약이 두 번 나가지 않는다.
    from unittest.mock import MagicMock
    from collector import find_new_records

    client = MagicMock()
    client.table.return_value.select.return_value.in_.return_value.execute.return_value.data = []
    recs = [{"id": "x", "cancel_type": None}, {"id": "x", "cancel_type": "O"}, {"id": "y"}]

    new = find_new_records(client, "sale_records", recs)

    assert [r["id"] for r in new] == ["x", "y"]
    assert new[0]["cancel_type"] == "O"


_REC = {"id": "g1", "apt_seq": "A", "size_label": "84", "area": 84.8, "price_만원": 90000,
        "deal_date": "2026-12-01", "floor": 10, "dealing_type": "중개거래", "cancel_type": None}
_RULE = {"id": "r84", "apt_seq": "A", "size_label": "84", "enabled": True,
         "display_name": "단지A", "max_price_만원": None, "min_jeonse_ratio": None}


def _run_main(monkeypatch, **overrides):
    # main()의 연결부는 단위 테스트가 닿지 않아, 입출력만 바꿔 한 번 끝까지 돌린다.
    import sys
    import collector

    rec, rule = _REC, _RULE
    for k in ("MOLIT_SERVICE_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.setenv(k, "x")
    sent = []

    def fake_collect(service_key, months, *, persist):
        persist("sale_records", [rec])
        return [rec], [], False, []

    patches = {
        "load_dotenv": lambda *a, **k: None,
        "log_egress_ip": lambda: None,
        "get_client": lambda url, key: object(),
        "collect_records": fake_collect,
        "find_new_records": lambda client, table, recs: recs,
        "upsert_records": lambda client, table, recs: None,
        "load_alert_rules": lambda client: [rule],
        "query_watch_reference": lambda client, **kw: {
            "med_180": 100000, "n_180": 5, "med_365": 100000, "n_365": 9, "last_deal_date": "2026-11-01"},
        "dedup_check": lambda client, cands: cands,
        "mark_alert_sent": lambda client, **kw: None,
        "refresh_materialized_views": lambda client: None,
        "enqueue_message": lambda client, *, kind, text: sent.append(text),
    } | overrides
    monkeypatch.setattr(sys, "argv", ["collector.py"])
    for name, fn in patches.items():
        monkeypatch.setattr(collector, name, fn)
    return collector.main(), sent


def test_main_wires_watchlist_into_alerts_and_summary(monkeypatch):
    code, sent = _run_main(monkeypatch)

    assert code == 0
    assert not sent[-1].startswith("⚠️")
    assert any("급매 조사 신호 · 단지A 84㎡" in t for t in sent)
    assert "🏠 관심단지 새 거래 1건" in sent[-1]
    assert "급매  1건" in sent[-1]


def test_main_alert_stage_failure_still_sends_summary_with_warning(monkeypatch):
    def broken_dedup(client, cands):
        raise RuntimeError("supabase down")

    code, sent = _run_main(monkeypatch, dedup_check=broken_dedup)

    assert code == 0
    summary = sent[-1]
    assert summary.startswith("⚠️ 알림 단계 실패: 급매")
    assert "🔴 단지A 84" in summary


def test_collects_only_given_districts():
    # 새 구 백필이 기존 구까지 다시 받지 않도록 대상 구를 좁힐 수 있어야 한다.
    attempted = []

    def fetch(*, lawd_cd, ymd, service_key):
        attempted.append((lawd_cd, ymd))
        return [_sale(lawd_cd)]

    sales, rents, aborted, _ = collect_records(
        "KEY", months=2,
        districts=[("41135", "분당구")],
        fetch_sales=fetch, fetch_rents=lambda **_: [],
        sleep=lambda *_: None,
    )

    assert aborted is False
    assert {cd for cd, _ in attempted} == {"41135"}
    assert len(attempted) == 2          # 2개월 × 1개 구
    assert len(sales) == 2


def test_bundang_is_a_collection_target():
    assert ("41135", "분당구") in DISTRICT_LAWD_CDS


# ── 리뷰 반영: 조용한 실패·유실 경로 ─────────────────────────────────────

def test_collect_records_lists_failed_batches():
    # 매매만 죽거나 한 구만 죽으면 서킷 브레이커가 안 켜져 요약에 아무 흔적이 없었다.
    from collector import ymd_list
    ymd = ymd_list(1)[0]

    def fail_gangnam_rent(*, lawd_cd, ymd, service_key):
        if lawd_cd == "11680":
            raise RuntimeError("boom")
        return [_rent(lawd_cd)]

    def persist(table, recs):
        if table == "sale_records" and recs[0]["apt_seq"] == "11200":
            raise RuntimeError("db down")

    *_, aborted, failures = collect_records(
        "KEY", 1, persist=persist, fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])],
        fetch_rents=fail_gangnam_rent, sleep=lambda s: None)

    assert not aborted
    assert sorted(failures) == sorted([f"전월세 강남구 {ymd}", f"매매 저장 성동구 {ymd}"])


def test_main_summary_warns_on_partial_collection_failure(monkeypatch):
    code, sent = _run_main(
        monkeypatch, collect_records=lambda key, months, *, persist: ([], [], False, ["매매 분당구 202612"]))

    assert code == 0
    assert sent[-1].startswith("⚠️ 일부 수집 실패 1건: 매매 분당구 202612")
    assert "수동 실행" in sent[-1].splitlines()[0], "다음 예정 실행이 사흘 뒤일 수 있다"
    assert "특이사항 없음" not in sent[-1]


def test_main_summary_points_to_manual_run_when_collection_aborts(monkeypatch):
    # 토요일에 조기 종료하면 다음 예정 실행은 화요일이다 — "다음 실행에서 보정"만으로는 사흘을 기다리게 된다.
    _, sent = _run_main(monkeypatch, collect_records=lambda key, months, *, persist: ([], [], True, []))

    assert "수동 실행" in sent[-1]


def test_main_loads_rules_before_saving_anything(monkeypatch):
    # 저장 뒤에 죽으면 재실행해도 그 거래는 '신규'가 아니라 급매·요약 줄이 영영 사라진다.
    import pytest
    saved = []

    def boom(client):
        raise RuntimeError("supabase 5xx")

    with pytest.raises(RuntimeError):
        _run_main(monkeypatch, load_alert_rules=boom, upsert_records=lambda c, t, r: saved.append(t))
    assert saved == []


def test_main_watchlist_failure_still_sends_summary(monkeypatch):
    import pytest
    for name in ("evaluate_watched_deals", "format_watched_section"):
        def boom(*a, **k):
            raise ValueError("bad area")
        code, sent = _run_main(monkeypatch, **{name: boom})
        assert code == 0
        assert sent[-1].startswith("⚠️ 알림 단계 실패: 관심단지"), name


def test_main_reports_geupmae_send_failure(monkeypatch):
    sent = []

    def flaky_enqueue(client, *, kind, text):
        if kind == "geupmae":
            raise RuntimeError("insert 5xx")
        sent.append(text)

    code, _ = _run_main(monkeypatch, enqueue_message=flaky_enqueue)

    assert code == 0
    assert sent[-1].startswith("⚠️ 알림 단계 실패: 급매 발송 1건")


def test_main_summary_send_failure_exits_nonzero(monkeypatch):
    # 요약은 유일한 하트비트 — 실패를 0으로 끝내면 텔레그램이 고장 나도 어떤 감시도 울리지 않는다.
    def enqueue(client, *, kind, text):
        if kind == "summary":
            raise RuntimeError("insert 5xx")

    code, _ = _run_main(monkeypatch, enqueue_message=enqueue)

    assert code == 1


def test_main_upsert_failure_is_not_counted_as_new(monkeypatch):
    import pytest

    def fake_collect(key, months, *, persist):
        with pytest.raises(RuntimeError):
            persist("sale_records", [_REC])
        return [_REC], [], False, []

    def boom(client, table, recs):
        raise RuntimeError("upsert 5xx")

    code, sent = _run_main(monkeypatch, collect_records=fake_collect, upsert_records=boom)

    assert "(신규 0건)" in sent[-1]
    assert "관심단지 새 거래" not in sent[-1]
    assert not any("급매 조사 신호" in t for t in sent)


def test_main_identifies_new_records_before_saving(monkeypatch):
    calls = []
    _run_main(monkeypatch,
              find_new_records=lambda c, t, r: calls.append("find") or r,
              upsert_records=lambda c, t, r: calls.append("upsert"))
    assert calls == ["find", "upsert"]


def test_main_alerts_only_on_new_sales(monkeypatch):
    old = _REC | {"id": "old"}

    def fake_collect(key, months, *, persist):
        persist("sale_records", [old, _REC])
        return [old, _REC], [], False, []

    code, sent = _run_main(
        monkeypatch, collect_records=fake_collect,
        find_new_records=lambda c, t, recs: [r for r in recs if r["id"] != "old"],
        load_alert_rules=lambda c: [_RULE | {"max_price_만원": 200000}],
        query_median_jeonse_deposit=lambda client, **kw: (None, 0))

    assert "🏠 관심단지 새 거래 1건" in sent[-1]
    assert sum("급매 조사 신호" in t for t in sent) == 1
    assert sum("매매가 임계값 도달" in t for t in sent) == 1


def test_find_new_records_drops_ids_already_in_db():
    from unittest.mock import MagicMock
    from collector import find_new_records

    client = MagicMock()
    client.table.return_value.select.return_value.in_.return_value.execute.return_value.data = [{"id": "x"}]

    assert [r["id"] for r in find_new_records(client, "sale_records", [{"id": "x"}, {"id": "y"}])] == ["y"]


def test_district_codes_match_sql_seed():
    # 한 곳만 빠지면 v_complexes.sgg_name이 NULL이 돼 /rem-trend 구별 블록에서 그 구가 조용히 빠진다.
    import re
    from pathlib import Path
    sql_dir = Path(__file__).parent.parent / "sql"
    sql = "".join((sql_dir / f).read_text() for f in ("004_districts_and_sgg_name.sql", "009_district_bundang.sql"))

    assert set(re.findall(r"\('(\d{5})',\s*'", sql)) == {cd for cd, _ in DISTRICT_LAWD_CDS}


def test_mark_failure_after_enqueue_counts_as_queued(monkeypatch):
    # 메시지는 이미 대기열에 들어가 09:00에 나간다 — '발송 실패'로 세면 요약이 사실과 반대로 읽힌다.
    collector, queued, _ = _patch_io(monkeypatch)

    def boom(client, **kw):
        raise RuntimeError("insert 5xx")

    monkeypatch.setattr(collector, "mark_alert_sent", boom)

    assert collector.process_geupmae_alerts(None, _geup_deals(), dry_run=False) == (1, 0)
    assert len(queued) == 1


def test_main_runs_without_telegram_credentials(monkeypatch):
    # 수집은 텔레그램을 더 쓰지 않는다 — 봇 토큰을 계속 요구하면 수집 단계에 불필요한 비밀이 남는다.
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)

    code, sent = _run_main(monkeypatch)

    assert code == 0
    assert "일일 모니터링 보고" in sent[-1]


def test_collect_records_can_skip_recent_months():
    # 주간 재수집은 최근 2개월(일일 수집 창)을 건너뛴다 — 먼저 넣으면 오늘 새 거래가 신규로 안 잡혀 알림이 빠진다.
    from collector import ymd_list
    seen = []

    def fetch(*, lawd_cd, ymd, service_key):
        seen.append(ymd)
        return []

    collect_records("KEY", 3, skip_recent=2, districts=[("11200", "성동구")],
                    fetch_sales=fetch, fetch_rents=fetch, sleep=lambda s: None)

    assert set(seen) == {ymd_list(3)[2]}


def test_collect_records_retries_failed_batch_once_at_end():
    # 러너→data.go.kr 지연은 일시적이라, 재시도 3회를 다 쓴 배치도 잠시 뒤 다시 받으면 대개 성공한다.
    calls = {"11680": 0}
    persisted = []

    def flaky_gangnam_rent(*, lawd_cd, ymd, service_key):
        if lawd_cd == "11680":
            calls["11680"] += 1
            if calls["11680"] == 1:
                raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    _, rents, aborted, failures = collect_records(
        "KEY", 1, persist=lambda table, recs: persisted.append((table, recs[0]["apt_seq"])),
        fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])], fetch_rents=flaky_gangnam_rent,
        sleep=lambda s: None)

    assert not aborted
    assert failures == []
    assert calls["11680"] == 2
    assert ("rent_records", "11680") in persisted
    assert len(rents) == len(DISTRICT_LAWD_CDS)


def test_retry_pass_keeps_batch_listed_when_it_fails_again():
    calls = []

    def dead_gangnam_rent(*, lawd_cd, ymd, service_key):
        if lawd_cd == "11680":
            calls.append(ymd)
            raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    *_, failures = collect_records(
        "KEY", 1, fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])], fetch_rents=dead_gangnam_rent,
        sleep=lambda s: None)

    assert len(calls) == 2
    assert len(failures) == 1 and failures[0].startswith("전월세 강남구")


def test_retry_pass_stops_when_time_budget_runs_out(caplog):
    # 끝 재시도 1건은 페이지 수×최대 52초라, 건수가 아닌 시간으로 끊어야 job 제한(20분)을 지킨다.
    # 10초 간격이면 예산 경계(150초)에 정확히 닿고 대기 10초도 구별된다: >=·대기 뒤 기준이면 15건, > 16건, 대기 앞 기준 14건.
    step = 10
    now = [0.0]
    rent_calls = []

    def dead_rent(*, lawd_cd, ymd, service_key):
        rent_calls.append(lawd_cd)
        now[0] += step
        raise RuntimeError("Read timed out")

    def fake_sleep(seconds):
        now[0] += seconds

    with caplog.at_level("WARNING", logger="collector"):
        *_, aborted, failures = collect_records(
            "KEY", 2, fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])], fetch_rents=dead_rent,
            sleep=fake_sleep, clock=lambda: now[0])

    queued = 2 * len(DISTRICT_LAWD_CDS)
    retried = math.ceil(RETRY_PASS_BUDGET / step)
    assert not aborted
    assert len(rent_calls) == queued + retried
    assert len(failures) == queued
    assert f"남은 {queued - retried}건 생략" in caplog.text


def test_retry_pass_reaches_other_districts_after_one_district_fails_twice():
    # 한 구의 매매·전월세가 나란히 다시 실패해도 뒤에 있는 다른 구는 재시도돼야 한다.
    gangnam = "11680"
    last_lawd = DISTRICT_LAWD_CDS[-1][0]
    last_calls = []

    def sales(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            raise RuntimeError("Read timed out")
        return [_sale(lawd_cd)]

    def rents(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            raise RuntimeError("Read timed out")
        if lawd_cd == last_lawd:
            last_calls.append(ymd)
            if len(last_calls) == 1:
                raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    *_, failures = collect_records("KEY", 1, fetch_sales=sales, fetch_rents=rents, sleep=lambda s: None)

    assert len(last_calls) == 2
    assert [f.split()[:2] for f in failures] == [["매매", "강남구"], ["전월세", "강남구"]]


def test_no_retry_pass_after_circuit_breaker_abort():
    attempted = []

    def failing(*, lawd_cd, ymd, service_key):
        attempted.append(lawd_cd)
        raise RuntimeError("API down")

    *_, aborted, _ = collect_records(
        "KEY", 1, max_consecutive_failures=3, fetch_sales=failing, fetch_rents=failing,
        sleep=lambda s: None)

    assert aborted
    assert len(attempted) == 6


def test_retry_pass_removes_only_the_recovered_entry():
    # 같은 구의 매매는 다시 실패하고 전월세만 복구되면, 지워지는 건 전월세 항목뿐이어야 한다.
    gangnam = "11680"
    rent_calls = []

    def sales(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            raise RuntimeError("Read timed out")
        return [_sale(lawd_cd)]

    def rents(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            rent_calls.append(ymd)
            if len(rent_calls) == 1:
                raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    *_, failures = collect_records("KEY", 1, fetch_sales=sales, fetch_rents=rents, sleep=lambda s: None)

    assert len(failures) == 1 and failures[0].startswith("매매 강남구")


def test_retry_pass_keeps_earlier_save_failure_entry():
    # 앞서 생긴 '저장' 실패는 끝 재시도 복구와 무관하다 — 남아 있어야 요약이 데이터 누락을 알린다.
    first_lawd, first_name = DISTRICT_LAWD_CDS[0]
    last_lawd, last_name = DISTRICT_LAWD_CDS[-1]
    rent_calls = []

    def rents(*, lawd_cd, ymd, service_key):
        if lawd_cd == last_lawd:
            rent_calls.append(ymd)
            if len(rent_calls) == 1:
                raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    def persist(table, recs):
        if table == "rent_records" and recs[0]["apt_seq"] == first_lawd:
            raise RuntimeError("upsert 500")

    *_, failures = collect_records(
        "KEY", 1, persist=persist, fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])], fetch_rents=rents,
        sleep=lambda s: None)

    assert len(rent_calls) == 2
    assert len(failures) == 1 and failures[0].startswith(f"전월세 저장 {first_name}")


def test_retry_pass_save_failure_is_isolated_and_listed():
    # 끝 재시도분 저장 예외가 새면 main이 이미 저장한 신규 거래의 알림을 못 보내고, 다음 실행에선 신규가 아니다.
    gangnam = "11680"
    rent_calls = []

    def rents(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            rent_calls.append(ymd)
            if len(rent_calls) == 1:
                raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    def persist(table, recs):
        if table == "rent_records" and recs[0]["apt_seq"] == gangnam:
            raise RuntimeError("upsert 500")

    _, got_rents, aborted, failures = collect_records(
        "KEY", 1, persist=persist, fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])], fetch_rents=rents,
        sleep=lambda s: None)

    assert not aborted
    assert len(failures) == 1 and failures[0].startswith("전월세 저장 강남구")
    assert len(got_rents) == len(DISTRICT_LAWD_CDS)


def test_retry_pass_recovers_sale_batch_into_sale_table():
    gangnam = "11680"
    sale_calls = []
    persisted = []

    def sales(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            sale_calls.append(ymd)
            if len(sale_calls) == 1:
                raise RuntimeError("Read timed out")
        return [_sale(lawd_cd)]

    got_sales, got_rents, _, failures = collect_records(
        "KEY", 1, persist=lambda table, recs: persisted.append((table, recs[0]["apt_seq"])),
        fetch_sales=sales, fetch_rents=lambda **kw: [_rent(kw["lawd_cd"])], sleep=lambda s: None)

    n = len(DISTRICT_LAWD_CDS)
    assert failures == []
    assert ("sale_records", gangnam) in persisted
    assert ("rent_records", gangnam) in persisted and persisted.count(("rent_records", gangnam)) == 1
    assert len(got_sales) == n and len(got_rents) == n


def test_retry_pass_without_persist_reports_no_failure():
    # backfill --dry-run은 persist=None — 복구분을 저장하려다 가짜 '저장' 실패를 내면 안 된다.
    gangnam = "11680"
    rent_calls = []

    def rents(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            rent_calls.append(ymd)
            if len(rent_calls) == 1:
                raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    *_, failures = collect_records(
        "KEY", 1, fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])], fetch_rents=rents, sleep=lambda s: None)

    assert failures == []


def test_retry_pass_waits_only_when_there_are_failures():
    def run(fetch_rents):
        slept = []
        collect_records("KEY", 1, fetch_sales=lambda **kw: [_sale(kw["lawd_cd"])], fetch_rents=fetch_rents,
                        sleep=slept.append)
        return slept

    calls = []

    def flaky(*, lawd_cd, ymd, service_key):
        calls.append(lawd_cd)
        if len(calls) == 1:
            raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    assert RETRY_PASS_DELAY in run(flaky)
    assert RETRY_PASS_DELAY not in run(lambda **kw: [_rent(kw["lawd_cd"])])


def test_retry_pass_removes_recovered_entry_ahead_of_remaining_failure():
    # 복구 항목이 목록 맨 끝이 아닐 때도 그 항목만 지워야 한다(마지막 원소를 지우는 회귀 방지).
    gangnam = "11680"
    last_lawd, last_name = DISTRICT_LAWD_CDS[-1]
    rent_calls = []

    def sales(*, lawd_cd, ymd, service_key):
        if lawd_cd == last_lawd:
            raise RuntimeError("Read timed out")
        return [_sale(lawd_cd)]

    def rents(*, lawd_cd, ymd, service_key):
        if lawd_cd == gangnam:
            rent_calls.append(ymd)
            if len(rent_calls) == 1:
                raise RuntimeError("Read timed out")
        return [_rent(lawd_cd)]

    *_, failures = collect_records("KEY", 1, fetch_sales=sales, fetch_rents=rents, sleep=lambda s: None)

    assert len(rent_calls) == 2
    assert len(failures) == 1 and failures[0].startswith(f"매매 {last_name}")


def test_queued_kinds_are_allowed_by_the_outbox_check():
    # CHECK에 없는 kind는 운영에서만 INSERT가 매번 실패한다 — 매매가 알림은 새 거래로만 평가돼 그 알림은 영영 빠진다.
    import re
    from pathlib import Path
    root = Path(__file__).parent.parent
    used = set(re.findall(r'kind="(\w+)"', (root / "collector.py").read_text()))
    (check,) = re.findall(r"check \(kind in \(([^)]*)\)\)", (root / "sql/011_outbox_and_dispatch.sql").read_text())

    assert used and used <= set(re.findall(r"'([^']+)'", check))
