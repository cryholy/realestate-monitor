"""healthcheck 판정 로직 — 감시 자신이 GitHub schedule이라 수 시간 늦게 떠도 강건해야 한다.

핵심: '최신 success가 30분 이내인가'라는 단일·과민 검사 대신
  ① 최신 자동(trigger=cron) run이 staleness 임계값 내 존재하는가 (디스패치 누락 감지)
  ② 그 run이 끝났다면 conclusion == success 인가 (취소/실패 즉시 감지)
로 분리한다. ②는 감시 지연과 무관하게 정확하므로 오탐의 주범인 ①의 임계값을
넉넉히(>1일) 둬도 실제 실패를 당일에 잡는다.
"""
import json
import re
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from scripts import healthcheck
from scripts.healthcheck import evaluate_health
from tests._cron import cron_weekdays, job_schedule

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
             "conclusion": "success", "display_title": "monitor (cron)"},
            {"created_at": "2026-09-28T17:06:58Z", "status": "completed",
             "conclusion": "success", "display_title": "monitor (cron)"},
        ]
    }
    monkeypatch.setattr(
        healthcheck.urllib.request, "urlopen",
        lambda req, timeout=None: _FakeResponse(payload),
    )

    latest = healthcheck.fetch_latest_cron_run(repo="o/r", token="t", workflow="monitor.yml")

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

    healthcheck.fetch_latest_cron_run(repo="o/r", token="t", workflow="monitor.yml")

    query = parse_qs(urlparse(seen["url"]).query)
    assert int(query["per_page"][0]) > 1
    assert query["event"] == ["workflow_dispatch"], "자동 run은 이제 pg_cron이 workflow_dispatch로 띄운다"


def test_fetch_ignores_manual_runs(monkeypatch):
    # 수동 /rem-run이 자동 run으로 집계되면 pg_cron·토큰 고장이 수동 실행에 가려진다.
    payload = {"workflow_runs": [
        {"created_at": "2026-12-29T09:00:00Z", "status": "completed", "conclusion": "success",
         "display_title": "monitor (manual)"},
        {"created_at": "2026-12-28T20:30:05Z", "status": "completed", "conclusion": "success",
         "display_title": "monitor (cron)"},
    ]}
    monkeypatch.setattr(
        healthcheck.urllib.request, "urlopen",
        lambda req, timeout=None: _FakeResponse(payload),
    )

    latest = healthcheck.fetch_latest_cron_run(repo="o/r", token="t", workflow="monitor.yml")
    assert latest["created_at"] == datetime(2026, 12, 28, 20, 30, 5, tzinfo=UTC)

    payload["workflow_runs"].pop()
    assert healthcheck.fetch_latest_cron_run(repo="o/r", token="t", workflow="monitor.yml") is None


def test_fetch_survives_a_malformed_run_in_the_window(monkeypatch):
    """창 안의 손상된 항목 하나가 감시 장치 전체를 죽이면 안 된다.

    파싱에서 예외가 나면 main()이 send_telegram에 도달하지 못해 알림이 한 건도
    나가지 않는다 — 감시 장치가 조용히 죽는, 가장 나쁜 방향의 실패다.
    창을 1건에서 30건으로 넓히면서 이 노출면도 30배가 됐다.
    """
    payload = {
        "workflow_runs": [
            {"status": "completed", "conclusion": "success", "display_title": "monitor (cron)"},  # created_at 없음
            {"created_at": None, "status": "completed", "conclusion": "success", "display_title": "monitor (cron)"},
            {"created_at": "not-a-timestamp", "status": "completed",
             "conclusion": "success", "display_title": "monitor (cron)"},
            {"created_at": "2026-09-28T17:06:58Z", "status": "completed",
             "conclusion": "success", "display_title": "monitor (cron)"},
        ]
    }
    monkeypatch.setattr(
        healthcheck.urllib.request, "urlopen",
        lambda req, timeout=None: _FakeResponse(payload),
    )

    latest = healthcheck.fetch_latest_cron_run(repo="o/r", token="t", workflow="monitor.yml")

    assert latest["created_at"] == datetime(2026, 9, 28, 17, 6, 58, tzinfo=UTC)


