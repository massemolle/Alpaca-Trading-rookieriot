"""Main cycle for the Alpaca AI Trading Agents Hackathon submission.

Pipeline, once per invocation (scheduled ~every 30min during market hours by
cron — see run_options_cron.sh):

  0. Reconcile broker positions vs local book — block entries on mismatch.
  1. Manage existing open/pending spreads (only while market is open for
     ordinary closes; force-close still attempted when market open).
  2. Screen ETF universe → swing signals (neutral rejected) → trend/vol
     filters → build spreads → first risk gate.
  3. Build an immutable executable candidate menu (with sized contracts).
  4. LLM + mechanical + random select from the SAME menu.
  5. Final quantity-aware pre-trade gate → bounded limit order → fill track.
  6. Shadow counterfactuals on the same menu; account snapshot from fresh
     broker equity.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from alpaca.data.timeframe import TimeFrame

import benchmark
import black_scholes
import credit_forecasts
import db
import executor_mcp
import llm_reasoner
import portfolio_beta
import protections
import reasoner_cache
import reconciler
import rhetoric
import risk_gate
import shadow_book
from alpaca_client import AlpacaClient, two_sided_mid
from config import config
from mcp_client import AlpacaMCP
from pretrade_gate import _daily_pl, pre_trade_check
from screening import correlation_clusters
from screening.filters import filter_universe
from screening.universe import get_universe
from selector import aggregate_max_loss, shadow_select
from signals.indicators import compute_atr
from signals.swing import generate_swing_signals
from signals.trend_filter import TrendFilter
from sizing import optimal_contracts
from spread_builder import build_spread

LOG_DIR = Path(__file__).resolve().parent / "state"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    filename=str(LOG_DIR / "bot.log"),
)
logger = logging.getLogger(__name__)

TREND_FILTER_LOOKBACK_DAYS = 400


def _realized_vol_percentile(bars_df: pd.DataFrame) -> float | None:
    vol_cfg = config.volatility
    atr = compute_atr(bars_df["high"], bars_df["low"], bars_df["close"], period=vol_cfg.lookback_window)
    atr_pct = (atr / bars_df["close"]).dropna()
    if len(atr_pct) < vol_cfg.lookback_window * 2:
        return None
    return float(atr_pct.rank(pct=True).iloc[-1])


def _fetch_daily_bars(client: AlpacaClient, ticker: str) -> pd.DataFrame:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=TREND_FILTER_LOOKBACK_DAYS)
    bars = client.get_bars(
        ticker, TimeFrame.Day,
        start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"),
        limit=300,
    )
    return pd.DataFrame(bars)


def _day_context(bars_df: pd.DataFrame) -> dict:
    """Previous session close and (once the feed prints today's in-progress
    daily bar) today's open — the judge's live-tape anchors. The screening
    signals are computed from DAILY bars, so on 2026-11-24/25 the judge
    asserted "the trend pushes price away from the short strike" (c1081)
    while the underlying was rallying intraday; it had no fact to see the
    session. Missing columns/bars yield None — the facts are then simply
    omitted and the judge reasons without them (never a blocked candidate).
    """
    out: dict = {"prev_close": None, "today_open": None}
    if bars_df.empty or "timestamp" not in bars_df.columns or "close" not in bars_df.columns:
        return out
    today = datetime.now(timezone.utc).date().isoformat()
    dates = bars_df["timestamp"].astype(str).str[:10]
    prior = bars_df.loc[dates < today, "close"]
    if not prior.empty and float(prior.iloc[-1]) > 0:
        out["prev_close"] = float(prior.iloc[-1])
    if "open" in bars_df.columns:
        todays = bars_df.loc[dates == today, "open"]
        if not todays.empty and float(todays.iloc[0]) > 0:
            out["today_open"] = float(todays.iloc[0])
    return out


def _apply_trend_and_volatility_filters(
    client: AlpacaClient, signals: list
) -> tuple[list[tuple], list[dict]]:
    """Returns (kept, rejections). Each rejection is
    {"ticker", "stage": "trend_filter"|"vol_filter", "reasons": [...]} so the
    decision journal can show why the menu narrowed — before 2026-09-01 a
    trend-filter block was a silent `continue` and empty-menu days were
    unattributable at evening review."""
    # ADX-gated mode (2026-09-02, env-opt-in): only block counter-trend
    # entries when the trend has conviction (ADX > 25). Lab evidence is
    # UNIVERSE-CONDITIONAL: on the live 9-ETF universe it's expectancy-
    # neutral with more trades ($790 vs $743, same drawdown); on the
    # 12-single-name basket it's badly negative ($364 vs $1,289) — if the
    # universe ever includes single names again, turn this back off.
    trend_filter = TrendFilter(
        block_only_strong_trend=os.environ.get("TREND_BLOCK_ONLY_STRONG", "false").lower() == "true"
    )
    trend_survivors: list[tuple] = []
    rejections: list[dict] = []
    for sig in signals:
        try:
            bars_df = _fetch_daily_bars(client, sig.ticker)
        except Exception:
            logger.exception("Failed to fetch bars for %s, skipping", sig.ticker)
            rejections.append({"ticker": sig.ticker, "stage": "trend_filter",
                              "reasons": ["daily bars fetch failed"]})
            continue

        if bars_df.empty or "close" not in bars_df.columns:
            logger.info("%s has no usable daily bars this cycle, skipping", sig.ticker)
            rejections.append({"ticker": sig.ticker, "stage": "trend_filter",
                              "reasons": ["no usable daily bars"]})
            continue

        try:
            trend_result = trend_filter.check(bars_df, sig.direction)
            trend_allowed = trend_result.allowed
        except Exception:
            # Fail-closed: unverified trend alignment must not trade.
            logger.exception("Trend filter failed for %s, rejecting", sig.ticker)
            rejections.append({"ticker": sig.ticker, "stage": "trend_filter",
                              "reasons": ["trend filter errored (fail-closed)"]})
            continue
        if not trend_allowed:
            logger.info(
                "%s %s rejected by trend filter: %s",
                sig.ticker, sig.direction, "; ".join(trend_result.reasoning),
            )
            rejections.append({"ticker": sig.ticker, "stage": "trend_filter",
                              "reasons": list(trend_result.reasoning)})
            continue

        trend_survivors.append((sig, bars_df))

    vol_cfg = config.volatility
    min_percentile = vol_cfg.min_percentile

    if vol_cfg.enabled and trend_survivors:
        percentiles: list[float] = []
        for sig, bars_df in trend_survivors:
            try:
                pct = _realized_vol_percentile(bars_df)
            except Exception:
                logger.exception("Volatility percentile failed for %s", sig.ticker)
                pct = None
            if pct is not None:
                percentiles.append(pct)

        if percentiles:
            rejection_rate = sum(1 for p in percentiles if p < min_percentile) / len(percentiles)
            if rejection_rate > vol_cfg.max_rejection_rate_before_relax:
                logger.info(
                    "Volatility filter would reject %.0f%% — relaxing to %.2f this cycle",
                    rejection_rate * 100, vol_cfg.relaxed_min_percentile,
                )
                min_percentile = vol_cfg.relaxed_min_percentile

    kept = []
    for sig, bars_df in trend_survivors:
        if vol_cfg.enabled:
            try:
                pct = _realized_vol_percentile(bars_df)
            except Exception:
                logger.exception("Volatility filter failed for %s, rejecting", sig.ticker)
                rejections.append({"ticker": sig.ticker, "stage": "vol_filter",
                                  "reasons": ["vol percentile errored (fail-closed)"]})
                continue
            if pct is None:
                logger.info("%s rejected: realized vol percentile unrankable", sig.ticker)
                rejections.append({"ticker": sig.ticker, "stage": "vol_filter",
                                  "reasons": ["realized vol percentile unrankable"]})
                continue
            if pct < min_percentile:
                # Three decimals, not two: the check is strict `<`, and .2f
                # rounding produced journal lines like "0.10 below 0.10"
                # (SPY, all of 2026-09-03) that read as a filter bug at
                # evening review when the real value was ~0.095.
                logger.info(
                    "%s rejected: realized vol percentile %.3f below %.3f",
                    sig.ticker, pct, min_percentile,
                )
                rejections.append({
                    "ticker": sig.ticker, "stage": "vol_filter",
                    "reasons": [
                        f"realized vol percentile {pct:.3f} below {min_percentile:.3f}"
                        + (" (relaxed)" if min_percentile == vol_cfg.relaxed_min_percentile
                           and vol_cfg.relaxed_min_percentile != vol_cfg.min_percentile else "")
                    ],
                })
                continue

        realized_vol = black_scholes.realized_vol_from_bars(bars_df)
        kept.append((sig, realized_vol, _day_context(bars_df)))
    return kept, rejections


def _entry_limit_credit(judged_credit: float, fresh_credit: float) -> float:
    """Marketable-limit floor anchored to the credit the LLM selected on.

    The pre-trade gate re-anchors plan.credit_estimate to the fresh mid,
    tolerating up to CREDIT_SHRINK_MAX (20%) of decay; flooring the limit
    off that re-anchored number compounds with max_entry_slippage_pct into
    fills up to 28% below the judged economics. 2026-09-11, both wide-quoted
    fills landed exactly at that compounded floor (GLD judged $68 → filled
    $51, XLK judged $53 → filled $39), and XLK's stop — 2x of the *fill* —
    then sat below the spread's own crossing cost at entry: it stopped out
    90 minutes later on a day XLK rose +1.31%, realizing the quote width.
    Anchoring on max(judged, fresh) keeps the whole entry inside the single
    documented slippage budget: the order fills within
    max_entry_slippage_pct of what the judge approved, or rests unfilled
    and dies through the existing pending → rejected path.
    """
    return executor_mcp.limit_credit_price(max(judged_credit, fresh_credit))


def _spread_order_ids(spread: dict) -> list:
    ids = spread.get("alpaca_order_ids") or []
    if isinstance(ids, str):
        import json
        try:
            ids = json.loads(ids)
        except Exception:
            ids = []
    return ids


async def manage_open_spreads(
    mcp: AlpacaMCP,
    client: AlpacaClient,
    *,
    market_open: bool,
) -> list[str]:
    notes = []
    for spread in db.get_manageable_spreads() + db.get_spreads_by_status("pending_close"):
        status = spread.get("status")
        # Pending: try to resolve fill state before managing exits.
        if status == "pending":
            order_ids = _spread_order_ids(spread)
            if order_ids and hasattr(client, "get_order"):
                try:
                    order = client.get_order(str(order_ids[0]))
                    ost = str(order.get("status") or "").lower()
                    if ost in executor_mcp.FILLED_STATUSES:
                        # Same sign gotcha the executor fixed 2026-08-30: a
                        # REST order's top-level filled_avg_price is "cost to
                        # acquire" — NEGATIVE for a credit open. The naive
                        # float() read here recorded a pending-resolved credit
                        # as negative, which flips should_close into an
                        # instant bogus "profit target" exit. Reuse the
                        # executor's pinned extractor (per-leg preferred,
                        # top-level negated) instead.
                        fill_per_share = executor_mcp._extract_filled_avg_price(order)
                        fill_credit = (
                            round(fill_per_share * 100, 2)
                            if fill_per_share is not None else None
                        )
                        db.update_spread_status(
                            spread["id"], "open", fill_credit=fill_credit,
                        )
                        spread = {**spread, "status": "open", "credit_received": fill_credit or spread["credit_received"]}
                        notes.append(f"Pending #{spread['id']} filled → open")
                    elif ost in executor_mcp.TERMINAL_BAD:
                        db.update_spread_status(spread["id"], "rejected")
                        notes.append(f"Pending #{spread['id']} rejected ({ost})")
                        continue
                    else:
                        continue  # still pending
                except Exception:
                    logger.exception("Failed to resolve pending spread %s", spread["id"])
                    continue
            else:
                continue

        # Pending close (2026-09-23): a close order that rested past the
        # executor's poll window. Settle it against the broker before
        # anything else — the position may be gone (order filled) or still
        # ours (order died unfilled).
        if status == "pending_close":
            order_ids = _spread_order_ids(spread)
            if not order_ids or not hasattr(client, "get_order"):
                continue
            try:
                order = client.get_order(str(order_ids[0]))
            except Exception:
                logger.exception("Failed to resolve pending close for spread %s", spread["id"])
                continue
            ost = str(order.get("status") or "").lower()
            if ost in executor_mcp.FILLED_STATUSES:
                fill_per_share = executor_mcp._extract_filled_avg_price(order)
                # Same convention as close_spread: the extractor returns net
                # cash RECEIVED per share (negative for the debit paid to
                # close a credit spread), so the debit is its negation.
                if fill_per_share is not None:
                    close_debit = round(-fill_per_share * 100, 2)
                    realized_pnl = (
                        (float(spread["credit_received"]) - close_debit)
                        * int(spread.get("contracts") or 1)
                    )
                    db.record_spread_close(
                        spread["id"],
                        "closed_profit" if realized_pnl > 0 else "closed_stop",
                        realized_pnl,
                    )
                    notes.append(
                        f"Pending close #{spread['id']} filled "
                        f"({spread['underlying']} {spread['direction']}, "
                        f"P&L ${realized_pnl:+.2f})"
                    )
                else:
                    db.record_spread_close(spread["id"], "closed_pending", None)
                    notes.append(
                        f"Pending close #{spread['id']} filled, "
                        f"fill price unreadable (P&L unknown)"
                    )
                continue
            if ost in executor_mcp.TERMINAL_BAD:
                exp_date = datetime.strptime(str(spread["expiration"]), "%Y-%m-%d").date()
                if exp_date < datetime.now(timezone.utc).date():
                    # The contracts themselves expired before any close
                    # filled — settlement already happened at the broker;
                    # the cash P&L is not knowable from here.
                    db.record_spread_close(spread["id"], "closed_expiry", None)
                    notes.append(
                        f"Pending close #{spread['id']} {ost}; contracts "
                        f"expired (P&L unknown)"
                    )
                    continue
                # The close never filled and the position is still ours:
                # back to open, and fall through so the exit logic
                # re-evaluates it THIS cycle with a fresh mark. (The row's
                # order ids now point at the dead close order; only the
                # pending-entry resolver reads that field.)
                db.update_spread_status(spread["id"], "open")
                spread = {**spread, "status": "open"}
                notes.append(
                    f"Close order for #{spread['id']} {ost} unfilled — "
                    f"position still open, resuming exit management"
                )
            else:
                continue  # close order still working at the broker

        expiration = datetime.strptime(str(spread["expiration"]), "%Y-%m-%d").date()
        force_close, force_reason = risk_gate.should_force_close(expiration=expiration)

        # Ordinary closes require market hours; force-close also requires open
        # session so the limit order can be accepted (US options RTH).
        if not market_open:
            if force_close:
                notes.append(
                    f"Force-close pending for {spread['underlying']} ({force_reason}) "
                    f"— market closed, will retry after open"
                )
            continue

        try:
            mark, short_two_sided = await executor_mcp.get_spread_mark_detail(
                mcp, spread["short_symbol"], spread["long_symbol"]
            )
        except Exception:
            logger.exception("Failed to get mark for spread %s", spread["id"])
            if not force_close:
                continue
            mark, short_two_sided = None, False

        if force_close:
            should_close, reason = True, force_reason
        elif mark is None:
            continue
        else:
            should_close, reason = risk_gate.should_close(
                credit_received=float(spread["credit_received"]),
                current_mark=mark,
                short_leg_two_sided=short_two_sided,
            )
        if not should_close:
            continue
        try:
            limit_debit = (
                executor_mcp.limit_debit_price(mark)
                if mark is not None
                else executor_mcp.limit_debit_price(float(spread["credit_received"]) * 2)
            )
            result = await executor_mcp.close_spread(
                mcp,
                short_symbol=spread["short_symbol"],
                long_symbol=spread["long_symbol"],
                contracts=int(spread.get("contracts") or 1),
                client=client,
                limit_debit=limit_debit,
                underlying=spread["underlying"],
                direction=spread["direction"],
            )
            contracts_held = int(spread.get("contracts") or 1)
            if result.status == "pending":
                # 2026-09-23 (TLT id 35): a resting close order is NOT a
                # fill. The old fallback booked the MARK as the exit price
                # the moment the order was submitted — the DB said
                # closed_profit +$38 while both legs (and the working
                # order) were still at the broker, and the reconciler then
                # fail-closed every remaining cycle of the session against
                # the divergence this very branch had written. Park the row
                # as pending_close; the resolver above settles it against
                # the broker on the next cycle.
                db.update_spread_status(
                    spread["id"], "pending_close",
                    alpaca_order_ids=result.order_ids,
                )
                notes.append(
                    f"Close submitted {spread['underlying']} {spread['direction']}: "
                    f"{reason} — order resting, no fill yet"
                )
                continue
            close_debit = result.fill_credit if result.fill_credit is not None else mark
            if close_debit is None:
                realized_pnl = None
                status = "closed_expiry" if force_close else "closed_pending"
                notes.append(
                    f"Close submitted {spread['underlying']} {spread['direction']}: "
                    f"{reason} (P&L unknown)"
                )
            else:
                realized_pnl = (float(spread["credit_received"]) - close_debit) * contracts_held
                status = (
                    "closed_expiry" if force_close
                    else ("closed_profit" if realized_pnl > 0 else "closed_stop")
                )
                notes.append(
                    f"Closed {spread['underlying']} {spread['direction']}: "
                    f"{reason} (P&L ${realized_pnl:+.2f})"
                )
            db.record_spread_close(spread["id"], status, realized_pnl)
        except Exception as exc:
            logger.exception("Failed to close spread %s", spread["id"])
            notes.append(f"ERROR closing {spread['underlying']}: {exc}")
    return notes


def _book_context_facts(
    tkr: str,
    as_of: str,
    open_spread_counts: dict[str, int],
    existing_exposure: dict[str, float],
    open_live_details: dict[str, list[dict]] | None = None,
    plan=None,
) -> list[dict]:
    # Book-state facts for the judge (2026-09-02): six identical QQQ 725/730
    # spreads were stacked in one day, each cycle's reasoning claiming budget
    # restraint — the judge cannot weigh exposure it never sees. Values come
    # from the same broker-reconciled DB read the risk gate uses.
    # Strike-level detail added 2026-12-02: with counts alone the judge twice
    # "deliberately added" to a held name (cycles 1171, 1173) without any way
    # to see the add was the SAME strikes and expiration — one short strike
    # taken twice, whose stops cascade together (PLAN D25), not a diversified
    # add. OPEN_POSITIONS lists what is held; DUPLICATE_OF_HELD compares the
    # cycle's own candidate plan against it.
    facts = [
        {"fact_id": f"{tkr}_OPEN_SPREADS", "value": open_spread_counts.get(tkr, 0),
         "as_of": as_of, "source": "db.open_spreads", "quality": "computed",
         "derivation": "count of live spreads on this underlying (open, or with an entry/close order still in flight)"},
        {"fact_id": f"{tkr}_OPEN_MAX_LOSS", "value": round(existing_exposure.get(tkr, 0.0), 2),
         "as_of": as_of, "source": "db.open_spreads", "quality": "computed",
         "derivation": "sum of max_loss x contracts across those live spreads, in $"},
    ]
    details = (open_live_details or {}).get(tkr, [])
    if details:
        described = "; ".join(
            f"{d['direction']} {d['short_strike']:g}/{d['long_strike']:g} exp {d['expiration']}"
            + (f" x{d['contracts']}" if int(d.get("contracts") or 1) > 1 else "")
            for d in details
        )
        facts.append(
            {"fact_id": f"{tkr}_OPEN_POSITIONS", "value": described,
             "as_of": as_of, "source": "db.open_spreads", "quality": "computed",
             "derivation": "each live spread on this underlying as 'direction short/long exp YYYY-MM-DD', 'xN' when more than 1 contract"})
        if plan is not None:
            duplicate = any(
                d["direction"] == plan.direction
                and abs(d["short_strike"] - float(plan.short_strike)) < 1e-6
                and abs(d["long_strike"] - float(plan.long_strike)) < 1e-6
                and d["expiration"] == plan.expiration.isoformat()
                for d in details
            )
            facts.append(
                {"fact_id": f"{tkr}_DUPLICATE_OF_HELD", "value": duplicate,
                 "as_of": as_of, "source": "db.open_spreads", "quality": "computed",
                 "derivation": "true when this cycle's candidate has exactly the held spread's direction, strikes and expiration"})
    return facts


async def find_candidates(
    mcp: AlpacaMCP, client: AlpacaClient, account: dict, open_count: int,
    capacity_waived: bool = False,
    breaker_waived: bool = False,
) -> tuple[list[dict], list[dict]]:
    universe = get_universe()
    # Funnel rejections (screening → trend/vol → sizing → risk gate) all land
    # in the journal's gate_rejections so empty-menu days are attributable.
    funnel_rejections: list[dict] = []
    filtered = filter_universe(universe, client, rejections_out=funnel_rejections)
    tickers = [c.symbol for c in filtered]
    signals = generate_swing_signals(tickers, client)
    # Strategy freeze: neutral never becomes a bear-call by accident.
    signals = [s for s in signals if getattr(s, "direction", None) in ("long", "short")]
    # Gate 0 per-underlying protections: cooldown after a stop-out, chronic-
    # loser lock. Journaled like every other funnel stage.
    kept_signals = []
    for sig in signals:
        p = protections.check_underlying(sig.ticker)
        if p.allowed:
            kept_signals.append(sig)
        else:
            logger.info("%s locked by protections: %s", sig.ticker, "; ".join(p.reasons))
            funnel_rejections.append({"ticker": sig.ticker, "stage": "protections",
                                      "reasons": p.reasons})
    signals = kept_signals
    signals_with_vol, filter_rejections = _apply_trend_and_volatility_filters(client, signals)
    funnel_rejections.extend(filter_rejections)

    today = datetime.now(timezone.utc).date()

    existing_exposure: dict[str, float] = {}
    cluster_exposure: dict[str, float] = {}
    open_spread_counts: dict[str, int] = {}
    open_direction_counts: dict[tuple[str, str], int] = {}
    open_live_details: dict[str, list[dict]] = {}
    # Live rows, not just status='open': a spread whose close order is still
    # resting (pending_close) is risk the account carries RIGHT NOW. On
    # 2026-09-25 two such rows vanished from these dicts all afternoon — the
    # judge was told XLE held 1 spread/$413 while the broker held 2/$824 and
    # deliberately stacked a third on the understated fact.
    for s in db.get_live_spreads():
        underlying = s["underlying"]
        n = int(s.get("contracts") or 1)
        max_loss_total = float(s.get("max_loss", 0)) * n
        existing_exposure[underlying] = existing_exposure.get(underlying, 0) + max_loss_total
        open_spread_counts[underlying] = open_spread_counts.get(underlying, 0) + 1
        open_live_details.setdefault(underlying, []).append({
            "direction": s.get("direction") or "",
            "short_strike": float(s.get("short_strike") or 0),
            "long_strike": float(s.get("long_strike") or 0),
            "expiration": str(s.get("expiration") or ""),
            "contracts": n,
        })
        dir_key = (underlying, s.get("direction") or "")
        open_direction_counts[dir_key] = open_direction_counts.get(dir_key, 0) + 1
        cluster = correlation_clusters.cluster_for(underlying)
        if cluster is not None:
            cluster_exposure[cluster] = cluster_exposure.get(cluster, 0) + max_loss_total

    # Contracts the account holds (or may hold within seconds): a plan must
    # never SELL a held-long or BUY a held-short contract — Alpaca infers
    # close intent per leg and 422-rejects the whole order (cycle 266,
    # 2026-09-18: QQQ 700/695 built while spread id 42 was long the 700P).
    # Pending entries can fill any moment, and pending_close legs exist
    # until the close fills — the same live-book set the exposure loop
    # above now uses (2026-09-25).
    held_long_symbols: set[str] = set()
    held_short_symbols: set[str] = set()
    # Legs with a WORKING close order (pending_close): the close buys the
    # old short and sells the old long, so a new plan selling that short or
    # buying that long is opposite-side orders on one contract — Alpaca
    # 403-rejects it as a potential wash trade (cycle 536, 2026-10-12: the
    # judge's XLF add rebuilt the exact 54/49 legs whose profit-target
    # close had rested 103 seconds earlier). The builder skips these pairs
    # the same way it skips held-leg collisions.
    closing_short_symbols: set[str] = set()
    closing_long_symbols: set[str] = set()
    for s in db.get_live_spreads():
        for key, held in (
            ("short_symbol", held_short_symbols),
            ("long_symbol", held_long_symbols),
            ("call_short_symbol", held_short_symbols),
            ("call_long_symbol", held_long_symbols),
        ):
            if s.get(key):
                held.add(s[key])
        if s.get("status") == "pending_close":
            for key, closing in (
                ("short_symbol", closing_short_symbols),
                ("call_short_symbol", closing_short_symbols),
                ("long_symbol", closing_long_symbols),
                ("call_long_symbol", closing_long_symbols),
            ):
                if s.get(key):
                    closing.add(s[key])

    candidates = []
    gate_rejections: list[dict] = list(funnel_rejections)
    equity = float(account["equity"])
    for sig, realized_vol, day_ctx in signals_with_vol:
        try:
            spot = client.get_latest_quote(sig.ticker)
            spot_mid = two_sided_mid(spot)
            if spot_mid is None:
                # A one-sided underlying quote would halve the spot fed to
                # strike selection (same defect class as the 09-30 spy_price
                # 381.19 snapshots) — skip the ticker this cycle instead.
                logger.warning(
                    "%s: one-sided underlying quote (bid=%s ask=%s) — skipping",
                    sig.ticker, spot.get("bid_price"), spot.get("ask_price"))
                gate_rejections.append({"ticker": sig.ticker, "stage": "spread_builder",
                                       "reasons": ["one-sided underlying quote (no usable mid)"]})
                continue
            build_failures: list[str] = []
            plan = await build_spread(
                mcp, sig.ticker, sig.direction,
                spot_price=spot_mid, realized_vol=realized_vol,
                held_long_symbols=held_long_symbols,
                held_short_symbols=held_short_symbols,
                closing_short_symbols=closing_short_symbols,
                closing_long_symbols=closing_long_symbols,
                failure_reasons=build_failures,
            )
        except Exception:
            logger.exception("Failed to build spread for %s", sig.ticker)
            gate_rejections.append({"ticker": sig.ticker, "stage": "spread_builder",
                                   "reasons": ["spread build errored"]})
            continue
        if plan is None:
            logger.info("%s: no viable spread plan (spread_builder returned None)", sig.ticker)
            gate_rejections.append({"ticker": sig.ticker, "stage": "spread_builder",
                                   "reasons": ["no viable spread plan"] + build_failures})
            continue

        contracts = optimal_contracts(
            equity=equity,
            max_loss_per_contract=plan.max_loss,
            max_risk_pct=config.risk.max_loss_per_spread_pct,
            max_contracts=config.risk.max_contracts_per_spread,
        )
        if contracts < 1:
            gate_rejections.append({
                "ticker": sig.ticker,
                "stage": "sizing",
                "reasons": [f"1-contract max loss ${plan.max_loss:.2f} exceeds risk budget"],
            })
            continue

        total_max_loss = plan.max_loss * contracts
        # Menu-only screening at the concurrent cap (D26, 2026-10-09): with
        # capacity_waived the count feeding the cap check is zeroed so the
        # gate answers "would this be executable if a slot were free?" —
        # every OTHER limit (circuit breaker, per-spread loss, DTE,
        # concentration, cluster, per-direction stack cap) still sees real
        # inputs. Nothing from a waived menu can execute: the order path in
        # run_cycle is only reachable when remaining_budget > 0.
        #
        # breaker_waived (D29, 2026-11-27) is the halt-probe analogue: the
        # daily-loss breaker reads SHARED-account daily P&L, so on a
        # drawdown-halted day (the only path that sets this flag) it is
        # usually tripped by the same cross-sleeve marks that tripped the
        # halt, and the probe would record zero rows on exactly the days it
        # exists to measure. Zeroing the INPUT (risk_gate itself untouched,
        # same technique as the cap waiver) makes the gate answer "would
        # this be executable if the account-level halt coupling weren't
        # tripped?" — every sleeve-local limit still sees real inputs, and
        # nothing from this path can execute either.
        check = risk_gate.check_new_spread(
            equity=equity,
            daily_pl_pct=0.0 if breaker_waived else float(account.get("daily_pl_pct") or 0.0),
            open_spreads_count=0 if capacity_waived else open_count,
            max_loss=total_max_loss,
            expiration=plan.expiration,
            today=today,
            existing_exposure=existing_exposure,
            underlying=sig.ticker,
            cluster_exposure=cluster_exposure,
            # The live-rows dict is keyed by the DB's direction vocabulary
            # ('bull_put'/'bear_call'); sig.direction is the signal's
            # 'long'/'short'. A sig-keyed lookup always missed, so the D25
            # stack cap never fired pre-LLM (2026-10-14: a 3rd XLE bull_put
            # reached the judge four cycles running while the post-LLM gate
            # rejected it at the cap every time).
            same_direction_count=open_direction_counts.get((sig.ticker, plan.direction), 0),
            direction=plan.direction,
        )
        if not check.allowed:
            logger.info("%s rejected by risk gate: %s", sig.ticker, check.reasons)
            gate_rejections.append(
                {"ticker": sig.ticker, "stage": "risk_gate", "reasons": check.reasons}
            )
            continue

        as_of = datetime.now(timezone.utc).isoformat()
        tkr = sig.ticker
        facts = [
            {"fact_id": f"{tkr}_SIGNAL_STRENGTH", "value": sig.strength, "as_of": as_of,
             "source": "signals.swing", "quality": "computed", "derivation": None},
            {"fact_id": f"{tkr}_REALIZED_VOL", "value": round(float(realized_vol), 4), "as_of": as_of,
             "source": "signals.indicators", "quality": "computed",
             "derivation": "20d ATR% annualized — used as IV proxy (no broker Greeks on this feed)"},
            {"fact_id": f"{tkr}_SPOT_MID", "value": round(spot_mid, 2), "as_of": as_of,
             "source": "alpaca_stock_quote", "quality": "realtime_iex", "derivation": "bid/ask mid"},
            {"fact_id": f"{tkr}_CREDIT_EST", "value": plan.credit_estimate, "as_of": as_of,
             "source": "alpaca_mcp_option_snapshot", "quality": "indicative_delayed",
             "derivation": "(short mid - long mid) x 100, per contract"},
            {"fact_id": f"{tkr}_MAX_LOSS", "value": plan.max_loss, "as_of": as_of,
             "source": "computed", "quality": "computed", "derivation": "strike width x 100 - credit"},
            {"fact_id": f"{tkr}_CONTRACTS", "value": contracts, "as_of": as_of,
             "source": "sizing.optimal_contracts", "quality": "computed",
             "derivation": "floor(equity * max_loss_pct / max_loss_per_contract)"},
            {"fact_id": f"{tkr}_DTE", "value": (plan.expiration - today).days, "as_of": as_of,
             "source": "computed", "quality": "computed", "derivation": "expiration - today, in code"},
        ]
        # Real-width measurement (2026-12-28): the 12-14 lab session showed
        # quote width alone explains the live-vs-lab P&L gap, but no journal
        # fact carried the legs' actual bid-ask — mid-derived CREDIT_EST
        # destroys the width. Journaled on every candidate (menu-only cycles
        # included) so the evening review can build the real entry-width
        # distribution that decides the W1-vs-W2 stop-regime question.
        if plan.short_leg_width is not None and plan.long_leg_width is not None:
            facts.append(
                {"fact_id": f"{tkr}_ROUND_TRIP_WIDTH_EST",
                 "value": round((plan.short_leg_width + plan.long_leg_width) * 100, 2),
                 "as_of": as_of,
                 "source": "alpaca_mcp_option_snapshot", "quality": "indicative_delayed",
                 "derivation": "(short leg ask-bid + long leg ask-bid) x 100, per contract "
                               "— quoted cost of crossing both legs' full spread once over "
                               "an entry+exit round trip, at entry-time quotes"})
        # Live-tape facts (2026-11-25): signals come from daily bars and are
        # blind to the current session — on back-to-back gap-reversal days
        # the judge argued trade direction from yesterday's trend while the
        # tape ran the other way intraday (c1079/c1081/c1091, all stopped
        # same-day). Omitted (not zeroed) when the bars don't support them.
        prev_close = day_ctx.get("prev_close")
        if prev_close:
            facts.append(
                {"fact_id": f"{tkr}_DAY_MOVE_PCT",
                 "value": round((spot_mid / prev_close - 1) * 100, 2), "as_of": as_of,
                 "source": "alpaca_stock_quote+daily_bars", "quality": "computed",
                 "derivation": "(spot mid / previous session daily close - 1) x 100"})
        today_open = day_ctx.get("today_open")
        if today_open:
            facts.append(
                {"fact_id": f"{tkr}_FROM_OPEN_PCT",
                 "value": round((spot_mid / today_open - 1) * 100, 2), "as_of": as_of,
                 "source": "alpaca_stock_quote+daily_bars", "quality": "computed",
                 "derivation": "(spot mid / today's session open - 1) x 100; "
                               "present only once today's daily bar prints on the feed"})
        facts += _book_context_facts(
            tkr, as_of, open_spread_counts, existing_exposure,
            open_live_details, plan,
        )
        candidates.append({
            "ticker": sig.ticker,
            "direction": sig.direction,
            "strength": sig.strength,
            "signal_reasoning": sig.reasoning,
            "credit_estimate": plan.credit_estimate,
            "max_loss": plan.max_loss,
            "contracts": contracts,
            "expiration": plan.expiration.isoformat(),
            "facts": facts,
            "_plan": plan,
        })
    return candidates, gate_rejections


def _skip_reasoning(
    *,
    options_level_ok: bool,
    options_level,
    market_open: bool,
    blackout: bool,
    blackout_reason: str | None,
    prot: protections.ProtectionResult,
    close_window: bool,
    close_window_reason: str | None,
    remaining_budget: int,
    open_spread_count: int,
    deadline_passed: bool = False,
) -> str:
    """Journaled reason when a cycle screens no candidates.

    Precedence: operator alarms first (account misconfiguration, then the
    expired contest deadline — both permanent until the operator acts), then
    the closed market, then the entry suppressions in gate order, then the
    concurrent-spread cap. The closed market must outrank the TRANSIENT
    suppressions: on 2026-09-07 (holiday) every morning cycle journaled the
    contest-window message, implying entries were being suppressed on a day
    when nothing could trade at all. The expired deadline is different in
    kind — it is not a suppression of trades that could otherwise happen but
    a permanent latch (in_contest_close_window never un-latches), so like
    the options-level alarm it outranks even the closed market: on
    2026-12-07 CONTEST_END_UTC had expired over the weekend and every
    journal named the (coincident) drawdown halt instead, implying entries
    would resume when equity recovered. The cap sits last among the
    suppressions: the other conditions are time-bounded external events
    worth surfacing even on a full book, whereas at-cap is the book's normal
    state. On 2026-09-15 (book at cap all day) every cycle fell through to
    "No eligible candidates" although screening never ran.
    """
    if not options_level_ok:
        return f"Options trading level is {options_level!r}, need >=3 for spreads — not screening this cycle."
    if deadline_passed:
        return (
            f"No new positions — contest deadline "
            f"(CONTEST_END_UTC {config.risk.contest_end_utc}) has passed and "
            f"the entry latch never un-latches: entries stay off every "
            f"future cycle until the operator extends CONTEST_END_UTC. "
            f"Exits stay active."
        )
    if not market_open:
        return "Market is closed — not screening for new candidates this cycle."
    if blackout:
        return f"No new positions: {blackout_reason}. Exits stay active."
    if not prot.allowed:
        return f"No new positions — protections: {'; '.join(prot.reasons)}. Exits stay active."
    if close_window:
        return (
            f"No new positions: {close_window_reason} — any spread opened now "
            f"would be force-closed on the next cycle. Exits stay active."
        )
    if remaining_budget <= 0:
        return (
            f"No new positions — book at the concurrent-spread cap "
            f"({open_spread_count} open, 0 remaining budget); not screening. "
            f"Exits stay active."
        )
    return "No eligible candidates this cycle."


def _drawdown_only_halt(prot: protections.ProtectionResult) -> bool:
    """True when the protections halt is PURELY the account-drawdown check.

    The drawdown halt measures shared-account equity, so another sleeve's
    marks can bench this one (10-19, 11-23, 11-27) — that coupling is what
    the D29 halt probe prices. A stop_streak reason is the sleeve's own
    record and would halt even a sleeve-scoped bot, and the drawdown
    fail-closed error ("drawdown check errored — ...") means we don't know
    why we're halted — neither may be probed as coupling cost.
    """
    return (
        not prot.allowed
        and bool(prot.reasons)
        and all(r.startswith("drawdown:") for r in prot.reasons)
    )


async def run_cycle() -> None:
    client = AlpacaClient()

    try:
        market_open = client.get_clock()["is_open"]
    except Exception:
        logger.exception("Failed to check market clock, assuming closed (fail safe)")
        market_open = False

    recon = reconciler.reconcile(client, block_on_mismatch=True)
    if not recon.ok:
        print(f"RECONCILE BLOCK: {recon.reason}")
        # Still snapshot so the dashboard shows the halt.
        try:
            account = client.get_account()
            daily_pl, daily_pl_pct = _daily_pl(account)
            db.record_account_snapshot(
                equity=float(account["equity"]),
                last_equity=float(account.get("last_equity")) if account.get("last_equity") else None,
                cash=float(account.get("cash")) if account.get("cash") else None,
                open_spreads_count=len(db.get_live_spreads()),
                daily_pl=daily_pl,
                daily_pl_pct=daily_pl_pct,
                spy_price=benchmark.spy_mid(client),
            )
            db.record_cycle([], "reconcile_block", recon.reason or "broker/DB mismatch")
        except Exception:
            logger.exception("Failed to record reconcile-block snapshot")
        return

    account = client.get_account()
    daily_pl, daily_pl_pct = _daily_pl(account)
    account["daily_pl"] = daily_pl
    account["daily_pl_pct"] = daily_pl_pct

    # Options approval level (2026-08-30, added after cross-checking a
    # sibling project's own hardening pass): 3 = "Spreads/Straddles",
    # required for every multi-leg order this bot places. Fail-closed on a
    # missing/unreadable value, same convention as every other gate here.
    options_level = account.get("options_trading_level")
    options_level_ok = options_level is not None and options_level >= 3
    if not options_level_ok:
        logger.error(
            "options_trading_level=%r, need >=3 (Spreads/Straddles) for multi-leg orders -- "
            "skipping candidate screening this cycle", options_level,
        )

    async with AlpacaMCP() as mcp:
        close_notes = await manage_open_spreads(mcp, client, market_open=market_open)
        await shadow_book.manage_open(mcp, market_open=market_open)
        await portfolio_beta.record_beta_weighted_delta(mcp)

        # Budget against the LIVE book (open + entry/close in flight): a
        # pending_close row still holds its legs until the broker confirms
        # the fill. 2026-09-25: two resting closes made this count read 2
        # low for six hours and the concurrent cap was breached (9 live
        # spreads at the bell) without any gate ever saying no.
        open_spreads = db.get_live_spreads()
        remaining_budget = max(0, config.risk.max_concurrent_spreads - len(open_spreads))

        open_notes: list[str] = []
        candidates: list[dict] = []
        slim_candidates: list[dict] = []
        decision = "skipped"
        blackout, blackout_reason = risk_gate.in_macro_blackout()
        # Entry/exit symmetry: while should_force_close's contest-window
        # trigger is live, a fresh spread would be flushed next cycle at the
        # cost of the bid/ask spread — so no screening either.
        close_window, close_window_reason = risk_gate.in_contest_close_window()
        # Gate 0 (Roadmap v2): journal-derived protections — stop-streak and
        # drawdown halts. Exits/management above are never blocked.
        prot = protections.global_halt()
        reasoning = _skip_reasoning(
            options_level_ok=options_level_ok,
            options_level=options_level,
            market_open=market_open,
            blackout=blackout,
            blackout_reason=blackout_reason,
            prot=prot,
            close_window=close_window,
            close_window_reason=close_window_reason,
            remaining_budget=remaining_budget,
            open_spread_count=len(open_spreads),
            deadline_passed=risk_gate.contest_deadline_passed(),
        )
        gate_rejections: list[dict] = []
        pre_trade_rejections: list[dict] = []
        shadow_selected: list[str] = []
        llm_selected: list[str] = []
        p_by_ticker: dict[str, float | None] = {}
        cycle_id: int | None = None
        error_text: str | None = None
        counterfactual_gate: list[dict] = []

        # Entry suppressions that also suppress screening; the concurrent cap
        # deliberately does NOT (D26) — it only suppresses execution.
        screening_ok = (
            market_open and options_level_ok and not blackout
            and not close_window and prot.allowed
        )
        menu_only = False

        if remaining_budget > 0 and screening_ok:
            candidates, gate_rejections = await find_candidates(
                mcp, client, account, len(open_spreads),
            )
            # Immutable executable menu shared by LLM / shadow / random.
            slim_candidates = [{k: v for k, v in c.items() if k != "_plan"} for c in candidates]

            # Content-hash cache (Roadmap v2): identical decision-relevant
            # menu today -> reuse the decision, skip the paid LLM call.
            cache_key = reasoner_cache.menu_hash(slim_candidates, remaining_budget)
            cached = reasoner_cache.get(cache_key) if reasoner_cache.enabled() else None
            if cached is not None:
                outcome = {"selected": cached["selected"], "reasoning": cached["reasoning"]}
                reasoning = (
                    f"(facts unchanged since {cached.get('from', 'earlier today')} — "
                    f"decision reused, no new LLM call) " + outcome["reasoning"]
                )
                logger.info("reasoner cache HIT (%s)", cache_key)
            else:
                outcome = llm_reasoner.decide(slim_candidates, remaining_budget)
                reasoning = outcome["reasoning"]
                if reasoner_cache.enabled() and not outcome["reasoning"].startswith("LLM reasoning step failed"):
                    reasoner_cache.put(
                        cache_key, outcome,
                        datetime.now(timezone.utc).strftime("%H:%M UTC"),
                    )
            # Podium upgrade (2026-10-04): accept the p_win-bearing shape,
            # audit what the model SAYS (not just what it does), and record
            # every stated probability — taken and declined — for Brier scoring.
            raw_selected, p_by_ticker = llm_reasoner.normalize_selected(outcome["selected"])
            audit_flags = rhetoric.audit_values(slim_candidates, reasoning) + rhetoric.audit_alignment(
                [{"ticker": tk, "p_move": p_by_ticker.get(tk)} for tk in raw_selected
                 if p_by_ticker.get(tk) is not None],
                min_p=float(os.environ.get("MIN_STATED_P_WIN", "0.55")),
            )
            if audit_flags:
                # A judge that misquotes its evidence or contradicts its own
                # stated probability does not trade this cycle.
                logger.warning("RHETORIC AUDIT blocked the selection: %s", audit_flags)
                pre_trade_rejections.append({"stage": "rhetoric_audit", "reasons": audit_flags})
                reasoning = f"[RHETORIC AUDIT BLOCKED: {'; '.join(audit_flags)}] " + reasoning
                raw_selected = []
            # Hard-cap LLM selection to remaining_budget (prompt alone is insufficient).
            llm_selected = raw_selected[:remaining_budget]
            # Drop any ticker not in the menu.
            menu_tickers = {c["ticker"] for c in slim_candidates}
            llm_selected = [t for t in llm_selected if t in menu_tickers]

            llm_risk = aggregate_max_loss(slim_candidates, llm_selected)
            shadow_selected = shadow_select(
                slim_candidates, remaining_budget, max_aggregate_loss=llm_risk or None,
            )

            opened_this_cycle = 0
            # Opens submitted to the broker but not yet visible as live DB
            # rows. Once record_spread_open lands, get_live_spreads() owns the
            # count — feeding opened_this_cycle to the gate as well counted the
            # same row twice and made the cap bind one slot early on
            # multi-pick cycles (cycle 413, 2026-10-01: open_count_used 8 on a
            # 7-row live book erased the judge's second pick).
            opened_unrecorded = 0
            for c in candidates:
                if c["ticker"] not in set(llm_selected):
                    continue
                plan = c["_plan"]
                try:
                    gate = await pre_trade_check(
                        mcp, client, plan,
                        opened_this_cycle=opened_unrecorded,
                        contracts=c.get("contracts"),
                    )
                    if not gate.allowed:
                        logger.info("Pre-trade check blocked %s: %s", plan.underlying, gate.reason)
                        open_notes.append(f"Pre-trade check blocked {plan.underlying}: {gate.reason}")
                        pre_trade_rejections.append(
                            {"ticker": c["ticker"], "reasons": gate.reasons, "facts": gate.facts}
                        )
                        continue
                    judged_credit = plan.credit_estimate
                    plan = gate.plan
                    contracts = gate.contracts
                    limit_credit = _entry_limit_credit(judged_credit, plan.credit_estimate)
                    result = await executor_mcp.open_spread(
                        mcp, plan, contracts=contracts,
                        client=client, limit_credit=limit_credit,
                    )
                    opened_this_cycle += 1
                    opened_unrecorded += 1
                    status = "open" if result.status in ("filled", "dry_run") else "pending"
                    credit = result.fill_credit if result.fill_credit is not None else plan.credit_estimate
                    # One cycle row per bot run: unguarded, this re-ran for
                    # every executed pick (2026-11-24 cycles 1065/1066 — a
                    # 2-pick selection wrote two cycle rows, the journal and
                    # menu rows attached only to the last, and the first
                    # became a journal-less phantom in every per-cycle read).
                    if cycle_id is None:
                        cycle_id = db.record_cycle(slim_candidates, "opened", reasoning)
                    try:
                        db.record_spread_open(
                            underlying=plan.underlying,
                            direction=plan.direction,
                            expiration=plan.expiration.isoformat(),
                            short_strike=plan.short_strike,
                            long_strike=plan.long_strike,
                            short_symbol=plan.short_symbol,
                            long_symbol=plan.long_symbol,
                            contracts=contracts,
                            credit_received=credit,
                            max_loss=plan.max_loss,
                            alpaca_order_ids=result.order_ids,
                            cycle_id=cycle_id,
                            status=status,
                            fill_credit=result.fill_credit,
                            client_order_id=result.client_order_id,
                        )
                        # The row is a live DB row now; the gate's
                        # get_live_spreads() read counts it from here on.
                        opened_unrecorded -= 1
                    except Exception:
                        # Order may exist at broker — never silently drop.
                        logger.exception(
                            "DB write failed after order %s — RECONCILE REQUIRED",
                            result.order_ids,
                        )
                        open_notes.append(
                            f"CRITICAL: order placed {result.order_ids} but DB write failed "
                            f"for {plan.underlying} — reconcile manually"
                        )
                        decision = "error"
                        error_text = "db_write_after_submit_failed"
                        raise
                    open_notes.append(
                        f"{'Opened' if status == 'open' else 'Submitted'} "
                        f"{plan.underlying} {plan.direction} x{contracts}: "
                        f"credit ${credit * contracts:.2f} total "
                        f"(${credit:.2f}/contract), "
                        f"max loss ${plan.max_loss * contracts:.2f} total "
                        f"[{status}]"
                    )
                    decision = "opened"
                except Exception as exc:
                    logger.exception("Failed to open spread for %s", plan.underlying)
                    open_notes.append(f"ERROR opening {plan.underlying}: {exc}")
                    decision = "error"
                    error_text = f"{type(exc).__name__}: {exc}"

            if decision == "skipped" and slim_candidates and not llm_selected:
                decision = "abstained"
            elif decision == "skipped" and slim_candidates and llm_selected and opened_this_cycle == 0:
                decision = "gate_blocked"

            # Record whether each counterfactual pick would also pass a fresh gate
            # (diagnostic — does not place orders).
            for ticker in set(shadow_selected) - set(llm_selected):
                cand = next((c for c in candidates if c["ticker"] == ticker), None)
                if cand is None:
                    continue
                try:
                    gate = await pre_trade_check(
                        mcp, client, cand["_plan"],
                        opened_this_cycle=opened_unrecorded,
                        contracts=cand.get("contracts"),
                    )
                    counterfactual_gate.append({
                        "ticker": ticker,
                        "allowed": gate.allowed,
                        "reasons": gate.reasons,
                    })
                except Exception as exc:
                    counterfactual_gate.append({
                        "ticker": ticker,
                        "allowed": False,
                        "reasons": [str(exc)],
                    })

        elif screening_ok:
            # Menu-only screening at the concurrent cap (D26, 2026-10-09).
            # Before this, at-cap cycles skipped screening entirely (11 of 16
            # market cycles on 10-09, all day on 09-15) and the evidence
            # engine went dark exactly when the book was fullest: no menu
            # rows, so the cap's opportunity cost was unmeasurable. Here the
            # funnel runs with the cap check waived (cap-only; see
            # find_candidates) and survivors are tracked virtually in the
            # menu book. No LLM call (budget 0 — nothing to select, and no
            # paid call for a hypothetical), no shadow/random picks (the
            # policy arms stay matched: neither could trade these cycles),
            # and the execution path above is unreachable. decision stays
            # "skipped" — a skipped cycle WITH journaled candidates is the
            # queryable marker evening_context uses to segregate these rows
            # from the judge's regret stats.
            menu_only = True
            candidates, gate_rejections = await find_candidates(
                mcp, client, account, len(open_spreads), capacity_waived=True,
            )
            slim_candidates = [{k: v for k, v in c.items() if k != "_plan"} for c in candidates]
            if slim_candidates:
                reasoning += (
                    f" Menu-only screening ran: {len(slim_candidates)} gate-approved "
                    f"candidate(s) tracked virtually to price the cap "
                    f"(no LLM call, nothing executable)."
                )

        elif (
            remaining_budget > 0 and market_open and options_level_ok
            and not blackout and not close_window and _drawdown_only_halt(prot)
        ):
            # Menu-only screening during the account-drawdown halt (D29,
            # 2026-11-27). The halt reads SHARED-account equity, so another
            # sleeve's marks can bench this one for whole days (10-19,
            # 11-23, 11-27 — zero menu rows each time), and the standing
            # sleeve-scoped-halt proposal has no data behind it: the
            # evidence engine went dark exactly when the coupling bit.
            # Same doctrine as D26: suppress execution, not evidence. The
            # funnel runs with the shared-account daily-loss input zeroed
            # (breaker_waived; the halt and the breaker trip on the same
            # cross-sleeve marks) and survivors are tracked virtually in
            # the menu book. No LLM call, no shadow/random picks (the
            # policy arms stay matched: the halt benched them too), and
            # the execution path above is unreachable. Guarded to the
            # PURE drawdown halt: stop_streak is the sleeve's own record
            # and a sleeve-scoped bot would be benched by it just the
            # same. decision stays "skipped"; evening_context tells these
            # rows from cap-window rows by the journal's protections
            # prefix, so they price the halt, not the cap or the judge.
            menu_only = True
            candidates, gate_rejections = await find_candidates(
                mcp, client, account, len(open_spreads), breaker_waived=True,
            )
            slim_candidates = [{k: v for k, v in c.items() if k != "_plan"} for c in candidates]
            if slim_candidates:
                reasoning += (
                    f" Menu-only screening ran: {len(slim_candidates)} gate-approved "
                    f"candidate(s) tracked virtually to price the entry halt "
                    f"(no LLM call, nothing executable)."
                )

        elif (
            remaining_budget > 0 and market_open and options_level_ok
            and not blackout and risk_gate.contest_deadline_passed()
            and (prot.allowed or _drawdown_only_halt(prot))
        ):
            # Menu-only screening after the contest deadline (2026-12-08).
            # CONTEST_END_UTC expired on 12-06 and the entry latch never
            # un-latches (by design — the 09-04 churn incident), but it was
            # ALSO suppressing screening, the D29 halt probe and every
            # virtual book: 12-07 and 12-08 produced zero menu rows, so the
            # operator's extend-or-stop decision has no evidence of what
            # the darkness costs. Same doctrine as D26/D29: suppress
            # execution, not evidence. The funnel runs with REAL inputs
            # (no waiver needed — the latch lives at this bot level, not in
            # the gate; breaker_waived only when the account is ALSO on the
            # pure drawdown halt, D29's own case) and survivors are tracked
            # virtually in the menu book, which holds them to normal
            # profit/stop/DTE exits (shadow_book skips the contest
            # force-close for rows opened post-deadline). No LLM call, no
            # shadow/random picks (the policy arms stay matched: none could
            # trade), the execution path above is unreachable (screening_ok
            # is False while the window is latched), and real entries stay
            # off until the operator moves the deadline. The transient
            # 2-hour PRE-deadline window never probes: contest_deadline_
            # passed() is strictly post-deadline, and flushing real exits
            # there is intentional quiet. decision stays "skipped";
            # evening_context routes these rows by the journaled deadline
            # prefix into deadline_window_*, apart from the cap, the halt
            # and the judge's regret stats.
            menu_only = True
            candidates, gate_rejections = await find_candidates(
                mcp, client, account, len(open_spreads),
                breaker_waived=not prot.allowed,
            )
            slim_candidates = [{k: v for k, v in c.items() if k != "_plan"} for c in candidates]
            if slim_candidates:
                reasoning += (
                    f" Menu-only screening ran: {len(slim_candidates)} gate-approved "
                    f"candidate(s) tracked virtually to price the latch darkness "
                    f"(no LLM call, nothing executable, real entries stay latched)."
                )

        if cycle_id is None:
            cycle_id = db.record_cycle(slim_candidates, decision, reasoning, error=error_text)
        elif error_text is not None:
            # The cycle row was created by an earlier successful open, so a
            # later pick's failure would otherwise never reach the cycles
            # table (the row would read "opened", error null, and only
            # bot.log would know).
            db.update_cycle_error(cycle_id, error_text)

        # Attach counterfactual gate results into pre_trade_rejections journal.
        if counterfactual_gate:
            pre_trade_rejections.append({"counterfactual_gate": counterfactual_gate})

        db.record_decision_journal(
            cycle_id=cycle_id,
            candidates=slim_candidates,
            llm_selected=llm_selected,
            llm_reasoning=reasoning,
            shadow_selected=shadow_selected,
            gate_rejections=gate_rejections,
            pre_trade_rejections=pre_trade_rejections,
        )

        shadow_book.open_counterfactuals(
            cycle_id=cycle_id,
            candidates=candidates,
            llm_selected=llm_selected,
            shadow_selected=shadow_selected,
            sizing_fn=lambda **kw: optimal_contracts(
                equity=kw["equity"],
                max_loss_per_contract=kw["max_loss_per_contract"],
                max_risk_pct=kw["max_risk_pct"],
                max_contracts=config.risk.max_contracts_per_spread,
            ),
            equity=float(account["equity"]),
            max_risk_pct=config.risk.max_loss_per_spread_pct,
        )
        # Podium upgrade: record every forecast (taken + declined) and score
        # whatever has since resolved. Non-fatal, no extra cron. Menu-only
        # cycles record nothing: "declined" means the judge declined, and on
        # those cycles the judge never saw the menu (D26).
        try:
            if not menu_only:
                credit_forecasts.record(cycle_id, candidates, p_by_ticker, llm_selected)
            credit_forecasts.resolve_due()
        except Exception:
            logger.exception("credit forecast step failed (non-fatal)")

        shadow_book.open_menu_book(
            cycle_id=cycle_id,
            candidates=candidates,
            llm_selected=llm_selected,
            sizing_fn=lambda **kw: optimal_contracts(
                equity=kw["equity"],
                max_loss_per_contract=kw["max_loss_per_contract"],
                max_risk_pct=kw["max_risk_pct"],
                max_contracts=config.risk.max_contracts_per_spread,
            ),
            equity=float(account["equity"]),
            max_risk_pct=config.risk.max_loss_per_spread_pct,
        )

        # Fresh broker equity AFTER any fills this cycle.
        try:
            fresh = client.get_account()
            f_pl, f_pl_pct = _daily_pl(fresh)
        except Exception:
            logger.exception("Failed to refresh account for snapshot; using cycle-start")
            fresh = account
            f_pl, f_pl_pct = daily_pl, daily_pl_pct

        db.record_account_snapshot(
            equity=float(fresh["equity"]),
            last_equity=float(fresh.get("last_equity")) if fresh.get("last_equity") else None,
            cash=float(fresh.get("cash")) if fresh.get("cash") else None,
            # Live rows, not status='open' (same 2026-09-25 doctrine as every
            # exposure read): a pending_close spread's legs are still at the
            # broker, so the snapshot otherwise understates the carried book —
            # 2026-10-19/20 the count read 5 all afternoon while 7 spreads'
            # risk was live (two XLE rows parked in pending_close).
            open_spreads_count=len(db.get_live_spreads()),
            daily_pl=f_pl,
            daily_pl_pct=f_pl_pct,
            spy_price=benchmark.spy_mid(client),
        )

        for note in close_notes + open_notes:
            print(note)


if __name__ == "__main__":
    asyncio.run(run_cycle())
