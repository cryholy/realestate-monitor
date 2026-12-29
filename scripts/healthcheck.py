"""monitor.yml(수집)·send.yml(발송) 자동 실행 누락/실패 감지.

두 워크플로는 Supabase pg_cron이 workflow_dispatch(trigger=cron)로 띄운다(sql/012). 워크플로마다
최신 자동 run(제목 '<이름> (cron)')을 GitHub API로 조회해 두 가지를 판정한다.
  ① 최신 run이 staleness 임계값 내에 존재하는가  → 없으면 트리거 자체가 누락(pg_cron·Vault 토큰 고장 등)
  ② 그 run이 끝났다면 conclusion == success 인가 → 아니면 실행은 됐으나 실패/취소

이 감시 자신은 일부러 GitHub schedule로 돈다 — pg_cron·토큰과 고장 경로가 달라야 그쪽이 멈춘 것을
잡는다. 대신 수 시간씩 늦게 뜨므로 ①의 임계값은 넉넉히(>1일) 두고, 실제 run 실패는 ②로 당일에 잡는다.

②가 보는 것은 run 종료 상태뿐이다. 일부 구·종류 수집 실패와 알림 단계 실패는 run이
성공으로 끝나므로 여기서 잡히지 않고, 텔레그램 요약 맨 위 ⚠️ 줄로만 드러난다.
요약을 대기열에 넣지 못하면 monitor가 1로, 텔레그램 발송이 끝내 실패하면 send가 1로 끝나 ②에 걸린다.

(주의) DB의 fetched_at은 신규 거래가 0건이면 갱신되지 않으므로 워크플로우 실행 신호로
사용할 수 없다. 자동화 누락 감지에는 GitHub Actions run history가 단일 진실 원천.
"""
import json
import os
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.notifier import send_telegram  # noqa: E402


KST = timezone(timedelta(hours=9))

# 실행일 간격(24h) + 이 감시 자신의 schedule 지연 여유(~12h). 이 안에 자동 run이
# 하나도 없으면 트리거 누락으로 본다. 실제 run 실패는 conclusion 검사가 당일에 잡으므로
# 이 값은 오탐 방지를 위해 넉넉히 둔다. 쉬는 날이 낀 날의 기준은 stale_threshold_hours 참조.
STALE_THRESHOLD_HOURS = 36
# send는 매일 00:00Z 정시라 정상이면 최신 run이 24h를 넘지 않는다. 36h면 감시가 일찍 뜬 날(지연 2.5h 이하) 하루치 누락을 놓친다.
SEND_STALE_THRESHOLD_HOURS = 30

# monitor 자동 run이 없는 요일(UTC, date.weekday() 기준 월=0) — 토·일. rem-monitor 잡이 UTC 월~금 20:30
# (= KST 화~토 05:30)에 돌아 KST 일·월 새벽엔 받을 신고분이 없다. 잡과 어긋나면 test_rest_days_match_the_cron_jobs가 잡는다.
MONITOR_OFF_WEEKDAYS = frozenset({5, 6})

# 감시 대상별 (쉬는 요일, 기본 허용 나이). send는 매일 09:00 KST에 돈다.
WATCHED = {
    "monitor.yml": (MONITOR_OFF_WEEKDAYS, STALE_THRESHOLD_HOURS),
    "send.yml": (frozenset(), SEND_STALE_THRESHOLD_HOURS),
}

# run을 한 건만 받으면 그 한 건이 정말 최신인지 검증할 방법이 없다. 창을 두고 max를
# 취하면 정렬이 깨진 응답에 면역이고, 무엇보다 받은 창 전체를 로그로 남길 수 있다.
# 2026-09-29 그 로그가 오탐의 실체를 밝혔다 — 정렬이 깨진 게 아니라 '부분 결과'였다
# (아래 BAD_VERDICT_RETRIES 참조). 수동 run(/rem-run)도 같은 이벤트로 섞여 와서, 자동 run이 창 밖으로
# 밀리지 않게 30건을 받는다.
RUNS_WINDOW = 30

# 나쁜 소식(ok가 아닌 판정)은 알리기 전에 재조회로 확인한다. 근거는 assess_health 참조.
# ponytail: 2회×10초는 관측 표본이 적어 잡은 값이다. 워크플로 timeout은 5분이라
# 여유가 크다 — 오탐이 남으면 먼저 이 두 값을 올린다.
BAD_VERDICT_RETRIES = 2
BAD_VERDICT_RETRY_DELAY_S = 10


