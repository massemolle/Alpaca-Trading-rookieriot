"""Virtual stops need the quote-width-free mid to agree before they book.

Live evidence 2026-12-09 (first latch-darkness probe day, D31): four menu
rows booked closed_stop at −$194.5..−$264.5 — −8x..−10x their credit, versus
a historical virtual-stop cluster of −1x..−2.25x — on far-OTM spreads whose
short strikes were never within ~3% of spot all session (SPY 693/690 bull
put "stopped" near full width while SPY never traded below ~717; IWM 283/288
bear call booked −$231 with IWM's high ~274). The ask-based cost-to-close
(short ask − long bid) breached 2x credit on bid/ask width alone, and a
token short-leg bid defeated the 2026-09-25 two_sided guard. Those numbers
flowed straight into deadline_window_* — the figure the operator's
extend-or-stop decision reads.

Pinned here:
- executor_mcp.get_spread_close_quotes returns the marketable cost (old
  math, unchanged), the short-leg sidedness (old flag, unchanged) and a
  mid-based cost; the mid is None on a bid-less short, and the long leg's
  mid falls back to its bid when its ask is empty (can only OVERSTATE the
  mid cost — easier confirmation, bounded by the old always-confirm
  behavior);
- get_spread_mark_detail keeps its exact 2-tuple contract (bot.py's real
  book and emergency_flatten's get_spread_mark are built on it);
- shadow_book.manage_open realizes a virtual stop only when the mid cost
  also breaches stop_loss_multiple × credit; a width-only breach holds the
  row and the last honest mark stands;
- a confirmed stop still books the MARKETABLE cost (real closes pay the
  spread too), not the mid;
- the profit target and the DTE/expiry settlement paths never require mid
  confirmation.
"""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import date, timedelta

import pytest

import executor_mcp
import risk_gate
import shadow_book
from tests.conftest import FakeMCP, snapshot


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


SHORT = "SPY261221P00693000"
LONG = "SPY261221P00690000"


# ------------------------------------------------ get_spread_close_quotes math

def test_close_quotes_marketable_cost_and_mid():
    # Short 0.20 x 3.00 (the junk-ask shape: token bid, inflated ask),
    # long 0.01 x 0.05. Marketable cost (3.00 − 0.01)·100 = 299; mid cost
    # (1.60 − 0.03)·100 = 157.
    mcp = FakeMCP({SHORT: snapshot(0.20, 3.00), LONG: snapshot(0.01, 0.05)})
    cost, two_sided, mid = run(executor_mcp.get_spread_close_quotes(mcp, SHORT, LONG))
    assert cost == pytest.approx(299.0)
    assert two_sided is True
    assert mid == pytest.approx(157.0)


def test_close_quotes_bidless_short_has_no_mid():
    # An ask-only mid is still fictional: no bid, no confirmation basis.
    mcp = FakeMCP({SHORT: snapshot(0.0, 2.50), LONG: snapshot(0.01, 0.05)})
    cost, two_sided, mid = run(executor_mcp.get_spread_close_quotes(mcp, SHORT, LONG))
    assert cost == pytest.approx(249.0)
    assert two_sided is False
    assert mid is None


def test_close_quotes_long_askless_falls_back_to_bid():
    # Long book 0.10 x (empty): long mid falls back to its bid, which
    # overstates the mid cost — (1.00 − 0.10)·100 = 90, not lower.
    mcp = FakeMCP({SHORT: snapshot(0.50, 1.50), LONG: snapshot(0.10, 0.0)})
    cost, two_sided, mid = run(executor_mcp.get_spread_close_quotes(mcp, SHORT, LONG))
    assert cost == pytest.approx(140.0)
    assert two_sided is True
    assert mid == pytest.approx(90.0)


def test_close_quotes_missing_leg_is_none():
    mcp = FakeMCP({SHORT: snapshot(0.20, 0.30)})  # long symbol absent
    cost, two_sided, mid = run(executor_mcp.get_spread_close_quotes(mcp, SHORT, LONG))
    assert cost is None and two_sided is False and mid is None


def test_mark_detail_contract_unchanged():
    # The real book (bot.py) and get_spread_mark stay on the 2-tuple.
    mcp = FakeMCP({SHORT: snapshot(0.20, 3.00), LONG: snapshot(0.01, 0.05)})
    mark, two_sided = run(executor_mcp.get_spread_mark_detail(mcp, SHORT, LONG))
    assert mark == pytest.approx(299.0)
    assert two_sided is True


