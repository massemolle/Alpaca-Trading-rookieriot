"""Deterministic risk gate — the hard backstop the LLM decision layer cannot
override. This is what the hackathon's required one-pager's "risk gates"
section describes: every one of these checks runs in plain Python, after
the LLM has proposed a trade, not as a prompt instruction the model could
ignore or rationalize past.

Gates, in order, any one of which blocks the trade:
1. Daily loss circuit breaker — no new spreads once today's account P&L
   breaches -max_daily_loss_pct (mirrors trading_bot/config.py's own
   validated 3% breaker).
2. Max concurrent spreads — caps total open positions regardless of how
   many attractive signals show up in one cycle.
3. Per-spread max loss — a spread whose defined max loss (width - credit)
   exceeds max_loss_per_spread_pct of current equity is rejected outright,
   never resized down silently (a silently-shrunk position is a different
   trade than the one that was reasoned about).
4. DTE window — rejects anything outside [min_dte, max_dte], since the
   entire judged window is ~5 trading days and this keeps every position's
   fate resolved on a timescale the judges can actually see.
5. Concentration — per-underlying dollar cap, correlation-cluster dollar
   cap, and a count cap on live same-(underlying, direction) spreads
   (stacked identical verticals are one bet taken N times; 2026-10-08).

`should_force_close` is a separate, unconditional exit trigger (not part of
the entry gate above): a spread opened late in the week could otherwise
still be open, unrealized, and undemonstrated when the contest ends — this
closes it regardless of profit/loss once expiration or the contest deadline
is imminent (2026-08-26 research pass; see ONE_PAGER.md).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from config import config
from screening import correlation_clusters


@dataclass
class RiskCheckResult:
    allowed: bool
    reasons: list[str]


def check_new_spread(
    *,
    equity: float,
    daily_pl_pct: float,
    open_spreads_count: int,
    max_loss: float,
    expiration: date,
    today: date,
    existing_exposure: dict[str, float] | None = None,
    underlying: str | None = None,
    cluster_exposure: dict[str, float] | None = None,
    same_direction_count: int | None = None,
    direction: str | None = None,
) -> RiskCheckResult:
    reasons: list[str] = []
    limits = config.risk

    if daily_pl_pct <= -limits.max_daily_loss_pct:
        reasons.append(
            f"daily P&L {daily_pl_pct:.2%} already breaches the "
            f"-{limits.max_daily_loss_pct:.0%} circuit breaker"
        )

    if open_spreads_count >= limits.max_concurrent_spreads:
        reasons.append(
            f"{open_spreads_count} spreads already open, "
            f"at the {limits.max_concurrent_spreads} concurrent cap"
        )

    max_loss_cap = equity * limits.max_loss_per_spread_pct
    if max_loss > max_loss_cap:
        reasons.append(
            f"max loss ${max_loss:,.2f} exceeds the "
            f"{limits.max_loss_per_spread_pct:.0%} of equity cap (${max_loss_cap:,.2f})"
        )

    dte = (expiration - today).days
    if not (limits.min_dte <= dte <= limits.max_dte):
        reasons.append(
            f"{dte} DTE is outside the allowed [{limits.min_dte}, {limits.max_dte}] window"
        )

    if existing_exposure is not None and underlying is not None:
        projected_exposure = existing_exposure.get(underlying, 0) + max_loss
        concentration_cap = equity * limits.max_concentration_pct
        if projected_exposure > concentration_cap:
            reasons.append(
                f"projected exposure ${projected_exposure:.2f} for {underlying} "
                f"exceeds {limits.max_concentration_pct:.0%} concentration cap "
                f"(${concentration_cap:.2f})"
            )

    # Correlation-cluster cap (2026-08-30, adapted from a sibling project):
    # the per-underlying concentration cap above does NOT catch five
    # concurrent verticals across five different mega-cap tech names --
    # those are not five independent bets in a broad selloff (pairwise
    # correlations well-documented to spike toward ~0.9 in stress). See
    # screening/correlation_clusters.py for cluster membership and the
    # "not exhaustive" caveat -- a ticker in no cluster is simply
    # uncovered by this gate, not a claim it's uncorrelated with anything.
    if cluster_exposure is not None and underlying is not None:
        cluster = correlation_clusters.cluster_for(underlying)
        if cluster is not None:
            projected_cluster_exposure = cluster_exposure.get(cluster, 0) + max_loss
            cluster_cap = equity * limits.max_cluster_concentration_pct
            if projected_cluster_exposure > cluster_cap:
                reasons.append(
                    f"projected exposure ${projected_cluster_exposure:.2f} for the "
                    f"'{cluster}' cluster (adding {underlying}) exceeds the "
                    f"{limits.max_cluster_concentration_pct:.0%} cluster cap "
                    f"(${cluster_cap:.2f})"
                )

    # Same-direction stack cap (2026-10-08): identical-direction verticals
    # on one underlying are one bet taken N times — the 4 concurrent IWM
    # bull puts all stopped out inside an hour on the 10-07 gap (−$344),
    # and the dollar concentration cap above cannot catch this (four
    # 1-contract spreads ≈ $1.7k against a ~$19.5k cap). Count-based, live
    # rows only, caller supplies the count keyed (underlying, direction).
    # Omitting the kwarg keeps the gate backward compatible.
    if same_direction_count is not None:
        if same_direction_count >= limits.max_per_underlying_direction:
            reasons.append(
                f"{same_direction_count} live {underlying or 'same-underlying'} "
                f"{direction or 'same-direction'} spread(s) already held, at the "
                f"{limits.max_per_underlying_direction} per-underlying/direction cap"
            )

    return RiskCheckResult(allowed=not reasons, reasons=reasons)


def should_close(
    *,
    credit_received: float,
    current_mark: float,
    is_credit_spread: bool = True,
    short_leg_two_sided: bool = True,
) -> tuple[bool, str] | tuple[bool, None]:
    """`current_mark` is the current cost to close (debit to buy back the
    spread). Credit spreads profit as this shrinks toward zero.

    `short_leg_two_sided` (2026-09-25): the mark is ask-based; when the
    short leg's book has no bid (typical seconds after the open, or on
    far-OTM strikes) the ask can be arbitrarily inflated and the mark is
    not a price anyone would actually pay. Such a mark must not fire the
    STOP — TLT id 35 was "stopped" at a $250 mark (true value ~$25) at
    13:30:07Z and the bogus close order poisoned the book's state for the
    whole session. The profit target stays live either way: an inflated
    ask can only UNDERSTATE captured profit, never fake it. A genuine
    stop-worthy short leg always has bids (real intrinsic value), so this
    suppression can only delay a stop by one cycle on a book that is
    still forming, not hide a real loss. Callers that cannot assess the
    book (tests, lab) keep today's behavior via the default."""
    limits = config.risk
    profit_captured_pct = 1 - (current_mark / credit_received) if credit_received else 0
    if profit_captured_pct >= limits.profit_target_pct:
        return True, f"profit target hit: {profit_captured_pct:.0%} of max credit captured"
    if current_mark >= credit_received * limits.stop_loss_multiple:
        if not short_leg_two_sided:
            return False, None
        return True, (
            f"stop hit: cost to close (${current_mark:.2f}) reached "
            f"{limits.stop_loss_multiple}x credit received (${credit_received:.2f})"
        )
    return False, None


