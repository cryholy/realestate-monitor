"""과거 거래 백필 — 1회성 수동 실행. 로컬 Python은 TLS 프록시에 막혀 보통 Actions(backfill.yml)로 돌린다.

사용:
  python3.11 scripts/backfill.py --months 12
  python3.11 scripts/backfill.py --months 19 --lawd 41135   # 새로 넣은 구만
  python3.11 scripts/backfill.py --months 12 --dry-run
  python3.11 scripts/backfill.py --months 8 --skip-recent 2   # 주간 재수집(recollect.yml)
"""
import argparse
import logging
import os
import sys
from pathlib import Path

# 부모 디렉토리를 path에 추가하여 lib/* 임포트 가능하게
sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

from collector import (
    DISTRICT_LAWD_CDS,
    collect_records,
    setup_logging,
)
from lib.db import get_client, upsert_records


def select_districts(lawd: str) -> list[tuple[str, str]]:
    """'41135,11680' → 그 구만, 빈 값이면 전체. 수집 대상에 없는 코드는 ValueError."""
    wanted = [c.strip() for c in lawd.split(",") if c.strip()]
    if not wanted:
        return DISTRICT_LAWD_CDS
    unknown = sorted(set(wanted) - {cd for cd, _ in DISTRICT_LAWD_CDS})
    if unknown:
        raise ValueError(f"수집 대상(DISTRICT_LAWD_CDS)에 없는 LAWD_CD: {', '.join(unknown)}")
    return [d for d in DISTRICT_LAWD_CDS if d[0] in wanted]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--months", type=int, default=12, help="백필 개월 수")
    parser.add_argument("--lawd", default="", help="대상 구 LAWD_CD, 쉼표 구분 (비우면 전체)")
    parser.add_argument("--skip-recent", type=int, default=0,
                        help="최근 N개월(이번 달 포함)은 건너뜀 — 일일 수집 창을 먼저 채워 새 거래 알림을 삼키지 않게")
    parser.add_argument("--dry-run", action="store_true", help="DB UPSERT 안 함")
    args = parser.parse_args()

    setup_logging()
    logger = logging.getLogger("backfill")

    here = Path(__file__).parent.parent
    if (here / ".env").exists():
        load_dotenv(here / ".env")

    service_key = os.environ.get("MOLIT_SERVICE_KEY", "").strip()
    if not service_key:
        logger.error("MOLIT_SERVICE_KEY 미설정")
        return 2

    client = None
    if not args.dry_run:
        url = os.environ.get("SUPABASE_URL", "").strip()
        key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        if not url or not key:
            logger.error("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY 미설정")
            return 2
        client = get_client(url, key)

    try:
        districts = select_districts(args.lawd)
    except ValueError as e:
        logger.error("%s", e)
        return 2

    def persist(table: str, records: list[dict]) -> None:
        # 구·월 단위로 바로 저장해 timeout·중간 예외에도 받은 만큼은 남긴다. 100건씩: 크게 보내면 Supabase timeout.
        for i in range(0, len(records), 100):
            upsert_records(client, table, records[i:i+100])

    logger.info("백필 시작: %d개월 × %d개 구(%s) × 매매·전세",
                args.months, len(districts), ", ".join(name for _, name in districts))
    sales, rents, aborted, failures = collect_records(
        service_key, args.months, districts=districts, persist=None if args.dry_run else persist,
        skip_recent=args.skip_recent)
    logger.info("수집: 매매 %d건, 전세 %d건", len(sales), len(rents))
    if aborted:
        logger.error("서킷 브레이커로 조기 종료 — 아래 실패 목록 밖의 구·월도 시도하지 못했다. "
                     "같은 인자로 전체를 다시 돌릴 것 (받은 만큼은 이미 UPSERT)")

    if args.dry_run:
        logger.info("[DRY-RUN] UPSERT skip — 첫 5개 매매 sample:")
        for r in sales[:5]:
            logger.info("  %s %s %s %s만원 %s㎡",
                        r.get("apt_name"), r.get("size_label"),
                        r.get("deal_date"), r.get("price_만원"), r.get("area"))

    if failures:
        # 일일 수집은 최근 2개월만 다시 받으므로 여기서 빠진 과거 월은 다시 백필하기 전까지 비어 있다.
        logger.error("백필 실패 %d건 — 이 구·월은 다시 백필해야 한다: %s", len(failures), ", ".join(failures))
        return 1
    logger.info("백필 완료: 매매 %d / 전세 %d", len(sales), len(rents))
    return 0


if __name__ == "__main__":
    sys.exit(main())
