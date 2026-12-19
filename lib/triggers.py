"""edge 트리거 판정 — 가격 임계값 + 전세가율 임계값 + 관심단지 새 거래(급매)."""
import logging
from dataclasses import dataclass
from datetime import date
from typing import Callable

from lib.matcher import match_alert_rules

logger = logging.getLogger(__name__)

# 급매선은 rem-trend·2026-07 backtest와 같은 −8%. 정수 비교로 경계(정확히 −8%)를 포함한다.
GEUPMAE_PCT = 92
HIGH_PCT = 103
MIN_REF_SAMPLES = 3
GAP_DAYS = 90


@dataclass
class PriceCandidate:
    rule_id: str
    rule: dict
    record: dict
    dedup_key: str          # 'sale:<record.id>'
    alert_type: str = "price_threshold"


@dataclass
class JeonseCandidate:
    rule_id: str
    rule: dict
    dedup_key: str          # 'jeonse:YYYY-MM'
    ratio: float
    median_sale: int
    median_jeonse: int
    sample_count_sale: int
    sample_count_jeonse: int
    alert_type: str = "jeonse_ratio"


def evaluate_price_threshold(
    new_sale_records: list[dict],
    rules: list[dict],
) -> list[PriceCandidate]:
    """신규 매매 거래 × 룰 → 가격 임계값 도달 후보 리스트.

    매칭: rule.apt_seq == record.apt_seq AND rule.size_label IN (record.size_label, 'any')
    트리거: rule.max_price_만원 is not None AND record.price_만원 < rule.max_price_만원
    """
    candidates: list[PriceCandidate] = []
    for record in new_sale_records:
        # price<=0(파싱 실패 fallback)은 하류 ZeroDivision을 유발하고, 취소거래는
        # 인위적 저가라 매수 알림을 오발송하므로 후보에서 제외한다.
        # 취소 신호는 cancel_type='O'로 판정한다. cancel_date는 MOLIT cdealDay 형식이
        # 8자리 YYYYMMDD가 아니라 항상 null이므로 신뢰할 수 없다(DB 347건 검증).
        if record.get("price_만원", 0) <= 0:
            continue
        if record.get("cancel_type") == "O":
            continue
        matching_rules = match_alert_rules(record, rules)
        for rule in matching_rules:
            if rule.get("max_price_만원") is None:
                continue
            if record["price_만원"] >= rule["max_price_만원"]:
                continue
            candidates.append(PriceCandidate(
                rule_id=rule["id"],
                rule=rule,
                record=record,
                dedup_key=f"sale:{record['id']}",
            ))
    return candidates


def evaluate_jeonse_ratio(
    *,
    rules: list[dict],
    median_sale_fn: Callable,
    median_jeonse_fn: Callable,
    today: str,
    min_samples: int = 5,
    lookback_days: int = 90,
) -> list[JeonseCandidate]:
    """alert_rules 중 min_jeonse_ratio 설정된 룰을 평가 (size_label 'any' 룰은 제외).

    각 룰마다:
    - median_sale_fn / median_jeonse_fn 호출 → (median 값, 표본 수) 튜플
    - 표본 < min_samples면 skip
    - 전세가율 = median_jeonse / median_sale
    - 임계값 미달이면 skip
    - 그 외에는 후보 생성 (dedup_key = 'jeonse:YYYY-MM')

    호출자(collector.py)는 `partial(query_median_*, client)`로 client를 미리 주입.
    """
    month_key = today[:7]
    candidates: list[JeonseCandidate] = []

    for rule in rules:
        if rule.get("min_jeonse_ratio") is None:
            continue
        if not rule.get("enabled", True):
            continue
        # 'any'는 단지 전 평형을 한 중위값으로 묶어 매매·전세의 평형 구성이 다르면 비율이 무의미하다.
        if rule["size_label"] == "any":
            continue

        median_sale, n_sale = median_sale_fn(
            apt_seq=rule["apt_seq"], size_label=rule["size_label"], days=lookback_days,
        )
        median_jeonse, n_jeonse = median_jeonse_fn(
            apt_seq=rule["apt_seq"], size_label=rule["size_label"], days=lookback_days,
        )

        if n_sale < min_samples or n_jeonse < min_samples:
            continue
        if not median_sale or median_jeonse is None:
            continue

        # 반올림 전 참값으로 임계 비교(경계 false positive 방지). round는 표시용으로만.
        ratio_raw = median_jeonse / median_sale
        if ratio_raw < rule["min_jeonse_ratio"]:
            continue

        candidates.append(JeonseCandidate(
            rule_id=rule["id"], rule=rule,
            dedup_key=f"jeonse:{month_key}",
            ratio=round(ratio_raw, 4),
            median_sale=median_sale,
            median_jeonse=median_jeonse,
            sample_count_sale=n_sale,
            sample_count_jeonse=n_jeonse,
        ))

    return candidates