def in_contest_close_window(
    now_utc: datetime | None = None,
) -> tuple[bool, str] | tuple[bool, None]:
    """True from 2 hours before the contest deadline onward — including every
    moment AFTER the deadline (the condition never un-latches). Shared by the
    exit side (should_force_close trigger 2) and the entry side (bot.py skips
    screening): while this is True, any spread opened would be force-closed on
    the very next cycle, so opening one only donates the bid/ask spread.
    2026-09-04 evidence: with the deadline passed at 15:00 UTC, the unblocked
    entry side ran eight open→force-close round-trips in one afternoon,
    ≈ −$134 of pure churn.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    contest_end = datetime.fromisoformat(config.risk.contest_end_utc)
    if now_utc >= contest_end - timedelta(hours=2):
        return True, "contest deadline is within 2 hours (or already passed)"
    return False, None


def contest_deadline_passed(now_utc: datetime | None = None) -> bool:
    """True strictly from the contest deadline onward — the PERMANENT half of
    in_contest_close_window's latch, split out for journal truthfulness only.

    2026-12-07 evidence: CONTEST_END_UTC (extended to 2026-12-06T17:58Z on
    09-07) expired over the weekend. Every market-hours cycle was already
    drawdown-halted, so the journals named the halt and nothing named the
    latch — the operator would have read "entries resume when equity
    recovers" when in fact entries were off permanently until the deadline
    moves, and the D29 halt probe was dark too (its guard requires
    `not close_window`). This predicate lets bot._skip_reasoning rank the
    expired deadline as an operator alarm. It gates nothing: entry/exit
    behavior stays on in_contest_close_window / should_force_close.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    return now_utc >= datetime.fromisoformat(config.risk.contest_end_utc)