def humanize_delta(delta_h: float) -> str:
    """0.5 → '30분', 24.5 → '24시간 30분'."""
    total_min = int(delta_h * 60)
    hours, mins = divmod(total_min, 60)
    if hours == 0:
        return f"{mins}분"
    if mins == 0:
        return f"{hours}시간"
    return f"{hours}시간 {mins}분"


def cron_run_title(workflow: str) -> str:
    """pg_cron이 띄운 run의 제목. 워크플로 run-name이 '<이름> (${{ inputs.trigger }})'다."""
    return f"{workflow.removesuffix('.yml')} (cron)"


def is_quiet_hours(now: datetime) -> bool:
    """22:00~08:00 KST — 이때 경보는 소리 없이 보낸다(사용자 결정 2026-12-29)."""
    hour = now.astimezone(KST).hour
    return hour >= 22 or hour < 8


def stale_threshold_hours(now: datetime, off_weekdays: frozenset[int] = MONITOR_OFF_WEEKDAYS,
                          base: int = STALE_THRESHOLD_HOURS) -> int:
    """now 시점에 허용하는 최신 run의 나이(시간). monitor는 토 48 · 일 72 · 월 84 · 화~금 36, 매일 도는 send는 30.

    쉬는 날에는 run이 생기지 않으므로 오늘(UTC) 직전에 이어진 쉬는 날 하루마다 24h를 더
    봐준다. 오늘이 쉬는 날이면 기다릴 run이 없어 12h만 더한다 — 감시가 11시간 넘게 늦게 뜬
    주말에 금요일 run 누락을 월요일 전에 잡는다. 요일 경계가 UTC 자정이라 예정 요일의 run이 그 UTC 날 안에
    시작한다는 전제가 깔려 있다(rem-monitor 20:30Z 디스패치, 지연은 보통 수 분).
    """
    today = now.astimezone(timezone.utc).date()
    hours = base + (12 if today.weekday() in off_weekdays else 0)
    # 7일을 다 쉬는 설정이어도 감시가 무한 루프로 조용히 죽지 않게 범위를 묶는다.
    for back in range(1, 7):
        if (today - timedelta(days=back)).weekday() not in off_weekdays:
            break
        hours += 24
    return hours


def fetch_latest_cron_run(*, repo: str, token: str, workflow: str) -> dict | None:
    """workflow의 자동(trigger=cron) run 중 가장 최근 1건. 수동 run은 제목으로 걸러 낸다.

    status 필터를 걸지 않아 in_progress / 실패 / 취소 run도 포함한다(최신 상태를
    그대로 봐야 conclusion을 판정할 수 있다). 반환: {created_at, status, conclusion}
    또는 run이 없으면 None.

    API가 created_at 내림차순으로 준다고 신뢰하지 않는다 — RUNS_WINDOW건을 받아
    max를 취한다. 근거는 RUNS_WINDOW 주석 참조.
    """
    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs"
        f"?event=workflow_dispatch&per_page={RUNS_WINDOW}"
    )
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read())
    title = cron_run_title(workflow)
    parsed = []
    for r in body.get("workflow_runs", []):
        if r.get("display_title") != title:
            continue
        try:
            parsed.append({
                "created_at": datetime.fromisoformat(
                    r["created_at"].replace("Z", "+00:00")),
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
            })
        except Exception as e:
            # 손상된 한 건을 격리한다(collector._fetch_batch와 같은 방침). 여기서
            # 예외로 죽으면 main()이 send_telegram에 도달하지 못해 알림이 한 건도
            # 나가지 않는다 — 감시 장치가 조용히 죽는 최악의 실패다. 창을 30건으로
            # 넓히면서 이 노출면도 30배가 됐으므로 격리가 필수다.
            print(f"run 파싱 실패, 건너뜀: {e!r}")
    if not parsed:
        return None
    latest = max(parsed, key=lambda p: p["created_at"])
    # 진단용. 부분 결과가 얼마나 자주·어떤 모양으로 오는지는 이 로그로만 알 수 있다.
    # 정상이면 연속된 일자가 나오고, 부분 결과면 구간이 통째로 빠진 채 내림차순만
    # 지켜진 창이 나온다. 재조회 로그와 같이 보면 빈도까지 집계된다. 지우지 말 것.
    print(
        f"{workflow} window({len(parsed)}) "
        f"{[p['created_at'].strftime('%Y-%m-%d %H:%M') for p in parsed]} "
        f"→ latest={latest['created_at'].isoformat()}"
    )
    return latest


