from unittest.mock import MagicMock

import pytest

from lib.db import upsert_records, load_alert_rules, dedup_check, mark_alert_sent, query_watch_reference


@pytest.fixture
def mock_supabase():
    return MagicMock()


def test_upsert_records_calls_upsert_with_ignore(mock_supabase):
    records = [
        {"id": "abc", "apt_seq": "11000-0001", "price_만원": 198000},
        {"id": "def", "apt_seq": "11000-0001", "price_만원": 175000},
    ]
    mock_supabase.table.return_value.upsert.return_value.execute.return_value.data = records

    upsert_records(mock_supabase, "sale_records", records)

    mock_supabase.table.assert_called_with("sale_records")
    mock_supabase.table.return_value.upsert.assert_called_once()
    args, kwargs = mock_supabase.table.return_value.upsert.call_args
    assert args[0] == records
    assert kwargs.get("on_conflict") == "id"


def test_upsert_dedupes_batch_by_id(mock_supabase):
    """단일 배치 내 중복 id는 upsert 전에 제거(마지막=최신 유지) — ON CONFLICT cardinality 위반 방지."""
    records = [
        {"id": "dup", "cancel_date": None},
        {"id": "dup", "cancel_date": "2026-06-10"},   # 나중 = 취소 반영, 이게 남아야 함
        {"id": "uniq", "cancel_date": None},
    ]
    mock_supabase.table.return_value.upsert.return_value.execute.return_value.data = []

    upsert_records(mock_supabase, "sale_records", records)

    args, _ = mock_supabase.table.return_value.upsert.call_args
    sent = args[0]
    assert [r["id"] for r in sent] == ["dup", "uniq"]
    assert next(r for r in sent if r["id"] == "dup")["cancel_date"] == "2026-06-10"


def test_upsert_records_empty_returns_early(mock_supabase):
    upsert_records(mock_supabase, "sale_records", [])
    mock_supabase.table.assert_not_called()


def test_load_alert_rules_filters_enabled(mock_supabase):
    rules = [{"id": "r1", "apt_seq": "11000-0001", "enabled": True}]
    mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = rules

    result = load_alert_rules(mock_supabase)

    mock_supabase.table.assert_called_with("alert_rules")
    mock_supabase.table.return_value.select.assert_called_with("*")
    mock_supabase.table.return_value.select.return_value.eq.assert_called_with("enabled", True)
    assert result == rules


def test_dedup_check_returns_existing_keys(mock_supabase):
    mock_supabase.table.return_value.select.return_value.in_.return_value.execute.return_value.data = [
        {"rule_id": "r1", "dedup_key": "sale:abc"},
        {"rule_id": "r1", "dedup_key": "sale:def"},
    ]

    candidates = [
        {"rule_id": "r1", "dedup_key": "sale:abc"},
        {"rule_id": "r1", "dedup_key": "sale:def"},
        {"rule_id": "r1", "dedup_key": "sale:ghi"},
    ]

    new_alerts = dedup_check(mock_supabase, candidates)

    assert len(new_alerts) == 1
    assert new_alerts[0]["dedup_key"] == "sale:ghi"


def test_dedup_check_empty_candidates(mock_supabase):
    assert dedup_check(mock_supabase, []) == []
    mock_supabase.table.assert_not_called()


def test_mark_alert_sent_inserts_row(mock_supabase):
    mark_alert_sent(mock_supabase, rule_id="r1", dedup_key="sale:xyz", alert_type="price_threshold")

    mock_supabase.table.assert_called_with("alerts_sent")
    mock_supabase.table.return_value.insert.assert_called_once()
    args, _ = mock_supabase.table.return_value.insert.call_args
    payload = args[0]
    assert payload["rule_id"] == "r1"
    assert payload["dedup_key"] == "sale:xyz"
    assert payload["alert_type"] == "price_threshold"


def test_query_watch_reference_calls_rpc(mock_supabase):
    row = {"med_180": 247500, "n_180": 6, "med_365": 250000, "n_365": 13, "last_deal_date": "2026-07-20"}
    mock_supabase.rpc.return_value.execute.return_value.data = [row]

    result = query_watch_reference(mock_supabase, apt_seq="A", size_label="84", area=84.8, before="2026-12-01")

    mock_supabase.rpc.assert_called_once_with(
        "watch_reference",
        {"p_apt_seq": "A", "p_size_label": "84", "p_area": 84.8, "p_before": "2026-12-01"})
    assert result == row


def test_query_watch_reference_empty(mock_supabase):
    mock_supabase.rpc.return_value.execute.return_value.data = []

    result = query_watch_reference(mock_supabase, apt_seq="A", size_label="84", area=84.8, before="2026-12-01")

    assert result["n_180"] == 0 and result["n_365"] == 0
    assert result["med_180"] is None and result["med_365"] is None
    assert result["last_deal_date"] is None
