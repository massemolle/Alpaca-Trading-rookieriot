"""Menu-only screening after the contest deadline (2026-12-08) — offline.

CONTEST_END_UTC expired on 2026-12-06 and the entry latch never un-latches
(by design — the 2026-09-04 churn incident). But the latch was also
suppressing screening, the D29 halt probe and every virtual book: 12-07 and
12-08 produced ZERO menu rows, so the operator's extend-or-stop decision has
no evidence of what the darkness costs. Doctrine (D26, D29): suppress
execution, not evidence. These tests pin the pieces:

(1) should_force_close's contest_trigger opt-out disables ONLY the contest
    window trigger — the DTE trigger always fires, and the default keeps
    the latched flush (the 09-04 symmetry);
(2) shadow_book flushes pre-deadline rows exactly as before (pinned 12-07
    behavior) but holds rows OPENED after the deadline to their normal
    profit/stop/DTE exits — a missing or unparseable opened_at reads as
    pre-deadline (conservative: the flush stays live);
(3) regret_summary segregates post-deadline rows into deadline_window_*
    fields, apart from the judge's dropped stats, the cap window and the
    halt window — and the latch outranks the halt (same precedence as
    bot._skip_reasoning);
(4) resolved_dropped_cycles never asks for the (nonexistent) drop reasoning
    of a deadline-probe cycle;
(5) evening_context tells deadline probes from cap/halt probes by the
    journaled deadline prefix, which is pinned against _skip_reasoning's
    actual output;
(6) structural pins on bot.run_cycle: the probe branch exists, is gated on
    contest_deadline_passed(), and never adds an unconditional breaker
    waiver.

Every test pins contest_end_utc explicitly (2026-10-04 / 2026-12-07 lesson:
never let these tests measure the calendar).
"""
from __future__ import annotations

import dataclasses
import inspect
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot
import evening_context
import executor_mcp
import protections
import risk_gate
import shadow_book

# The real expired value, 2026-12-06T17:58:16Z — tests pin it so they stay
# deterministic when the operator later extends the env value.
PAST_END = "2026-12-06T17:58:16+00:00"
PRE_DEADLINE_OPEN = "2026-12-03 17:32:37.041569+00:00"   # DB timestamp shape
POST_DEADLINE_OPEN = "2026-12-09 14:30:10.123456+00:00"
FAR_EXPIRY = date(2099, 1, 1)


def _pin_contest_end(monkeypatch, value: str = PAST_END) -> None:
    pinned = dataclasses.replace(
        risk_gate.config,
        risk=dataclasses.replace(risk_gate.config.risk, contest_end_utc=value),
    )
    monkeypatch.setattr(risk_gate, "config", pinned)


# ---------------------------------------------------------------------------
# should_force_close: the opt-out is contest-trigger-only
# ---------------------------------------------------------------------------

def test_default_contest_trigger_stays_latched(monkeypatch):
    # The 09-04 symmetry: with no kwarg, a far-dated spread is still flushed
    # forever after the deadline. Real-book callers pass nothing.
    _pin_contest_end(monkeypatch)
    force, reason = risk_gate.should_force_close(expiration=FAR_EXPIRY)
    assert force and "contest deadline" in reason


def test_contest_trigger_optout_skips_window_only(monkeypatch):
    _pin_contest_end(monkeypatch)
    force, reason = risk_gate.should_force_close(
        expiration=FAR_EXPIRY, contest_trigger=False,
    )
    assert not force and reason is None


def test_contest_trigger_optout_never_disables_dte(monkeypatch):
    _pin_contest_end(monkeypatch)
    force, reason = risk_gate.should_force_close(
        expiration=date.today() + timedelta(days=1), contest_trigger=False,
    )
    assert force and "expiration" in reason


# ---------------------------------------------------------------------------
# _opened_after_deadline: row classification
# ---------------------------------------------------------------------------

