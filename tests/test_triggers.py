from lib.triggers import (
    evaluate_price_threshold,
    evaluate_jeonse_ratio,
    PriceCandidate,
    JeonseCandidate,
)


def test_evaluate_price_below_threshold():
    record = {"id": "abc123", "apt_seq": "11000-0001", "size_label": "84",
              "price_만원": 198000, "deal_date": "2026-04-28", "floor": 15}
    rule = {"id": "rule1", "apt_seq": "11000-0001", "size_label": "84",
            "max_price_만원": 200000, "enabled": True, "display_name": "예시단지A"}

    cands = evaluate_price_threshold([record], [rule])

    assert len(cands) == 1
    c = cands[0]
    assert isinstance(c, PriceCandidate)
    assert c.rule_id == "rule1"
    assert c.dedup_key == "sale:abc123"
    assert c.record == record
    assert c.rule == rule


def test_evaluate_price_above_threshold():
    record = {"id": "abc", "apt_seq": "11000-0001", "size_label": "84",
              "price_만원": 220000, "deal_date": "2026-04-28", "floor": 15}
    rule = {"id": "r1", "apt_seq": "11000-0001", "size_label": "84",
            "max_price_만원": 200000, "enabled": True, "display_name": "X"}

    assert evaluate_price_threshold([record], [rule]) == []


def test_evaluate_price_skipped_when_max_price_null():
    record = {"id": "abc", "apt_seq": "11000-0001", "size_label": "84",
              "price_만원": 100000, "deal_date": "2026-04-28", "floor": 15}
    rule = {"id": "r1", "apt_seq": "11000-0001", "size_label": "84",
            "max_price_만원": None, "enabled": True, "display_name": "X"}

    assert evaluate_price_threshold([record], [rule]) == []


def test_evaluate_jeonse_ratio_above_threshold():
    rule = {"id": "r1", "apt_seq": "11000-0001", "size_label": "84",
            "min_jeonse_ratio": 0.65, "enabled": True, "display_name": "예시단지A"}

    cands = evaluate_jeonse_ratio(
        rules=[rule],
        median_sale_fn=lambda **kw: (200000, 8),
        median_jeonse_fn=lambda **kw: (132000, 14),
        today="2026-05-04",
    )

    assert len(cands) == 1
    c = cands[0]
    assert isinstance(c, JeonseCandidate)
    assert c.rule_id == "r1"
    assert c.dedup_key == "jeonse:2026-05"
    assert c.ratio == 0.66
    assert c.median_sale == 200000
    assert c.median_jeonse == 132000


def test_evaluate_jeonse_ratio_below_threshold():
    rule = {"id": "r1", "apt_seq": "11000-0001", "size_label": "84",
            "min_jeonse_ratio": 0.65, "enabled": True, "display_name": "X"}

    cands = evaluate_jeonse_ratio(
        rules=[rule],
        median_sale_fn=lambda **kw: (200000, 8),
        median_jeonse_fn=lambda **kw: (120000, 10),
        today="2026-05-04",
    )

    assert cands == []


def test_evaluate_jeonse_ratio_insufficient_samples():
    rule = {"id": "r1", "apt_seq": "11000-0001", "size_label": "84",
            "min_jeonse_ratio": 0.65, "enabled": True, "display_name": "X"}

    cands = evaluate_jeonse_ratio(
        rules=[rule],
        median_sale_fn=lambda **kw: (200000, 3),
        median_jeonse_fn=lambda **kw: (132000, 14),
        today="2026-05-04",
    )

    assert cands == []


def test_evaluate_jeonse_ratio_skipped_when_min_null():
    rule = {"id": "r1", "apt_seq": "11000-0001", "size_label": "84",
            "min_jeonse_ratio": None, "enabled": True, "display_name": "X"}

    cands = evaluate_jeonse_ratio(
        rules=[rule],
        median_sale_fn=lambda **kw: (200000, 8),
        median_jeonse_fn=lambda **kw: (132000, 14),
        today="2026-05-04",
    )

    assert cands == []


# ── 관심단지 새 거래: 기준가 선택·라벨 판정 ─────────────────────────────

from lib.triggers import pick_reference, evaluate_watched_deals, WatchedDeal

RULE84 = {"id": "r84", "apt_seq": "A", "size_label": "84", "enabled": True, "display_name": "단지A"}


def _deal(**kw):
    d = {"id": "s1", "apt_seq": "A", "size_label": "84", "area": 84.8, "price_만원": 100000,
         "deal_date": "2026-12-01", "floor": 10, "dealing_type": "중개거래", "cancel_type": None}
    d.update(kw)
    return d


def _ref(med_180=100000, n_180=5, med_365=100000, n_365=9, last="2026-11-01"):
    return lambda **kw: {"med_180": med_180, "n_180": n_180, "med_365": med_365,
                         "n_365": n_365, "last_deal_date": last}


def test_pick_reference_prefers_180():
    assert pick_reference({"med_180": 100000, "n_180": 3, "med_365": 90000, "n_365": 9}) == (100000, 3, 180)


def test_pick_reference_falls_back_365():
    assert pick_reference({"med_180": 95000, "n_180": 2, "med_365": 90000, "n_365": 3}) == (90000, 3, 365)


