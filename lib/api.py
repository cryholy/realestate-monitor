"""국토교통부 실거래가 API 클라이언트 (매매 + 전월세)."""
import hashlib
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from datetime import date
from typing import Optional

import requests

from lib.matcher import compute_size_label

logger = logging.getLogger(__name__)

# serviceKey 값(인코딩/비인코딩 모두)을 로그·예외에서 마스킹. GH secret 마스킹은
# %2B/%2F/%3D로 인코딩된 키를 놓치므로 파이썬 레벨에서 직접 제거한다.
_SERVICE_KEY_RE = re.compile(r"(serviceKey(?:=|%3D))[^&\s'\"()]*", re.IGNORECASE)


def _mask_service_key(text: str) -> str:
    return _SERVICE_KEY_RE.sub(r"\1[REDACTED]", text)


SALE_ENDPOINT = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
RENT_ENDPOINT = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"

API_TIMEOUT = 15
# 4회→3회 시도로 축소. 최장 10초 백오프 꼬리를 제거해 fetch 1건당 최악 소요를
# 74초→52초로 낮춘다(서킷 브레이커와 함께 cron 타임아웃 취소를 방지). read timeout(15s)은
# '느리지만 동작하는' 정부 API를 끊지 않도록 유지.
API_RETRY_BACKOFFS = [2, 5]


def _text(item: ET.Element, tag: str) -> str:
    el = item.find(tag)
    return el.text.strip() if el is not None and el.text else ""


def _int_or_none(s: str) -> Optional[int]:
    s = s.replace(",", "").replace(" ", "")
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _float_or_none(s: str) -> Optional[float]:
    """비수치 excluUseAr('-' 등) 1건이 parse_xml 컴프리헨션 전체를 ValueError로
    드롭시키지 않도록, 다른 숫자 필드와 동일하게 안전 파싱한다."""
    s = s.replace(",", "").replace(" ", "")
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _ymd_or_none(year: str, month: str, day: str) -> Optional[str]:
    """y/m/d 문자열 → 'YYYY-MM-DD' 또는 None (달력상 실재하는 날짜만 통과).

    date()가 2026-02-30·2026-04-31 등 Postgres `date` 컬럼이 거부할 무효 날짜를
    걸러낸다. deal_date·contract_date·cancel_date·register_date 네 컬럼이 모두
    이 지점을 경유하므로 여기 한 곳만 막으면 전 date 컬럼이 방어된다.
    """
    try:
        y, m, d = int(year), int(month), int(day)
        if not (1900 <= y <= 2100):
            return None
        return date(y, m, d).isoformat()
    except (ValueError, TypeError):
        return None


def _yyyymmdd_or_none(s: str) -> Optional[str]:
    """8자리 YYYYMMDD 문자열 → 'YYYY-MM-DD' 또는 None."""
    if not s or len(s) != 8 or not s.isdigit():
        return None
    return _ymd_or_none(s[:4], s[4:6], s[6:8])


def _parse_sale_item(item: ET.Element) -> dict:
    deal_date = _ymd_or_none(
        _text(item, "dealYear"),
        _text(item, "dealMonth"),
        _text(item, "dealDay"),
    )

    cancel_date = _yyyymmdd_or_none(_text(item, "cdealDay"))
    register_date = _yyyymmdd_or_none(_text(item, "rgstDate"))

    road_bonbun = _text(item, "roadNmBonbun").lstrip("0") or "0"
    road_bubun = _text(item, "roadNmBubun").lstrip("0")
    road_nm = _text(item, "roadNm")
    if road_nm:
        road_address = f"{road_nm} {road_bonbun}"
        if road_bubun:
            road_address += f"-{road_bubun}"
    else:
        road_address = None

    area = _float_or_none(_text(item, "excluUseAr")) or 0.0

    return {
        "apt_seq":         _text(item, "aptSeq"),
        "apt_name":        _text(item, "aptNm"),
        "umd_nm":          _text(item, "umdNm"),
        "umd_cd":          _text(item, "umdCd") or None,
        "sgg_cd":          _text(item, "sggCd"),
        "jibun":           _text(item, "jibun") or None,
        "road_address":    road_address,
        "deal_date":       deal_date,
        "price_만원":       _int_or_none(_text(item, "dealAmount")) or 0,
        "area":            area,
        "size_label":      compute_size_label(area),
        "floor":           _int_or_none(_text(item, "floor")),
        "build_year":      _int_or_none(_text(item, "buildYear")),
        "dealing_type":    _text(item, "dealingGbn") or None,
        "buyer_type":      _text(item, "buyerGbn") or None,
        "seller_type":     _text(item, "slerGbn") or None,
        "agent_sgg_name":  _text(item, "estateAgentSggNm") or None,
        "is_land_lease":   _text(item, "landLeaseholdGbn") == "Y",
        "cancel_date":     cancel_date,
        "cancel_type":     _text(item, "cdealType") or None,
        "register_date":   register_date,
    }