def evaluate_health(
    latest: dict | None,
    *,
    now: datetime,
    threshold_hours: float,
) -> tuple[str, float | None]:
    """최신 자동 run 상태 → (verdict, delta_h).

    verdict:
      "never"  최신 run 자체가 없음 (한 번도 트리거 안 됨)
      "stale"  최신 run이 threshold_hours보다 오래됨 (트리거 누락)
      "failed" run은 최근이고 끝났으나 conclusion != success (실패/취소)
      "ok"     최근 success, 또는 아직 진행 중(in_progress)
    """
    if latest is None:
        return ("never", None)

    delta_h = (now - latest["created_at"]).total_seconds() / 3600
    if delta_h > threshold_hours:
        return ("stale", delta_h)

    if latest.get("status") == "completed" and latest.get("conclusion") != "success":
        return ("failed", delta_h)

    return ("ok", delta_h)


def assess_health(
    *,
    repo: str,
    token: str,
    workflow: str = "monitor.yml",
    fetch=fetch_latest_cron_run,
    now_fn=None,
    sleep=time.sleep,
) -> tuple[dict | None, str, float | None]:
    """조회 → 판정. ok가 아니면 재조회로 확인한 뒤 최종 판정을 돌려준다.

    GitHub이 run 목록을 '부분 결과'로 돌려주는 일이 있다(2026-09-23·28·29 관측).
    정렬도 필드도 정상이고 일부 구간만 통째로 빠져 있어, 응답만 보고는 진짜 트리거
    누락과 구분할 방법이 없다. 다만 요청 단위로 발생해서 — 같은 코드·토큰으로
    2시간 간격 두 번 중 한 번만 재현됐다 — 재조회하면 대개 해소된다.

    정상 경로에는 비용이 0이고, 진짜 장애 감지는 최대 RETRIES×DELAY초 늦어질 뿐이다.

    반환: (latest, verdict, delta_h)
    """
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    for attempt in range(BAD_VERDICT_RETRIES + 1):
        if attempt:
            sleep(BAD_VERDICT_RETRY_DELAY_S)
        latest = fetch(repo=repo, token=token, workflow=workflow)
        now = now_fn()
        verdict, delta_h = evaluate_health(
            latest, now=now, threshold_hours=stale_threshold_hours(now, *WATCHED[workflow]))
        if verdict == "ok":
            if attempt:
                print(f"재조회 {attempt}회 만에 정상 — 직전 판정은 부분 응답이었다")
            return latest, verdict, delta_h
        if attempt < BAD_VERDICT_RETRIES:
            print(f"판정={verdict} — 알리기 전 재조회 {attempt + 1}/{BAD_VERDICT_RETRIES}")
    return latest, verdict, delta_h


# 워크플로별 (무엇, 언제 — KST)
_WHAT_WHEN = {"monitor.yml": ("수집", "화~토 05:30"), "send.yml": ("알림 발송", "매일 09:00")}
# dispatch_workflow를 직접 부르면 그 run도 (cron) 제목이라 자동 run으로 세어진다 — 잡이 꺼진 고장을 가리지 않게 잡부터 본다.
_DISPATCH_CHECK = ("Supabase cron 잡(rem-monitor·rem-send) active 여부, 그다음 Vault 토큰(github_dispatch_token) 만료 — "
                   "디스패치 응답은 net._http_response에 6시간만 남으니 dispatch_workflow를 직접 불러 status_code 확인")