def test_opened_after_deadline_classification(monkeypatch):
    _pin_contest_end(monkeypatch)
    assert shadow_book._opened_after_deadline({"opened_at": POST_DEADLINE_OPEN})
    assert not shadow_book._opened_after_deadline({"opened_at": PRE_DEADLINE_OPEN})
    # psycopg2 hands back datetime objects, not strings.
    assert shadow_book._opened_after_deadline(
        {"opened_at": datetime(2026, 12, 9, 14, 30, tzinfo=timezone.utc)})
    # Missing/garbage opened_at reads pre-deadline: the flush stays live.
    assert not shadow_book._opened_after_deadline({})
    assert not shadow_book._opened_after_deadline({"opened_at": "not-a-date"})


# ---------------------------------------------------------------------------
# manage_open: pre-deadline rows flush, post-deadline rows ride normal exits
# ---------------------------------------------------------------------------

def _row(**over) -> dict:
    row = {
        "id": 1,
        "short_symbol": "SPY261218P00700000",
        "long_symbol": "SPY261218P00695000",
        "credit_received": "100.0",
        "contracts": 1,
        "expiration": "2099-01-01",  # far out: DTE trigger stays False
        "opened_at": POST_DEADLINE_OPEN,
    }
    row.update(over)
    return row


def _wire(monkeypatch, *, rows, mark, two_sided):
    _pin_contest_end(monkeypatch)
    marks: list[tuple] = []
    closes: list[tuple] = []
    monkeypatch.setattr(shadow_book, "_get_open", lambda: rows)
    monkeypatch.setattr(shadow_book, "_mark", lambda rid, m: marks.append((rid, m)))
    monkeypatch.setattr(
        shadow_book, "_close", lambda rid, status, pnl: closes.append((rid, status, pnl))
    )

    async def fake_close_quotes(mcp, short, long):
        # mid = ask-based mark: the mid confirmation (2026-12-09) always
        # agrees, so these tests keep measuring the deadline carve-out.
        return mark, two_sided, mark

    monkeypatch.setattr(executor_mcp, "get_spread_close_quotes", fake_close_quotes)
    return marks, closes


@pytest.mark.asyncio
async def test_pre_deadline_row_still_flushed(monkeypatch):
    # Pinned 12-07 behavior: a row opened BEFORE the deadline is settled by
    # the latched contest trigger at the next open-market mark.
    marks, closes = _wire(
        monkeypatch,
        rows=[_row(opened_at=PRE_DEADLINE_OPEN)],
        mark=90.0, two_sided=True,
    )
    await shadow_book.manage_open(None, market_open=True)
    assert closes == [(1, "closed_expiry", 10.0)]


@pytest.mark.asyncio
async def test_post_deadline_probe_row_is_held(monkeypatch):
    # Neither profit target (50%) nor stop (2x credit) is hit — the probe
    # row must stay open instead of being flushed by the latched window.
    marks, closes = _wire(monkeypatch, rows=[_row()], mark=120.0, two_sided=True)
    await shadow_book.manage_open(None, market_open=True)
    assert marks == [(1, 120.0)]
    assert closes == []


@pytest.mark.asyncio
async def test_post_deadline_probe_row_still_stops(monkeypatch):
    # The carve-out disables ONLY the contest flush: a real 2x-credit stop
    # must still realize, or darkness rows would record fictional holds.
    marks, closes = _wire(monkeypatch, rows=[_row()], mark=250.0, two_sided=True)
    await shadow_book.manage_open(None, market_open=True)
    assert closes == [(1, "closed_stop", -150.0)]


@pytest.mark.asyncio
async def test_post_deadline_probe_row_still_dte_closes(monkeypatch):
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    marks, closes = _wire(
        monkeypatch, rows=[_row(expiration=tomorrow)], mark=20.0, two_sided=True,
    )
    await shadow_book.manage_open(None, market_open=True)
    assert closes == [(1, "closed_expiry", 80.0)]


# ---------------------------------------------------------------------------
# regret_summary: deadline rows price the latch, not the judge/cap/halt
# ---------------------------------------------------------------------------

