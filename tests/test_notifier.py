from unittest.mock import patch

import pytest

from lib.notifier import (
    format_won,
    format_price_message,
    format_jeonse_message,
    format_summary_message,
    send_telegram,
)


def test_format_won_basic():
    assert format_won(198000) == "19억 8,000"
    assert format_won(200000) == "20억"
    assert format_won(7300) == "7,300"
    assert format_won(75000) == "7억 5,000"


def test_format_won_zero():
    assert format_won(0) == "0"


def test_format_price_message_includes_all_fields():
    rule = {"display_name": "예시단지A", "size_label": "84", "max_price_만원": 200000}
    record = {"price_만원": 198000, "floor": 15, "deal_date": "2026-04-28",
              "dealing_type": "중개거래"}
    msg = format_price_message(rule, record, median_jeonse=125000,
                                sample_count_jeonse=12)

    assert "예시단지A 84㎡" in msg
    assert "19억 8,000" in msg
    assert "15층" in msg
    assert "계약 2026-04-28" in msg
    assert "신고" not in msg
    assert "12억 5,000" in msg
    assert "전세가율" in msg
    assert "63" in msg


def test_format_price_message_when_no_jeonse_data():
    rule = {"display_name": "예시단지F", "size_label": "84"}
    record = {"price_만원": 195000, "floor": 10, "deal_date": "2026-04-20"}
    msg = format_price_message(rule, record, median_jeonse=None,
                                sample_count_jeonse=0)

    assert "전세 데이터 부족" in msg


def test_format_jeonse_message():
    rule = {"display_name": "예시단지A", "size_label": "84", "min_jeonse_ratio": 0.65}
    msg = format_jeonse_message(rule, ratio=0.656, median_sale=195000, median_jeonse=128000,
                                 sample_count_sale=8, sample_count_jeonse=14, month_key="2026-05")

    assert "전세가율 임계값 도달" in msg
    assert "예시단지A 84㎡" in msg
    assert "65" in msg
    assert "19억 5,000" in msg
    assert "12억 8,000" in msg
    assert "2026-05" in msg


def test_format_summary_message_contains_key_stats():
    msg = format_summary_message(
        run_started_at="2026-05-14 14:30 KST",
        months=2,
        districts=9,
        sales_total=1234,
        sales_new=56,
        rents_total=987,
        rents_new=34,
        rules_active=12,
        price_alerts_sent=2,
        jeonse_alerts_sent=1,
    )

    assert "2026-05-14 14:30 KST" in msg, "실행 시각 누락"
    # 핵심 통계가 메시지에 포함돼야 함 — 본문 작성 시 자유롭게 포맷팅하되
    # 아래 숫자들은 어떤 형태로든 들어가야 보고로서 의미가 있음.
    assert "1,234건 (신규 56건)" in msg, "매매 건수 누락"
    assert "987건 (신규 34건)" in msg, "전월세 건수 누락"
    assert "알림 룰 12개" in msg, "rules_active 누락"
    assert "매매가 임계값  2건" in msg and "전세가율 임계값  1건" in msg, "알림 건수 누락"


def test_format_summary_message_zero_alerts():
    """후보 0건이어도 발송돼야 하는 게 이 함수의 존재 이유."""
    msg = format_summary_message(
        run_started_at="2026-05-14 05:30 KST",
        months=2,
        districts=9,
        sales_total=800,
        sales_new=0,
        rents_total=600,
        rents_new=0,
        rules_active=10,
        price_alerts_sent=0,
        jeonse_alerts_sent=0,
    )
    assert isinstance(msg, str) and len(msg) > 0
    assert "특이사항 없음" in msg


@patch("lib.notifier.requests.post")
def test_send_telegram_success(mock_post):
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"ok": True}

    send_telegram(token="DUMMY_TOKEN", chat_id="12345", text="hello")

    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert "DUMMY_TOKEN" in args[0]
    assert kwargs["json"]["chat_id"] == "12345"
    assert kwargs["json"]["text"] == "hello"


@patch("lib.notifier.requests.post")
def test_send_telegram_silent_disables_notification(mock_post):
    # 밤 감시 경보는 소리 없이 남긴다(사용자 결정) — 기본은 지금처럼 소리 있음.
    mock_post.return_value.status_code = 200

    send_telegram(token="X", chat_id="1", text="hi")
    send_telegram(token="X", chat_id="1", text="hi", silent=True)

    first, second = (c.kwargs["json"] for c in mock_post.call_args_list)
    assert first["disable_notification"] is False
    assert second["disable_notification"] is True


@patch("lib.notifier.requests.post")
def test_send_telegram_failure_raises(mock_post):
    mock_post.return_value.status_code = 500
    mock_post.return_value.text = "Server Error"

    with pytest.raises(RuntimeError, match="텔레그램"):
        send_telegram(token="X", chat_id="1", text="hi")


# ── 관심단지 새 거래: 급매 메시지·요약 섹션 ──────────────────────────────

from lib.triggers import WatchedDeal
from lib.notifier import format_geupmae_message, format_watched_section


def _wd(name="단지A", size="84", area=84.8, price=100000, floor=10, date="2026-12-05",
        label="avg", dev=0.0, ref=100000, n=5, window=180, gap=None, last="2026-11-01",
        dealing="중개거래", failed=False, id="s1"):
    return WatchedDeal(
        rule={"id": "r", "display_name": name, "size_label": size},
        record={"id": id, "size_label": size, "area": area, "price_만원": price, "floor": floor,
                "deal_date": date, "dealing_type": dealing},
        ref_price=ref, ref_n=n, ref_window=window, dev_pct=dev, gap_days=gap, last_deal_date=last,
        normal=(floor or 0) >= 3 and dealing == "중개거래", label=label,
        dedup_key=f"geupmae:{id}", ref_failed=failed)