def test_bad_verdict_is_reconfirmed_before_alerting():
    """나쁜 소식은 알리기 전에 재조회로 확인한다.

    2026-09-23·28·29 오탐의 실체는 GitHub이 run 목록을 '부분 결과'로 돌려주는
    것이었다. 정렬도 필드도 정상이라 응답만 보고는 진짜 트리거 누락과 구분할 수
    없다. 다만 요청 단위로 발생하므로 재조회하면 대개 해소된다.
    """
    results = [_run(352), _run(12)]  # 1차 부분결과 → stale, 2차 정상 → ok
    calls = []

    def fake_fetch(**_):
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

    def ts(hours_ago):
        return (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    sent = _main_env(monkeypatch)
    _serve(monkeypatch, {
        "monitor.yml": [_runs("monitor.yml", ts(352)), _runs("monitor.yml", ts(12))],  # 1차 부분결과 → stale, 2차 정상
        "send.yml": _runs("send.yml", ts(12)),
    })

    rc = healthcheck.main()

    assert sent == [], "재조회로 해소된 판정에 알림이 나갔다"
    assert rc == 0


def test_persistent_bad_verdict_still_alerts():
    """재조회가 진짜 장애를 삼키면 안 된다 — 전부 stale이면 그대로 알린다."""
    calls = []

    def fake_fetch(**_):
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

    def fake_fetch(**_):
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


def _at(y, m, d, hour=12, minute=0):
    return datetime(y, m, d, hour, minute, tzinfo=UTC)


def test_stale_threshold_by_weekday():
    # 쉬는 날(UTC 토·일 = KST 일·월 새벽 무수집)에는 기다릴 run이 없어 12h씩만 더 봐준다(감시가 11시간 넘게 늦은 주말에 금요일 누락을 월요일 전에 잡는다).
    # 월요일은 그날 20:30Z run이 뜨기 전까지 금요일 run이 최신이라 이틀을 통째로 더한다. 화~금은 종전 36h.
    expected = {
        _at(2026, 12, 27): 72,   # 일
        _at(2026, 12, 28): 84,   # 월 — 월요일 run(20:30Z)이 아직 안 떴을 수 있다
        _at(2026, 12, 29): 36,   # 화
        _at(2026, 12, 30): 36,   # 수
        _at(2026, 12, 31): 36,   # 목
        _at(2027, 1, 1): 36,     # 금
        _at(2027, 1, 2): 48,     # 토
    }
    assert {now: healthcheck.stale_threshold_hours(now) for now in expected} == expected


def test_send_threshold_has_no_rest_days():
    # send는 매일 00:00Z 정시라 정상이면 최신 run이 24h를 넘지 않는다 — 쉬는 날 보정이나 36h면 하루치 누락을 놓친다.
    assert {healthcheck.stale_threshold_hours(_at(2026, 12, d), *healthcheck.WATCHED["send.yml"])
            for d in range(25, 32)} == {30}


def _assess_send(latest_at, now):
    run = {"created_at": latest_at, "status": "completed", "conclusion": "success"}
    _, verdict, _ = healthcheck.assess_health(
        repo="o/r", token="t", workflow="send.yml", fetch=lambda **_: run,
        now_fn=lambda: now, sleep=lambda _s: None,
    )
    return verdict


def test_send_catches_one_missed_day_when_healthcheck_runs_early():
    # 감시가 지연 1.5h(11:00Z)로 일찍 뜬 날: 화 00:00Z 발송이 빠져 월 run이 34.5h 묵었다 — 36h면 그날 놓치고 다음 날 성공하면 영영 모른다.
    assert _assess_send(_at(2026, 12, 28, 0, 0), _at(2026, 12, 29, 11, 0)) == "stale"
    # 정상: 자정 직전에도, 자정 직후 다음 run이 아직 안 떴어도 오탐하지 않는다.
    assert _assess_send(_at(2026, 12, 29, 0, 0), _at(2026, 12, 29, 23, 59)) == "ok"
    assert _assess_send(_at(2026, 12, 29, 0, 0), _at(2026, 12, 30, 0, 20)) == "ok"


def test_friday_run_is_not_stale_on_monday_before_monitor_starts():
    # 월요일 run(20:30Z) 직전: 금요일 run이 72h 가까이 묵었지만 쉬는 이틀 때문이다.
    assert _assess(_at(2026, 12, 25, 20, 30), _at(2026, 12, 28, 20)) == "ok"


def test_stale_alert_states_the_allowance_that_was_actually_applied():
    # 84h 기준으로 판정해 놓고 "허용 지연: 36시간"이라고 알리면 읽는 사람이 판정을 재현할 수 없다.
    text = healthcheck.build_alert_text(
        "stale", {"created_at": _at(2026, 12, 24, 10)}, 96, now=_at(2026, 12, 28, 10), repo="o/r")

    assert "허용 지연: 84시간" in text
    assert "일·월" in text, "쉬는 날을 뺀 실제 공백을 읽는 사람이 계산할 수 없다"
    assert "매일" not in text


def test_never_alert_does_not_claim_a_daily_schedule():
    assert "매일" not in healthcheck.build_alert_text("never", None, None, now=_at(2026, 12, 29), repo="o/r")


def test_send_alert_names_the_send_workflow():
    text = healthcheck.build_alert_text(
        "stale", {"created_at": _at(2026, 12, 27, 0)}, 40, now=_at(2026, 12, 28, 16), repo="o/r",
        workflow="send.yml")

    assert "알림 발송" in text and "매일 09:00" in text
    assert "gh workflow run send.yml" in text
    assert "github_dispatch_token" in text, "자동 실행이 멈추는 가장 흔한 원인은 pg_cron·토큰이다"
    assert "일·월" not in text


def test_failed_send_alert_says_the_queue_carries_over():
    text = healthcheck.build_alert_text(
        "failed", _run(1, conclusion="failure"), 1, now=NOW, repo="o/r", workflow="send.yml")

    assert "send.yml" in text and "다음 발송 때 이어서" in text


def _assess(latest_at, now):
    run = {"created_at": latest_at, "status": "completed", "conclusion": "success"}
    _, verdict, _ = healthcheck.assess_health(
        repo="o/r", token="t", fetch=lambda **_: run,
        now_fn=lambda: now, sleep=lambda _s: None,
    )
    return verdict


def test_missed_friday_run_is_caught_on_monday():
    # 목요일 run이 최신인 채 월요일이 됐다 = 토요일 KST 새벽 수집이 빠졌다. 그날은 09:00 발송의 누락 경고가 먼저 알린다.
    assert _assess(_at(2026, 12, 24, 20, 30), _at(2026, 12, 28, 12)) == "stale"


def test_friday_run_is_still_fresh_late_on_sunday():
    assert _assess(_at(2026, 12, 25, 20, 30), datetime(2026, 12, 27, 23, 59, tzinfo=UTC)) == "ok"


def test_weekday_threshold_is_not_loosened_by_the_weekend_allowance():
    # 판정이 요일별 값 대신 가장 느슨한 84h를 쓰면 화~금 누락 감지가 이틀 늦어진다.
    assert _assess(_at(2026, 12, 28, 20), _at(2026, 12, 30, 12)) == "stale"


def test_threshold_day_boundary_is_utc_midnight():
    # pg_cron이 UTC라 요일도 UTC로 자른다. KST로 자르면 월 15:00Z부터 36h가 적용돼 월요일 run 전에 금요일 run을 오탐한다.
    expected = {
        datetime(2026, 12, 28, 16, 0, tzinfo=UTC): 84,    # 월 16:00Z = 화 01:00 KST
        datetime(2026, 12, 28, 23, 59, tzinfo=UTC): 84,
        datetime(2026, 12, 29, 0, 0, tzinfo=UTC): 36,
        datetime(2027, 1, 2, 16, 0, tzinfo=UTC): 48,      # 토 16:00Z = 일 01:00 KST
    }
    assert {now: healthcheck.stale_threshold_hours(now) for now in expected} == expected


_TITLE = {"monitor.yml": "monitor (cron)", "send.yml": "send (cron)"}


def _runs(workflow, *created_at):
    return {"workflow_runs": [
        {"created_at": c, "status": "completed", "conclusion": "success", "display_title": _TITLE[workflow]}
        for c in created_at]}


def _serve(monkeypatch, payloads):
    """urlopen 대역 — URL의 워크플로 파일명으로 응답을 고른다. 값이 list면 호출마다 하나씩 꺼낸다."""
    def _fake_urlopen(req, timeout=None):
        (wf,) = [w for w in _TITLE if f"/workflows/{w}/" in req.full_url]
        p = payloads[wf]
        return _FakeResponse(p.pop(0) if isinstance(p, list) else p)

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", _fake_urlopen)


def _main_env(monkeypatch):
    sent = []
    monkeypatch.setattr(healthcheck, "send_telegram", lambda **kw: sent.append(kw))
    monkeypatch.setattr(healthcheck, "BAD_VERDICT_RETRY_DELAY_S", 0)
    for key in ("GITHUB_REPOSITORY", "GH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.setenv(key, "x")
    return sent


def _freeze(monkeypatch, *ticks):
    it = iter(ticks)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(it, ticks[-1])

    monkeypatch.setattr(healthcheck, "datetime", _Clock)


def test_alert_reports_the_threshold_the_verdict_used_across_utc_midnight(monkeypatch):
    # 판정(월 23:59:59, 84h)과 문구가 시각을 따로 읽으면 자정을 넘긴 문구가 "허용 지연: 36시간"이 된다.
    _freeze(monkeypatch, datetime(2026, 12, 28, 23, 59, 59, tzinfo=UTC), datetime(2026, 12, 29, 0, 0, 1, tzinfo=UTC))
    sent = _main_env(monkeypatch)
    _serve(monkeypatch, {"monitor.yml": _runs("monitor.yml", "2026-12-25T08:59:59Z"),
                         "send.yml": _runs("send.yml", "2026-12-28T00:00:30Z")})

    assert healthcheck.main() == 1
    assert len(sent) == 1
    assert "허용 지연: 84시간" in sent[0]["text"]
    assert sent[0]["silent"] is False   # 화 08:59 KST — 밤 무음 구간 밖


def test_quiet_hours_are_2200_to_0800_kst():
    expected = {
        _at(2026, 12, 29, 12, 59): False,   # 21:59 KST
        _at(2026, 12, 29, 13): True,        # 22:00 KST
        _at(2026, 12, 29, 22, 59): True,    # 07:59 KST
        _at(2026, 12, 29, 23): False,       # 08:00 KST
    }
    assert {t: healthcheck.is_quiet_hours(t) for t in expected} == expected


def test_main_alerts_only_the_missing_workflow_quietly_at_night(monkeypatch):
    # 감시는 GitHub schedule이라 밤늦게 뜨는 일이 잦다 — 22:00~08:00 KST 경보는 소리 없이 남겨 아침에 본다(사용자 결정).
    _freeze(monkeypatch, datetime(2026, 12, 30, 14, 0, tzinfo=UTC))   # 수 23:00 KST
    sent = _main_env(monkeypatch)
    _serve(monkeypatch, {"monitor.yml": _runs("monitor.yml", "2026-12-29T20:30:05Z"),
                         "send.yml": {"workflow_runs": []}})

    assert healthcheck.main() == 1
    assert len(sent) == 1
    assert "알림 발송" in sent[0]["text"]
    assert sent[0]["silent"] is True


def test_rest_days_match_the_cron_jobs():
    # 한쪽만 바꾸면 조용히 어긋난다 — 잡을 넓히면 감시가 무뎌지고, 쉬는 날만 줄이면 매주 오탐이 난다.
    assert set(range(7)) - cron_weekdays(job_schedule("rem-monitor")) == healthcheck.MONITOR_OFF_WEEKDAYS
    assert cron_weekdays(job_schedule("rem-send")) == set(range(7))
    assert healthcheck.WATCHED["send.yml"][0] == frozenset()


def test_run_names_mark_cron_runs():
    # 감시는 run 제목으로 자동 실행을 고른다 — run-name을 바꾸면 매일 '실행 없음' 오경보가 난다.
    for wf in healthcheck.WATCHED:
        text = (Path(__file__).parent.parent / ".github/workflows" / wf).read_text()
        (run_name,) = re.findall(r"^run-name:\s*(.+)$", text, re.M)
        assert run_name.replace("${{ inputs.trigger }}", "cron") == healthcheck.cron_run_title(wf), wf


def test_manual_runs_default_to_manual_trigger():
    # 수동 명령(/rem-run·경보 안내·README)은 -f trigger 없이 기본값에 기댄다 — 기본이 cron이면 수동 run이 자동으로 세어져 pg_cron 고장이 가려진다.
    for wf in healthcheck.WATCHED:
        text = (Path(__file__).parent.parent / ".github/workflows" / wf).read_text()
        (default,) = re.findall(r"^\s+trigger:\n(?:\s+(?!default:).*\n)*?\s+default:\s*(\S+)", text, re.M)
        assert default == "manual", wf


def test_monitor_alert_says_to_send_after_a_manual_collect():
    # 수집은 대기열에 쌓기만 한다 — 경보 안내대로 monitor만 돌리면 결과가 다음 09:00까지 묶인다.
    for verdict, latest in (("never", None), ("stale", _run(40)), ("failed", _run(1, conclusion="failure"))):
        text = healthcheck.build_alert_text(verdict, latest, 40, now=NOW, repo="o/r", workflow="monitor.yml")
        assert "gh workflow run send.yml" in text, verdict


def test_failed_send_alert_points_at_last_error():
    # 영구 실패 한 통은 매일 같은 자리에서 대기열을 막는다 — '다음 발송 때 이어서'만 믿으면 계속 기다리게 된다.
    text = healthcheck.build_alert_text("failed", _run(1, conclusion="failure"), 1, now=NOW, repo="o/r",
                                        workflow="send.yml")
    assert "last_error" in text


def test_dispatch_check_points_at_the_http_response_log():
    # 디스패치는 비동기라 cron 잡 기록은 성공으로 남고, 401·404는 net._http_response에 6시간만 남는다.
    for verdict, latest in (("never", None), ("stale", _run(40))):
        text = healthcheck.build_alert_text(verdict, latest, 40, now=NOW, repo="o/r", workflow="send.yml")
        assert "net._http_response" in text, verdict


def test_one_workflow_error_does_not_skip_the_other(monkeypatch):
    # monitor 조회의 일시 502 하나가 send 점검과 경보까지 건너뛰게 하면 안 된다.
    _freeze(monkeypatch, datetime(2026, 12, 30, 3, 0, tzinfo=UTC))   # 수 12:00 KST
    sent = _main_env(monkeypatch)

    def _fake_urlopen(req, timeout=None):
        if "/workflows/monitor.yml/" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", None, None)
        return _FakeResponse({"workflow_runs": []})

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", _fake_urlopen)

    assert healthcheck.main() == 1
    assert len(sent) == 1 and "알림 발송" in sent[0]["text"]


def test_send_stale_alert_states_the_send_allowance():
    # 판정은 30h로 하고 문구가 monitor 기준(36·48·72·84h)을 적으면 언제 다시 봐야 할지 틀리게 안내한다.
    now = _at(2026, 12, 26, 12, 0)   # 토 — monitor라면 48h
    text = healthcheck.build_alert_text("stale", {"created_at": _at(2026, 12, 25, 0, 0)}, 36, now=now, repo="o/r",
                                        workflow="send.yml")
    assert "허용 지연: 30시간)" in text


def test_main_fails_when_every_check_errors_without_an_alert(monkeypatch):
    # 예외를 삼키고 0을 돌려주면 두 조회가 모두 일시 오류인 날 감시 run이 초록으로 조용히 지나간다.
    _freeze(monkeypatch, datetime(2026, 12, 30, 3, 0, tzinfo=UTC))
    sent = _main_env(monkeypatch)

    def _fake_urlopen(req, timeout=None):
        if "/workflows/monitor.yml/" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", None, None)
        return _FakeResponse(_runs("send.yml", "2026-12-30T00:00:30Z"))

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", _fake_urlopen)

    assert healthcheck.main() == 1
    assert sent == []