def _parse_rent_item(item: ET.Element) -> dict:
    contract_date = _ymd_or_none(
        _text(item, "dealYear"),
        _text(item, "dealMonth"),
        _text(item, "dealDay"),
    )
    area = _float_or_none(_text(item, "excluUseAr")) or 0.0

    return {
        "apt_seq":              _text(item, "aptSeq"),
        "apt_name":             _text(item, "aptNm"),
        "umd_nm":               _text(item, "umdNm"),
        "sgg_cd":               _text(item, "sggCd"),
        "contract_date":        contract_date,
        "deposit_만원":          _int_or_none(_text(item, "deposit")) or 0,
        "monthly_rent_만원":     _int_or_none(_text(item, "monthlyRent")) or 0,
        "area":                 area,
        "size_label":           compute_size_label(area),
        "floor":                _int_or_none(_text(item, "floor")),
        "build_year":           _int_or_none(_text(item, "buildYear")),
        "contract_type":        _text(item, "contractType") or None,
        "contract_term":        _text(item, "contractTerm") or None,
        "pre_deposit_만원":      _int_or_none(_text(item, "preDeposit")),
        "pre_monthly_rent_만원": _int_or_none(_text(item, "preMonthlyRent")),
        "used_renewal_right":   _text(item, "useRRRight") == "사용",
    }


def parse_xml(xml_text: str, kind: str) -> list[dict]:
    """국토부 API 응답 파싱 → 저장 가능한 record만.

    kind: 'sale' | 'rent'

    오류 응답:
    - 게이트웨이 에러 (returnReasonCode) → RuntimeError
    - 서비스 에러 (resultCode != 0) → RuntimeError
    - XML parse 실패 → ValueError
    """
    return _parse_page(xml_text, kind)[0]


def _is_storable(r: dict, kind: str) -> bool:
    # 날짜는 NOT NULL, 가격·면적 0은 결측 fallback이라 중위값·면적 그룹을 오염시킨다.
    if kind == "sale":
        return bool(r["deal_date"]) and r["price_만원"] > 0 and r["area"] > 0
    return bool(r["contract_date"]) and r["area"] > 0 and (r["deposit_만원"] > 0 or r["monthly_rent_만원"] > 0)