# ------------------------------------------- manage_open: stop confirmation

def _row(**over) -> dict:
    row = {
        "id": 1,
        "short_symbol": SHORT,
        "long_symbol": LONG,
        "credit_received": "100.0",
        "contracts": 1,
        "expiration": "2099-01-01",  # far out: DTE force-close stays False
    }
    row.update(over)
    return row


def _wire(monkeypatch, *, rows, mark, two_sided, mid):
    # Pin the exit limits AND the contest end (2026-10-04 lesson: unpinned,
    # these tests measure the calendar, not the guard).
    far_future = (date.today() + timedelta(days=365)).isoformat() + "T15:00:00+00:00"
    monkeypatch.setattr(
        risk_gate, "config",
        dataclasses.replace(
            risk_gate.config,
            risk=dataclasses.replace(
                risk_gate.config.risk,
                profit_target_pct=0.50, stop_loss_multiple=2.0,
                contest_end_utc=far_future,
            ),
        ),
    )
    marks: list[tuple] = []
    closes: list[tuple] = []
    monkeypatch.setattr(shadow_book, "_get_open", lambda: rows)
    monkeypatch.setattr(shadow_book, "_mark", lambda rid, m: marks.append((rid, m)))
    monkeypatch.setattr(
        shadow_book, "_close", lambda rid, status, pnl: closes.append((rid, status, pnl))
    )

    async def fake_close_quotes(mcp, short, long):
        return mark, two_sided, mid

    monkeypatch.setattr(executor_mcp, "get_spread_close_quotes", fake_close_quotes)
    return marks, closes


@pytest.mark.asyncio
async def test_width_only_breach_holds_the_row(monkeypatch):
    # The 2026-12-09 shape: marketable cost 2.5x credit, mid nowhere near
    # the 2x threshold. The row holds; the honest mark is still stored.
    marks, closes = _wire(monkeypatch, rows=[_row()], mark=250.0, two_sided=True, mid=120.0)
    await shadow_book.manage_open(None, market_open=True)
    assert marks == [(1, 250.0)]
    assert closes == []


@pytest.mark.asyncio
async def test_mid_confirmed_stop_books_marketable_cost(monkeypatch):
    # Mid breaches 2x credit too → a real loss. Books at the marketable
    # cost (−150), not the mid: real closes pay the spread as well.
    marks, closes = _wire(monkeypatch, rows=[_row()], mark=250.0, two_sided=True, mid=210.0)
    await shadow_book.manage_open(None, market_open=True)
    assert closes == [(1, "closed_stop", -150.0)]


@pytest.mark.asyncio
async def test_missing_mid_cannot_confirm_a_stop(monkeypatch):
    # Defensive: a breaching ask-mark with no assessable mid never books.
    marks, closes = _wire(monkeypatch, rows=[_row()], mark=250.0, two_sided=True, mid=None)
    await shadow_book.manage_open(None, market_open=True)
    assert marks == [(1, 250.0)]
    assert closes == []


@pytest.mark.asyncio
async def test_profit_target_needs_no_confirmation(monkeypatch):
    # An inflated ask can only UNDERSTATE captured profit (2026-09-25 rule):
    # a winner closing on the ask-based mark is honest without a mid.
    marks, closes = _wire(monkeypatch, rows=[_row()], mark=40.0, two_sided=True, mid=None)
    await shadow_book.manage_open(None, market_open=True)
    assert closes == [(1, "closed_profit", 60.0)]


@pytest.mark.asyncio
async def test_expiry_settlement_needs_no_confirmation(monkeypatch):
    # The DTE force-close is settlement, not a stop: it realizes at the
    # marketable cost even when the mid would not confirm a stop.
    marks, closes = _wire(
        monkeypatch,
        rows=[_row(expiration=(date.today() + timedelta(days=1)).isoformat())],
        mark=250.0, two_sided=True, mid=120.0,
    )
    await shadow_book.manage_open(None, market_open=True)
    assert closes == [(1, "closed_expiry", -150.0)]


@pytest.mark.asyncio
async def test_contracts_scale_the_confirmed_stop(monkeypatch):
    # Outcome math unchanged: (credit − mark) × contracts.
    marks, closes = _wire(
        monkeypatch, rows=[_row(contracts=3)], mark=250.0, two_sided=True, mid=210.0
    )
    await shadow_book.manage_open(None, market_open=True)
    assert closes == [(1, "closed_stop", -450.0)]