def build_alert_text(verdict: str, latest: dict | None, delta_h: float | None, *, now: datetime, repo: str,
                     workflow: str = "monitor.yml") -> str:
    """verdict별 텔레그램 알림 문구."""
    what, when = _WHAT_WHEN[workflow]
    now_kst = now.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
    manual = f"▶︎ 수동 실행: gh workflow run {workflow} --repo {repo}"
    if workflow == "monitor.yml":
        # 수집은 대기열에 쌓기만 한다 — send까지 돌려야 결과가 다음 09:00이 아니라 지금 온다.
        manual += f"\n   끝나면 gh workflow run send.yml --repo {repo}"

    if verdict == "never":
        return (
            f"🚨 부동산 데이터 자동 {what}이 한 번도 동작하지 않았어요\n\n"
            f"{when} KST에 Supabase pg_cron이 실행하도록 설정되어 있지만,\n"
            "실제로 자동 실행(trigger=cron)된 기록이 없습니다.\n"
            f"(수동 실행은 별개. 확인 시각: {now_kst})\n\n"
            "▶︎ 점검\n"
            f"  • {_DISPATCH_CHECK}\n"
            f"  • GitHub Actions에서 {workflow} 활성 상태인지\n"
            f"  • {manual}"
        )

    last_kst = latest["created_at"].astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
    if verdict == "stale":
        delay_str = humanize_delta(delta_h)
        rest = " — 실행이 없는 일·월 포함" if WATCHED[workflow][0] else ""
        return (
            f"🚨 부동산 데이터 {what}이 {delay_str}째 트리거되지 않았어요\n\n"
            f"{when} KST에 돌아야 할 자동 {what}이 멈춘 상태입니다.\n"
            f"(허용 지연: {humanize_delta(stale_threshold_hours(now, *WATCHED[workflow]))}{rest})\n\n"
            f"마지막 실행  {last_kst}\n"
            f"현재         {now_kst}\n\n"
            f"▶︎ 점검: {_DISPATCH_CHECK}\n"
            f"{manual}"
        )

    # verdict == "failed": 트리거는 됐으나 success가 아님 (타임아웃 취소·예외 등)
    conclusion = latest.get("conclusion") or "미완료/취소"
    if workflow == "send.yml":
        return (
            f"🚨 부동산 데이터 알림 발송이 실패했어요 (결과: {conclusion})\n\n"
            "자동 실행은 트리거됐지만 정상 종료하지 못했습니다.\n\n"
            f"실행 시각  {last_kst}\n"
            f"확인 시각  {now_kst}\n\n"
            "▶︎ 점검: GitHub Actions에서 send.yml 최근 run 로그 확인\n"
            "※ 대기열에 남은 메시지는 다음 발송 때 이어서 나갑니다. 매일 같은 메시지에서 막히면\n"
            "   outbox에서 sent_at이 빈 가장 오래된 행의 last_error 확인\n"
            f"{manual}"
        )
    return (
        f"🚨 부동산 데이터 수집이 실패했어요 (결과: {conclusion})\n\n"
        "자동 실행은 트리거됐지만 정상 종료하지 못했습니다.\n"
        "(예: 외부 API 지연으로 인한 타임아웃 취소)\n\n"
        f"실행 시각  {last_kst}\n"
        f"확인 시각  {now_kst}\n\n"
        "▶︎ 점검: GitHub Actions에서 monitor.yml 최근 run 로그 확인\n"
        "※ 실패한 run도 새 거래를 이미 저장했을 수 있어, 재실행해도 그 거래의 급매·요약 줄은 복구되지 않습니다\n"
        f"{manual}"
    )


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    gh_token = os.environ["GH_TOKEN"]
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]

    # 판정과 문구가 시각을 따로 읽으면 UTC 자정을 사이에 두고 서로 다른 요일 기준을 쓴다.
    now = datetime.now(timezone.utc)
    alerted = False
    for workflow, rule in WATCHED.items():
        # 한쪽 조회의 일시 오류(GitHub 5xx)가 다른 쪽 점검·경보까지 건너뛰게 하면 안 된다. run은 실패로 남는다.
        try:
            latest, verdict, delta_h = assess_health(repo=repo, token=gh_token, workflow=workflow, now_fn=lambda: now)
            if verdict == "ok":
                print(f"OK {workflow} latest={latest} delta_h={delta_h} "
                      f"threshold={stale_threshold_hours(now, *rule)}")
                continue
            alert_text = build_alert_text(verdict, latest, delta_h, now=now, repo=repo, workflow=workflow)
            send_telegram(token=bot_token, chat_id=chat_id, text=alert_text, silent=is_quiet_hours(now))
            print(f"ALERT {workflow} verdict={verdict} latest={latest} delta_h={delta_h}")
        except Exception:
            traceback.print_exc()
            print(f"ERROR {workflow} — 점검하지 못했다")
        alerted = True
    return 1 if alerted else 0

if __name__ == "__main__":
    sys.exit(main())
