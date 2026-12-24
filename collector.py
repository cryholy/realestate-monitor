"""부동산 매매·전월세 일일 수집·트리거·알림 메인 엔트리.

GitHub Actions cron이 호출. 또는 로컬에서 수동 실행:
  python3.11 collector.py
  python3.11 collector.py --dry-run
  python3.11 collector.py --backfill-months 12
"""
import argparse
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import requests
from dotenv import load_dotenv

from lib.api import fetch_sales, fetch_rents, make_record_id
from lib.db import (
    get_client,
    upsert_records,
    load_alert_rules,
    dedup_check,
    mark_alert_sent,
    query_median_sale_price,
    query_median_jeonse_deposit,
    query_watch_reference,
)
from lib.notifier import (
    format_price_message,
    format_jeonse_message,
    format_geupmae_message,
    format_watched_section,
    format_summary_message,
    send_telegram,
)
from lib.triggers import (
    evaluate_price_threshold,
    evaluate_jeonse_ratio,
    evaluate_watched_deals,
    WatchedDeal,
)

KST = timezone(timedelta(hours=9))

DISTRICT_LAWD_CDS = [
    ("11200", "성동구"),
    ("11215", "광진구"),
    ("11440", "마포구"),
    ("11650", "서초구"),
    ("11680", "강남구"),
    ("11710", "송파구"),
    ("11170", "용산구"),
    ("11590", "동작구"),
    ("11740", "강동구"),
    ("41135", "분당구"),
]

logger = logging.getLogger("collector")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stdout,
    )
    # urllib3 DEBUG는 serviceKey 포함 전체 URL을 찍어 _mask_service_key(예외 경로만
    # 커버)를 우회한다. 루트 레벨을 낮춰도 키가 새지 않도록 WARNING으로 고정.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def log_egress_ip() -> None:
    """러너의 외부 IP를 남긴다 (data.go.kr connect timeout 진단용).

    성공 run과 실패 run의 IP를 대조하면 특정 대역 차단인지 확정된다.
    ipify는 data.go.kr과 다른 호스트라, 여기는 되고 data.go.kr만 timeout이면
    "러너 인터넷 정상 / 목적지만 차단"이 증명된다.
    부가 진단 정보이므로 조회 실패는 무시한다.
    """
    try:
        ip = requests.get("https://api.ipify.org", timeout=5).text.strip()
        logger.info("egress IP: %s", ip)
    except Exception as e:
        logger.info("egress IP 조회 실패(무시): %s", e)


def ymd_list(months_back: int) -> list[str]:
    """오늘 기준 직전 N개월 (이번달 포함) YYYYMM 리스트, 최신 먼저."""
    today = datetime.now(KST)
    out = []
    y, m = today.year, today.month
    for _ in range(months_back):
        out.append(f"{y:04d}{m:02d}")
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    return out


_LABEL = {"sale": "매매", "rent": "전월세"}


def _failure_label(kind, district_name, ymd, *, save=False) -> str:
    # 요약에 보이는 문자열이면서 끝 재시도가 복구분을 지울 때 찾는 키다 — 만드는 곳을 하나로 둔다.
    return f"{_LABEL[kind]}{' 저장' if save else ''} {district_name} {ymd}"


def _fetch_batch(fetch_fn, kind, *, lawd_cd, ymd, service_key) -> tuple[list[dict], bool]:
    """단일 구·단일 종류 fetch. (records, ok) 반환. 실패는 로깅하고 ([], False)."""
    label = _LABEL[kind]
    try:
        batch = list(fetch_fn(lawd_cd=lawd_cd, ymd=ymd, service_key=service_key))
        for r in batch:
            r["id"] = make_record_id(r, kind=kind)
        return batch, True
    except Exception as e:
        logger.error("%s fetch 실패 lawd=%s ymd=%s: %s", label, lawd_cd, ymd, e)
        return [], False


