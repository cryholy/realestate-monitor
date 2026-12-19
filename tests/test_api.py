import urllib.parse
from unittest.mock import patch

import pytest
import requests

from lib.api import (
    parse_xml,
    fetch_sales,
    fetch_rents,
    make_record_id,
    _http_get,
    _mask_service_key,
    API_RETRY_BACKOFFS,
)


@patch("lib.api.time.sleep", lambda *_: None)
@patch("lib.api.requests.get")
def test_http_get_retries_bounded_then_raises(mock_get):
    """API가 계속 죽으면 (백오프 수 + 1)회만 시도하고 RuntimeError를 던진다.

    cron 타임아웃의 근본 원인이 '재시도 누적 시간'이므로 시도 횟수를 잠근다.
    """
    mock_get.side_effect = requests.exceptions.ReadTimeout("timed out")

    with pytest.raises(RuntimeError) as exc:
        _http_get("https://example.com", {"a": 1})

    attempts = len(API_RETRY_BACKOFFS) + 1
    assert mock_get.call_count == attempts
    assert f"{attempts}회 시도" in str(exc.value)


def test_parse_xml_sale(sale_xml):
    records = parse_xml(sale_xml, kind="sale")

    assert len(records) == 2

    r0 = records[0]
    assert r0["apt_seq"] == "11000-0001"
    assert r0["apt_name"] == "예시단지A"
    assert r0["umd_nm"] == "가락동"
    assert r0["sgg_cd"] == "11710"
    assert r0["umd_cd"] == "11500"
    assert r0["price_만원"] == 198000
    assert r0["area"] == 84.92
    assert r0["size_label"] == "84"
    assert r0["floor"] == 15
    assert r0["build_year"] == 2018
    assert r0["deal_date"] == "2026-04-28"
    assert r0["dealing_type"] == "중개거래"
    assert r0["buyer_type"] == "개인"
    assert r0["seller_type"] == "개인"
    assert r0["agent_sgg_name"] == "서울 송파구"
    assert r0["is_land_lease"] is False
    assert r0["cancel_date"] is None
    assert r0["road_address"] == "송파대로 345"

    r1 = records[1]
    assert r1["price_만원"] == 175000
    assert r1["size_label"] == "59"
    assert r1["dealing_type"] == "직거래"
    assert r1["buyer_type"] == "법인"


def test_parse_xml_rent(rent_xml):
    records = parse_xml(rent_xml, kind="rent")

    assert len(records) == 3

    r0 = records[0]
    assert r0["apt_seq"] == "11000-0001"
    assert r0["deposit_만원"] == 125000
    assert r0["monthly_rent_만원"] == 0
    assert r0["contract_date"] == "2026-03-15"
    assert r0["contract_type"] == "신규"
    assert r0["contract_term"] == "202504~202704"
    assert r0["pre_deposit_만원"] is None
    assert r0["used_renewal_right"] is False

    r1 = records[1]
    assert r1["contract_type"] == "갱신"
    assert r1["pre_deposit_만원"] == 120000
    assert r1["used_renewal_right"] is True

    r2 = records[2]
    assert r2["monthly_rent_만원"] == 200


def test_ymd_rejects_invalid_calendar_dates():
    """달력상 없는 날짜(2026-02-30·2026-04-31)는 None → Postgres date 거부(INSERT 크래시) 방어.

    deal_date뿐 아니라 cancel_date/register_date도 _yyyymmdd_or_none 경유로 같은 게이트를 탄다.
    """
    from lib.api import _ymd_or_none, _yyyymmdd_or_none

    assert _ymd_or_none("2026", "02", "30") is None
    assert _ymd_or_none("2026", "04", "31") is None
    assert _ymd_or_none("2026", "13", "01") is None
    assert _ymd_or_none("2026", "02", "28") == "2026-02-28"   # 실재하는 날짜는 통과
    assert _ymd_or_none("2024", "02", "29") == "2024-02-29"   # 윤년
    assert _yyyymmdd_or_none("20260230") is None              # cancel/register 경로
    assert _yyyymmdd_or_none("20260610") == "2026-06-10"


def test_parse_xml_sale_drops_invalid_deal_date():
    """무효 달력 날짜 record는 parse_xml에서 필터링돼 DB로 넘어가지 않는다."""
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<response><header><resultCode>00</resultCode></header><body><items>
  <item><aptSeq>11000-0001</aptSeq><sggCd>11710</sggCd><excluUseAr>84.9</excluUseAr>
        <dealYear>2026</dealYear><dealMonth>2</dealMonth><dealDay>30</dealDay>
        <dealAmount>198,000</dealAmount></item>
