from tests._cron import cron_weekdays, job_schedule


def test_job_schedule_ignores_commented_lines():
    # 주석으로 남긴 옛 잡 줄을 읽으면 감시·발송 요일이 실제 잡과 조용히 어긋난다.
    sql = ("-- select cron.schedule('rem-monitor', '0 0 * * *', $$x$$);\n"
           "select cron.schedule('rem-monitor', '30 20 * * 1-5', $$x$$);\n")
    assert job_schedule("rem-monitor", sql) == "30 20 * * 1-5"


def test_cron_weekdays_maps_sunday_zero_to_python_weekday():
    assert cron_weekdays("30 20 * * 1-5") == {0, 1, 2, 3, 4}
    assert cron_weekdays("0 0 * * *") == set(range(7))
