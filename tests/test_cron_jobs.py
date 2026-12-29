import re
from pathlib import Path

from scripts import healthcheck
from tests._cron import cron_weekdays, job_schedule, job_workflow

DISPATCH_SQL = Path(__file__).parent.parent / "sql/011_outbox_and_dispatch.sql"


def test_job_schedule_ignores_commented_lines():
    # 주석으로 남긴 옛 잡 줄을 읽으면 감시·발송 요일이 실제 잡과 조용히 어긋난다.
    sql = ("-- select cron.schedule('rem-monitor', '0 0 * * *', $$x$$);\n"
           "select cron.schedule('rem-monitor', '30 20 * * 1-5', $$x$$);\n")
    assert job_schedule("rem-monitor", sql) == "30 20 * * 1-5"


def test_cron_weekdays_maps_sunday_zero_to_python_weekday():
    assert cron_weekdays("30 20 * * 1-5") == {0, 1, 2, 3, 4}
    assert cron_weekdays("0 0 * * *") == set(range(7))


def test_each_job_dispatches_its_own_workflow():
    # 두 줄이 거의 같아 복사 실수가 쉽다 — rem-send가 monitor.yml을 부르면 수집만 두 번 돌고 대기열은 쌓이기만 한다.
    assert {n: job_workflow(n) for n in ("rem-monitor", "rem-send")} == {"rem-monitor": "monitor.yml", "rem-send": "send.yml"}


def test_dispatch_marks_runs_as_cron_and_allows_only_watched_workflows():
    # 본문의 'cron'이 바뀌면 자동 run 제목이 '(cron)'이 아니게 돼 감시가 never·stale로만 드러난다.
    sql = DISPATCH_SQL.read_text()

    assert "jsonb_build_object('trigger', 'cron')" in sql
    assert "p_workflow is null or" in sql   # NULL NOT IN (...)은 NULL이라 가드 없이는 허용 목록을 지나친다
    (allowed,) = re.findall(r"p_workflow not in \(([^)]*)\)", sql)
    assert set(re.findall(r"'([^']+)'", allowed)) == set(healthcheck.WATCHED)
