"""Shadow book — live ablation on the SAME executable candidate menu.

Policies:
- 'shadow': mechanical rule (selector.shadow_select)
- 'random': matched trade count AND aggregate max-loss budget to the LLM
- 'menu':   EVERY gate-approved candidate, picked or not — the full
            counterfactual menu, so the evening review can measure regret
            (profitable candidates the LLM dropped). Not an ablation arm:
            it is not risk-matched, so it must never be summed against the
            policy books above.

Virtual fills use the candidate's credit_estimate (conservative synthetic mid)
so policy attribution is comparable; real broker fills are reported separately
as execution quality on the live book.
"""
from __future__ import annotations

import json
import logging
import os
import random
import statistics
from datetime import date, datetime, timedelta, timezone

import db
import executor_mcp
import risk_gate
from selector import aggregate_max_loss

logger = logging.getLogger(__name__)

# D32 (2026-12-09, live from the 2026-12-10 open): virtual stops booked
# before this date could realize pure bid/ask width on far-OTM spreads (the
# mid-confirmation guard did not exist yet). Stops closed before this date
# are reported separately in regret_summary so the deadline-darkness
# headline the operator reads is not inflated by measurement artifacts.
MID_CONFIRM_STOPS_LIVE_DATE = "2026-12-10"

# Analysis-only (2026-12-30): the credit-to-width viability floor under
# evaluation for the candidate pipeline (a candidate is "floor-pass" when its
# booked mid credit is at least this multiple of its round-trip quote width,
# both $/contract). Used ONLY to partition the dark-window regret totals into
# a forward pass-vs-fail A/B so the filter decision accrues real-quote
# evidence daily — nothing live filters on it. Keep in sync with the lab's F
# rungs (backtest_lab.py) when the candidate value changes.
CREDIT_TO_WIDTH_FLOOR = 3.0

# Analysis-only (2027-01-01): a floor_daily day bucket enters the persistence
# scorecard only when its fail side has at least this many rows — below that,
# a per-row mid average is one or two marks, not a day's verdict. Chosen so
# roughly the latest two weeks of dark-window days score while near-empty
# early buckets stay out.
FLOOR_PERSISTENCE_MIN_FAIL_N = 5


def _record_open(cycle_id: int, policy: str, cand: dict, plan, contracts: int, same_as_llm: bool) -> None:
    with db._connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            insert into {db._schema()}.shadow_positions
                (cycle_id, policy, underlying, direction, expiration, short_strike, long_strike,
                 short_symbol, long_symbol, contracts, credit_received, max_loss, status, same_as_llm)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'open',%s)
            """,
            (cycle_id, policy, plan.underlying, plan.direction, plan.expiration.isoformat(),
             plan.short_strike, plan.long_strike, plan.short_symbol, plan.long_symbol,
             contracts, plan.credit_estimate, plan.max_loss, same_as_llm),
        )


def _get_open() -> list[dict]:
    import psycopg2.extras
    with db._connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(f"select * from {db._schema()}.shadow_positions where status='open' order by opened_at")
        return list(cur.fetchall())


def _mark(row_id: int, mark: float) -> None:
    with db._connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"update {db._schema()}.shadow_positions set unrealized_mark=%s where id=%s",
            (mark, row_id),
        )


def _close(row_id: int, status: str, realized_pnl: float | None) -> None:
    with db._connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""update {db._schema()}.shadow_positions
                set status=%s, realized_pnl=%s, closed_at=now(), unrealized_mark=NULL
                where id=%s""",
            (status, realized_pnl, row_id),
        )


def _pick_random_matched(
    candidates: list[dict],
    llm_selected: list[str],
    cycle_id: int,
) -> list[str]:
    """Match LLM on trade count and approximate aggregate max-loss budget."""
    by_ticker = {c["ticker"]: c for c in candidates}
    n_llm = len(llm_selected)
    if n_llm == 0 or not by_ticker:
        return []
    llm_risk = aggregate_max_loss(candidates, llm_selected)
    rng = random.Random(cycle_id)
    pool = sorted(by_ticker.keys())
    # Try several draws; keep the one closest under the LLM risk budget.
    best: list[str] = []
    best_gap = float("inf")
    for offset in range(20):
        rng_i = random.Random(cycle_id * 100_003 + offset)
        picks = rng_i.sample(pool, min(n_llm, len(pool)))
        risk = aggregate_max_loss(candidates, picks)
        if risk <= llm_risk + 1e-9:
            return picks
        gap = abs(risk - llm_risk)
        if gap < best_gap:
            best_gap = gap
            best = picks
    return best or rng.sample(pool, min(n_llm, len(pool)))