</items></body></response>"""
    assert parse_xml(xml, kind="sale") == []


def test_parse_xml_invalid_xml():
    with pytest.raises(ValueError, match="XML"):
        parse_xml("not xml", kind="sale")


def test_parse_xml_gateway_error(error_xml):
    with pytest.raises(RuntimeError, match="게이트웨이"):
        parse_xml(error_xml, kind="sale")


def test_parse_xml_service_error():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<response><header><resultCode>22</resultCode><resultMsg>LIMIT</resultMsg></header><body><items></items></body></response>"""
    with pytest.raises(RuntimeError, match="resultCode=22"):
        parse_xml(xml, kind="sale")


def test_make_record_id_deterministic():
    rec = {
        "apt_seq": "11000-0001",
        "deal_date": "2026-04-28",
        "floor": 15,
        "price_만원": 198000,
        "area": 84.92,
    }
    h1 = make_record_id(rec, kind="sale")
    h2 = make_record_id(rec, kind="sale")
    assert h1 == h2
    assert len(h1) == 40   # sha1 hex


def test_make_record_id_differs_by_kind():
    rec = {
        "apt_seq": "11000-0001",
        "deal_date": "2026-04-28",
        "contract_date": "2026-04-28",
        "floor": 15,
        "price_만원": 198000,
        "deposit_만원": 198000,
        "monthly_rent_만원": 0,
        "area": 84.92,
    }
    sale_id = make_record_id(rec, kind="sale")
    rent_id = make_record_id(rec, kind="rent")
    assert sale_id != rent_id


@patch("lib.api._http_get")
def test_fetch_sales_calls_endpoint(mock_get, sale_xml):
    mock_get.return_value = sale_xml
    records = fetch_sales(lawd_cd="11710", ymd="202604", service_key="DUMMY")

    assert mock_get.call_count == 1
    args, _ = mock_get.call_args
    url, params = args[0], args[1]
    assert "getRTMSDataSvcAptTradeDev" in url
    assert params["LAWD_CD"] == "11710"
    assert params["DEAL_YMD"] == "202604"
    assert params["serviceKey"] == "DUMMY"
    assert len(records) == 2


@patch("lib.api._http_get")
def test_fetch_rents_calls_endpoint(mock_get, rent_xml):
    mock_get.return_value = rent_xml
    records = fetch_rents(lawd_cd="11710", ymd="202603", service_key="DUMMY")

    args, _ = mock_get.call_args
    url = args[0]
    assert "getRTMSDataSvcAptRent" in url
    assert len(records) == 3


def _item(price="100,000", area="84.97", floor=1):
    return (f"<item><aptSeq>A</aptSeq><dealYear>2026</dealYear><dealMonth>12</dealMonth><dealDay>1</dealDay>"
            f"<dealAmount>{price}</dealAmount><excluUseAr>{area}</excluUseAr><floor>{floor}</floor></item>")


def _xml(items, total):
    return ("<response><header><resultCode>000</resultCode></header><body><items>"
            + "".join(items) + f"</items><totalCount>{total}</totalCount></body></response>")


@patch("lib.api._http_get")
def test_fetch_follows_pages_up_to_total_count(mock_get):
    # 한 구·한 달이 1,000건을 넘으면 2페이지부터가 조용히 버려졌다(강남 전월세 월 1,800건).
    mock_get.side_effect = lambda url, params: _xml(
        [_item(floor=i) for i in range(1000 if params["pageNo"] == 1 else 500)], 1500)

    records = fetch_sales(lawd_cd="11680", ymd="202612", service_key="K")

    assert len(records) == 1500
    assert [c.args[1]["pageNo"] for c in mock_get.call_args_list] == [1, 2]


@patch("lib.api._http_get")
def test_fetch_raises_when_pages_fall_short_of_total(mock_get):
    mock_get.side_effect = lambda url, params: _xml(
        [_item(floor=i) for i in range(3 if params["pageNo"] == 1 else 0)], 5)

    with pytest.raises(RuntimeError, match="totalCount"):
        fetch_sales(lawd_cd="11680", ymd="202612", service_key="K")


def test_parse_drops_records_without_price_or_valid_area():
    # 값이 비어 0으로 저장되면 정상매물 중위값을 끌어내리고 '0㎡' 비교 그룹을 만든다.
    items = [_item(), _item(price=""), _item(area="NaN"), _item(area="1e999"), _item(area="-")]

    assert len(parse_xml(_xml(items, 5), kind="sale")) == 1