def collect_records(
    service_key: str,
    months: int,
    *,
    persist=None,
    districts=None,
    skip_recent: int = 0,
    max_consecutive_failures: int = 3,
    fetch_sales=fetch_sales,
    fetch_rents=fetch_rents,
    sleep=time.sleep,
    clock=time.monotonic,
) -> tuple[list[dict], list[dict], bool, list[str]]:
    """대상 구 × 매매·전월세 × N개월 수집. 각 record에 id 부착.

    districts: 선택. [(lawd_cd, 이름)] — None이면 DISTRICT_LAWD_CDS 전체. 새 구 백필용.
    skip_recent: 최근 N개월(이번 달 포함)은 건너뛴다. 주간 재수집이 일일 수집 창을 건드리지 않게 할 때 쓴다.

    persist: 선택. callable(table_name, records) — 구 단위로 즉시(끝 재시도 복구분은 복구 때) 호출돼 점진 저장한다.
             None이면 누적만 하고 저장은 호출자 몫. persist가 던지는 예외는 구 단위로
             격리(로그 후 계속)해 한 배치 실패가 나머지 구·요약 하트비트를 죽이지 않게 한다.
    max_consecutive_failures: 연속으로 이만큼의 구가 통째로(매매·전월세 모두) 실패하면
             외부 API 다운으로 보고 조기 종료한다. cron 타임아웃 누적을 막는 서킷 브레이커.

    Returns: (sales, rents, aborted, failures) — aborted=True면 서킷 브레이커로 조기 종료.
             failures는 실패한 배치(종류×구×월) 목록('전월세 강남구 202612', '매매 저장 성동구 202612').
             fetch 실패는 원인과 무관하게 루프 끝에서 RETRY_PASS_BUDGET초 안에서 한 번 더 받는다
             (서킷 브레이커 종료 시 생략). 다시 실패했거나 예산이 다해 못 받은 것만 남는다.
             서킷 브레이커가 안 켜지는 부분 실패(한 구·한 종류)를 요약에 드러내는 데 쓴다.
    """
    sales: list[dict] = []
    rents: list[dict] = []
    failures: list[str] = []
    retry_queue: list[tuple[str, str, str, str]] = []
    consecutive_failures = 0
    aborted = False

    for ymd in ymd_list(months)[skip_recent:]:
        if aborted:
            break
        for lawd_cd, district_name in (DISTRICT_LAWD_CDS if districts is None else districts):
            sale_batch, sale_ok = _fetch_batch(
                fetch_sales, "sale", lawd_cd=lawd_cd, ymd=ymd, service_key=service_key)
            rent_batch, rent_ok = _fetch_batch(
                fetch_rents, "rent", lawd_cd=lawd_cd, ymd=ymd, service_key=service_key)

            sales.extend(sale_batch)
            rents.extend(rent_batch)
            for kind, ok in (("sale", sale_ok), ("rent", rent_ok)):
                if not ok:
                    failures.append(_failure_label(kind, district_name, ymd))
                    retry_queue.append((kind, lawd_cd, district_name, ymd))
            if persist is not None:
                for table, kind, batch in (("sale_records", "sale", sale_batch), ("rent_records", "rent", rent_batch)):
                    if not batch:
                        continue
                    try:
                        persist(table, batch)
                    except Exception as e:
                        logger.error(
                            "%s 저장 실패 lawd=%s ymd=%s (이 배치 건너뜀, 나머지 구·하트비트 계속): %s",
                            table, lawd_cd, ymd, e)
                        failures.append(_failure_label(kind, district_name, ymd, save=True))

            if sale_ok or rent_ok:
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                if consecutive_failures >= max_consecutive_failures:
                    logger.error(
                        "연속 %d개 구 fetch 전부 실패 — 수집 경로 이상으로 판단, 조기 종료",
                        consecutive_failures)
                    aborted = True
                    break

            sleep(0.5)   # rate limit safety margin

    if not aborted and retry_queue:
        _retry_failed_batches(retry_queue, failures, sales, rents, service_key=service_key, persist=persist,
                              fetch_sales=fetch_sales, fetch_rents=fetch_rents, sleep=sleep, clock=clock)
    return sales, rents, aborted, failures


RETRY_PASS_DELAY = 10
# 1건이 페이지 수×최대 52초라 건수가 아닌 시간으로 끊는다 — 예산 직전 시작한 1건까지 최악 ~4.5분, 본 수집(~10분)과 합쳐도 job 제한 20분 안.
RETRY_PASS_BUDGET = 150


