"""Real-width measurement (2026-12-28) — offline.

The 2026-12-14 lab session (W experiment) showed quote width ALONE moves lab
L3 from +$11/trade to the shadow book's −$20/close — the live-vs-lab gap in
one variable. But the standing proposal "measure REAL width from the
journals" turned out to be impossible: the only option-quote fact journaled
was the mid-derived {TKR}_CREDIT_EST, which destroys the width. These tests
pin the fix: build_spread captures each chosen leg's quoted ask−bid on the
SpreadPlan, and find_candidates journals {TKR}_ROUND_TRIP_WIDTH_EST =
(short width + long width) × 100 — the quoted cost of crossing both legs'
full spread once over an entry+exit round trip — omitting the fact (never
zeroing it) when a leg width is unknown.
"""
from __future__ import annotations

import asyncio
import dataclasses
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot
import risk_gate
import spread_builder
from spread_builder import _width_from_snapshot, build_spread
from signals.swing import Signal
from tests.conftest import make_plan, snapshot
from tests.test_spread_builder_otm import ChainMCP, _chain


@pytest.fixture(autouse=True)
def _clear_contract_cache():
    spread_builder._contract_cache.clear()
    yield
    spread_builder._contract_cache.clear()


# ---------------------------------------------------------------------------
# _width_from_snapshot
# ---------------------------------------------------------------------------

def test_width_from_snapshot_is_quoted_ask_minus_bid():
    assert _width_from_snapshot(snapshot(0.45, 0.50)) == pytest.approx(0.05)


def test_width_from_snapshot_missing_or_one_sided_quote_is_none():
    assert _width_from_snapshot({}) is None
    assert _width_from_snapshot({"latestQuote": None}) is None
    assert _width_from_snapshot({"latestQuote": {"bp": 0.45, "ap": None}}) is None
    assert _width_from_snapshot({"latestQuote": {"bp": None, "ap": 0.50}}) is None


def test_legacy_plans_default_to_unknown_width():
    # Plans built before this field existed (and test fixtures that don't set
    # it) must read as "width unknown", never as zero width.
    plan = make_plan()
    assert plan.short_leg_width is None
    assert plan.long_leg_width is None


# ---------------------------------------------------------------------------
# build_spread captures the chosen legs' widths
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_build_spread_records_each_chosen_legs_width():
    contracts, snaps = _chain("TSTW", "call", {
        105.0: (1.00, 1.10),
        110.0: (0.45, 0.50),
        115.0: (0.20, 0.22),
    })
    plan = await build_spread(ChainMCP(contracts, snaps), "TSTW", "short",
                              spot_price=100.0, realized_vol=0.30)
    assert plan is not None
    # Whichever strikes won delta targeting, the recorded widths must be the
    # ask−bid of exactly the legs the plan names.
    for symbol, width in [(plan.short_symbol, plan.short_leg_width),
                          (plan.long_symbol, plan.long_leg_width)]:
        q = snaps[symbol]["latestQuote"]
        assert width == pytest.approx(q["ap"] - q["bp"])


# ---------------------------------------------------------------------------
# find_candidates journals the round-trip width fact
# ---------------------------------------------------------------------------

def _pin_risk(monkeypatch):
    risk = dataclasses.replace(
        risk_gate.config.risk, max_concurrent_spreads=8, min_dte=7, max_dte=21,
    )
    cfg = dataclasses.replace(risk_gate.config, risk=risk)
    monkeypatch.setattr(risk_gate, "config", cfg)


def _run_find_candidates(monkeypatch, plan):
    _pin_risk(monkeypatch)

    monkeypatch.setattr(bot, "get_universe", lambda: ["SPY"])
    monkeypatch.setattr(
        bot, "filter_universe",
        lambda universe, client, rejections_out=None: [SimpleNamespace(symbol="SPY")],
    )
    monkeypatch.setattr(
        bot, "generate_swing_signals",
        lambda tickers, client: [
            Signal(ticker="SPY", direction="long", strength=0.5,
                   indicators={}, reasoning=["test"]),
        ],
    )
    monkeypatch.setattr(
        bot, "_apply_trend_and_volatility_filters",
        lambda client, signals: ([(s, 0.15, {}) for s in signals], []),
    )
    monkeypatch.setattr(
        bot.protections, "check_underlying",
        lambda ticker: SimpleNamespace(allowed=True, reasons=[]),
    )
    monkeypatch.setattr(bot.db, "get_live_spreads", lambda: [])

    async def fake_build_spread(mcp, ticker, direction, **kwargs):
        return plan

    monkeypatch.setattr(bot, "build_spread", fake_build_spread)

    client = SimpleNamespace(
        get_latest_quote=lambda symbol: {"bid_price": 99.90, "ask_price": 100.10},
    )
    account = {"equity": 100_000.0, "daily_pl_pct": 0.0}
    return asyncio.run(bot.find_candidates(
        None, client, account, 0, capacity_waived=False,
    ))


def _fact(candidate: dict, fact_id: str) -> dict | None:
    return next((f for f in candidate["facts"] if f["fact_id"] == fact_id), None)


def test_round_trip_width_fact_published_from_plan_widths(monkeypatch):
    plan = make_plan(short_leg_width=0.05, long_leg_width=0.02)
    candidates, _ = _run_find_candidates(monkeypatch, plan)
    assert len(candidates) == 1
    fact = _fact(candidates[0], "SPY_ROUND_TRIP_WIDTH_EST")
    assert fact is not None
    assert fact["value"] == pytest.approx(7.0)  # (0.05 + 0.02) × 100
    assert fact["quality"] == "indicative_delayed"


def test_round_trip_width_fact_omitted_when_width_unknown(monkeypatch):
    candidates, _ = _run_find_candidates(monkeypatch, make_plan())
    assert len(candidates) == 1
    assert _fact(candidates[0], "SPY_ROUND_TRIP_WIDTH_EST") is None
