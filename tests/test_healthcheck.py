"""healthcheck 판정 로직 — GitHub Actions 스케줄 지연(수 시간)에 강건해야 한다.

핵심: '최신 success가 30분 이내인가'라는 단일·과민 검사 대신
  ① 최신 스케줄 run이 staleness 임계값 내 존재하는가 (트리거 누락 감지)
  ② 그 run이 끝났다면 conclusion == success 인가 (취소/실패 즉시 감지)
로 분리한다. ②는 스케줄 지연과 무관하게 정확하므로 오탐의 주범인 ①의 임계값을
넉넉히(>1일) 둬도 실제 실패를 당일에 잡는다.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from scripts import healthcheck
from scripts.healthcheck import evaluate_health

UTC = timezone.utc
NOW = datetime(2026, 6, 16, 9, 30, tzinfo=UTC)


def _run(hours_ago, *, status="completed", conclusion="success"):
    return {
        "created_at": NOW - timedelta(hours=hours_ago),
        "status": status,
        "conclusion": conclusion,
    }


def test_ok_when_recent_success():
    verdict, _ = evaluate_health(_run(0.4), now=NOW, threshold_hours=36)
    assert verdict == "ok"


def test_ok_despite_hours_of_schedule_jitter():
    # cron이 어제 정시에 돌고 healthcheck가 11시간 지각 → 35h 경과지만 정상이어야 한다.
    verdict, _ = evaluate_health(_run(35), now=NOW, threshold_hours=36)
    assert verdict == "ok"


def test_stale_when_no_run_within_threshold():
    verdict, delta_h = evaluate_health(_run(40), now=NOW, threshold_hours=36)
    assert verdict == "stale"
    assert round(delta_h) == 40


def test_failed_when_latest_run_cancelled_recently():
    # 06-15/06-16처럼 cron이 타임아웃 취소된 경우: run은 최근이지만 success가 아니다.
    verdict, _ = evaluate_health(
        _run(0.4, conclusion="cancelled"), now=NOW, threshold_hours=36
    )
    assert verdict == "failed"


def test_ok_when_latest_run_still_in_progress():
    # healthcheck가 cron 완료 전에 떴을 때(레이스) conclusion=None → 오탐 금지.
    verdict, _ = evaluate_health(
        _run(0.1, status="in_progress", conclusion=None), now=NOW, threshold_hours=36
    )
    assert verdict == "ok"


def test_never_when_no_run_at_all():
    verdict, delta_h = evaluate_health(None, now=NOW, threshold_hours=36)
    assert verdict == "never"
    assert delta_h is None


class _FakeResponse:
    """urlopen의 컨텍스트 매니저 응답 대역."""

    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def test_fetch_picks_newest_even_when_response_is_unsorted(monkeypatch):
    """2026-09-23·09-28 러너 오탐 재현.

    두 날 모두 응답 0번이 2026-09-14 run이었고 코드가 그걸 '최신'으로 믿어
    verdict=stale 오탐을 냈다. API의 정렬을 신뢰하지 말고 항상 max를 취해야 한다.
    """
    payload = {
        "workflow_runs": [
            {"created_at": "2026-09-14T15:20:35Z", "status": "completed",
             "conclusion": "success"},
            {"created_at": "2026-09-28T17:06:58Z", "status": "completed",
             "conclusion": "success"},
        ]
    }
    monkeypatch.setattr(
        healthcheck.urllib.request, "urlopen",
        lambda req, timeout=None: _FakeResponse(payload),
    )

    latest = healthcheck.fetch_latest_scheduled_run(repo="o/r", token="t")

    assert latest["created_at"] == datetime(2026, 9, 28, 17, 6, 58, tzinfo=UTC)


def test_fetch_requests_a_window_not_a_single_run(monkeypatch):
    """per_page=1이면 max()의 대상이 1건뿐이라 정렬 방어가 무효가 된다.

    누군가 창 크기를 1로 되돌리면 위 테스트는 여전히 통과하지만 프로덕션 방어는
    사라진다. 그 조용한 퇴행을 막기 위해 창 크기 자체를 잠근다.
    """
    seen = {}

    def _fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        return _FakeResponse({"workflow_runs": []})

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", _fake_urlopen)

    healthcheck.fetch_latest_scheduled_run(repo="o/r", token="t")

    per_page = int(parse_qs(urlparse(seen["url"]).query)["per_page"][0])
    assert per_page > 1


def test_fetch_survives_a_malformed_run_in_the_window(monkeypatch):
    """창 안의 손상된 항목 하나가 감시 장치 전체를 죽이면 안 된다.

    파싱에서 예외가 나면 main()이 send_telegram에 도달하지 못해 알림이 한 건도
    나가지 않는다 — 감시 장치가 조용히 죽는, 가장 나쁜 방향의 실패다.
    창을 1건에서 10건으로 넓히면서 이 노출면도 10배가 됐다.
    """
    payload = {
        "workflow_runs": [
            {"status": "completed", "conclusion": "success"},  # created_at 없음
            {"created_at": None, "status": "completed", "conclusion": "success"},
            {"created_at": "not-a-timestamp", "status": "completed",
             "conclusion": "success"},
            {"created_at": "2026-09-28T17:06:58Z", "status": "completed",
             "conclusion": "success"},
        ]
    }
    monkeypatch.setattr(
        healthcheck.urllib.request, "urlopen",
        lambda req, timeout=None: _FakeResponse(payload),
    )

    latest = healthcheck.fetch_latest_scheduled_run(repo="o/r", token="t")

    assert latest["created_at"] == datetime(2026, 9, 28, 17, 6, 58, tzinfo=UTC)


def test_bad_verdict_is_reconfirmed_before_alerting():
    """나쁜 소식은 알리기 전에 재조회로 확인한다.

    2026-09-23·28·29 오탐의 실체는 GitHub이 run 목록을 '부분 결과'로 돌려주는
    것이었다. 정렬도 필드도 정상이라 응답만 보고는 진짜 트리거 누락과 구분할 수
    없다. 다만 요청 단위로 발생하므로 재조회하면 대개 해소된다.
    """
    results = [_run(352), _run(12)]  # 1차 부분결과 → stale, 2차 정상 → ok
    calls = []

    def fake_fetch(*, repo, token):
        calls.append(1)
        return results.pop(0)

    _, verdict, _ = healthcheck.assess_health(
        repo="o/r", token="t", fetch=fake_fetch,
        now_fn=lambda: NOW, sleep=lambda _s: None,
    )

    assert verdict == "ok"
    assert len(calls) == 2


def test_main_does_not_alert_when_requery_clears_the_verdict(monkeypatch):
    """전체 경로 회귀 방지 — 재조회가 main()에 실제로 배선돼 있는가.

    assess_health를 main()이 쓰지 않으면 재조회는 프로덕션에서 무효가 되는데,
    단위 테스트만으로는 그 퇴행이 잡히지 않는다. per_page=1 때와 같은 함정이다.
    """
    now = datetime.now(timezone.utc)

    def _payload(hours_ago):
        ts = (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"workflow_runs": [
            {"created_at": ts, "status": "completed", "conclusion": "success"},
        ]}

    payloads = [_payload(352), _payload(12)]  # 1차 부분결과 → stale, 2차 정상
    sent = []

    monkeypatch.setattr(healthcheck, "send_telegram", lambda **kw: sent.append(kw))
    monkeypatch.setattr(healthcheck, "BAD_VERDICT_RETRY_DELAY_S", 0)
    monkeypatch.setattr(
        healthcheck.urllib.request, "urlopen",
        lambda req, timeout=None: _FakeResponse(payloads.pop(0)),
    )
    for key, value in {
        "GITHUB_REPOSITORY": "o/r", "GH_TOKEN": "t",
        "TELEGRAM_BOT_TOKEN": "b", "TELEGRAM_CHAT_ID": "c",
    }.items():
        monkeypatch.setenv(key, value)

    rc = healthcheck.main()

    assert sent == [], "재조회로 해소된 판정에 알림이 나갔다"
    assert rc == 0


def test_persistent_bad_verdict_still_alerts():
    """재조회가 진짜 장애를 삼키면 안 된다 — 전부 stale이면 그대로 알린다."""
    calls = []

    def fake_fetch(*, repo, token):
        calls.append(1)
        return _run(352)

    _, verdict, _ = healthcheck.assess_health(
        repo="o/r", token="t", fetch=fake_fetch,
        now_fn=lambda: NOW, sleep=lambda _s: None,
    )

    assert verdict == "stale"
    assert len(calls) == 1 + healthcheck.BAD_VERDICT_RETRIES


def test_ok_verdict_does_not_requery():
    """정상 경로는 비용이 0이어야 한다 — 매일 도는 감시에 API 호출을 3배로 쓰지 않는다."""
    calls = []

    def fake_fetch(*, repo, token):
        calls.append(1)
        return _run(12)

    _, verdict, _ = healthcheck.assess_health(
        repo="o/r", token="t", fetch=fake_fetch,
        now_fn=lambda: NOW, sleep=lambda _s: None,
    )

    assert verdict == "ok"
    assert len(calls) == 1


def test_failed_alert_warns_that_rerun_cannot_recover_new_trades():
    # 실패 run도 새 거래를 이미 저장했을 수 있다 — 재실행하면 '신규 0건 ✅'이 나와 없던 일처럼 보인다.
    text = healthcheck.build_alert_text("failed", _run(1, conclusion="failure"), 1, now=NOW, repo="o/r")
    assert "재실행해도" in text and "복구되지 않" in text


def _at(y, m, d, hour=12):
    return datetime(y, m, d, hour, tzinfo=UTC)


def test_stale_threshold_grows_by_a_day_for_each_day_monitor_rests():
    # 일요일은 토요일 run이 하루 더, 월·화요일은 이틀 더 묵어도 정상이다. 수~토는 종전 36h 그대로.
    expected = {
        _at(2026, 12, 27): 60,   # 일
        _at(2026, 12, 28): 84,   # 월
        _at(2026, 12, 29): 84,   # 화 — 화요일 run이 아직 안 떴을 수 있다
        _at(2026, 12, 30): 36,   # 수
        _at(2026, 12, 31): 36,   # 목
        _at(2027, 1, 1): 36,     # 금
        _at(2027, 1, 2): 36,     # 토
    }
    assert {now: healthcheck.stale_threshold_hours(now) for now in expected} == expected


def test_saturday_run_is_not_stale_on_tuesday_before_monitor_starts():
    # 화~토 cron 전환 직후 매주 났을 오탐: 토요일 run이 72h 묵었지만 그 사이 예정된 실행이 없었다.
    saturday_run = {"created_at": _at(2026, 12, 26, 10), "status": "completed", "conclusion": "success"}

    _, verdict, _ = healthcheck.assess_health(
        repo="o/r", token="t", fetch=lambda *, repo, token: saturday_run,
        now_fn=lambda: _at(2026, 12, 29, 10), sleep=lambda _s: None,
    )

    assert verdict == "ok"


def test_stale_alert_states_the_allowance_that_was_actually_applied():
    # 84h 기준으로 판정해 놓고 "허용 지연: 36시간"이라고 알리면 읽는 사람이 판정을 재현할 수 없다.
    text = healthcheck.build_alert_text(
        "stale", {"created_at": _at(2026, 12, 25, 10)}, 96, now=_at(2026, 12, 29, 10), repo="o/r")

    assert "허용 지연: 84시간" in text
    assert "매일" not in text


def _cron_weekdays(expr):
    """cron 요일 필드(일=0)를 date.weekday() 값(월=0) 집합으로."""
    field = expr.split()[4]
    if field == "*":
        return set(range(7))
    days = set()
    for part in field.split(","):
        lo, _, hi = part.partition("-")
        days.update(range(int(lo), int(hi or lo) + 1))
    return {(d - 1) % 7 for d in days}


def test_rest_days_match_the_monitor_cron():
    # 한쪽만 바꾸면 조용히 어긋난다 — cron만 넓히면 감시가 무뎌지고, 쉬는 날만 줄이면 매주 오탐이 난다.
    workflow = (Path(__file__).parent.parent / ".github/workflows/monitor.yml").read_text()
    cron = re.search(r'cron:\s*"([^"]+)"', workflow).group(1)

    assert set(range(7)) - _cron_weekdays(cron) == healthcheck.MONITOR_OFF_WEEKDAYS