def _retry_failed_batches(retry_queue, failures, sales, rents, *, service_key, persist,
                          fetch_sales, fetch_rents, sleep, clock) -> None:
    """fetch 실패 배치를 RETRY_PASS_BUDGET초 안에서 한 번씩 다시 받는다.

    복구분은 failures에서 지우고 sales/rents에 더한 뒤 persist로 저장한다(인자 모두 제자리 수정).
    """
    logger.info("수집 실패 %d건 끝에서 재시도", len(retry_queue))
    sleep(RETRY_PASS_DELAY)   # 마지막 배치가 실패했으면 쉬지 않고 곧바로 같은 경로를 다시 부르게 된다
    started = clock()
    recovered = tried = 0
    for kind, lawd_cd, district_name, ymd in retry_queue:
        if clock() - started >= RETRY_PASS_BUDGET:
            logger.warning("끝 재시도 시간 예산 %d초 소진 — 남은 %d건 생략", RETRY_PASS_BUDGET, len(retry_queue) - tried)
            break
        tried += 1
        fetch_fn, out, table = ((fetch_sales, sales, "sale_records") if kind == "sale"
                                else (fetch_rents, rents, "rent_records"))
        batch, ok = _fetch_batch(fetch_fn, kind, lawd_cd=lawd_cd, ymd=ymd, service_key=service_key)
        if not ok:
            continue
        failures.remove(_failure_label(kind, district_name, ymd))
        out.extend(batch)
        recovered += 1
        logger.info("끝 재시도 복구: %s (%d건)", _failure_label(kind, district_name, ymd), len(batch))
        if persist is not None and batch:
            try:
                persist(table, batch)
            except Exception as e:
                # 새면 main이 이미 저장한 신규 거래의 알림을 못 보내고, 그 거래는 다음 실행에서 신규가 아니다.
                logger.error("%s 저장 실패 lawd=%s ymd=%s (끝 재시도분): %s", table, lawd_cd, ymd, e)
                failures.append(_failure_label(kind, district_name, ymd, save=True))
        sleep(0.5)
    logger.info("끝 재시도 복구 %d/%d건 (대기 %d건)", recovered, tried, len(retry_queue))


def find_new_records(client, table: str, candidate_records: list[dict]) -> list[dict]:
    """후보 record 중 DB에 없는 신규만 식별 (UPSERT 전 사전 조회).

    PostgREST IN 쿼리는 URL query string으로 직렬화되어 URL 길이 한도(~8KB)에 걸리므로
    100건씩 chunk로 나눠 조회.
    """
    if not candidate_records:
        return []
    # 응답 하나에 같은 id가 두 번 올 수 있다 — upsert_records와 같은 '마지막 것 유지'로 맞춰 알림 중복을 막는다.
    candidate_records = list({r["id"]: r for r in candidate_records}.values())

    ids = [r["id"] for r in candidate_records]
    BATCH = 100
    existing: set[str] = set()
    for i in range(0, len(ids), BATCH):
        chunk = ids[i:i+BATCH]
        resp = client.table(table).select("id").in_("id", chunk).execute()
        existing.update(row["id"] for row in (resp.data or []))

    return [r for r in candidate_records if r["id"] not in existing]


def _deliver(client, bot_token: str, chat_id: str, msg: str, *,
             rule_id, dedup_key: str, alert_type: str, label: str) -> tuple[int, int]:
    """(발송 1/0, 실패 1/0). 매매가·급매는 새 거래로만 평가돼 발송 실패가 재발송되지 않는다(전세가율은 실행마다 재평가)."""
    try:
        send_telegram(token=bot_token, chat_id=chat_id, text=msg)
    except Exception as e:
        logger.error("%s 알림 발송 실패: %s", label, e)
        return 0, 1
    try:
        mark_alert_sent(client, rule_id=rule_id, dedup_key=dedup_key, alert_type=alert_type)
    except Exception as e:
        logger.error("%s 알림은 나갔으나 발송 기록 실패(재평가되면 중복 발송 가능): %s", label, e)
    return 1, 0


