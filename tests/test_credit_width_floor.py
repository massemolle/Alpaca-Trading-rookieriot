"""The credit-to-width viability floor is priced, not applied (2026-12-30).

Two days of real entry widths (12-29/12-30) show small-credit candidates
paying 25–86% of their credit to cross the quoted spread. Before any live
filter exists, the floor is evaluated in two dark places: the lab's F rungs
(same L3 events, skip candidates whose MID credit < k x round-trip width) and
regret_summary's deadline_window_floor_* split (forward A/B of the same rule
on the latched menu book, at mid and touch pricing). These tests pin the lab
helpers' math, the floor boundary (>=), the regret split's classification and
exclusions, and that no live path changed.
"""
from __future__ import annotations

import backtest_lab
import shadow_book


# --- lab helpers -------------------------------------------------------------

def test_round_trip_width_pct_binding():
    # hs_s = 2.0*0.05 = 0.10, hs_l = 1.0*0.05 = 0.05 -> 2*(0.15) = 0.30/share
    assert abs(backtest_lab.round_trip_width_est(2.0, 1.0, 0.05, 0.02) - 0.30) < 1e-12


def test_round_trip_width_min_floor_binding():
    # cheap legs: 0.20*0.05=0.01 and 0.10*0.05=0.005 both floor to 0.02
    assert backtest_lab.round_trip_width_est(0.20, 0.10, 0.05, 0.02) == 0.08


def test_floor_compares_mid_credit():
    # s=2.0, l=1.0: rt width 0.30, k=3 needs mid credit >= 0.90; credit 1.00
    assert backtest_lab.passes_credit_width_floor(2.0, 1.0, 0.05, 0.02, 3.0)
    # s=2.0, l=1.2: rt = 2*(0.10+0.06) = 0.32, needs 0.96; credit 0.80
    assert not backtest_lab.passes_credit_width_floor(2.0, 1.2, 0.05, 0.02, 3.0)


def test_floor_boundary_exact():
    # Construct exactly-at-floor: s=1.0, l=0.1 -> hs = 0.05, 0.02(min) ->
    # rt = 0.14; mid credit 0.90; k = 0.90/0.14
    k = 0.90 / 0.14
    assert backtest_lab.passes_credit_width_floor(1.0, 0.1, 0.05, 0.02, k)
    assert not backtest_lab.passes_credit_width_floor(1.0, 0.1, 0.05, 0.02, k + 1e-9)


# --- regret split ------------------------------------------------------------

def _menu_row(cycle_id, underlying, pnl, credit=100.0, contracts=1,
              status="closed_profit", closed_at="2026-12-29 18:00:00+00:00",
              opened_at="2026-12-28 15:00:00+00:00"):
    return {
        "cycle_id": cycle_id, "underlying": underlying, "direction": "bull_put",
        "short_strike": 10, "long_strike": 5, "expiration": "2027-01-08",
        "status": status, "same_as_llm": False, "credit_received": credit,
        "contracts": contracts, "realized_pnl": pnl, "closed_at": closed_at,
        "opened_at": opened_at,
    }


def test_floor_split_classification_and_touch_math():
    rows = [
        # exact width 4, credit 100 >= 3*4 -> pass; contracts=2 -> cost 8
        _menu_row(10, "SPY", 50.0, credit=100.0, contracts=2),
        # exact width 18, credit 20 < 54 -> fail; touch 30-18
        _menu_row(11, "GLD", 30.0, credit=20.0),
        # no width for cycle 12 -> GLD median 18; credit 60 >= 54 -> pass
        _menu_row(12, "GLD", -10.0, credit=60.0),
        # QQQ never measured -> unknown, in neither side, no drag
        _menu_row(13, "QQQ", 40.0),
    ]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10, 11, 12, 13},
        entry_widths={(10, "SPY"): 4.0, (11, "GLD"): 18.0},
    )
    assert s["deadline_window_floor_ratio"] == shadow_book.CREDIT_TO_WIDTH_FLOOR == 3.0
    assert s["deadline_window_floor_pass_count"] == 2
    assert s["deadline_window_floor_pass_usd"] == 40.0          # 50 - 10
    assert s["deadline_window_floor_pass_touch_usd"] == 14.0    # 42 - 28
    assert s["deadline_window_floor_fail_count"] == 1
    assert s["deadline_window_floor_fail_usd"] == 30.0
    assert s["deadline_window_floor_fail_touch_usd"] == 12.0
    # unknown row counted only in the existing unknown field
    assert s["deadline_window_width_unknown_count"] == 1
    # the split is a partition of the priced rows: touch sides + unknown mids
    # reconcile with the existing headline
    assert s["deadline_window_total_touch_usd"] == 66.0         # 110 - 44


def test_floor_split_passes_at_exact_multiple():
    rows = [_menu_row(10, "GLD", 5.0, credit=54.0)]  # 54 == 3 * 18
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10}, entry_widths={(10, "GLD"): 18.0},
    )
    assert s["deadline_window_floor_pass_count"] == 1
    assert s["deadline_window_floor_fail_count"] == 0


