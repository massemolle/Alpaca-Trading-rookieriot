"""Width-aware stop walk in the lab (the W configs, 2026-12-14).

walk_width_exits is the pure exit walk behind backtest_lab's W experiment:
marks pay lab_real_prices' half-spread; the stop fires on the marketable
cost (the live real-book rule) and, with mid_confirm, also requires the mid
cost to breach (shadow_book's D32 rule). These tests pin the trigger logic
with hand-built quote paths — no Black-Scholes, no network.

Quote tuples are (day, short_mid, long_mid, dte_left); credits/marks are
$/contract. With the default floor ($0.02/leg) the marketable cost sits
$4/contract above the mid cost once both legs are at the floor.
"""
from __future__ import annotations

import pandas as pd
import pytest

from backtest_lab import simulate_trade_width, walk_width_exits

KW = dict(profit_target_pct=0.50, stop_loss_multiple=2.0,
          half_spread_pct=0.05, min_half_spread=0.02)


def test_width_only_breach_stops_ask_mode_but_holds_with_mid_confirm():
    # The D32 scenario: $0.10 credit, stop level $20. Mid cost 16 never
    # breaches; the floor half-spreads push the marketable cost to exactly 20.
    quotes = [("d1", 0.17, 0.01, 3.0)]
    day, reason, pnl = walk_width_exits(10.0, quotes, mid_confirm=False, **KW)
    assert (day, reason) == ("d1", "stop")
    assert pnl == pytest.approx(10.0 - 20.0)

    # Same path with mid confirmation: holds through d1, settles at expiry
    # on d2 for a profit instead of booking a width-only stop.
    quotes_held = quotes + [("d2", 0.02, 0.003, 0.5)]
    day, reason, pnl = walk_width_exits(10.0, quotes_held, mid_confirm=True, **KW)
    assert (day, reason) == ("d2", "expiry")
    assert pnl > 0


def test_real_breach_stops_in_both_modes_and_books_marketable_cost():
    # Mid cost 220 breaches the $200 level on its own: both modes stop on the
    # same day, and the confirmed stop still pays the spread (mark 234.5).
    quotes = [("d1", 2.50, 0.30, 5.0)]
    for mid_confirm in (False, True):
        day, reason, pnl = walk_width_exits(100.0, quotes, mid_confirm=mid_confirm, **KW)
        assert (day, reason) == ("d1", "stop")
        assert pnl == pytest.approx(100.0 - 234.5)


def test_profit_target_identical_in_both_modes():
    quotes = [("d1", 0.40, 0.05, 5.0)]
    for mid_confirm in (False, True):
        day, reason, pnl = walk_width_exits(100.0, quotes, mid_confirm=mid_confirm, **KW)
        assert (day, reason) == ("d1", "profit_target")
        assert pnl == pytest.approx(100.0 - 39.0)


def test_data_end_is_labeled_and_marks_to_last():
    quotes = [("d1", 0.90, 0.20, 5.0), ("d2", 0.85, 0.18, 4.0)]
    day, reason, _pnl = walk_width_exits(100.0, quotes, mid_confirm=True, **KW)
    assert (day, reason) == ("d2", "data_end")


def test_simulate_trade_width_differs_only_on_stops():
    # Flat tape: theta decay, no stop scenario — both modes must book the
    # identical trade (mid confirmation may only change stop exits).
    idx = pd.bdate_range("2026-01-05", periods=40)
    df = pd.DataFrame({"close": [100.0] * 40}, index=idx)
    t_ask = simulate_trade_width(df, 0, "long", 100.0, 0.20, mid_confirm=False)
    t_mid = simulate_trade_width(df, 0, "long", 100.0, 0.20, mid_confirm=True)
    assert t_ask is not None and t_mid is not None
    assert t_ask.exit_reason != "stop"
    assert (t_ask.exit_date, t_ask.exit_reason, t_ask.pnl) == (
        t_mid.exit_date, t_mid.exit_reason, t_mid.pnl)