def open_counterfactuals(
    cycle_id: int,
    candidates: list[dict],
    llm_selected: list[str],
    shadow_selected: list[str],
    sizing_fn,
    equity: float,
    max_risk_pct: float,
) -> None:
    try:
        by_ticker = {c["ticker"]: c for c in candidates}
        random_selected = _pick_random_matched(candidates, llm_selected, cycle_id)

        for policy, picks in (("shadow", shadow_selected), ("random", random_selected)):
            for ticker in picks:
                cand = by_ticker.get(ticker)
                if cand is None or "_plan" not in cand:
                    continue
                plan = cand["_plan"]
                contracts = int(cand.get("contracts") or 0)
                if contracts < 1:
                    contracts = sizing_fn(
                        equity=equity,
                        max_loss_per_contract=plan.max_loss,
                        max_risk_pct=max_risk_pct,
                    )
                if contracts < 1:
                    continue
                _record_open(
                    cycle_id, policy, cand, plan, contracts,
                    same_as_llm=ticker in llm_selected,
                )
        logger.info(
            "shadow book: recorded shadow=%s random=%s (llm took %d)",
            shadow_selected, random_selected, len(llm_selected),
        )
    except Exception:
        logger.exception("shadow book open_counterfactuals failed (non-fatal)")


def _menu_open_symbol_pairs() -> set:
    with db._connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""select short_symbol, long_symbol from {db._schema()}.shadow_positions
                where policy='menu' and status='open'"""
        )
        return {(r[0], r[1]) for r in cur.fetchall()}


def open_menu_book(
    cycle_id: int,
    candidates: list[dict],
    llm_selected: list[str],
    sizing_fn,
    equity: float,
    max_risk_pct: float,
) -> None:
    """Virtually fill EVERY gate-approved candidate (policy='menu').

    Dedup on the open (short, long) symbol pair — an unchanged menu must not
    re-open the same spread every 30 minutes; a new episode starts only after
    the old virtual position closed. MENU_BOOK_MAX_OPEN caps marking load.
    """
    try:
        # Cap sized to the multi-day backlog: episodes stay open for days
        # (up to 14 DTE), so 20 was reached on 09-14 and 09-16 and silently
        # dropped the decision-cycle candidates regret exists to track.
        cap = int(os.environ.get("MENU_BOOK_MAX_OPEN", "40"))
        already = _menu_open_symbol_pairs()
        n_open = len(already)
        for cand in candidates:
            plan = cand.get("_plan")
            if plan is None:
                continue
            pair = (plan.short_symbol, plan.long_symbol)
            if pair in already:
                continue
            if n_open >= cap:
                logger.info("menu book: cap %d reached — skipping %s", cap, plan.underlying)
                continue
            contracts = int(cand.get("contracts") or 0)
            if contracts < 1:
                contracts = sizing_fn(
                    equity=equity,
                    max_loss_per_contract=plan.max_loss,
                    max_risk_pct=max_risk_pct,
                )
            if contracts < 1:
                continue
            _record_open(
                cycle_id, "menu", cand, plan, contracts,
                same_as_llm=cand.get("ticker") in llm_selected,
            )
            already.add(pair)
            n_open += 1
    except Exception:
        logger.exception("menu book open failed (non-fatal)")


def entry_widths_from_journals(journal_rows: list[dict]) -> dict[tuple[int, str], float]:
    """(cycle_id, underlying) -> journaled {TKR}_ROUND_TRIP_WIDTH_EST, $/contract.

    Pure extraction from decision_journal rows ({cycle_id, candidates}); the
    width fact exists only from 2026-12-29 on (the 12-28 instrumentation), so
    older cycles simply contribute nothing. Accepts candidates as a parsed
    list or a JSON string; malformed rows are skipped, never raised on.
    """
    out: dict[tuple[int, str], float] = {}
    suffix = "_ROUND_TRIP_WIDTH_EST"
    for row in journal_rows or []:
        cyc = row.get("cycle_id")
        cands = row.get("candidates")
        if isinstance(cands, str):
            try:
                cands = json.loads(cands)
            except (TypeError, ValueError):
                continue
        if cyc is None or not isinstance(cands, list):
            continue
        for cand in cands:
            for fact in (cand or {}).get("facts") or []:
                fid = str(fact.get("fact_id") or "")
                if fid.endswith(suffix) and fact.get("value") is not None:
                    try:
                        out[(cyc, fid[: -len(suffix)])] = float(fact["value"])
                    except (TypeError, ValueError):
                        pass
    return out


def regret_summary(
    menu_rows: list[dict],
    capacity_cycles: set[int] | None = None,
    halted_cycles: set[int] | None = None,
    deadline_cycles: set[int] | None = None,
    entry_widths: dict[tuple[int, str], float] | None = None,
) -> dict:
    """Pure regret computation for the evening context.

    outcome_usd per row: realized_pnl when closed; (credit − mark) × contracts
    while open and marked; None when never marked. 'Dropped' = the LLM did not
    take it (whatever the rule/random books did).

    capacity_cycles (D26, 2026-10-09): cycle ids screened menu-only while the
    real book sat at the concurrent cap. Their rows are flagged at_capacity
    and summed into the cap_window_* fields INSTEAD of dropped_* — the judge
    never saw those menus, so they price the cap, not the judge.

    halted_cycles (D29, 2026-11-27): cycle ids screened menu-only while the
    account-drawdown halt blocked entries. Same segregation, own fields
    (halt_window_*): the judge never saw these either, and they price the
    shared-account halt coupling — the standing sleeve-scoped-halt proposal's
    cost — not the cap and not the judge. A cycle in both sets counts as
    halted (the halt is the upstream suppression; see _skip_reasoning's
    precedence).

    deadline_cycles (2026-12-08): cycle ids screened menu-only after
    CONTEST_END_UTC expired (the permanent entry latch). Same segregation,
    own fields (deadline_window_*): the judge never saw these, and they
    price the cost of the latch darkness — the evidence the operator's
    extend-or-stop decision needs — not the cap, the halt, or the judge.
    The latch outranks both other suppressions (_skip_reasoning precedence),
    so a cycle in several sets counts as deadline first.

    Era split (D32, 2026-12-10): virtual stops booked before
    MID_CONFIRM_STOPS_LIVE_DATE could realize quote width, not price (no
    mid confirmation yet), so the deadline totals also report
    deadline_window_pre_mid_confirm_stop_* (those suspect stops alone) and
    deadline_window_total_mid_confirm_usd (the headline with them removed —
    the honest extend-or-stop input). Profit/expiry closes are not split:
    width inflation can only DELAY a profit booking, never fake one. A
    closed_stop row with no closed_at is legacy and counts as pre-era.

    Width bound (2026-12-29): the virtual books fill at mid, but a real fill
    would cross real quotes. entry_widths maps (cycle_id, underlying) to the
    journaled {TKR}_ROUND_TRIP_WIDTH_EST — the quoted cost, $/contract, of
    crossing both legs' full spread once over an entry+exit round trip. The
    deadline totals gain deadline_window_total_touch_usd = the mid-confirm
    headline minus that round-trip cost per row (exact journal width when the
    row's own cycle journaled one, the per-underlying median of all supplied
    widths otherwise) — the worst-case touch-fill bound; a real fill lands
    between the mid headline and this. Rows whose underlying has no measured
    width at all contribute no drag (counted in
    deadline_window_width_unknown_count — the bound is optimistic by exactly
    those rows).

    Floor A/B (2026-12-30): deadline_window_floor_* splits those same
    width-priced rows by CREDIT_TO_WIDTH_FLOOR (pass = booked mid credit >=
    floor x round-trip width, both $/contract) and reports each side's count,
    mid total, and touch total — the forward evidence for the proposed
    candidate-viability filter, accruing daily while the latch keeps the
    books dark. Analysis-only: no live path reads it.

    Trend view (2026-12-31): deadline_window_floor_daily (keyed by the row's
    entry day, 'unknown' when opened_at is missing) and
    deadline_window_floor_by_underlying re-cut the same partition, because the
    adoption rule is persistence ("fail side the loser over >= a week"), not a
    cumulative total one early cluster can dominate, and because the floor
    must be shown to be a viability signal rather than a proxy for one
    illiquid underlying. Judge persistence on the MID columns — the touch
    pass-vs-fail comparison is partly mechanical (fail rows carry large width
    relative to credit by definition, and touch subtracts that width). Rows
    also carry opened_at now, so ad-hoc day grouping no longer needs cycle-id
    range guesses.

    Verdict scorecard (2027-01-01): deadline_window_floor_persistence runs
    D35's adoption test mechanically — per scored day (fail_n >=
    FLOOR_PERSISTENCE_MIN_FAIL_N), which side's per-row MID average won — so
    the evening read is one field instead of hand-scoring the day buckets
    with a threshold that could drift night to night.
    deadline_window_floor_pass_concentration names the pass side's largest
    per-underlying mid contributor and the pass total without it, because a
    "pass side wins" verdict whose entire edge is one underlying is a ticker
    detector, not a viability filter (the 2027-01-01 read: pass +$208 mid
    overall but −$221 ex-GLD).
    """
    caps = capacity_cycles or set()
    halts = halted_cycles or set()
    deadlines = deadline_cycles or set()
    widths = entry_widths or {}
    width_medians = {
        u: statistics.median(ws)
        for u, ws in _group_widths_by_underlying(widths).items()
    }
    table = []
    for r in menu_rows:
        credit = float(r["credit_received"])
        contracts = int(r.get("contracts") or 1)
        if r.get("realized_pnl") is not None:
            outcome = float(r["realized_pnl"])
        elif r.get("unrealized_mark") is not None:
            outcome = (credit - float(r["unrealized_mark"])) * contracts
        else:
            outcome = None
        table.append({
            "cycle_id": r.get("cycle_id"),
            "underlying": r.get("underlying"),
            "direction": r.get("direction"),
            "short_strike": float(r["short_strike"]) if r.get("short_strike") is not None else None,
            "long_strike": float(r["long_strike"]) if r.get("long_strike") is not None else None,
            "expiration": str(r.get("expiration")),
            "status": r.get("status"),
            # Entry timestamp (2026-12-31): without it the dark-window rows
            # can only be day-grouped by guessing cycle-id ranges.
            "opened_at": str(r["opened_at"]) if r.get("opened_at") is not None else None,
            "closed_at": str(r["closed_at"]) if r.get("closed_at") is not None else None,
            "contracts": contracts,
            "credit_usd": round(credit, 2),
            "taken_by_llm": bool(r.get("same_as_llm")),
            "post_deadline": r.get("cycle_id") in deadlines,
            "halted_entry": r.get("cycle_id") in halts and r.get("cycle_id") not in deadlines,
            "at_capacity": (r.get("cycle_id") in caps and r.get("cycle_id") not in halts
                            and r.get("cycle_id") not in deadlines),
            "outcome_usd": round(outcome, 2) if outcome is not None else None,
        })
    dropped = [t for t in table
               if not t["taken_by_llm"] and not t["at_capacity"] and not t["halted_entry"]
               and not t["post_deadline"] and t["outcome_usd"] is not None]
    taken = [t for t in table if t["taken_by_llm"] and t["outcome_usd"] is not None]
    dropped_pos = [t for t in dropped if t["outcome_usd"] > 0]
    cap_rows = [t for t in table if t["at_capacity"] and t["outcome_usd"] is not None]
    cap_pos = [t for t in cap_rows if t["outcome_usd"] > 0]
    halt_rows = [t for t in table if t["halted_entry"] and t["outcome_usd"] is not None]
    halt_pos = [t for t in halt_rows if t["outcome_usd"] > 0]
    deadline_rows = [t for t in table if t["post_deadline"] and t["outcome_usd"] is not None]
    deadline_pos = [t for t in deadline_rows if t["outcome_usd"] > 0]
    # D32 era split: a stop booked before mid confirmation went live could be
    # pure quote width; missing closed_at means legacy, i.e. pre-era.
    deadline_pre_stops = [
        t for t in deadline_rows
        if t["status"] == "closed_stop"
        and (t["closed_at"] or "")[:10] < MID_CONFIRM_STOPS_LIVE_DATE
    ]
    deadline_pre_stop_usd = round(sum(t["outcome_usd"] for t in deadline_pre_stops), 2)
    deadline_total_usd = round(sum(t["outcome_usd"] for t in deadline_rows), 2)
    # Width bound (2026-12-29): what the mid-marked darkness would have paid
    # crossing real quotes — exact per-row width when the row's own cycle
    # journaled one, per-underlying median of supplied widths otherwise.
    width_known = width_est = width_unknown = 0
    round_trip_cost = 0.0
    # Floor A/B (2026-12-30): the same width-priced rows, partitioned by the
    # CREDIT_TO_WIDTH_FLOOR a live candidate filter would apply. Unknown-width
    # rows can't be classified and stay out of both sides (same optimism
    # caveat as the touch bound); pre-era stops stay excluded symmetrically.
    floor_pass = {"n": 0, "mid": 0.0, "touch": 0.0}
    floor_fail = {"n": 0, "mid": 0.0, "touch": 0.0}
    # Trend view (2026-12-31): the cumulative pass/fail split can be dominated
    # by one early cluster, but the adoption rule for the live filter is
    # "fail side persistently the loser" — that needs the same split per entry
    # day (and per underlying, to see whether the floor is a real viability
    # signal or just a proxy for one illiquid ticker). Mid columns are the
    # unbiased selection read: the touch pass-vs-fail gap is partly mechanical,
    # since fail rows by definition carry a large width relative to credit and
    # touch subtracts exactly that width.
    floor_daily: dict[str, dict] = {}
    floor_by_underlying: dict[str, dict] = {}

    def _floor_bucket(d: dict, key: str) -> dict:
        return d.setdefault(key, {
            "pass_n": 0, "pass_usd": 0.0, "pass_touch_usd": 0.0,
            "fail_n": 0, "fail_usd": 0.0, "fail_touch_usd": 0.0,
        })

    pre_stop_ids = {id(t) for t in deadline_pre_stops}
    for t in deadline_rows:
        if id(t) in pre_stop_ids:
            # excluded from the mid-confirm headline, so no width drag either
            continue
        w = widths.get((t["cycle_id"], t["underlying"]))
        if w is not None:
            width_known += 1
        else:
            w = width_medians.get(t["underlying"])
            if w is None:
                width_unknown += 1
                continue
            width_est += 1
        cost = w * t["contracts"]
        round_trip_cost += cost
        side = floor_pass if t["credit_usd"] >= CREDIT_TO_WIDTH_FLOOR * w else floor_fail
        side["n"] += 1
        side["mid"] += t["outcome_usd"]
        side["touch"] += t["outcome_usd"] - cost
        prefix = "pass" if side is floor_pass else "fail"
        day = (t["opened_at"] or "")[:10] or "unknown"
        for bucket in (_floor_bucket(floor_daily, day),
                       _floor_bucket(floor_by_underlying, t["underlying"])):
            bucket[f"{prefix}_n"] += 1
            bucket[f"{prefix}_usd"] += t["outcome_usd"]
            bucket[f"{prefix}_touch_usd"] += t["outcome_usd"] - cost
    for d in (floor_daily, floor_by_underlying):
        for bucket in d.values():
            for k in ("pass_usd", "pass_touch_usd", "fail_usd", "fail_touch_usd"):
                bucket[k] = round(bucket[k], 2)
    # Verdict scorecard (2027-01-01): the D35 adoption rule, run mechanically.
    # A day scores only when both sides are populated and the fail side has
    # enough rows for its per-row average to mean anything; ties score neither.
    pass_better_days = fail_better_days = days_scored = 0
    for day, b in floor_daily.items():
        if day == "unknown" or not b["pass_n"] or b["fail_n"] < FLOOR_PERSISTENCE_MIN_FAIL_N:
            continue
        days_scored += 1
        gap = b["pass_usd"] / b["pass_n"] - b["fail_usd"] / b["fail_n"]
        if gap > 0:
            pass_better_days += 1
        elif gap < 0:
            fail_better_days += 1
    pass_buckets = {u: b for u, b in floor_by_underlying.items() if b["pass_n"]}
    top_u = max(pass_buckets, key=lambda u: pass_buckets[u]["pass_usd"], default=None)
    floor_pass_concentration = None
    if top_u is not None:
        floor_pass_concentration = {
            "top_underlying": top_u,
            "top_pass_usd": pass_buckets[top_u]["pass_usd"],
            "top_pass_touch_usd": pass_buckets[top_u]["pass_touch_usd"],
            "pass_ex_top_usd": round(floor_pass["mid"] - pass_buckets[top_u]["pass_usd"], 2),
        }
    deadline_mid_confirm_usd = round(deadline_total_usd - deadline_pre_stop_usd, 2)
    deadline_touch_usd = (
        round(deadline_mid_confirm_usd - round_trip_cost, 2)
        if (width_known + width_est) else None
    )
    return {
        "note": (
            "Every gate-approved candidate is virtually tracked (policy='menu'), picked or "
            "not. Regret = profitable candidates the LLM dropped. One lucky miss is noise — "
            "act on patterns, and read the journal's cited reasoning for those cycles first. "
            "cap_window_* rows (at_capacity) were screened menu-only while the book sat at "
            "the concurrent cap — the judge never saw them; they price the cap, not the judge. "
            "halt_window_* rows (halted_entry) were screened menu-only while the account-"
            "drawdown halt blocked entries (shared-account coupling, D29) — the judge never "
            "saw them either; they price the halt, not the cap and not the judge. "
            "deadline_window_* rows (post_deadline) were screened menu-only after "
            "CONTEST_END_UTC expired — the judge never saw them; they price what the latch "
            "darkness is costing while the operator decides whether to extend. Stops booked "
            f"before {MID_CONFIRM_STOPS_LIVE_DATE} (D32 mid confirmation) could realize "
            "quote width, not price: deadline_window_total_mid_confirm_usd is the darkness "
            "headline with those suspect stops removed — read THAT for the extend-or-stop "
            "decision; the raw total keeps them for continuity. Virtual fills are mids: "
            "deadline_window_total_touch_usd re-prices the mid-confirm headline as if every "
            "entry+exit crossed the journaled real quotes (ROUND_TRIP_WIDTH_EST; exact per "
            "row when its cycle journaled one, per-underlying median else) — the worst-case "
            "bound; real fills land between the two headlines. width_unknown rows "
            "contribute no drag, so the bound is optimistic by exactly those. "
            "deadline_window_floor_* partitions the same width-priced rows by the "
            "candidate credit-to-width viability floor under evaluation (pass = booked mid "
            "credit >= floor_ratio x round-trip width, per contract): a forward A/B of the "
            "proposed candidate filter at both mid and touch pricing. Nothing live filters "
            "on it; unknown-width rows are in neither side. deadline_window_floor_daily "
            "(keyed by entry day) and _floor_by_underlying re-cut the same split for the "
            "persistence read the adoption rule needs — compare the MID columns: the touch "
            "pass-vs-fail gap is partly mechanical because fail rows by definition carry a "
            "large width relative to credit and touch subtracts exactly that width. "
            "deadline_window_floor_persistence scores that read mechanically (per day with "
            "fail_n >= min_fail_n, which side's per-row MID average won; ties score "
            "neither), and deadline_window_floor_pass_concentration reports the pass "
            "side's largest per-underlying mid contributor plus the pass total without it "
            "— a pass-side edge that vanishes ex-top is a ticker detector, not a "
            "viability signal."
        ),
        "rows": table,
        "taken_count": len(taken),
        "taken_total_usd": round(sum(t["outcome_usd"] for t in taken), 2),
        "dropped_count": len(dropped),
        "dropped_total_usd": round(sum(t["outcome_usd"] for t in dropped), 2),
        "dropped_positive_count": len(dropped_pos),
        "dropped_positive_total_usd": round(sum(t["outcome_usd"] for t in dropped_pos), 2),
        "best_dropped": max(dropped, key=lambda t: t["outcome_usd"], default=None),
        "cap_window_count": len(cap_rows),
        "cap_window_total_usd": round(sum(t["outcome_usd"] for t in cap_rows), 2),
        "cap_window_positive_count": len(cap_pos),
        "cap_window_positive_total_usd": round(sum(t["outcome_usd"] for t in cap_pos), 2),
        "halt_window_count": len(halt_rows),
        "halt_window_total_usd": round(sum(t["outcome_usd"] for t in halt_rows), 2),
        "halt_window_positive_count": len(halt_pos),
        "halt_window_positive_total_usd": round(sum(t["outcome_usd"] for t in halt_pos), 2),
        "deadline_window_count": len(deadline_rows),
        "deadline_window_total_usd": deadline_total_usd,
        "deadline_window_positive_count": len(deadline_pos),
        "deadline_window_positive_total_usd": round(sum(t["outcome_usd"] for t in deadline_pos), 2),
        "deadline_window_pre_mid_confirm_stop_count": len(deadline_pre_stops),
        "deadline_window_pre_mid_confirm_stop_usd": deadline_pre_stop_usd,
        "deadline_window_total_mid_confirm_usd": deadline_mid_confirm_usd,
        "deadline_window_width_known_count": width_known,
        "deadline_window_width_median_est_count": width_est,
        "deadline_window_width_unknown_count": width_unknown,
        "deadline_window_round_trip_cost_usd": round(round_trip_cost, 2),
        "deadline_window_total_touch_usd": deadline_touch_usd,
        "deadline_window_floor_ratio": CREDIT_TO_WIDTH_FLOOR,
        "deadline_window_floor_pass_count": floor_pass["n"],
        "deadline_window_floor_pass_usd": round(floor_pass["mid"], 2),
        "deadline_window_floor_pass_touch_usd": round(floor_pass["touch"], 2),
        "deadline_window_floor_fail_count": floor_fail["n"],
        "deadline_window_floor_fail_usd": round(floor_fail["mid"], 2),
        "deadline_window_floor_fail_touch_usd": round(floor_fail["touch"], 2),
        "deadline_window_floor_daily": dict(sorted(floor_daily.items())),
        "deadline_window_floor_by_underlying": dict(sorted(floor_by_underlying.items())),
        "deadline_window_floor_persistence": {
            "min_fail_n": FLOOR_PERSISTENCE_MIN_FAIL_N,
            "days_scored": days_scored,
            "pass_better_days": pass_better_days,
            "fail_better_days": fail_better_days,
        },
        "deadline_window_floor_pass_concentration": floor_pass_concentration,
    }


def _group_widths_by_underlying(
    widths: dict[tuple[int, str], float],
) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for (_cyc, underlying), w in widths.items():
        grouped.setdefault(underlying, []).append(w)
    return grouped


def ablation_totals(
    real_rows: list[dict],
    shadow_rows: list[dict],
    recent_days: int = 7,
    today: date | None = None,
) -> dict:
    """Closed-trade aggregates for the three-arm ablation (pure): all-time
    plus one shared recent clock window.

    Must be fed FULL-table rows, not the evening context's windowed lists:
    those are 'most recent N opens' per book, and because the rule book opens
    several times faster than the real book, its window reaches back a fraction
    as far — after a one-sided week the windows cover different regimes and a
    naive comparison inverts (observed 2026-09-21). Compare the arms here.

    All-time alone is not enough either: it never dilutes the early-era
    losses, so an arm that improved weeks ago can trail on the lifetime row
    indefinitely (the 09-21 review had to hand-compute a same-window
    comparison to see per-trade parity). recent_<N>d applies ONE cutoff —
    closed_at within the last recent_days — to every arm, so it is
    regime-fair by construction; rows closed without a closed_at (legacy)
    count all-time but never recent.

    expiry_unbooked_*: closed_expiry rows with realized_pnl None — closes
    settled without a broker fill, so no P&L was ever booked. These are
    NOT in closed_n/realized totals, and the censoring is asymmetric by
    mechanism: the real book's far-OTM winners can't fill mleg closes on
    quote-dead legs (0-for-7 since 09-23) and now ride to expiry
    settlement (D23), while its losers DO fill (near-money legs stay
    quoted, stops execute) and the virtual arms realize winners at mark
    with no fill needed. Left invisible, llm_real's realized totals keep
    every loss and drop expiry wins (TLT 35's +$74 on 09-29 was the
    first). expiry_unbooked_credit_usd is the ceiling of the missing
    P&L — exact when the spread expired fully OTM, which is what riding
    a winner to expiry means in practice.
    """
    cutoff = (today or date.today()) - timedelta(days=recent_days)
    recent_key = f"recent_{recent_days}d"
    arms = {"llm_real": real_rows}
    for policy in ("shadow", "random"):
        arms[policy] = [r for r in shadow_rows if r.get("policy") == policy]
    out = {
        "note": (
            "Closed-trade P&L per arm: all-time (window-free) plus "
            f"{recent_key} (closed_at within {recent_days} days — the SAME "
            "clock window for every arm, so it is regime-fair). Use these for "
            "the LLM-vs-rule-vs-random ablation — all-time for lifetime, "
            f"{recent_key} for the current judge; the row lists above are "
            "opened_at-windowed per book and not comparable across arms. "
            "expiry_unbooked_* = closed_expiry rows whose P&L was never "
            "booked (settled, no fill) — NOT in the realized totals; the "
            "credit sum is the ceiling of what the arm's totals are "
            "missing (exact for spreads that expired fully OTM). llm_real "
            "accumulates these on quote-dead winners, so read its realized "
            "totals alongside this column before comparing arms."
        ),
    }

    def _credit(r: dict) -> float:
        return float(r.get("credit_received") or 0) * int(r.get("contracts") or 1)

    for name, rows in arms.items():
        closed = [
            r for r in rows
            if str(r.get("status") or "").startswith("closed")
            and r.get("realized_pnl") is not None
        ]
        pnls = [float(r["realized_pnl"]) for r in closed]
        recent = [
            float(r["realized_pnl"]) for r in closed
            if r.get("closed_at") is not None and _to_date(r["closed_at"]) >= cutoff
        ]
        unbooked = [
            r for r in rows
            if r.get("status") == "closed_expiry" and r.get("realized_pnl") is None
        ]
        unbooked_recent = [
            r for r in unbooked
            if r.get("closed_at") is not None and _to_date(r["closed_at"]) >= cutoff
        ]
        out[name] = {
            "closed_n": len(pnls),
            "realized_total_usd": round(sum(pnls), 2),
            "avg_per_closed_usd": round(sum(pnls) / len(pnls), 2) if pnls else None,
            "open_n": sum(1 for r in rows if r.get("status") == "open"),
            "expiry_unbooked_n": len(unbooked),
            "expiry_unbooked_credit_usd": round(sum(_credit(r) for r in unbooked), 2),
            recent_key: {
                "closed_n": len(recent),
                "realized_total_usd": round(sum(recent), 2),
                "avg_per_closed_usd": round(sum(recent) / len(recent), 2) if recent else None,
                "expiry_unbooked_n": len(unbooked_recent),
                "expiry_unbooked_credit_usd": round(sum(_credit(r) for r in unbooked_recent), 2),
            },
        }
    return out


def resolved_dropped_cycles(regret_rows: list[dict], cap: int = 40) -> list[int]:
    """Cycle ids whose journal reasoning the evening review needs: menu
    episodes the LLM dropped that RESOLVED profitable. By resolution time the
    cycle usually sits outside journal_recent's window (c192/c193/c225 on
    09-16 and c242 on 09-21 all ended 'unclassifiable' that way), so the
    context builder re-fetches these journals explicitly. Newest first.

    The cap is a safety valve, NOT a recency filter: at cap=12 a rally week's
    fresh profitable drops crowded out the very cycles the review had flagged
    for classification — c242/c225/c193/c192/c142 all fell past the cap on
    2026-09-22, the first night this function ran. The input is already
    bounded by the menu query (100 newest rows ≈ a few dozen distinct
    cycles), so 40 means 'all of them' in practice while still bounding the
    context if the menu window ever widens."""
    out: list[int] = []
    for r in regret_rows:
        cid = r.get("cycle_id")
        if (
            cid is not None
            and not r.get("taken_by_llm")
            # at_capacity rows (D26), halted_entry rows (D29) and
            # post_deadline rows (2026-12-08) have no drop reasoning to
            # classify — their cycle's journal only holds the cap-skip /
            # halt-skip / deadline-latch message; the judge never saw them.
            and not r.get("at_capacity")
            and not r.get("halted_entry")
            and not r.get("post_deadline")
            and str(r.get("status") or "").startswith("closed")
            and (r.get("outcome_usd") or 0) > 0
            and cid not in out
        ):
            out.append(cid)
        if len(out) >= cap:
            break
    return out


async def manage_open(mcp, *, market_open: bool = True) -> None:
    try:
        for row in _get_open():
            try:
                mark, two_sided, mid_cost = await executor_mcp.get_spread_close_quotes(
                    mcp, row["short_symbol"], row["long_symbol"]
                )
            except Exception:
                logger.exception("shadow mark failed for %s", row["id"])
                continue
            # An ask-only (bid-less short) mark is as fictional for the
            # virtual books as it is for the real one (2026-09-25: a $250
            # at-open "mark" on a ~$25 spread) — don't store it as an
            # outcome, and don't let it realize a fake virtual stop; the
            # last honest mark stands until the book is two-sided again.
            if mark is not None and two_sided:
                _mark(row["id"], mark)
            # Realized exits require an open session, exactly like the real
            # book (bot.manage_open_spreads skips exits when closed): the
            # 20:30Z cron cycles were realizing virtual stops on after-hours
            # quotes no order could trade at (2026-10-21: XLK 188/193 and
            # 190/195 "stopped" at 20:30:16Z while the real spreads, same
            # strikes, lawfully held for the next open). Marks above still
            # refresh so the evening context stays current; outcomes wait.
            if not market_open:
                continue
            # Post-deadline probe rows (opened AFTER CONTEST_END_UTC — only
            # the menu book opens then, via bot.py's deadline probe branch)
            # exist to price the latch darkness: the contest force-close
            # trigger would flush them at the very next cycle's mark,
            # recording bid/ask churn instead of an outcome. They keep the
            # normal profit/stop/DTE exits. Rows opened BEFORE the deadline
            # keep the flush, matching the real book (pinned 2026-12-07).
            force, _force_reason = risk_gate.should_force_close(
                expiration=_as_date(row["expiration"]),
                contest_trigger=not _opened_after_deadline(row),
            )
            if mark is None:
                if force:
                    _close(row["id"], "closed_expiry", None)
                continue
            close, _reason = risk_gate.should_close(
                credit_received=float(row["credit_received"]), current_mark=mark,
                short_leg_two_sided=two_sided,
            )
            if force and not two_sided:
                # Same rule as _mark above: never realize an ask-only mark.
                _close(row["id"], "closed_expiry", None)
                continue
            if close or force:
                contracts = int(row.get("contracts") or 1)
                credit = float(row["credit_received"])
                realized = (credit - mark) * contracts
                # Mid confirmation (2026-12-09): the ask-based mark breaching
                # the stop is not evidence of a loss when the breach is pure
                # bid/ask width — on the first darkness-probe day, 4 virtual
                # stops booked −8x..−10x credit on spreads whose short strikes
                # were never threatened (a token short-leg bid defeats the
                # two_sided guard). A virtual stop realizes only when the
                # quote-width-free mid breaches the SAME threshold; otherwise
                # the row holds and the last honest mark stands, exactly like
                # the ask-only and after-hours rules above. The booked outcome
                # stays the marketable cost (real closes pay the spread too).
                # Profit target and DTE/contest settlement are untouched, and
                # the REAL book is untouched: its stop submits a live order
                # that fills at a traded price, not a mark.
                if close and not force and realized < 0:
                    stop_at = credit * risk_gate.config.risk.stop_loss_multiple
                    if mid_cost is None or mid_cost < stop_at:
                        continue
                status = (
                    "closed_expiry" if force
                    else ("closed_profit" if realized > 0 else "closed_stop")
                )
                _close(row["id"], status, realized)
    except Exception:
        logger.exception("shadow book manage_open failed (non-fatal)")


def _as_date(value) -> date:
    if isinstance(value, date):
        return value
    return datetime.fromisoformat(str(value)).date()


def _opened_after_deadline(row: dict) -> bool:
    """True when the virtual row was opened at/after CONTEST_END_UTC — i.e.
    it is a deadline-probe row. A missing/unparseable opened_at reads False
    (pre-deadline semantics: the contest force-close stays live, the
    conservative side)."""
    opened_at = row.get("opened_at")
    if opened_at is None:
        return False
    try:
        if isinstance(opened_at, datetime):
            dt = opened_at
        else:
            dt = datetime.fromisoformat(str(opened_at).replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return risk_gate.contest_deadline_passed(dt)
    except (ValueError, TypeError):
        return False


def _to_date(value) -> date:
    # Unlike _as_date, normalizes datetimes to plain dates so the result is
    # always comparable against a date cutoff (psycopg2 hands back tz-aware
    # datetimes; the JSON round-trip hands back strings).
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.fromisoformat(str(value)).date()