def test_floor_split_excludes_pre_mid_confirm_stops():
    rows = [_menu_row(10, "SPY", -80.0, credit=100.0, status="closed_stop",
                      closed_at="2026-12-09 18:00:00+00:00")]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10}, entry_widths={(10, "SPY"): 4.0},
    )
    assert s["deadline_window_pre_mid_confirm_stop_count"] == 1
    assert s["deadline_window_floor_pass_count"] == 0
    assert s["deadline_window_floor_fail_count"] == 0


def test_floor_split_empty_outside_deadline_window():
    rows = [_menu_row(10, "SPY", 50.0)]
    s = shadow_book.regret_summary(rows, entry_widths={(10, "SPY"): 4.0})
    assert s["deadline_window_floor_pass_count"] == 0
    assert s["deadline_window_floor_fail_count"] == 0
    assert s["deadline_window_floor_pass_usd"] == 0.0


def test_table_rows_carry_credit():
    s = shadow_book.regret_summary([_menu_row(10, "SPY", 50.0, credit=33.5)])
    assert s["rows"][0]["credit_usd"] == 33.5


# --- trend view (2026-12-31) --------------------------------------------------

def test_table_rows_carry_opened_at():
    s = shadow_book.regret_summary([_menu_row(10, "SPY", 50.0)])
    assert s["rows"][0]["opened_at"] == "2026-12-28 15:00:00+00:00"
    s = shadow_book.regret_summary([dict(_menu_row(10, "SPY", 50.0), opened_at=None)])
    assert s["rows"][0]["opened_at"] is None


def test_floor_daily_groups_by_entry_day_and_reconciles():
    rows = [
        # day 1: pass (width 4, credit 100 >= 12), contracts=2 -> cost 8
        _menu_row(10, "SPY", 50.0, credit=100.0, contracts=2,
                  opened_at="2026-12-29 15:00:00+00:00"),
        # day 1: fail (width 18, credit 20 < 54)
        _menu_row(11, "GLD", 30.0, credit=20.0,
                  opened_at="2026-12-29 18:30:00+00:00"),
        # day 2: pass via GLD median width 18 (credit 60 >= 54)
        _menu_row(12, "GLD", -10.0, credit=60.0,
                  opened_at="2026-12-30 15:00:00+00:00"),
    ]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10, 11, 12},
        entry_widths={(10, "SPY"): 4.0, (11, "GLD"): 18.0},
    )
    daily = s["deadline_window_floor_daily"]
    assert list(daily.keys()) == ["2026-12-29", "2026-12-30"]
    assert daily["2026-12-29"] == {
        "pass_n": 1, "pass_usd": 50.0, "pass_touch_usd": 42.0,
        "fail_n": 1, "fail_usd": 30.0, "fail_touch_usd": 12.0,
    }
    assert daily["2026-12-30"] == {
        "pass_n": 1, "pass_usd": -10.0, "pass_touch_usd": -28.0,
        "fail_n": 0, "fail_usd": 0.0, "fail_touch_usd": 0.0,
    }
    # daily buckets partition the cumulative split exactly
    assert sum(d["pass_n"] for d in daily.values()) == s["deadline_window_floor_pass_count"]
    assert sum(d["fail_n"] for d in daily.values()) == s["deadline_window_floor_fail_count"]
    assert sum(d["pass_usd"] for d in daily.values()) == s["deadline_window_floor_pass_usd"]
    assert sum(d["fail_touch_usd"] for d in daily.values()) == s["deadline_window_floor_fail_touch_usd"]


def test_floor_by_underlying_split():
    rows = [
        _menu_row(10, "SPY", 50.0, credit=100.0, contracts=2),  # pass
        _menu_row(11, "GLD", 30.0, credit=20.0),                # fail
        _menu_row(12, "GLD", -10.0, credit=60.0),               # pass (median 18)
    ]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10, 11, 12},
        entry_widths={(10, "SPY"): 4.0, (11, "GLD"): 18.0},
    )
    by_u = s["deadline_window_floor_by_underlying"]
    assert set(by_u) == {"GLD", "SPY"}
    assert by_u["SPY"] == {
        "pass_n": 1, "pass_usd": 50.0, "pass_touch_usd": 42.0,
        "fail_n": 0, "fail_usd": 0.0, "fail_touch_usd": 0.0,
    }
    assert by_u["GLD"] == {
        "pass_n": 1, "pass_usd": -10.0, "pass_touch_usd": -28.0,
        "fail_n": 1, "fail_usd": 30.0, "fail_touch_usd": 12.0,
    }


def test_floor_daily_missing_opened_at_is_unknown():
    rows = [dict(_menu_row(10, "SPY", 50.0), opened_at=None)]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10}, entry_widths={(10, "SPY"): 4.0},
    )
    assert list(s["deadline_window_floor_daily"].keys()) == ["unknown"]


def test_floor_breakdowns_exclude_unknown_width_and_pre_era_stops():
    rows = [
        # QQQ never width-measured -> in neither cumulative side, so in no bucket
        _menu_row(13, "QQQ", 40.0),
        # pre-mid-confirm stop -> excluded symmetrically with the headline
        _menu_row(14, "SPY", -80.0, status="closed_stop",
                  closed_at="2026-12-09 18:00:00+00:00"),
    ]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={13, 14}, entry_widths={(14, "SPY"): 4.0},
    )
    assert s["deadline_window_floor_daily"] == {}
    assert s["deadline_window_floor_by_underlying"] == {}
