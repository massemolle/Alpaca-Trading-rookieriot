"""Book-context facts for the judge (2026-09-02): six identical QQQ 725/730
bear calls were stacked in one day (cycles 53, 54, 62, 63, 65, 66), each
cycle's reasoning claiming budget restraint — the fact packet contained no
book state, so the judge could not know it was re-buying the same position.
These tests pin the {TICKER}_OPEN_SPREADS / {TICKER}_OPEN_MAX_LOSS facts and
their coupling to the reasoner prompt.

Strike-level detail (2026-12-02, cycles 1171/1173): counts alone still let the
judge "deliberately add" the exact strikes and expiration it already held —
{TICKER}_OPEN_POSITIONS and {TICKER}_DUPLICATE_OF_HELD close that gap."""
from __future__ import annotations

import re
from datetime import date

import bot
import llm_reasoner
from spread_builder import SpreadPlan

AS_OF = "2026-09-02T19:30:00+00:00"


def _facts(tkr, counts, exposure, details=None, plan=None):
    return {f["fact_id"]: f
            for f in bot._book_context_facts(tkr, AS_OF, counts, exposure, details, plan)}


def _plan(short=62.5, long=57.5, exp=date(2026, 12, 18), direction="bull_put"):
    return SpreadPlan(
        underlying="XLE", direction=direction, expiration=exp,
        short_strike=short, long_strike=long,
        short_symbol="XLE261218P00062500", long_symbol="XLE261218P00057500",
        credit_estimate=58.0, max_loss=442.0,
    )


HELD_XLE = {"direction": "bull_put", "short_strike": 62.5, "long_strike": 57.5,
            "expiration": "2026-12-18", "contracts": 1}


def test_held_underlying_reports_count_and_exposure():
    facts = _facts("QQQ", {"QQQ": 6, "SPY": 1}, {"QQQ": 2509.999, "SPY": 436.5})
    assert facts["QQQ_OPEN_SPREADS"]["value"] == 6
    assert facts["QQQ_OPEN_MAX_LOSS"]["value"] == 2510.0  # rounded to cents


def test_unheld_underlying_reports_zero():
    facts = _facts("XLK", {"QQQ": 6}, {"QQQ": 2510.0})
    assert facts["XLK_OPEN_SPREADS"]["value"] == 0
    assert facts["XLK_OPEN_MAX_LOSS"]["value"] == 0.0


def test_unheld_underlying_has_no_position_detail_facts():
    # The detail facts are emitted only when something is held — a "none"
    # placeholder would invite spurious citations on every empty-book cycle.
    facts = _facts("XLK", {"QQQ": 6}, {"QQQ": 2510.0},
                   {"QQQ": [HELD_XLE]}, _plan())
    assert "XLK_OPEN_POSITIONS" not in facts
    assert "XLK_DUPLICATE_OF_HELD" not in facts


def test_held_underlying_lists_positions():
    held = [HELD_XLE,
            {"direction": "bull_put", "short_strike": 60.0, "long_strike": 55.0,
             "expiration": "2026-12-14", "contracts": 2}]
    facts = _facts("XLE", {"XLE": 2}, {"XLE": 880.0}, {"XLE": held})
    assert facts["XLE_OPEN_POSITIONS"]["value"] == (
        "bull_put 62.5/57.5 exp 2026-12-18; bull_put 60/55 exp 2026-12-14 x2"
    )


def test_exact_duplicate_is_flagged_true():
    facts = _facts("XLE", {"XLE": 1}, {"XLE": 436.0}, {"XLE": [HELD_XLE]}, _plan())
    assert facts["XLE_DUPLICATE_OF_HELD"]["value"] is True


def test_different_strikes_or_expiry_flag_false():
    # An add at different strikes, a different expiration, or the other
    # direction is NOT a duplicate — only the exact same vertical is.
    for plan in (
        _plan(short=60.0, long=55.0),
        _plan(exp=date(2026, 12, 14)),
        _plan(direction="bear_call"),
    ):
        facts = _facts("XLE", {"XLE": 1}, {"XLE": 436.0}, {"XLE": [HELD_XLE]}, plan)
        assert facts["XLE_DUPLICATE_OF_HELD"]["value"] is False


def test_no_plan_means_no_duplicate_fact():
    facts = _facts("XLE", {"XLE": 1}, {"XLE": 436.0}, {"XLE": [HELD_XLE]})
    assert "XLE_OPEN_POSITIONS" in facts
    assert "XLE_DUPLICATE_OF_HELD" not in facts


def _all_facts():
    return bot._book_context_facts("XLE", AS_OF, {"XLE": 1}, {"XLE": 436.0},
                                   {"XLE": [HELD_XLE]}, _plan())


def test_facts_carry_full_provenance():
    # D10: every packet fact has provenance; missing keys would break the
    # journal/dashboard contract the other seven facts follow.
    facts = _all_facts()
    assert len(facts) == 4
    for fact in facts:
        assert set(fact) == {"fact_id", "value", "as_of", "source", "quality", "derivation"}
        assert fact["as_of"] == AS_OF
        assert fact["source"] == "db.open_spreads"
        assert fact["quality"] == "computed"


def test_fact_ids_are_citable():
    # _check_citations extracts [A-Z0-9_.]+ — the new ids must match, or every
    # legitimate citation would log a spurious unknown-fact warning.
    pattern = re.compile(r"^[A-Z0-9_.]+$")
    for fact in _all_facts():
        assert pattern.match(fact["fact_id"])


def test_prompt_names_all_book_facts():
    # The prompt teaches the judge what the facts mean; if the facts are ever
    # renamed or dropped, the prompt guidance must move with them.
    assert "_OPEN_SPREADS" in llm_reasoner.SYSTEM_PROMPT
    assert "_OPEN_MAX_LOSS" in llm_reasoner.SYSTEM_PROMPT
    assert "_OPEN_POSITIONS" in llm_reasoner.SYSTEM_PROMPT
    assert "_DUPLICATE_OF_HELD" in llm_reasoner.SYSTEM_PROMPT
