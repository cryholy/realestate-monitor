"""텔레그램 알림 + 메시지 포맷."""
from decimal import ROUND_HALF_UP, Decimal

import requests

from lib.triggers import GAP_DAYS, WatchedDeal

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"


def format_won(만원: int) -> str:
    """198000 만원 → '19억 8,000'. 음수는 부호 분리 후 절대값 포맷(-5000 → '-5,000')."""
    if 만원 == 0:
        return "0"
    sign = "-" if 만원 < 0 else ""
    n = abs(만원)
    억 = n // 10000
    rest = n % 10000
    if 억 == 0:
        return f"{sign}{rest:,}"
    if rest == 0:
        return f"{sign}{억}억"
    return f"{sign}{억}억 {rest:,}"


def _floor(floor) -> str:
    return f"{floor}층" if floor is not None else "층 미상"


def format_price_message(
    rule: dict,
    record: dict,
    *,
    median_jeonse: int | None,
    sample_count_jeonse: int,
) -> str:
    """가격 임계값 도달 알림 메시지."""
    head = (
        f"🏠 매매가 임계값 도달 ({rule['display_name']} {rule['size_label']}㎡)\n\n"
        f"💰 매매가  {format_won(record['price_만원'])} "
        f"({_floor(record.get('floor'))}, 계약 {record['deal_date']})"
    )
    if record.get("dealing_type"):
        head += f" · {record['dealing_type']}"

    if median_jeonse is None:
        body = f"\n📊 전세 데이터 부족 (최근 90일 {sample_count_jeonse}건)"
        body += "\n🔻 갭 계산 불가"
    else:
        gap = record["price_만원"] - median_jeonse
        ratio = median_jeonse / record["price_만원"]
        body = (
            f"\n📊 직전 90일 전세 시세 ({rule['size_label']}㎡, {sample_count_jeonse}건)\n"
            f"   • 중위값  {format_won(median_jeonse)}\n"
            f"🔻 갭 (매매 − 전세 중위값)  약 {format_won(gap)}\n"
            f"📈 전세가율  {ratio*100:.1f}%"
        )
    return head + body


def format_jeonse_message(
    rule: dict,
    *,
    ratio: float,
    median_sale: int,
    median_jeonse: int,
    sample_count_sale: int,
    sample_count_jeonse: int,
    month_key: str,
) -> str:
    """전세가율 임계값 도달 알림 메시지."""
    threshold_pct = rule['min_jeonse_ratio'] * 100
    gap = median_sale - median_jeonse
    return (
        f"📈 전세가율 임계값 도달 ({rule['display_name']} {rule['size_label']}㎡, "
        f"{threshold_pct:.0f}% ↑)\n\n"
        f"📊 직전 90일 중위값\n"
        f"   • 매매  {format_won(median_sale)}\n"
        f"   • 전세  {format_won(median_jeonse)}\n"
        f"🔻 갭  약 {format_won(gap)}\n"
        f"📈 전세가율  {ratio*100:.1f}%  (임계값 {threshold_pct:.1f}%)\n\n"
        f"표본: 매매 {sample_count_sale}건 / 전세 {sample_count_jeonse}건\n"
        f"{month_key} 신호 — 이 달은 추가 알림 없음"
    )


_LABEL_EMOJI = {"geupmae": "🔴", "high": "🔵", "avg": "⚪", "noref": "⬜"}


def _eok(만원: int) -> str:
    """201000 → '20.1억', 247500 → '24.75억', 310000 → '31억'."""
    return f"{만원 / 10000:.2f}".rstrip("0").rstrip(".") + "억"


def _area_label(deal: WatchedDeal) -> str:
    size = deal.record.get("size_label")
    if size in ("59", "84"):
        return size
    # SQL 묶음(ROUND(p_area::numeric(6,2)), 0에서 먼 쪽 반올림)과 같아야 보이는 면적이 비교 대상 타입과 맞는다.
    two = Decimal(repr(deal.record["area"])).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return str(two.quantize(Decimal("1"), ROUND_HALF_UP))


def format_geupmae_message(deal: WatchedDeal) -> str:
    """급매(자기 시세 −8% 이하) 조사 신호 메시지."""
    r = deal.record
    return (
        f"🔴 급매 조사 신호 · {deal.rule['display_name']} {_area_label(deal)}㎡\n"
        f"{_eok(r['price_만원'])} ({_floor(r.get('floor'))}, 계약 {r['deal_date']}) · "
        f"자기 {deal.ref_window}일 시세 {_eok(deal.ref_price)} 대비 {deal.dev_pct:+.1f}% (표본 {deal.ref_n})\n"
        "매수 신호 아님 — 왜 이 단지만 싼지 확인할 것"
    )