def process_price_alerts(
    client,
    bot_token: str,
    chat_id: str,
    new_sales: list[dict],
    rules: list[dict],
    dry_run: bool,
) -> tuple[int, int]:
    """가격 임계값 도달 후보 평가 → dedup → 발송. (발송, 실패) 건수."""
    candidates = evaluate_price_threshold(new_sales, rules)
    if not candidates:
        return 0, 0

    cand_dicts = [{"rule_id": c.rule_id, "dedup_key": c.dedup_key} for c in candidates]
    new_keys = {(d["rule_id"], d["dedup_key"]) for d in dedup_check(client, cand_dicts)}

    sent_count = failed_count = 0
    for c in candidates:
        if (c.rule_id, c.dedup_key) not in new_keys:
            continue

        median_jeonse, n_jeonse = query_median_jeonse_deposit(
            client, apt_seq=c.record["apt_seq"], size_label=c.record["size_label"], days=90,
        )

        msg = format_price_message(
            c.rule, c.record,
            median_jeonse=median_jeonse,
            sample_count_jeonse=n_jeonse,
        )
        candidate_log = (
            f"[CANDIDATE] type=price_threshold rule_id={c.rule_id} "
            f"apt_seq={c.record['apt_seq']} deal_date={c.record['deal_date']} "
            f"price={c.record['price_만원']}"
        )
        logger.info(candidate_log)

        if dry_run:
            logger.info("[DRY-RUN] would send: %s", msg.replace("\n", " | "))
            continue

        sent, failed = _deliver(client, bot_token, chat_id, msg, rule_id=c.rule_id,
                                dedup_key=c.dedup_key, alert_type=c.alert_type, label="매매가")
        sent_count += sent
        failed_count += failed

    return sent_count, failed_count


def process_geupmae_alerts(
    client,
    bot_token: str,
    chat_id: str,
    deals: list[WatchedDeal],
    dry_run: bool,
) -> tuple[int, int]:
    """관심단지 새 거래 중 급매(자기 시세 −8% 이하) → dedup → 발송. (발송, 실패) 건수."""
    candidates = [d for d in deals if d.label == "geupmae"]
    if not candidates:
        return 0, 0

    cand_dicts = [{"rule_id": d.rule["id"], "dedup_key": d.dedup_key} for d in candidates]
    new_keys = {(c["rule_id"], c["dedup_key"]) for c in dedup_check(client, cand_dicts)}

    sent_count = failed_count = 0
    for d in candidates:
        if (d.rule["id"], d.dedup_key) not in new_keys:
            continue

        msg = format_geupmae_message(d)
        logger.info(
            "[CANDIDATE] type=geupmae rule_id=%s apt_seq=%s deal_date=%s price=%s ref=%s",
            d.rule["id"], d.record["apt_seq"],
            d.record["deal_date"], d.record["price_만원"], d.ref_price)

        if dry_run:
            logger.info("[DRY-RUN] would send: %s", msg.replace("\n", " | "))
            continue

        sent, failed = _deliver(client, bot_token, chat_id, msg, rule_id=d.rule["id"],
                                dedup_key=d.dedup_key, alert_type=d.alert_type, label="급매")
        sent_count += sent
        failed_count += failed

    return sent_count, failed_count


def process_jeonse_alerts(
    client,
    bot_token: str,
    chat_id: str,
    rules: list[dict],
    today: str,
    dry_run: bool,
) -> tuple[int, int]:
    """전세가율 임계값 도달 후보 평가 → dedup → 발송. (발송, 실패) 건수."""
    candidates = evaluate_jeonse_ratio(
        rules=rules,
        median_sale_fn=partial(query_median_sale_price, client),
        median_jeonse_fn=partial(query_median_jeonse_deposit, client),
        today=today,
    )
    if not candidates:
        return 0, 0

    cand_dicts = [{"rule_id": c.rule_id, "dedup_key": c.dedup_key} for c in candidates]
    new_keys = {(d["rule_id"], d["dedup_key"]) for d in dedup_check(client, cand_dicts)}

    sent_count = failed_count = 0
    for c in candidates:
        if (c.rule_id, c.dedup_key) not in new_keys:
            continue

        msg = format_jeonse_message(
            c.rule,
            ratio=c.ratio,
            median_sale=c.median_sale,
            median_jeonse=c.median_jeonse,
            sample_count_sale=c.sample_count_sale,
            sample_count_jeonse=c.sample_count_jeonse,
            month_key=c.dedup_key.split(":")[1],
        )
        candidate_log = (
            f"[CANDIDATE] type=jeonse_ratio rule_id={c.rule_id} "
            f"apt_seq={c.rule['apt_seq']} ratio={c.ratio} "
            f"median_sale={c.median_sale} median_jeonse={c.median_jeonse}"
        )
        logger.info(candidate_log)

        if dry_run:
            logger.info("[DRY-RUN] would send: %s", msg.replace("\n", " | "))
            continue

        sent, failed = _deliver(client, bot_token, chat_id, msg, rule_id=c.rule_id,
                                dedup_key=c.dedup_key, alert_type=c.alert_type, label="전세가율")
        sent_count += sent
        failed_count += failed

    return sent_count, failed_count


