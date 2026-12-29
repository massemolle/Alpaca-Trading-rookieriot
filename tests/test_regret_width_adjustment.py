"""The darkness headline carries its own real-fill bound (2026-12-29).

Virtual books fill at mid; a real fill crosses real quotes. regret_summary's
deadline_window_total_touch_usd re-prices the mid-confirm headline minus the
journaled ROUND_TRIP_WIDTH_EST per row — exact when the row's own cycle
journaled a width for its underlying, per-underlying median of supplied
widths otherwise, no drag (but counted) when the underlying was never
measured. These tests pin the extraction, the fallback ladder, the contracts
scaling, and that nothing outside the deadline window moves.
"""
from __future__ import annotations

import json

import shadow_book


def _menu_row(cycle_id, underlying, pnl, contracts=1, status="closed_profit"):
    return {
        "cycle_id": cycle_id, "underlying": underlying, "direction": "bull_put",
        "short_strike": 10, "long_strike": 5, "expiration": "2027-01-08",
        "status": status, "same_as_llm": False, "credit_received": 100.0,
        "contracts": contracts, "realized_pnl": pnl,
        "closed_at": "2026-12-29 18:00:00+00:00",
    }


def _journal_row(cycle_id, ticker, width, as_string=False):
    cands = [{
        "ticker": ticker,
        "facts": [
            {"fact_id": f"{ticker}_CREDIT_EST", "value": 30.0},
            {"fact_id": f"{ticker}_ROUND_TRIP_WIDTH_EST", "value": width},
        ],
    }]
    return {
        "cycle_id": cycle_id,
        "candidates": json.dumps(cands) if as_string else cands,
    }


# --- extraction ------------------------------------------------------------

def test_entry_widths_extraction_list_and_string():
    rows = [
        _journal_row(1, "SPY", 4.0),
        _journal_row(2, "GLD", 18.0, as_string=True),
        # no width fact journaled (pre-instrumentation cycle)
        {"cycle_id": 3, "candidates": [{"ticker": "QQQ", "facts": [
            {"fact_id": "QQQ_CREDIT_EST", "value": 25.0}]}]},
    ]
    w = shadow_book.entry_widths_from_journals(rows)
    assert w == {(1, "SPY"): 4.0, (2, "GLD"): 18.0}


def test_entry_widths_extraction_never_raises_on_malformed():
    rows = [
        {"cycle_id": None, "candidates": [{"facts": [
            {"fact_id": "SPY_ROUND_TRIP_WIDTH_EST", "value": 4.0}]}]},
        {"cycle_id": 4, "candidates": "not json {{"},
        {"cycle_id": 5, "candidates": [None, {"facts": None}, {}]},
        {"cycle_id": 6, "candidates": [{"facts": [
            {"fact_id": "IWM_ROUND_TRIP_WIDTH_EST", "value": "oops"},
            {"fact_id": "IWM_ROUND_TRIP_WIDTH_EST", "value": None}]}]},
    ]
    assert shadow_book.entry_widths_from_journals(rows) == {}


# --- the touch bound -------------------------------------------------------

def test_exact_width_and_contracts_scaling():
    rows = [_menu_row(10, "SPY", 50.0, contracts=3)]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10},
        entry_widths={(10, "SPY"): 4.0},
    )
    assert s["deadline_window_total_mid_confirm_usd"] == 50.0
    assert s["deadline_window_width_known_count"] == 1
    assert s["deadline_window_width_median_est_count"] == 0
    assert s["deadline_window_width_unknown_count"] == 0
    assert s["deadline_window_round_trip_cost_usd"] == 12.0  # 4.0 x 3
    assert s["deadline_window_total_touch_usd"] == 38.0


