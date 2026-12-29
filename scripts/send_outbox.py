"""outbox 대기열 발송 — send.yml이 매일 09:00 KST(pg_cron 디스패치)에, /rem-run이 수동 수집 직후에 부른다.

collector가 쌓은 텔레그램 메시지를 만든 순서대로 보낸다. 한 통이 끝내 실패하면 거기서 멈춰
순서를 지키고, 다음 발송 때 이어서 보낸다. --check-today(자동 발송)면 화~토에 오늘 05:30
수집의 요약이 대기열에 들어왔는지도 확인해, 없으면 경고 한 통을 대기열 없이 직접 보낸다.
"""
import argparse
import logging
import os
import sys
import time
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import (  # noqa: E402
    fetch_pending_messages,
    get_client,
    has_summary_since,
    mark_message_sent,
    record_send_error,
)
from lib.notifier import send_telegram  # noqa: E402

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))

# monitor 자동 수집 요일(KST, date.weekday() 월=0) — pg_cron rem-monitor(UTC 월~금 20:30)의 다음 날이다.
MONITOR_KST_WEEKDAYS = frozenset({1, 2, 3, 4, 5})
MISSING_SUMMARY_TEXT = "⚠️ 오늘 05:30 수집 결과가 없습니다 — Actions 확인"

# 텔레그램은 한 채팅에 초당 1통 안팎을 넘기면 429를 돌려준다.
SEND_GAP_S = 1
SEND_RETRY_DELAY_S = 10


def _send_with_retry(send, text: str, sleep) -> None:
    try:
        send(text)
    except Exception as e:
        logger.warning("발송 실패, %d초 뒤 한 번 더 시도: %s", SEND_RETRY_DELAY_S, e)
        sleep(SEND_RETRY_DELAY_S)
        send(text)


def send_pending(client, *, send, sleep=time.sleep) -> bool:
    """미발송 메시지를 만든 순서대로 보내고 행마다 보낸 시각을 기록한다. 전부 보냈으면 True."""
    for i, row in enumerate(fetch_pending_messages(client)):
        if i:
            sleep(SEND_GAP_S)
        try:
            _send_with_retry(send, row["body"], sleep)
        except Exception as e:
            logger.error("발송 실패 id=%s kind=%s — 다음 발송 때 이어서 보냅니다: %s", row["id"], row["kind"], e)
            try:
                record_send_error(client, row["id"], str(e))
            except Exception:
                logger.exception("오류 기록도 실패 id=%s", row["id"])
            return False
        try:
            mark_message_sent(client, row["id"])
        except Exception as e:
            # 계속 보내면 이 행이 다음 발송 때 뒤 메시지들보다 늦게 다시 나가 순서가 꼬인다.
            logger.error("보냈으나 발송 기록 실패 id=%s — 다음 발송 때 중복 1통 가능: %s", row["id"], e)
            return False
    return True


def today_cutoff(now: datetime) -> datetime:
    """now가 속한 KST 날짜의 05:00 KST. 15:00~23:59Z(KST 00~09시)에는 UTC 날짜가 하루 전이라 KST 날짜로 자른다."""
    return datetime.combine(now.astimezone(KST).date(), dtime(5), tzinfo=KST)


def summary_missing(client, now: datetime) -> bool:
    """오늘(KST)이 수집 요일인데 오늘 수집의 일일 요약이 대기열에 없는가."""
    if now.astimezone(KST).weekday() not in MONITOR_KST_WEEKDAYS:
        return False
    return not has_summary_since(client, today_cutoff(now))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-today", action="store_true",
                        help="자동 발송용 — 오늘 05:30 수집의 요약이 없으면 경고(새벽 수동 실행의 오경보를 피하려 수동은 끈다)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    env = {k: os.environ.get(k, "").strip() for k in
           ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY")}
    missing = [k for k, v in env.items() if not v]
    if missing:
        logger.error("필수 환경변수 누락: %s", missing)
        return 2

    client = get_client(env["SUPABASE_URL"], env["SUPABASE_SERVICE_ROLE_KEY"])

    def send(text: str) -> None:
        send_telegram(token=env["TELEGRAM_BOT_TOKEN"], chat_id=env["TELEGRAM_CHAT_ID"], text=text)

    if not send_pending(client, send=send):
        return 1
    if args.check_today and summary_missing(client, datetime.now(timezone.utc)):
        logger.warning("오늘 수집 요약 없음 — 경고 발송")
        send(MISSING_SUMMARY_TEXT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
