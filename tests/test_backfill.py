"""backfill 대상 구 선택 — 새 구만 백필할 때 기존 구를 다시 받지 않게."""
import pytest

from collector import DISTRICT_LAWD_CDS
from scripts.backfill import select_districts


def test_empty_selects_all_districts():
    assert select_districts("") == DISTRICT_LAWD_CDS


def test_selects_only_given_codes():
    assert select_districts(" 41135 ") == [("41135", "분당구")]


def test_unknown_code_is_rejected():
    # 오타 난 코드로 0개 구를 '성공' 백필하고 끝나면 안 된다.
    with pytest.raises(ValueError, match="41136"):
        select_districts("41135,41136")


def test_backfill_saves_per_district_and_exits_nonzero_on_failures(monkeypatch):
    # 끝에 몰아 저장하면 30분 timeout에 받은 것까지 다 잃고, 일부 실패도 초록으로 끝났다.
    import sys
    import scripts.backfill as backfill
    saved = []

    def fake_collect(service_key, months, *, districts, persist, skip_recent):
        persist("sale_records", [{"id": "a"}])
        return [], [], False, ["전월세 분당구 202605"]

    for k in ("MOLIT_SERVICE_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(backfill, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(backfill, "get_client", lambda url, key: object())
    monkeypatch.setattr(backfill, "collect_records", fake_collect)
    monkeypatch.setattr(backfill, "upsert_records", lambda client, table, recs: saved.append((table, len(recs))))
    monkeypatch.setattr(sys, "argv", ["backfill.py", "--months", "1", "--lawd", "41135"])

    assert backfill.main() == 1
    assert saved == [("sale_records", 1)]


def test_backfill_abort_asks_for_full_rerun(monkeypatch, caplog):
    # 조기 종료면 시도하지 못한 구·월은 실패 목록에 없다 — 목록만 다시 돌리면 나머지가 빈 채로 남는다.
    import sys
    import scripts.backfill as backfill

    for k in ("MOLIT_SERVICE_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(backfill, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(backfill, "get_client", lambda url, key: object())
    monkeypatch.setattr(backfill, "collect_records",
                        lambda key, months, *, districts, persist, skip_recent: ([], [], True, ["매매 성동구 202612"]))
    monkeypatch.setattr(sys, "argv", ["backfill.py", "--months", "3"])

    assert backfill.main() == 1
    assert "같은 인자로 전체를 다시" in caplog.text


def test_backfill_passes_skip_recent(monkeypatch):
    import sys
    import scripts.backfill as backfill
    got = {}

    def fake_collect(service_key, months, *, districts, persist, skip_recent):
        got.update(months=months, skip_recent=skip_recent)
        return [], [], False, []

    for k in ("MOLIT_SERVICE_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(backfill, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(backfill, "get_client", lambda url, key: object())
    monkeypatch.setattr(backfill, "collect_records", fake_collect)
    monkeypatch.setattr(sys, "argv", ["backfill.py", "--months", "8", "--skip-recent", "2"])

    assert backfill.main() == 0
    assert got == {"months": 8, "skip_recent": 2}