def should_force_close(
    *,
    expiration: date,
    now_utc: datetime | None = None,
    contest_trigger: bool = True,
) -> tuple[bool, str] | tuple[bool, None]:
    """Unconditional exit — fires independent of should_close's profit/loss
    checks. Two triggers, either sufficient on its own:
    1. Expiration is tomorrow or sooner (assignment/pin risk on American-
       style equity options isn't worth carrying into the final session).
    2. The contest deadline itself is within 2 hours — nothing should still
       be open, undemonstrated, when judging starts.

    contest_trigger=False disables trigger 2 ONLY. Sole legitimate caller:
    the VIRTUAL books (shadow_book.manage_open), and only for rows opened
    AFTER the deadline — post-deadline menu-probe rows exist to price the
    latch darkness (D26/D29 doctrine) and would otherwise be flushed at the
    next cycle's mark, recording bid/ask churn instead of an outcome. The
    real book must never pass False: with the window latched, a real spread
    held past the deadline is exactly the 2026-09-04 churn incident. The
    DTE trigger is never disabled for anyone.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    today = now_utc.date()

    dte = (expiration - today).days
    if dte <= 1:
        return True, f"force-close: only {dte} day(s) to expiration"

    # Signal force-close once we are inside the final session window.
    # Actual order submission still requires market hours (enforced in bot.py);
    # this flag only marks the spread as needing a verified RTH close.
    if contest_trigger:
        in_window, _ = in_contest_close_window(now_utc)
        if in_window:
            return True, "force-close: contest deadline is within 2 hours — close after options RTH open"

    return False, None


# Macro-event blackout (2026-08-30, D20): no NEW positions in a window
# around scheduled high-impact releases — we sell premium, and a violent
# scheduled gap is exactly what hurts a fresh short spread. Exits are never
# blocked. Windows are UTC ISO ranges, env-overridable. Defaults cover this
# contest week: JOLTS Tue Sep 1 (14:00 UTC release) and NFP Fri Sep 4
# (12:30 UTC release, hours before the 15:00 UTC submission deadline).
import os as _os

_DEFAULT_BLACKOUTS = (
    "2026-09-01T13:30/2026-09-01T15:00,"
    "2026-09-04T12:00/2026-09-04T13:45"
)


def in_macro_blackout(now_utc: datetime | None = None) -> tuple[bool, str | None]:
    now_utc = now_utc or datetime.now(timezone.utc)
    raw = _os.environ.get("MACRO_BLACKOUTS", _DEFAULT_BLACKOUTS)
    for window in filter(None, (w.strip() for w in raw.split(","))):
        try:
            start_s, end_s = window.split("/")
            start = datetime.fromisoformat(start_s).replace(tzinfo=timezone.utc)
            end = datetime.fromisoformat(end_s).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if start <= now_utc <= end:
            return True, f"macro blackout window {window} UTC (scheduled release)"
    return False, None