def _menu_row(cycle_id: int, *, status: str = "open", realized=None, mark=None,
              credit: float = 100.0, closed_at=None) -> dict:
    return {
        "cycle_id": cycle_id, "underlying": "SPY", "direction": "bull_put",
        "short_strike": 640.0, "long_strike": 635.0, "expiration": "2026-12-18",
        "status": status, "same_as_llm": False, "credit_received": credit,
        "contracts": 1, "realized_pnl": realized, "unrealized_mark": mark,
        "closed_at": closed_at,
    }


def test_deadline_rows_segregated_from_all_other_stats():
    rows = [
        _menu_row(1, status="closed_profit", realized=50.0),   # real judge drop
        _menu_row(2, status="closed_profit", realized=40.0),   # cap-window row
        _menu_row(3, status="closed_stop", realized=-35.0),    # halt-window row
        _menu_row(4, status="closed_profit", realized=25.0),   # deadline winner
        _menu_row(4, status="closed_stop", realized=-15.0),    # deadline loser
    ]
    summary = shadow_book.regret_summary(
        rows, capacity_cycles={2}, halted_cycles={3}, deadline_cycles={4},
    )
    assert summary["dropped_count"] == 1
    assert summary["dropped_total_usd"] == 50.0
    assert summary["cap_window_count"] == 1
    assert summary["halt_window_count"] == 1
    assert summary["deadline_window_count"] == 2
    assert summary["deadline_window_total_usd"] == 10.0
    assert summary["deadline_window_positive_count"] == 1
    assert summary["deadline_window_positive_total_usd"] == 25.0
    by_key = {(t["cycle_id"], t["outcome_usd"]): t for t in summary["rows"]}
    assert by_key[(4, 25.0)]["post_deadline"]
    assert not by_key[(4, 25.0)]["halted_entry"]
    assert not by_key[(4, 25.0)]["at_capacity"]
    assert not by_key[(1, 50.0)]["post_deadline"]


def test_deadline_era_split_isolates_pre_mid_confirm_stops():
    # D32 (live 2026-12-10): stops booked before mid confirmation could
    # realize quote width. The darkness headline the operator reads must
    # exclude them; the raw total keeps them for continuity.
    rows = [
        # pre-era width-artifact stop (the 12-09 pattern: ~8-10x credit)
        _menu_row(1, status="closed_stop", realized=-264.5, credit=30.0,
                  closed_at="2026-12-09 18:00:00+00:00"),
        # post-era confirmed stop (sane multiple)
        _menu_row(2, status="closed_stop", realized=-78.0, credit=53.0,
                  closed_at="2026-12-10 15:30:00+00:00"),
        # pre-era profit: never split — width can only delay a profit booking
        _menu_row(3, status="closed_profit", realized=39.0,
                  closed_at="2026-12-09 20:00:00+00:00"),
        # legacy stop with no closed_at counts as pre-era
        _menu_row(4, status="closed_stop", realized=-50.0),
    ]
    summary = shadow_book.regret_summary(rows, deadline_cycles={1, 2, 3, 4})
    assert summary["deadline_window_count"] == 4
    assert summary["deadline_window_total_usd"] == -353.5
    assert summary["deadline_window_pre_mid_confirm_stop_count"] == 2
    assert summary["deadline_window_pre_mid_confirm_stop_usd"] == -314.5
    assert summary["deadline_window_total_mid_confirm_usd"] == -39.0
    by_cycle = {t["cycle_id"]: t for t in summary["rows"]}
    assert by_cycle[2]["closed_at"] == "2026-12-10 15:30:00+00:00"
    assert by_cycle[4]["closed_at"] is None


def test_deadline_outranks_halt_and_cap():
    # _skip_reasoning journals the latch above the protections halt, so a
    # cycle in every set classifies as deadline — never double counted.
    rows = [_menu_row(7, status="closed_profit", realized=30.0)]
    summary = shadow_book.regret_summary(
        rows, capacity_cycles={7}, halted_cycles={7}, deadline_cycles={7},
    )
    assert summary["deadline_window_count"] == 1
    assert summary["halt_window_count"] == 0
    assert summary["cap_window_count"] == 0
    assert summary["dropped_count"] == 0