@patch("lib.api._http_get")
def test_fetch_counts_dropped_items_toward_total(mock_get):
    mock_get.return_value = _xml([_item(), _item(price="")], 2)

    assert len(fetch_sales(lawd_cd="11680", ymd="202612", service_key="K")) == 1


@patch("lib.api._http_get")
def test_fetch_raises_when_every_item_is_unstorable(mock_get):
    # 필드 이름이 바뀌면 전 item이 걸러져 '0건 성공'이 된다 — 건수 대조로는 안 잡혀 따로 막는다.
    mock_get.return_value = _xml([_item(price="") for _ in range(3)], 3)

    with pytest.raises(RuntimeError, match="저장 불가"):
        fetch_sales(lawd_cd="11680", ymd="202612", service_key="K")


def test_parse_rent_drops_records_without_area_or_amount():
    def rent(deposit, rent_, area):
        return (f"<item><aptSeq>A</aptSeq><dealYear>2026</dealYear><dealMonth>12</dealMonth><dealDay>1</dealDay>"
                f"<deposit>{deposit}</deposit><monthlyRent>{rent_}</monthlyRent><excluUseAr>{area}</excluUseAr></item>")
    items = [rent("50,000", "0", "84.9"), rent("0", "150", "59.9"), rent("", "0", "84.9"), rent("50,000", "0", "-")]

    assert len(parse_xml(_xml(items, 4), kind="rent")) == 2


@patch("lib.api.time.sleep", lambda *_: None)
@patch("lib.api.requests.get")
def test_http_get_logs_each_failed_attempt_without_service_key(mock_get, caplog):
    # 재시도가 대부분 살려서 실행은 '성공'인데 수집이 1분→9분으로 는 것을 아무도 몰랐다 — 시도마다 남긴다.
    key = "Ab+cD/eF=="   # requests는 예외 문구에 퍼센트 인코딩된 키를 넣는다 — 원문 치환만으로는 못 가린다
    params = {"serviceKey": key, "LAWD_CD": "41135", "DEAL_YMD": "202611", "pageNo": 2}
    encoded_url = "https://example.com/getRTMSDataSvcAptRent?" + urllib.parse.urlencode(params)
    ok = type("R", (), {"text": "<ok/>", "raise_for_status": lambda self: None})()
    mock_get.side_effect = [
        requests.exceptions.ReadTimeout("Read timed out. (read timeout=15)"),
        requests.exceptions.ConnectionError(f"Max retries exceeded with url: {encoded_url}"),
        ok,
    ]

    with caplog.at_level("WARNING", logger="lib.api"):
        assert _http_get("https://example.com/getRTMSDataSvcAptRent", params) == "<ok/>"

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2
    assert "1/3" in warnings[0] and "ReadTimeout" in warnings[0]
    assert "2/3" in warnings[1] and "ConnectionError" in warnings[1]
    assert all("getRTMSDataSvcAptRent" in w and "lawd=41135" in w and "ymd=202611" in w and "page=2" in w
               for w in warnings)
    assert key not in caplog.text and urllib.parse.quote_plus(key) not in caplog.text


@patch("lib.api.time.sleep")
@patch("lib.api.requests.get")
def test_http_get_logs_last_attempt_with_elapsed_and_cause(mock_get, _sleep, caplog):
    mock_get.side_effect = requests.exceptions.ConnectionError(
        "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))")

    with caplog.at_level("WARNING", logger="lib.api"), pytest.raises(RuntimeError):
        _http_get("https://example.com/getRTMSDataSvcAptTradeDev",
                  {"serviceKey": "k", "LAWD_CD": "11680", "DEAL_YMD": "202612", "pageNo": 1})

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 3
    assert "3/3" in warnings[-1] and "초" in warnings[-1] and "Remote end closed" in warnings[-1]


def test_mask_service_key_covers_url_nested_in_another_query():
    # 리다이렉트 오류 문구처럼 원 URL이 다른 URL 쿼리에 인코딩돼 들어가면 'serviceKey%3D' 형태가 된다.
    text = "for url: https://x/err?returnUrl=https%3A%2F%2Fapis%2Fy%3FserviceKey%3DAb%252BcD%253D%26LAWD_CD%3D1"
    assert "Ab%252BcD" not in _mask_service_key(text)
