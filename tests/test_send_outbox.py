"""09:00 대기열 발송 — 순서를 지키고, 실패하면 멈추고, 수집이 빠진 날을 알린다."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import send_outbox
from tests._cron import cron_weekdays, job_schedule

UTC = timezone.utc
ROOT = Path(__file__).parent.parent


def _row(id, body):
    return {"id": id, "kind": "summary", "body": body}


@pytest.fixture
def db(monkeypatch):
    state = {"pending": [], "marked": [], "errors": [], "mark_fails": set(), "error_fails": False}

    def mark(client, message_id):
        if message_id in state["mark_fails"]:
            raise RuntimeError("update 5xx")
        state["marked"].append(message_id)

    def record_error(client, message_id, error):
        if state["error_fails"]:
            raise RuntimeError("update 5xx")
        state["errors"].append(message_id)

    monkeypatch.setattr(send_outbox, "fetch_pending_messages", lambda client: list(state["pending"]))
    monkeypatch.setattr(send_outbox, "mark_message_sent", mark)
    monkeypatch.setattr(send_outbox, "record_send_error", record_error)
    monkeypatch.setattr(send_outbox, "SEND_GAP_S", 0)
    monkeypatch.setattr(send_outbox, "SEND_RETRY_DELAY_S", 0)
    return state


def _sender(fail_times=None):
    """fail_times: {본문: 앞에서부터 실패할 횟수}. 성공한 본문만 sent에 모은다."""
    sent, attempts = [], {}

    def send(text):
        attempts[text] = attempts.get(text, 0) + 1
        if attempts[text] <= (fail_times or {}).get(text, 0):
            raise RuntimeError("429 Too Many Requests")
        sent.append(text)

    return send, sent, attempts


def test_sends_pending_in_order_and_marks_each(db):
    db["pending"] = [_row(1, "a"), _row(2, "b")]
    send, sent, _ = _sender()

    assert send_outbox.send_pending(None, send=send) is True
    assert sent == ["a", "b"]
    assert db["marked"] == [1, 2]


def test_send_retries_once_then_stops(db):
    # 일시 실패(429)는 한 번 더 시도해 넘기고, 두 번 연속이면 멈춰 순서를 지킨다 — 다음 09:00에 이어 보낸다.
    db["pending"] = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    send, sent, attempts = _sender({"a": 1, "b": 2})

    assert send_outbox.send_pending(None, send=send) is False
    assert sent == ["a"]
    assert db["marked"] == [1]
    assert db["errors"] == [2]
    assert attempts == {"a": 2, "b": 2}


def test_mark_failure_stops_before_next_message(db):
    # 계속 보내면 기록 못 한 행이 다음 발송 때 뒤 메시지들보다 늦게 다시 나가 순서가 꼬인다.
    db["pending"] = [_row(1, "a"), _row(2, "b")]
    db["mark_fails"] = {1}
    send, sent, _ = _sender()

    assert send_outbox.send_pending(None, send=send) is False
    assert sent == ["a"]


def test_error_record_failure_does_not_hide_the_send_failure(db):
    db["pending"] = [_row(1, "a")]
    db["error_fails"] = True
    send, _, _ = _sender({"a": 2})

    assert send_outbox.send_pending(None, send=send) is False


def test_today_cutoff_uses_kst_date_at_utc_midnight():
    # 09:00 KST 발송은 UTC로 자정이다 — UTC 날짜로 자르면 '오늘 05:00'이 내일 새벽이 된다.
    now = datetime(2026, 12, 30, 0, 0, 30, tzinfo=UTC)

    assert send_outbox.today_cutoff(now) == datetime(2026, 12, 29, 20, 0, tzinfo=UTC)


def test_summary_missing_only_on_collection_days(monkeypatch):
    found = {"v": False}
    calls = []

    def has_summary_since(client, since):
        calls.append(since)
        return found["v"]

    monkeypatch.setattr(send_outbox, "has_summary_since", has_summary_since)

    assert send_outbox.summary_missing(None, datetime(2026, 12, 28, 0, 0, tzinfo=UTC)) is False  # 월 09:00 KST
    assert calls == []
    tuesday = datetime(2026, 12, 29, 0, 0, tzinfo=UTC)
    assert send_outbox.summary_missing(None, tuesday) is True
    found["v"] = True
    assert send_outbox.summary_missing(None, tuesday) is False


def _main(monkeypatch, argv, *, missing=True, fail=False):
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.setenv(k, "x")
    sent = []

    def send_telegram(*, token, chat_id, text, **kw):
        if fail:
            raise RuntimeError("403 bot was kicked")
        sent.append(text)

    monkeypatch.setattr(send_outbox, "get_client", lambda url, key: object())
    monkeypatch.setattr(send_outbox, "send_telegram", send_telegram)
    monkeypatch.setattr(send_outbox, "summary_missing", lambda client, now: missing)
    return send_outbox.main(argv), sent


def test_warns_when_today_summary_missing_even_with_leftover_queue(monkeypatch, db):
    # 어제 실패분이 남은 날 오늘 수집까지 빠지면, '대기열이 비었을 때만' 확인하는 방식은 경고를 삼킨다.
    db["pending"] = [_row(9, "어제 요약")]

    rc, sent = _main(monkeypatch, ["--check-today"])

    assert sent == ["어제 요약", "⚠️ 오늘 05:30 수집 결과가 없습니다 — Actions 확인"]
    assert rc == 0


def test_manual_send_does_not_warn(monkeypatch, db):
    # 새벽 수동 실행(/rem-run)은 오늘 수집 전이라 확인하면 매번 오경보다.
    rc, sent = _main(monkeypatch, [])

    assert sent == []
    assert rc == 0


def test_main_exits_nonzero_without_warning_when_a_message_fails(monkeypatch, db):
    db["pending"] = [_row(1, "a")]

    rc, sent = _main(monkeypatch, ["--check-today"], fail=True)

    assert rc == 1
    assert sent == []


def test_main_requires_credentials(monkeypatch, db):
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.delenv(k, raising=False)

    assert send_outbox.main([]) == 2


def test_check_days_are_the_day_after_monitor_job_utc_days():
    # 잡은 UTC 20:30이라 KST로는 다음 날이다 — 잡 시각을 자정 전으로 옮기면 이 +1이 깨진다.
    expr = job_schedule("rem-monitor")

    assert int(expr.split()[1]) + 9 >= 24
    assert {(d + 1) % 7 for d in cron_weekdays(expr)} == send_outbox.MONITOR_KST_WEEKDAYS


def test_send_waits_for_collection_in_the_same_queue():
    # 그룹이 다르면 수집이 09:00을 넘긴 날 대기열의 절반만 나간다.
    for wf in ("monitor.yml", "send.yml"):
        text = (ROOT / ".github/workflows" / wf).read_text()
        assert "group: rem-db" in text and "queue: max" in text, wf