def refresh_materialized_views(client) -> None:
    """대시보드용 MV 새로고침. PostgreSQL 직접 실행이 어려우므로 SQL 한 번에."""
    try:
        # Supabase에 저장된 wrapper RPC가 없으면 그냥 무시 (대시보드만 영향)
        client.rpc("refresh_monthly_stats").execute()
    except Exception as e:
        logger.warning("MV refresh 실패 (대시보드만 영향): %s", e)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="알림 발송 X, 후보만 로그")
    parser.add_argument("--backfill-months", type=int, default=2,
                        help="N개월 fetch (기본 2: 이번달 + 직전달)")
    parser.add_argument("--skip-fetch", action="store_true",
                        help="API fetch 생략 — 신규 거래가 없어 전세가율만 평가된다. --dry-run과 함께 쓸 것(디버그용)")
    args = parser.parse_args()

    setup_logging()
    log_egress_ip()

    here = Path(__file__).parent
    if (here / ".env").exists():
        load_dotenv(here / ".env")

    service_key = os.environ.get("MOLIT_SERVICE_KEY", "").strip()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()

    missing = [k for k, v in [
        ("MOLIT_SERVICE_KEY", service_key),
        ("TELEGRAM_BOT_TOKEN", bot_token),
        ("TELEGRAM_CHAT_ID", chat_id),
        ("SUPABASE_URL", supabase_url),
        ("SUPABASE_SERVICE_ROLE_KEY", supabase_key),
    ] if not v]
    if missing:
        logger.error("필수 환경변수 누락: %s", missing)
        return 2

    client = get_client(supabase_url, supabase_key)
    run_started_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    today_iso = datetime.now(KST).date().isoformat()

    new_sales: list[dict] = []
    new_rents: list[dict] = []
    sales: list[dict] = []
    rents: list[dict] = []
    aborted = False
    fetch_failures: list[str] = []

    # 저장 전에 읽는다 — 저장 뒤 여기서 죽으면 재실행해도 그 거래는 신규가 아니라 알림이 영영 빠진다.
    rules = load_alert_rules(client)
    logger.info("활성 알림 룰: %d개", len(rules))

    if not args.skip_fetch:
        # 구 단위 점진 저장: fetch 직후 신규 식별(upsert 전!) → upsert. 중간에 서킷
        # 브레이커로 끊겨도 받은 만큼은 이미 DB에 들어가 있다.
        def persist(table: str, records: list[dict]) -> None:
            target = new_sales if table == "sale_records" else new_rents
            # 신규 식별은 read-only라 dry-run에서도 수행(후보 평가·로그에 필요).
            # 실제 쓰기(upsert)만 dry-run에서 스킵 → backfill --dry-run과 동일 시맨틱.
            new = find_new_records(client, table, records)
            if not args.dry_run:
                upsert_records(client, table, records)
            # 집계는 저장 성공 뒤에 — 저장 실패한 배치는 다음 실행에 다시 신규로 와서 그때 알린다.
            target.extend(new)

        logger.info("데이터 수집 시작 (직전 %d개월, %d개 구)", args.backfill_months, len(DISTRICT_LAWD_CDS))
        sales, rents, aborted, fetch_failures = collect_records(
            service_key, args.backfill_months, persist=persist)
        logger.info("수집 완료: 매매 %d건, 전월세 %d건", len(sales), len(rents))
        logger.info("DB 신규: 매매 %d건, 전월세 %d건", len(new_sales), len(new_rents))
        if aborted:
            logger.warning(
                "수집 실패로 일부 구만 수집하고 조기 종료했습니다 "
                "(API 서버 장애 / 러너 네트워크 차단 둘 다 가능 — 위 egress IP 로그 참고)")
        if fetch_failures:
            logger.warning("일부 수집 실패 %d건: %s", len(fetch_failures), ", ".join(fetch_failures))

    failed_stages: list[str] = []

    def attempt(stage: str, fn, *fn_args, default):
        # 새 거래는 이미 DB에 저장돼 다음 실행에 다시 오지 않는다 — 어느 단계가 죽어도 요약(🔴 줄 포함)은 보낸다.
        try:
            return fn(*fn_args)
        except Exception:
            logger.exception("%s 단계 실패", stage)
            failed_stages.append(stage)
            return default

    def guarded(stage: str, fn, *fn_args) -> int:
        sent, failed = attempt(stage, fn, *fn_args, default=(0, 0))
        if failed:
            failed_stages.append(f"{stage} 발송 {failed}건")
        return sent

    price_sent = guarded("매매가", process_price_alerts, client, bot_token, chat_id, new_sales, rules, args.dry_run)
    deals = attempt("관심단지 평가", evaluate_watched_deals, new_sales, rules,
                    partial(query_watch_reference, client), default=[])
    geupmae_sent = guarded("급매", process_geupmae_alerts, client, bot_token, chat_id, deals, args.dry_run)
    jeonse_sent = guarded("전세가율", process_jeonse_alerts, client, bot_token, chat_id, rules, today_iso,
                          args.dry_run)

    logger.info("발송 완료: price %d건, 급매 %d건, jeonse %d건 (관심단지 새 거래 %d건)",
                price_sent, geupmae_sent, jeonse_sent, len(deals))

    summary = format_summary_message(
        run_started_at=run_started_at,
        months=args.backfill_months,
        districts=len(DISTRICT_LAWD_CDS),
        sales_total=len(sales),
        sales_new=len(new_sales),
        rents_total=len(rents),
        rents_new=len(new_rents),
        rules_active=len(rules),
        price_alerts_sent=price_sent,
        jeonse_alerts_sent=jeonse_sent,
        geupmae_alerts_sent=geupmae_sent,
        watched_section=attempt("관심단지 요약", format_watched_section, deals, default=""),
        has_warning=bool(failed_stages or fetch_failures or aborted),
    )
    if fetch_failures:
        shown = ", ".join(fetch_failures[:5]) + (" 외" if len(fetch_failures) > 5 else "")
        summary = f"⚠️ 일부 수집 실패 {len(fetch_failures)}건: {shown} — Actions 로그 확인, 급하면 수동 실행(다음 예정 실행은 길면 사흘 뒤)\n\n" + summary
    if aborted:
        summary = ("⚠️ 수집 실패 — 일부 구만 수집 (조기 종료)\n"
                   "원인 미확정: API 서버 장애 또는 러너 네트워크 차단\n"
                   "데이터는 다음 성공 실행에서 UPSERT로 보정됩니다(일·월은 쉬므로 급하면 수동 실행)\n\n") + summary
    if failed_stages:
        summary = f"⚠️ 알림 단계 실패: {', '.join(failed_stages)} — Actions 로그 확인\n\n" + summary
    summary_failed = False
    if args.dry_run:
        logger.info("[DRY-RUN] would send summary: %s", summary.replace("\n", " | "))
    else:
        try:
            send_telegram(token=bot_token, chat_id=chat_id, text=summary)
        except Exception as e:
            logger.error("요약 알림 발송 실패: %s", e)
            summary_failed = True

    if not args.dry_run:
        refresh_materialized_views(client)

    # 요약은 유일한 하트비트 — 텔레그램이 고장 나면 Actions 실패 메일로라도 알린다.
    return 1 if summary_failed else 0


if __name__ == "__main__":
    sys.exit(main())