def test_no_deadline_set_preserves_existing_behavior():
    rows = [_menu_row(1, status="closed_profit", realized=50.0)]
    summary = shadow_book.regret_summary(rows, capacity_cycles=set(), halted_cycles=set())
    assert summary["dropped_count"] == 1
    assert summary["deadline_window_count"] == 0
    assert all(not t["post_deadline"] for t in summary["rows"])


def test_resolved_dropped_cycles_skips_deadline_rows():
    rows = [
        _menu_row(1, status="closed_profit", realized=50.0),
        _menu_row(4, status="closed_profit", realized=25.0),
    ]
    summary = shadow_book.regret_summary(rows, deadline_cycles={4})
    # Cycle 4 resolved profitable but the judge never saw it — there is no
    # drop reasoning in its journal to classify, so it must not be fetched.
    assert shadow_book.resolved_dropped_cycles(summary["rows"]) == [1]


# ---------------------------------------------------------------------------
# evening_context: the journaled prefix routes deadline probes
# ---------------------------------------------------------------------------

def test_split_probe_cycles_three_way():
    rows = [
        {"id": 10, "reasoning": (
            "No new positions — protections: drawdown: equity 99,166 is 3.8% "
            "below the 5-day peak (max 3%) — entries halted. Exits stay active.")},
        {"id": 11, "reasoning": (
            "No new positions — book at the concurrent-spread cap (8 open, 0 "
            "remaining budget); not screening. Exits stay active.")},
        {"id": 12, "reasoning": (
            "No new positions — contest deadline (CONTEST_END_UTC "
            "2026-12-06T17:58:16+00:00) has passed and the entry latch never "
            "un-latches: entries stay off every future cycle until the "
            "operator extends CONTEST_END_UTC. Exits stay active. Menu-only "
            "screening ran: 3 gate-approved candidate(s) tracked virtually "
            "to price the latch darkness (no LLM call, nothing executable, "
            "real entries stay latched).")},
    ]
    capacity, halted, deadline = evening_context._split_probe_cycles(rows)
    assert deadline == {12}
    assert halted == {10}
    assert capacity == {11}


def test_deadline_prefix_matches_bot_skip_reasoning():
    # The split keys off _skip_reasoning's exact deadline message; if that
    # string ever changes, this pin fails before the classification silently
    # breaks in production.
    msg = bot._skip_reasoning(
        options_level_ok=True, options_level=3, market_open=True,
        blackout=False, blackout_reason=None,
        prot=protections.ProtectionResult(allowed=True, reasons=[]),
        close_window=True,
        close_window_reason="contest deadline is within 2 hours (or already passed)",
        remaining_budget=5, open_spread_count=0, deadline_passed=True,
    )
    assert msg.startswith(evening_context._DEADLINE_SKIP_PREFIX)
    # And the deadline prefix can never collide with the halt prefix.
    assert not msg.startswith(evening_context._HALT_SKIP_PREFIX)


# ---------------------------------------------------------------------------
# bot.run_cycle: structural pins on the probe branch
# ---------------------------------------------------------------------------

def test_run_cycle_deadline_branch_structure():
    src = inspect.getsource(bot.run_cycle)
    # The branch exists and is gated on the strictly-post-deadline predicate
    # (the transient pre-deadline window must never probe).
    assert "risk_gate.contest_deadline_passed()" in src
    assert "to price the latch darkness" in src
    # The breaker waiver is conditional on the D29 drawdown-only case — the
    # deadline branch must not add an unconditional waiver (D29's own test
    # pins the count of literal `breaker_waived=True` call sites at 1).
    assert "breaker_waived=not prot.allowed" in src
    # Real entries stay latched: the probe branch must not loosen
    # screening_ok, which still requires `not close_window`.
    assert "and not close_window and prot.allowed" in src