def test_pick_reference_none():
    assert pick_reference({"med_180": 95000, "n_180": 2, "med_365": 90000, "n_365": 2}) == (None, 2, None)


def test_geupmae_boundary_inclusive():
    [d] = evaluate_watched_deals([_deal(price_만원=92000)], [RULE84], _ref())
    assert isinstance(d, WatchedDeal)
    assert d.label == "geupmae"
    assert d.dev_pct == -8.0
    assert d.dedup_key == "geupmae:s1"
    assert d.alert_type == "geupmae"
    assert d.ref_price == 100000 and d.ref_n == 5 and d.ref_window == 180

    [d] = evaluate_watched_deals([_deal(price_만원=92001)], [RULE84], _ref())
    assert d.label == "avg"


def test_high_boundary():
    [d] = evaluate_watched_deals([_deal(price_만원=103000)], [RULE84], _ref())
    assert d.label == "high"
    [d] = evaluate_watched_deals([_deal(price_만원=102999)], [RULE84], _ref())
    assert d.label == "avg"


def test_low_floor_and_direct_never_flagged():
    [d] = evaluate_watched_deals([_deal(price_만원=80000, floor=2)], [RULE84], _ref())
    assert d.label == "avg" and d.normal is False
    assert d.dev_pct == -20.0
    [d] = evaluate_watched_deals([_deal(price_만원=80000, dealing_type="직거래")], [RULE84], _ref())
    assert d.label == "avg" and d.normal is False


def test_noref_when_samples_short():
    [d] = evaluate_watched_deals([_deal()], [RULE84], _ref(n_180=1, n_365=2))
    assert d.label == "noref"
    assert d.dev_pct is None and d.ref_price is None


def test_reference_failure_isolated():
    calls = []

    def flaky(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise RuntimeError("rpc down")
        return _ref()(**kw)

    a, b = evaluate_watched_deals(
        [_deal(id="s1"), _deal(id="s2", price_만원=90000)], [RULE84], flaky)
    assert a.label == "noref" and a.ref_failed is True
    assert b.label == "geupmae" and b.ref_failed is False


def test_reference_fn_receives_area_and_contract_date():
    seen = {}

    def spy(**kw):
        seen.update(kw)
        return _ref()(**kw)

    evaluate_watched_deals([_deal(size_label="other", area=136.4, deal_date="2026-10-27")],
                           [RULE84 | {"size_label": "any"}], spy)
    assert seen == {"apt_seq": "A", "size_label": "other", "area": 136.4, "before": "2026-10-27"}


def test_one_deal_two_rules_single_entry():
    rule_any = RULE84 | {"id": "rany", "size_label": "any"}
    deals = evaluate_watched_deals([_deal()], [RULE84, rule_any], _ref())
    assert len(deals) == 1
    assert deals[0].rule["id"] == "r84"


def test_cancelled_and_zero_price_excluded():
    deals = evaluate_watched_deals(
        [_deal(id="c", cancel_type="O"), _deal(id="z", price_만원=0)], [RULE84], _ref())
    assert deals == []


def test_gap_days():
    [d] = evaluate_watched_deals([_deal(deal_date="2026-12-01")], [RULE84], _ref(last="2026-08-01"))
    assert d.gap_days == 122 and d.last_deal_date == "2026-08-01"
    [d] = evaluate_watched_deals([_deal()], [RULE84], _ref(last=None))
    assert d.gap_days is None


def test_unwatched_ignored():
    assert evaluate_watched_deals([_deal(apt_seq="B")], [RULE84], _ref()) == []


def test_missing_date_or_area_skipped():
    deals = evaluate_watched_deals(
        [_deal(id="d", deal_date=None), _deal(id="a", area=None)], [RULE84], _ref())
    assert deals == []


def test_rule_choice_independent_of_rule_order():
    # load_alert_rules는 순서를 보장하지 않는다 — 재평가 때 다른 룰을 고르면 dedup 키가 달라져 급매가 두 번 나간다.
    rule_any = RULE84 | {"id": "rany", "size_label": "any"}
    deals = evaluate_watched_deals([_deal()], [rule_any, RULE84], _ref())
    assert deals[0].rule["id"] == "r84"


def test_dev_pct_display_never_crosses_label_threshold():
    labels = {p: evaluate_watched_deals([_deal(price_만원=p)], [RULE84], _ref())[0]
              for p in (92001, 91999, 102999, 103000)}
    assert (labels[92001].label, labels[92001].dev_pct) == ("avg", -7.9)
    assert (labels[91999].label, labels[91999].dev_pct) == ("geupmae", -8.0)
    assert (labels[102999].label, labels[102999].dev_pct) == ("avg", 2.9)
    assert (labels[103000].label, labels[103000].dev_pct) == ("high", 3.0)


def test_jeonse_ratio_skips_any_rules():
    # 'any'는 단지 전체 평형을 한 중위값으로 묶어, 매매·전세의 평형 구성이 다르면 비율이 무의미하다.
    rule = {"id": "r1", "apt_seq": "A", "size_label": "any", "min_jeonse_ratio": 0.1,
            "enabled": True, "display_name": "X"}

    assert evaluate_jeonse_ratio(rules=[rule], median_sale_fn=lambda **kw: (200000, 8),
                                 median_jeonse_fn=lambda **kw: (150000, 14), today="2026-12-19") == []