def _watched_line(deal: WatchedDeal) -> str:
    r = deal.record
    head = f"{_LABEL_EMOJI[deal.label]} {deal.rule['display_name']} {_area_label(deal)}  {_eok(r['price_만원'])}"
    if deal.dev_pct is not None:
        head += f" ({deal.dev_pct:+.1f}%)"
    parts = [head, f"계약 {r['deal_date'][5:].replace('-', '/')}", _floor(r.get('floor'))]
    if r.get("floor") is not None and r["floor"] <= 2:
        parts.append("저층")
    if r.get("dealing_type") == "직거래":
        parts.append("직거래")
    if deal.ref_failed:
        parts.append("기준 조회 실패")
    elif deal.last_deal_date is None:
        parts.append("직전 거래 없음")
    elif deal.gap_days is not None and deal.gap_days >= GAP_DAYS:
        parts.append(f"{deal.gap_days}일 만의 거래")
    return " · ".join(parts)


def format_watched_section(deals: list[WatchedDeal], *, max_lines: int = 15) -> str:
    """일일 요약 끝에 붙일 관심단지 새 거래 섹션. 0건이면 빈 문자열.

    max_lines는 밀린 신고가 한꺼번에 들어오는 날 텔레그램 4,096자 한도를 넘지 않게 하는 상한.
    """
    if not deals:
        return ""
    ordered = sorted(deals, key=lambda d: (d.dev_pct is None, d.dev_pct or 0))
    lines = [f"🏠 관심단지 새 거래 {len(deals)}건"] + [_watched_line(d) for d in ordered[:max_lines]]
    if len(ordered) > max_lines:
        lines.append(f"… 외 {len(ordered) - max_lines}건")
    return "\n".join(lines)


def format_summary_message(
    *,
    run_started_at: str,
    months: int,
    districts: int,
    sales_total: int,
    sales_new: int,
    rents_total: int,
    rents_new: int,
    rules_active: int,
    price_alerts_sent: int,
    jeonse_alerts_sent: int,
    geupmae_alerts_sent: int = 0,
    watched_section: str = "",
    has_warning: bool = False,
) -> str:
    """배치 실행 결과 요약 메시지.

    매 cron 실행 후 1회 발송 — 알림이 0건이어도 발송돼서
    "배치 자체가 살아 있다"는 신호 역할을 한다.

    Args:
        run_started_at: 실행 시작 시각 (사람 친화적 KST 표기 권장, 예: "2026-05-14 14:30 KST")
        months: backfill 대상 개월 수
        districts: 수집 대상 구 개수
        sales_total: 이번 실행 매매 API 응답 총건수
        sales_new: 이번 실행 매매 신규 (DB에 처음 들어온 것)
        rents_total: 이번 실행 전월세 API 응답 총건수
        rents_new: 이번 실행 전월세 신규
        rules_active: 활성 알림 룰 수
        price_alerts_sent: 매매가 임계값 알림 발송 건수
        jeonse_alerts_sent: 전세가율 알림 발송 건수
        geupmae_alerts_sent: 급매(자기 시세 −8% 이하) 알림 발송 건수
        watched_section: format_watched_section 결과. 비어 있지 않으면 끝에 붙인다
        has_warning: 호출자가 ⚠️ 머리말을 붙이는 날이면 True — '특이사항 없음'을 뺀다

    Returns:
        텔레그램에 그대로 보낼 수 있는 단일 문자열.
    """
    total_alerts = price_alerts_sent + jeonse_alerts_sent + geupmae_alerts_sent
    lines = [
        "📋 일일 모니터링 보고",
        f"실행 {run_started_at}",
        "",
        f"🗺  대상  {districts}개 구 × {months}개월",
        "",
        f"🏠 매매  {sales_total:,}건 (신규 {sales_new:,}건)",
        f"🏡 전월세  {rents_total:,}건 (신규 {rents_new:,}건)",
        "",
        f"🔔 알림 룰 {rules_active}개 활성",
        f"   • 매매가 임계값  {price_alerts_sent}건 발송",
        f"   • 전세가율 임계값  {jeonse_alerts_sent}건 발송",
        f"   • 급매  {geupmae_alerts_sent}건 발송",
    ]
    if total_alerts == 0 and not watched_section and not has_warning:
        lines.append("")
        lines.append("✅ 특이사항 없음")
    if watched_section:
        lines.append("")
        lines.append(watched_section)
    return "\n".join(lines)


def send_telegram(*, token: str, chat_id: str, text: str, silent: bool = False) -> None:
    """텔레그램 봇 메시지 전송. silent면 소리·진동 없이 도착한다. 실패 시 RuntimeError."""
    url = TELEGRAM_API.format(token=token)
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
                "disable_notification": silent,
            },
            timeout=15,
        )
    except requests.RequestException as e:
        # 연결 오류 문자열에 토큰이 든 URL이 실린다 — 원 예외는 체인에서도 끊는다.
        raise RuntimeError(f"텔레그램 연결 실패: {str(e).replace(token, '[REDACTED]')}") from None
    if resp.status_code != 200:
        raise RuntimeError(f"텔레그램 발송 실패 ({resp.status_code}): {resp.text[:200]}")