@dataclass
class WatchedDeal:
    rule: dict
    record: dict
    ref_price: int | None
    ref_n: int
    ref_window: int | None   # 180 | 365 | None
    dev_pct: float | None    # 표시용(소수 1자리). 판정은 정수 비교로 따로 한다
    gap_days: int | None
    last_deal_date: str | None
    normal: bool             # 3층 이상 + 중개거래
    label: str               # 'geupmae' | 'high' | 'avg' | 'noref'
    dedup_key: str           # 'geupmae:<record.id>'
    ref_failed: bool = False
    alert_type: str = "geupmae"


def pick_reference(stats: dict) -> tuple[int | None, int, int | None]:
    """(기준가, 표본, 창일수). 180일 표본이 모자라면 365일로 넓히고, 그래도 모자라면 기준 없음."""
    n_180 = stats.get("n_180") or 0
    if n_180 >= MIN_REF_SAMPLES:
        return stats["med_180"], n_180, 180
    n_365 = stats.get("n_365") or 0
    if n_365 >= MIN_REF_SAMPLES:
        return stats["med_365"], n_365, 365
    return None, n_365, None


def evaluate_watched_deals(
    new_sale_records: list[dict],
    rules: list[dict],
    reference_fn: Callable,
) -> list[WatchedDeal]:
    """신규 매매 중 관심단지 거래를 자기 시세와 비교해 라벨을 붙인다.

    거래당 룰 1개만 쓴다(한 거래 = 요약 한 줄·급매 1통). 평형 지정 룰이 `any`보다 우선.
    저층·직거래는 기준가 오염 거래라 편차만 보여 주고 급매·고가 라벨은 붙이지 않는다.
    """
    deals: list[WatchedDeal] = []
    for record in new_sale_records:
        if record.get("price_만원", 0) <= 0 or record.get("cancel_type") == "O":
            continue
        if not record.get("deal_date") or record.get("area") is None:
            continue
        matched = match_alert_rules(record, rules)
        if not matched:
            continue

        ref_failed = False
        try:
            stats = reference_fn(apt_seq=record["apt_seq"], size_label=record["size_label"],
                                 area=record["area"], before=record["deal_date"])
        except Exception as e:
            # 신규 거래는 다음 실행에 다시 '신규'로 오지 않으므로 기준만 비우고 줄은 남긴다.
            logger.warning("기준 시세 조회 실패 apt_seq=%s id=%s: %s", record["apt_seq"], record.get("id"), e)
            stats, ref_failed = {}, True

        ref, n, window = pick_reference(stats)
        # 룰 조회 순서는 보장되지 않는다 — 재평가 때 같은 룰(=같은 dedup 키)을 고르도록 평형 지정 룰·id 순으로 고정.
        rule = min(matched, key=lambda r: (r.get("size_label") == "any", str(r["id"])))
        price = record["price_만원"]
        normal = (record.get("floor") or 0) >= 3 and record.get("dealing_type") == "중개거래"
        last = str(stats["last_deal_date"]) if stats.get("last_deal_date") else None
        gap = (date.fromisoformat(record["deal_date"]) - date.fromisoformat(last)).days if last else None

        if ref is None:
            label = "noref"
        elif not normal:
            label = "avg"
        elif price * 100 <= ref * GEUPMAE_PCT:
            label = "geupmae"
        elif price * 100 >= ref * HIGH_PCT:
            label = "high"
        else:
            label = "avg"
        # 반올림하면 −7.96%가 '−8.0%'로 보이는데 라벨은 ⚪ — 0 쪽으로 잘라 표시가 판정을 넘지 않게 한다.
        dev = None
        if ref:
            t = abs(price - ref) * 1000 // ref
            dev = (t if price >= ref else -t) / 10

        deals.append(WatchedDeal(
            rule=rule, record=record,
            ref_price=ref, ref_n=n, ref_window=window,
            dev_pct=dev,
            gap_days=gap, last_deal_date=last,
            normal=normal, label=label,
            dedup_key=f"geupmae:{record['id']}",
            ref_failed=ref_failed,
        ))
    return deals