def _summary(**kw):
    base = dict(run_started_at="2026-12-19 18:00 KST", months=2, districts=9, sales_total=10,
                sales_new=1, rents_total=10, rents_new=1, rules_active=18,
                price_alerts_sent=0, jeonse_alerts_sent=0)
    return format_summary_message(**(base | kw))


def test_format_geupmae_message():
    d = _wd(name="광장 극동 2차", price=201000, floor=8, date="2026-08-11", label="geupmae",
            dev=-18.8, ref=247500, n=6, window=180)
    msg = format_geupmae_message(d)
    assert "🔴 급매 조사 신호 · 광장 극동 2차 84㎡" in msg
    assert "20.1억 (8층, 계약 2026-08-11) · 자기 180일 시세 24.75억 대비 -18.8% (표본 6)" in msg
    assert "매수 신호 아님 — 왜 이 단지만 싼지 확인할 것" in msg


def test_watched_section_lines_and_order():
    avg = _wd(name="잠실엘스", price=334000, floor=15, date="2026-12-05", dev=1.0, id="a")
    noref = _wd(name="광장 극동 1차", price=275000, floor=7, date="2026-11-28", label="noref",
                dev=None, ref=None, n=1, window=None, gap=162, last="2026-06-19", id="b")
    geup = _wd(name="광장 극동 2차", price=227500, dev=-9.0, label="geupmae", id="c")

    lines = format_watched_section([avg, noref, geup]).split("\n")

    assert lines[0] == "🏠 관심단지 새 거래 3건"
    assert lines[1].startswith("🔴 광장 극동 2차 84  22.75억 (-9.0%)")
    assert lines[2] == "⚪ 잠실엘스 84  33.4억 (+1.0%) · 계약 12/05 · 15층"
    assert lines[3] == "⬜ 광장 극동 1차 84  27.5억 · 계약 11/28 · 7층 · 162일 만의 거래"


def test_watched_section_high_emoji():
    assert format_watched_section([_wd(label="high", dev=3.5)]).split("\n")[1].startswith("🔵")


def test_watched_section_tags():
    def line(d):
        return format_watched_section([d]).split("\n")[1]

    assert line(_wd(floor=2)).endswith("· 2층 · 저층")
    assert line(_wd(dealing="직거래")).endswith("· 직거래")
    failed = line(_wd(label="noref", dev=None, ref=None, failed=True, last=None))
    assert failed.endswith("· 기준 조회 실패") and "직전 거래 없음" not in failed
    assert line(_wd(last=None)).endswith("· 직전 거래 없음")
    assert line(_wd(gap=30)).endswith("· 10층")


def test_watched_section_other_area_label():
    assert "단지A 136  " in format_watched_section([_wd(size="other", area=136.4)])


def test_watched_section_caps_at_15():
    deals = [_wd(name=f"단지{i:02d}", dev=float(i), id=f"s{i}") for i in range(20)]
    section = format_watched_section(deals)
    lines = section.split("\n")
    assert len(lines) == 1 + 15 + 1
    assert lines[-1] == "… 외 5건"
    assert len(_summary(watched_section=section)) < 4096


def test_watched_section_empty():
    assert format_watched_section([]) == ""


def test_summary_includes_geupmae_and_section():
    section = "🏠 관심단지 새 거래 1건\n⚪ 단지A 84  10억 (+0.0%) · 계약 12/05 · 10층"
    msg = _summary(geupmae_alerts_sent=1, watched_section=section)
    assert "급매  1건" in msg
    assert section in msg
    assert "특이사항 없음" not in msg
    assert "특이사항 없음" not in _summary(watched_section=section)


def test_unknown_floor_is_labeled_not_none():
    section = format_watched_section([_wd(floor=None)])
    price_msg = format_price_message({"display_name": "단지A", "size_label": "84"},
                                     {"price_만원": 198000, "floor": None, "deal_date": "2026-04-28",
                                      "dealing_type": "중개거래"},
                                     median_jeonse=None, sample_count_jeonse=0)
    assert "None" not in section and "층 미상" in section
    assert "None" not in price_msg and "층 미상" in price_msg


def test_area_label_matches_sql_grouping():
    # SQL은 ROUND(p_area::numeric(6,2))로 묶는다 — 요약에 보이는 면적이 비교 대상 타입과 같아야 한다.
    labels = [format_watched_section([_wd(size="mid", area=a)]).splitlines()[1].split()[2]
              for a in (76.497, 76.5, 76.494, 112.5)]
    assert labels == ["77", "77", "76", "113"]


def test_send_telegram_error_hides_token(monkeypatch):
    # requests 연결 오류 문자열에는 /bot<TOKEN>/sendMessage URL이 그대로 담긴다.
    import requests
    import lib.notifier as notifier

    def boom(url, **kw):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(notifier.requests, "post", boom)
    with pytest.raises(RuntimeError) as ei:
        notifier.send_telegram(token="123:SECRET", chat_id="c", text="t")

    assert "SECRET" not in str(ei.value)
    # from e면 __cause__로, from 없이 던지면 __context__로 원 예외(토큰 포함)가 traceback에 찍힌다.
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_summary_with_warning_drops_all_clear():
    assert "특이사항 없음" not in _summary(has_warning=True)
    assert "특이사항 없음" in _summary()
