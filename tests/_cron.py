"""sql/012_cron_jobs.sql의 pg_cron 잡 일정을 읽는 테스트 도우미 — 일정의 단일 원천은 그 파일이다."""
import re
from pathlib import Path

CRON_JOBS_SQL = Path(__file__).parent.parent / "sql/012_cron_jobs.sql"


def job_schedule(name: str, sql: str | None = None) -> str:
    """cron.schedule('<name>', '<expr>', …)의 expr. `--` 주석 줄은 무시한다."""
    sql = CRON_JOBS_SQL.read_text() if sql is None else sql
    live = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    (expr,) = re.findall(rf"cron\.schedule\(\s*'{re.escape(name)}'\s*,\s*'([^']+)'", live)
    return expr


def cron_weekdays(expr: str) -> set[int]:
    """cron 요일 필드(일=0)를 date.weekday() 값(월=0) 집합으로."""
    field = expr.split()[4]
    if field == "*":
        return set(range(7))
    days = set()
    for part in field.split(","):
        lo, _, hi = part.partition("-")
        days.update(range(int(lo), int(hi or lo) + 1))
    return {(d - 1) % 7 for d in days}


def job_workflow(name: str, sql: str | None = None) -> str:
    """cron.schedule('<name>', …, $$select public.dispatch_workflow('<wf>')$$)의 wf."""
    sql = CRON_JOBS_SQL.read_text() if sql is None else sql
    live = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    (wf,) = re.findall(
        rf"cron\.schedule\(\s*'{re.escape(name)}'\s*,\s*'[^']+'\s*,\s*\$\$\s*select public\.dispatch_workflow\('([^']+)'\)", live)
    return wf