def test_median_fallback_for_unmeasured_cycle():
    # Row's own cycle (10) has no width, but GLD was measured elsewhere:
    # median of [8, 18, 23] = 18.
    rows = [_menu_row(10, "GLD", 100.0)]
    widths = {(11, "GLD"): 8.0, (12, "GLD"): 18.0, (13, "GLD"): 23.0}
    s = shadow_book.regret_summary(rows, deadline_cycles={10}, entry_widths=widths)
    assert s["deadline_window_width_known_count"] == 0
    assert s["deadline_window_width_median_est_count"] == 1
    assert s["deadline_window_round_trip_cost_usd"] == 18.0
    assert s["deadline_window_total_touch_usd"] == 82.0


def test_exact_width_beats_median():
    rows = [_menu_row(10, "GLD", 100.0)]
    widths = {(10, "GLD"): 23.0, (11, "GLD"): 8.0, (12, "GLD"): 8.0}
    s = shadow_book.regret_summary(rows, deadline_cycles={10}, entry_widths=widths)
    assert s["deadline_window_width_known_count"] == 1
    assert s["deadline_window_round_trip_cost_usd"] == 23.0


def test_unknown_underlying_counted_and_contributes_no_drag():
    rows = [
        _menu_row(10, "SPY", 50.0),
        _menu_row(10, "XLE", 30.0),  # never measured
    ]
    s = shadow_book.regret_summary(
        rows, deadline_cycles={10}, entry_widths={(10, "SPY"): 4.0},
    )
    assert s["deadline_window_width_known_count"] == 1
    assert s["deadline_window_width_unknown_count"] == 1
    assert s["deadline_window_round_trip_cost_usd"] == 4.0
    # XLE's mid outcome stays in the bound un-dragged (optimistic by that row)
    assert s["deadline_window_total_touch_usd"] == 76.0


def test_no_widths_at_all_gives_null_bound():
    rows = [_menu_row(10, "SPY", 50.0)]
    s = shadow_book.regret_summary(rows, deadline_cycles={10})
    assert s["deadline_window_total_mid_confirm_usd"] == 50.0
    assert s["deadline_window_width_unknown_count"] == 1
    assert s["deadline_window_round_trip_cost_usd"] == 0
    assert s["deadline_window_total_touch_usd"] is None


def test_pre_mid_confirm_stop_rows_charge_no_width():
    # A pre-D32 stop is excluded from the mid-confirm headline, so it must
    # not be charged a round trip against that headline either.
    stop = _menu_row(10, "SPY", -40.0, status="closed_stop")
    stop["closed_at"] = "2026-12-09 15:00:00+00:00"  # pre MID_CONFIRM_STOPS_LIVE_DATE
    win = _menu_row(11, "SPY", 50.0)
    s = shadow_book.regret_summary(
        [stop, win], deadline_cycles={10, 11},
        entry_widths={(10, "SPY"): 4.0, (11, "SPY"): 4.0},
    )
    assert s["deadline_window_total_mid_confirm_usd"] == 50.0
    assert s["deadline_window_width_known_count"] == 1
    assert s["deadline_window_round_trip_cost_usd"] == 4.0
    assert s["deadline_window_total_touch_usd"] == 46.0


def test_non_deadline_windows_unaffected_by_widths():
    dropped = _menu_row(1, "AAA", 120.0)
    capped = _menu_row(2, "BBB", 60.0)
    halted = _menu_row(3, "CCC", 40.0)
    s = shadow_book.regret_summary(
        [dropped, capped, halted],
        capacity_cycles={2}, halted_cycles={3},
        entry_widths={(1, "AAA"): 5.0, (2, "BBB"): 5.0, (3, "CCC"): 5.0},
    )
    assert s["dropped_total_usd"] == 120.0
    assert s["cap_window_total_usd"] == 60.0
    assert s["halt_window_total_usd"] == 40.0
    assert s["deadline_window_count"] == 0
    assert s["deadline_window_round_trip_cost_usd"] == 0
    assert s["deadline_window_total_touch_usd"] is None


def test_rows_carry_contracts():
    s = shadow_book.regret_summary([_menu_row(1, "AAA", 10.0, contracts=2)])
    assert s["rows"][0]["contracts"] == 2