def _parse_page(xml_text: str, kind: str) -> tuple[list[dict], int, Optional[int]]:
    """(저장 가능한 record, 응답 item 수, totalCount). item 수는 걸러내기 전 값이다."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise ValueError(f"XML 파싱 실패: {e}") from e

    reason_el = root.find(".//returnReasonCode")
    if reason_el is not None and reason_el.text:
        auth = root.findtext(".//returnAuthMsg") or ""
        err = root.findtext(".//errMsg") or ""
        msg = auth.strip() or err.strip()
        raise RuntimeError(f"API 게이트웨이 오류 reasonCode={reason_el.text.strip()} ({msg})")

    code_el = root.find(".//resultCode")
    if code_el is not None and code_el.text:
        code = code_el.text.strip()
        if code.lstrip("0") != "":
            msg = (root.findtext(".//resultMsg") or "").strip()
            raise RuntimeError(f"API 오류 resultCode={code} ({msg})")

    if kind == "sale":
        parser = _parse_sale_item
    elif kind == "rent":
        parser = _parse_rent_item
    else:
        raise ValueError(f"알 수 없는 kind: {kind}")

    items = root.findall(".//item")
    records = [r for r in (parser(item) for item in items) if _is_storable(r, kind)]
    if len(records) < len(items):
        logger.warning("%s 응답 %d건 중 %d건 제외(날짜·가격·면적 결측)", kind, len(items), len(items) - len(records))
    total = _int_or_none(root.findtext(".//totalCount") or "")
    return records, len(items), total


def make_record_id(record: dict, kind: str) -> str:
    """record의 결정적 sha1 ID. UPSERT의 PK로 사용."""
    if kind == "sale":
        key = "|".join([
            "sale",
            record["apt_seq"] or "",
            record["deal_date"] or "",
            str(record.get("floor") or 0),
            str(record["price_만원"]),
            f"{record['area']:.2f}",
        ])
    elif kind == "rent":
        key = "|".join([
            "rent",
            record["apt_seq"] or "",
            record["contract_date"] or "",
            str(record.get("floor") or 0),
            str(record["deposit_만원"]),
            str(record["monthly_rent_만원"]),
            f"{record['area']:.2f}",
        ])
    else:
        raise ValueError(f"알 수 없는 kind: {kind}")
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def _http_get(url: str, params: dict) -> str:
    delays = [0] + API_RETRY_BACKOFFS
    last_exc = None
    for attempt, delay in enumerate(delays, start=1):
        if delay:
            time.sleep(delay)
        started = time.monotonic()
        try:
            resp = requests.get(url, params=params, timeout=API_TIMEOUT)
            resp.raise_for_status()
            return resp.text
        except requests.RequestException as e:
            last_exc = e
            # 최종 오류엔 마지막 예외만 남아, 앞선 시도가 멈춤인지 끊김인지 보려면 시도마다 남겨야 한다.
            logger.warning(
                "API 시도 %d/%d 실패 %s lawd=%s ymd=%s page=%s %.1f초 %s: %s",
                attempt, len(delays), url.rsplit("/", 1)[-1], params.get("LAWD_CD"), params.get("DEAL_YMD"), params.get("pageNo"),
                time.monotonic() - started, type(e).__name__, _mask_service_key(str(e)))
    raise RuntimeError(_mask_service_key(f"API 호출 실패 ({len(delays)}회 시도): {url} — {last_exc}"))


PAGE_SIZE = 1000


def _fetch_all_pages(url: str, *, lawd_cd: str, ymd: str, service_key: str, kind: str) -> list[dict]:
    """totalCount까지 페이지를 이어 받는다. 받은 item 수가 totalCount와 다르면 RuntimeError."""
    records: list[dict] = []
    fetched, page = 0, 1
    while True:
        params = {"serviceKey": service_key, "LAWD_CD": lawd_cd, "DEAL_YMD": ymd,
                  "numOfRows": PAGE_SIZE, "pageNo": page}
        page_records, n_items, total = _parse_page(_http_get(url, params), kind)
        if n_items and not page_records:
            # 건수 대조는 걸러내기 전 item 수라 통과한다 — 전부 걸러졌으면 필드 이름이 바뀐 것이다.
            raise RuntimeError(f"응답 item {n_items}건이 전부 저장 불가 lawd={lawd_cd} ymd={ymd} — 필드 변경 의심")
        records.extend(page_records)
        fetched += n_items
        if total is None or fetched >= total or n_items == 0:
            break
        page += 1
    if total is not None and fetched != total:
        raise RuntimeError(f"페이지 수집 불일치 lawd={lawd_cd} ymd={ymd}: 받은 {fetched}건 ≠ totalCount {total}")
    return records


def fetch_sales(*, lawd_cd: str, ymd: str, service_key: str) -> list[dict]:
    return _fetch_all_pages(SALE_ENDPOINT, lawd_cd=lawd_cd, ymd=ymd, service_key=service_key, kind="sale")


def fetch_rents(*, lawd_cd: str, ymd: str, service_key: str) -> list[dict]:
    return _fetch_all_pages(RENT_ENDPOINT, lawd_cd=lawd_cd, ymd=ymd, service_key=service_key, kind="rent")
