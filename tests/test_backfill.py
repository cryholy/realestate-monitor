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
