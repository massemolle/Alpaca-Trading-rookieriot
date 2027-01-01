# Alpaca AI Trading Agents Hackathon — Plan & Decision Log (v3)

Source of truth for architecture and scientific approach. v2 incorporated an external evidence review (2026-08-27); v3 (2026-08-28) records the team merge. Update when a decision changes; note why.

## D16 — Team merge (2026-08-28)

Guillaume joined a team with Alex ([alpaca-options-agent](https://github.com/Alejdro83/alpaca-options-agent)) + one more. **Alex's repo is the adopted trading core** — reviewed and security-passed 2026-08-28: MCP-only execution, hard pre-LLM risk gates, LLM abstains on any failure, shadow-selector decision journal, atomic mleg orders with client IDs, live dashboard. His codebase *empirically resolves our D0 spike*: free/indicative feed has **no Greeks at all** (opra 403s without paid plan) → he self-computes Black-Scholes delta with a realized-vol proxy; `open_interest` often null even on SPY; MCP mleg works (string-typed `qty`); a real phantom-position incident occurred and was fixed fail-loud — validating D3/D8 empirically.

Plan: Alex's tree stays untouched (never reorganize a running trader mid-contest); Guillaume ports the science layer: **pre-trade gate #2**, **counterfactual-P&L ablation + random baseline**, **SPY attribution**, **chaos tests**. Open team decisions: add SPY/QQQ to the universe (supported by Alex's own delta-proxy error analysis on low-priced names), reasoner-model A/B in the shadow journal, third teammate's role. Sections below predating the merge describe our original solo architecture — still the reference for the science layer; superseded where Alex's working code decided otherwise.

## Hackathon facts

- Aug 28 → Sep 4 2026, deadline Sep 4 15:00 UTC (11:00 ET, mid-session). [Page](https://lablab.ai/ai-hackathons/alpaca-ai-trading-agents-hackathon)
- Rules as understood: Alpaca Trading API + MCP server or CLI required; **options trading mandatory**; final run on a **fresh dedicated paper account**; paper trading only. ⚠ Not every rule independently verified on the public page — keep an exact link or Discord quotation for each rule before relying on it.
- Judging: P&L, technology implementation, creativity/originality, presentation.
- Trading days: Fri 28, Mon 31 → Thu 3, Fri 4 morning. Sat–Sun closed (build/test window).
- Alpaca: stocks/ETFs/options (multi-leg, Level 3 spreads; options enabled by default on paper accounts — **verify actual account fields, don't assume**) + crypto spot 24/7 (no crypto options).

## Core hypothesis (falsifiable)

> Given an identical, risk-filtered candidate menu, can timestamped unstructured context improve option selection over a structured-only selector, without increasing predefined risk?

We do NOT claim "LLM agents produce trading alpha" — the literature does not support that (see D3a). The safety architecture is evidence-backed; the profitability thesis is the experiment. With ~10–15 decision cycles this is an **exploratory case study**, not proof.

## D0 — Feasibility spike (BLOCKING, before full build)

`scripts/spike_feasibility.py` must pass before scaffolded modules get implementations:

1. Read paper account; record actual options approval fields.
2. Fetch an option chain with quote timestamps, IV, Greeks; record feed type + quote age.
3. Submit and cancel one two-leg paper order (REST path). Separately, on the first market session, test multi-leg through the actual MCP client (known open issue: multi-leg array transmission failing in at least one Claude MCP client, Jul 2026).
4. Reconcile broker positions, orders, activities/fills.
5. Record every raw response as a committed test fixture (`fixtures/broker_responses/`).

Status: **blocked on credentials** (local env vars only; `.env.example` provided; never pasted into chat).

## D1 — Design B: "code generates, LLM selects" — with TWO gates (DECIDED, revised)

```
generate candidates (code) → eligibility gate (code) → LLM selects/abstains
  → re-fetch broker state + quotes (code) → pre-trade gate (code)
      → valid: submit idempotently → reconcile
      → invalid: abstain + log
```

1. **Perception (code)** — account state, prices, chains, IV, Greeks, news, calendar → typed market packet. Every fact carries provenance (D10).
2. **Candidate generation (code)** — deterministic modules per structure (credit spread, debit spread, collar, straddle), pre-priced: max loss/gain, break-evens, DTE, scenario grid (D9).
3. **Eligibility gate (code)** — hard limits filter the menu before the LLM sees it.
4. **Judgment (LLM)** — selector picks by candidate ID from the menu, sizes within bounds, or abstains. Schema-validated JSON; rationale must cite packet fact IDs.
5. **Pre-trade gate (code)** — AFTER selection: re-fetch account/orders/positions/quotes, recalculate risk on current state, reject or resize if anything changed. The LLM never argues with either gate.
6. **Execution (code)** — idempotent submit (client order ID), full order state machine (D8), reconcile broker response.

## D2 — Roster (REVISED: minimal LLM surface)

**Deterministic modules (no LLM, no personality):** candidate generators per option structure; both risk gates; scheduler; monitor; reconciler; attribution.

**LLM roles (3 only):**
- **Analyst/selector** — packet + retrieved memories → regime + vol view → menu selection or abstention.
- **Independent critic** — sees packet + chosen candidate **without the selector's rationale** (reduces anchoring); outputs strongest objections; disposition logged. Run critic-on/off as an ablation — its value is unproven.
- **Evening reflector** — learns from **process errors only** (execution failures, stale data, invalid assumptions), never infers new strategy from a few trades.

**Capital allocation:** **fixed risk budgets per sleeve, set before the run.** No performance-based reallocation on 5-day returns (that's noise — our own principle). Contest mechanism, if kept, is shadow-only or tiny capped changes; we do not claim short-term P&L reveals sleeve superiority.

Explicitly NOT building: fine-tuned models, full backtesting engine, >3 sleeves, LLM strategist "agents".

## D3a — What the literature supports (corrected verdicts, v2)

Survey context: agentic-trading research is immature — of 19 primary empirical studies, 2 had extractable time-consistent splits, 1 an explicit transaction-cost model, 17 not peer-reviewed. **No dependable consensus that LLM agents produce alpha.**

| Claim | Verdict | Our use |
|---|---|---|
| Bull/bear debate beats single opinion (TradingAgents) | Overstated — no equivalent single-agent ablation | Keep critic, but treat as ablation, blind to rationale |
| Layered memory beneficial (FinMem) | Plausible, narrow (mostly TSLA ablation) | Light memory; no "small+memory beats large" claim |
| Capital flows to winning sleeves (ContestTrade) | Unsupported at 5-day horizon (6-mo A-share backtest) | Fixed budgets; contest shadow-only |
| Dual-level risk control (FinCon) | Inspiration, not replication (CVaR alerts + training-time prompt optimization) | Code gates + process-only reflector |
| Pre-digested facts > raw series (Agent Trading Arena) | Shows charts > plain-text series; doesn't test fact packets | Keep as engineering choice, cite precisely |
| Constrained action space (constrained-agent paper) | Supports auditability, not proven performance | Keep menu/DSL for auditability |
| Explicit abstention (AgentAbstain) | Necessary, NOT solved by prompting — best agent 59.5% correct on act/abstain | **Code enforces** abstention on stale data, tool failure, inconsistent state |
| Broker as sole state truth (TradeTrap) | Strongly supported (phantom portfolios) | Re-fetch every cycle; LLM memory ≠ fact |
| Attribution + leakage control (KTD-Fin, Profit Mirage) | Strongly supported | Shadow benchmarks, ablation, leakage-aware replay |
| Critic prevents rubber-stamping (MAST) | Sensible, unvalidated as trading intervention | Blind critic + on/off ablation |

## D3 — Failure modes → mitigations

| Failure | Mitigation |
|---|---|
| State hallucination / phantom positions | Broker API sole source of truth; re-fetch each cycle |
| Hallucinated numbers propagate | All numbers from tools; rationale must cite fact IDs; no un-sourced numbers |
| Temporal errors | DTE, expiries, market hours, event-before-expiry computed in code |
| Overconfidence / action bias | Abstention enforced in code, not just prompted; "no trade" logged as first-class |
| Rubber-stamp validation | Blind critic; every agent justified; MAST-informed |
| Returns noise vs systematic failure | Risk-first: chaos tests, pre-mortem, guards over returns-chasing |
| Training-data leakage | Live week is clean; replays = plumbing tests on recent obscure windows only |
| Prompt injection via news | News is untrusted input (D10): structural separation, claim extraction, injection chaos tests, news tools never get execution permissions or risk-config influence |

## D4 — Cadence & tokens

- Every few min, zero LLM: code monitor — stops, fills, bound breaches, **assignment/exercise polling** (don't rely on websockets alone).
- Every 30–60 min: one cheap small-model "material change? yes/no" call; yes → escalate.
- 2–3×/day full pipeline: open, midday, ~1h before close.
- Budget: measure per-cycle cost after spike, then set tiers.

## D5 — Build & test around the closed market

- Injectable clock from line 1; replay harness on recorded/historical data (shadow mode); dry-run flag (log orders, don't place).
- Replay = plumbing/behavior test only, never performance estimate (leakage).
- Crypto weekend sleeve: **optional** — tests generic order plumbing only, NOT the critical multi-leg options path.
- Chaos tests: stale quote, timeout, malformed chain, unexpected position, prompt-injection payloads → degrade safely (abstain + alert).
- Accounts: dev account for testing; official fresh account started by Mon 31.

## D6 — Team & system shape

- Solo (Guillaume). Cut criteria (D11) binding.
- `backend/` Python modular monolith (domain / application / ports / adapters — see repo tree); `frontend/` read-only dashboard.
- **Admin controls** (authenticated endpoint or local CLI, NOT public dashboard): pause decisions, cancel open orders, flatten positions, disable sleeve, switch to dry-run, **global kill switch** on stale/corrupted state. Kill switch = operational maturity, not weakened autonomy.
- Universe: start SPY/QQQ; single names only if event sleeve justifies.

## D7 — Alpaca engineering facts (from review; verify in spike)

- **Free options feed is indicative**: delayed trades, modified quotes; OPRA needs paid plan. Every candidate carries feed type + quote age; stale/indicative affects eligibility.
- **No historical IV/Greeks endpoints** — snapshots only. "IV rank" requires storing our own snapshots over time, another source, or computing historical IV ourselves. Until then: don't cite IV rank as a fact.
- **MCP multi-leg open issue** (Jul 2026): array transmission failing in ≥1 Claude MCP client though REST worked. Test our exact client on day 1.
- **No equity legs in MLeg orders** → collar is non-atomic (stock + option legs separately): handle leg imbalance.
- **Paper trading omits** market impact, queue position, latency slippage, price improvement, fees → contest outcome, not scientific evidence.
- **Forced liquidation deadline** before Sep 4 15:00 UTC; avoid same-day-expiry / pin / assignment exposure near the end.

## D8 — Order state machine & idempotency

States: proposed → risk-approved → submitted → acknowledged → partially-filled → filled | cancel-pending → cancelled | rejected | replaced | **reconciliation-required**.
Every submission has a client order ID. On timeout: **never blindly retry — query Alpaca first** to learn whether the original order exists. Options lifecycle handled explicitly: expiration/pin risk, early assignment, exercise, ex-dividend for short calls, delayed paper activity reporting, multi-leg close semantics, partial fills / temporary leg imbalance, no stop orders on some multi-leg structures, deadline mid-session.

## D9 — Pre-trade gate contents & scenario risk

Final gate recalculates: buying power; current positions + open orders; quote freshness; candidate price + max loss; portfolio Greeks; concentration; duplicate exposure; data-feed quality; time remaining before deadline/expiry.
Greeks are local approximations — also evaluate a **scenario grid** per candidate: underlying −5/−3/−1/+1/+3/+5%; IV −10/−5/0/+5/+10 vol points; time now/+1d/near-expiry; correlated SPY/QQQ moves. Record **worst scenario loss** alongside theoretical max loss.

## D10 — Data provenance & security

Every packet fact: `{fact_id, value, as_of, source, feed, quality, derivation}`. LLM rationales cite fact IDs, never repeat unsupported numbers.
News/webpages/MCP responses are untrusted: structural separation of instructions from content; extract claims/timestamps/entities/URLs before the LLM sees them; never concatenate raw pages into prompts; injection examples in chaos tests; news tools can never acquire execution permissions or alter risk config.

## D11 — Cut criteria (solo survival)

- Multi-leg execution not reliable after first market session → simplify structures.
- Event data not reliable by Mon 31 → cut the event sleeve.
- Dashboard not reading real persisted decisions by Tue 1 → cut visual embellishments.
- No new agents after Wed 2.
- Thu 3 = stabilization + presentation only.

## D12 — Directions considered and REJECTED (2026-08-27, after trading-desk feedback)

| Direction | Why rejected |
|---|---|
| Forex, futures | Not offered by Alpaca (US stocks/ETFs/options/crypto only) |
| Cross-exchange arbitrage | One venue, one account, delayed indicative options feed. Worse: paper simulator fills at possibly-stale quotes, so "arbitrage" P&L would be fabricated — gaming the simulator, recognizable by Alpaca judges. We will state explicitly that our P&L contains none of this |
| Illiquid single-name options | Live: wide spreads are the market maker's edge — we'd pay it both ways ("get eaten"). Paper: simulator fills illiquid names at prices unavailable live → measured "edge" is an artifact. Corollary: SPY/QQQ-only universe CONFIRMED (deepest markets = most honest paper fills) |
| News-speed trading | Public information is priced in within seconds by pros (desk feedback). We never claim reaction-speed edge; unstructured context feeds *selection quality*, not speed |
| Same-day-expiry (0DTE) | Pin/assignment risk near deadline (already D7/D9) |
| General agent frameworks as the trader (e.g. Nous Hermes Agent, considered 2026-08-28) | Open-ended code execution + web access + broker credentials = the free-form authority our whole design exists to remove (D1 bounded menu, D10 injection isolation). Its skill-writing "learning" is unvalidated self-modification from tiny samples — exactly what D15's statistical promotion gate forbids. Possible niche as ops/alerting only; a plain webhook is simpler |

**Edges we DO claim (honest version):**
1. **Volatility risk premium**: options systematically price above subsequently realized vol; harvesting it with defined-risk credit spreads needs no speed or private info — compensation for tail risk, sized accordingly.
2. **Operational survival**: the contest is won on mechanics (assignment handling, sizing, no phantom state). Most teams blow up operationally; we're engineered not to.
3. **Manual Bloomberg/Reuters morning brief**: terminal access can't be piped in, so Guillaume enters 3–4 distilled facts each morning (IV vs realized, event calendar, positioning anomalies) as provenance-tagged input (`source: bloomberg_manual_brief`). Agent stays autonomous — it decides what to do with the brief. Higher-quality context than free-API scraping, no speed claim.
4. **AI consistency**: never bored, never revenge-trades, always documents. Breadth + discipline, not prediction.

## D13 — Capital, sizing, and crypto allocation

- **Think in risk budget, not capital.** Selling defined-risk premium consumes buying power as collateral; large cash balances are normal, not idle.
- Account $100k paper. Sizing so P&L is *legible*: risk per trade 1–2% ($1,000–2,000), daily loss stop ~3%, portfolio worst-scenario (D9 grid) capped ~10%.
- Target: +1.5–3% over the week with max drawdown < half the gain — a visible, steady equity curve. $5 of profit is invisible at this scale; so is 1-contract undertrading. Some teams will YOLO for +20%; we counter on risk-adjusted P&L + the other three judging criteria.
- **Crypto: ≤10% risk budget, possibly 0. Rejected 80/20.** Alpaca crypto is spot-only (no options hedge); BTC moves 3–5%/day, so a 20% allocation would swing the account ±1%/day on pure beta — drowning the options P&L we're trying to attribute. If kept: small BTC/ETH sleeve (~5%) for weekend liveness, clearly attributed as beta.

## D14 — Alpaca capability inventory (swept 2026-08-27)

Useful, not yet in plan: **news API** (Benzinga-backed, historical + websocket — candidate claim source); **screener/market-movers endpoints** (event-sleeve candidate discovery); **calendar & clock endpoints** (authoritative market hours for ClockPort — don't hand-roll); **corporate-actions API** (ex-dividend checks for short calls, D8); **websocket streams** for stocks/options data (monitor tier); **extended-hours equity trading** (pre/post market — options stay RTH; useful only for hedging the ETF core); **short selling** (enables synthetic structures; not needed v1); **fractional shares** (irrelevant); **bracket/OCO orders** (equities only — NOT multi-leg options, confirming D8's "no stops on spreads" handling).
Gotchas: **paper account reset wipes the equity curve — NEVER reset the official account** (add to runbook + admin-API guard); API **rate limit ~200 req/min** (fine at our cadence; monitor tier must budget it); PDT rules irrelevant at $100k; crypto has limited order types.

## D15 — Overnight strategy lab (STRETCH GOAL, 2026-08-27)

The 2026 frontier (FunSearch/AlphaEvolve lineage: QuantaAlpha, MadEvolve, AlgoEvolve, FactorMiner, XALPHA) is agents that *evolve strategy code*, not just judge trades. Our bounded version:

- Daytime: trade with **frozen** generators. Overnight: evolution loop mutates generator **parameters only** (delta bands, DTE windows, credit/width thresholds — never free-form code) and evaluates variants on the replay harness over historical options data.
- **Promotion gate is pure code**: variant replaces incumbent only on pre-registered out-of-sample criteria; losers run in shadow. No LLM discretion in promotion.
- Constraints: Alpaca historical options data starts ~Feb 2024 (short windows — report honestly); subject to D11 cut criteria; safe pipeline ships first; replay harness built evolution-ready (same harness, two consumers).
- Answers "anyone with Claude Code rebuilds this": the pipeline is reproducible; the agent-as-researcher demo ("here's the rule diff my agent derived Tuesday night + out-of-sample evidence") is the differentiator.

## Baseline anchoring (added 2026-08-27)

The no-LLM baseline in the ablation is not home-made: it follows **CBOE strategy-benchmark methodology** (PUT/BXM indices — published rules, ~30y track record, PUT ≈10.1%/y at lower vol than S&P). Claim upgrade: "the LLM tries to beat the industry-standard mechanical benchmark," and "the 30-year-old rule is still king" is a publishable negative result. Context for judges: public academic factors decay post-publication; risk premia (VRP) persist because they compensate risk — which is why the strategy survives being public, and why nobody (including competitors) has "the best algorithm."

## Science / evaluation

- **Verifiable decision record** (not "reasoning chain" claims): packet + menu hashes; fact IDs + provenance; model/prompt/schema versions; chosen + rejected candidates; critic objections + disposition; gate inputs/results; broker request/response/fills/reconciliation; subsequent outcome. Append-only.
- **Shadow ablation on every frozen menu** (pre-registered rules, horizon, pricing assumptions, risk budget):

| Policy | Purpose |
|---|---|
| Deterministic structured-only rule | Main no-LLM baseline |
| LLM without news/text context | Value of structured LLM reasoning |
| LLM with unstructured context | Core hypothesis |
| LLM + critic | Tests the critic |
| Random eligible candidate, matched trade rate | Sanity baseline |

- Metrics: risk-normalized P&L, drawdown, turnover, abstention rate, execution quality. Framing: exploratory case study.
- **SPY = synthetic shadow benchmark** (not capital-consuming). Options attribution additionally reports delta exposure, theta/vega changes, slippage where possible.
- `PREMORTEM.md`: each imagined failure → a guard or a test.

## D17 — Build-week schedule (agreed 2026-08-28 night; deadline Fri Sep 4, 15:00 UTC)

Baseline (Alex's, running): screening→signals→risk gate→LLM select→MCP execute, decision journal with shadow selector, dashboard/Mini App, claude_code reasoner (ours), cron every 30min, DRY_RUN on. Everything below is OUR layer, one small PR at a time; cut criteria D11 binding.

| When | Build | Feeds judging |
|---|---|---|
| **Sat 29** | **PR1 — pretrade gate hardening**: extract bot.py's `_pre_trade_check` → `pretrade_gate.py`; add re-fetch of account+open spreads at check time, concentration args (currently silently skipped post-LLM), intra-cycle open-count increment, buying-power floor; first pytest suite (fake MCP, no network) | Tech |
| **Sat 29** | **SPY attribution v1**: record SPY close with every snapshot; dashboard overlays normalized SPY vs equity ("skill vs market") | Presentation, Tech |
| **Sun 30** | **PR2 — shadow book / ablation P&L**: journal already stores llm_selected vs shadow_selected; add `shadow_positions` table (virtual fills at candidate credit), mark both books each cycle via MCP quotes → dashboard chart "Claude's picks vs mechanical rule, in $" | Creativity, Tech — the demo centerpiece |
| **Sun 30** | Replay of Fri's recorded cycle shapes through pretrade gate tests; PREMORTEM tick-off pass | Tech |
| **Mon 31** | Market open: **2 dry cycles → review journal ~17h Paris → flip DRY_RUN=false same day** (P&L needs the days); evening: reconcile bot.py with Alex's local iron-condor version (his live account traded condors; repo builds verticals — ask him to push or decide verticals-only) | P&L |
| **Tue 1** | **Morning-brief input** (D12 edge #3): `brief.md` the human writes from Bloomberg/Reuters each morning → injected into reasoner prompt as provenance-tagged context; journal records brief hash | Creativity |
| **Wed 2** | Chaos tests (stale quote, malformed MCP result, error-shaped success); **feature freeze** per D11; optional stretch ONLY if green: D15 parameter-lab shadow run | Tech |
| **Thu 3** | Stabilization + presentation: equity/attribution/ablation screenshots, 2-3min video, one-pager; scrub deferred identifiers (Open questions item 1); verify submission format requirements | Presentation |
| **Fri 4 AM** | Submit before 15:00 UTC; forced-close check on open positions (min DTE already ≥10 so no same-week expiries) | — |

Explicitly cut unless everything above is green early: D15 full evolution lab, multi-model reasoner A/B, event-straddle sleeve.

## D18 — No iron condors; instance divergence protocol (2026-08-28)

**Verticals only on our instance.** Guillaume's call, and the literature backs it rather than contradicting it: CBOE's 30y benchmark comparisons put put-writing strategies on top (BXMD 10.66%/y, PUT 10.13%/y) with the iron-condor index (CNDR) trailing; the volatility risk premium is concentrated in index puts, so a condor's short call adds rally risk for little extra credit. The repo's code already builds only verticals — we simply do NOT adopt Alex's local iron-condor evolution. Bear-call verticals stay allowed when the signal is genuinely bearish (directional trade, defined risk).

**Divergence protocol:** this instance (team repo `main` + this machine + the judged account) is ours; Alex experiments freely on his machine/branches — but **never trading the judged account while our cron holds it** (one live trader per account; his tests belong on a dev paper account). Comparison happens through artifacts, not shared state: decision journals, equity curves, and end-of-week attribution. Merges from his side come as reviewed PRs, not direct pushes to the trading path.

## D19 — Two-model split + gated nightly engineer (2026-08-30, Guillaume's call)

- **Intraday decisions: Claude Opus 4.8** (`REASONER_CLAUDE_MODEL` in .env, passed to `claude -p --model`) — fast, light on subscription limits, one call per cycle at most.
- **Evenings: Claude Fable 5 as the "nightly engineer"** (`run_evening_review.sh`, cron 21:00 UTC Mon–Fri): reads the day's journal/positions/ablation/lab (`evening_context.py` → `state/evening_context.json`), then MAY EDIT the trading algorithm within its charter (`prompts/evening_engineer.md`), logging every session to `NIGHTLY.md`.
- **The gate that reconciles this with D15/PREMORTEM #8** (unvalidated self-modification): the engineer's changes survive ONLY if compile + full pytest + a forced-DRY_RUN cycle pass afterwards; otherwise `git reset --hard` reverts the whole session. Protected surfaces (.env, crontab, risk-limit loosening, executor safety, DRY_RUN mechanics, emergency_flatten) are charter-forbidden and restored/reverted regardless. Credentials are scrubbed from the engineer's environment.
- Honest caveat, recorded: this gate checks CORRECTNESS, not performance — a change can pass tests and still trade worse. Mitigations: one-theme-per-night charter rule, NIGHTLY.md audit trail, per-commit revertability, and the live ablation exposing degradation within a day.

## D21 — Contest recalibration: activity over patience (2026-09-01, Guillaume's call)

Two silent trading days exposed a calibration mismatch, quantified in a 16-month
replay of the LIVE funnel on the live 3-ETF universe: **one trade per ~15 days**
— a patient-sniper configuration pointed at a 4-day judged contest. Nothing was
broken (the funnel's per-stage journal proved each rejection correct); the
mission changed. Three env-only changes (all in `.env`, reversible in one line):

1. **Vol floor `VOL_MIN_PERCENTILE` 0.40 → 0.10** (relaxed 0.25 → 0.05). Lab on
   the live universe: floor 0.10 = $795 P&L / 82% win / 1 trade per 10d vs
   0.40 = $599 / 83% / 1 per 15d — strictly better here. Floor 0.00 collapses
   to $51/70% — the filter's value is real but lives at the extreme low end.
   (The 0.40 tastytrade calibration was for a 12-stock basket, not index ETFs.)
2. **Universe 3 → 9 liquid optionable ETFs** (`SPY,QQQ,IWM,DIA,XLK,XLF,XLE,GLD,TLT`):
   ~4× event rate (1 per ~3.4 days lab lower-bound; live re-fires daily), $743 /
   74% win. Stays within D18's ETF-core spirit — no single names, no earnings risk.
   DIA joins the `us_index_etf` cluster cap; sector/commodity ETFs are uncovered
   by clusters (per-underlying + concurrency caps still apply).
3. **`MAX_CONCURRENT_SPREADS` 5 → 8** — a DELIBERATE, operator-approved risk-cap
   raise (the nightly engineer remains forbidden from doing this). At 1-contract
   sizing: max ~$3.6k at risk ≈ 3.6% of equity. Rationale: the judged demo needs
   a visibly active book, and the binding constraint was signals, not capital.

PR #6 resolution (same day): the original 0.13Δ/30%PT was lab-rejected (−77%
16-month expectancy; 4× worse in a 3-day equity-judged truncation — judged
equity already counts unrealized marks, and we are signal-limited, not
capital-limited). The revised PR (0.13Δ only, PT restored per Will) was MERGED
as the shared default — Alex/Will's instance philosophy — while OUR instance
pins `SHORT_LEG_TARGET_DELTA=0.17` in `.env` (live-config lab: 0.17=$743 vs
0.13=$417, identical win rate). Two instances, one measurable A/B — the D18
divergence protocol as intended. Also rejected: 20-trades/day scalping
(round-trip friction measured live at $4–8 on ~$50 credits = 8–16% per trip).
Unchanged: 0.17Δ, 50% PT, 2× stop, 1 contract, all gates, trend filter, blackouts.

## D22 — The book is what the broker holds: live-spread semantics (2026-09-25, nightly engineer)

Every exposure/budget/concentration read (`find_candidates` facts, the
`remaining_budget` fed to the judge, `pretrade_gate`) now uses
`db.get_live_spreads()` — status in (`open`, `pending`, `pending_close`) —
instead of `get_open_spreads()` (status `open` only). Evidence: on 09-25 two
rows parked in `pending_close` by resting close orders vanished from every
such read for six hours; the judge was told XLE held 1 spread/$413 while the
broker held 2/$824 and stacked a third, and the session ended 9 live spreads
against the D21 cap of 8. A position whose close order has not confirmed
filled is still risk. This is a tightening: counts can only grow. Companion
rule, same incident: an ask-only (bid-less short) mark can fake a stop but
never hide one, so `should_close` only fires the STOP off a two-sided short
leg (`get_spread_mark_detail`); profit target unchanged, real stops delayed
at most one cycle while a book forms. Reconciler, spread_monitor, and
emergency_flatten reads are deliberately untouched.

## D23 — Expired contracts settle, they don't diverge (2026-09-28, nightly engineer)

The reconciler now settles an `open` row to `closed_expiry` (P&L None)
when BOTH are proven: expiration strictly before today (UTC) and neither
leg present at the broker — the contracts ceased to exist at expiration
processing, so their absence is settlement, not divergence. Evidence:
TLT id 35's 13:30Z force-close on 09-28 (its expiration day) rested
unfilled to the bell; the resolver correctly flipped the dead
pending_close back to `open`, and overnight OCC processing removed the
legs — the next morning's reconcile would have read the row as phantom
and fail-closed every cycle (the 09-24 deadlock class, in the one
direction `_heal_false_closes` cannot repair, since the heal requires
legs PRESENT). Anything less than full proof — expiring today, one leg
surviving (possible assignment), unreadable expiration — is untouched
and blocks exactly as before; realized P&L stays None (settlement cash
is not knowable from here) for manual backfill from broker statements.

## D24 — The cap counts spreads, not bookkeeping echoes (2026-10-01, nightly engineer)

`bot.py` now feeds the pre-trade gate only opens the DB cannot see yet
(`opened_unrecorded`: incremented at submission, decremented once
`record_spread_open` lands), instead of the journal counter
`opened_this_cycle`. Since every successful open is recorded as a live row
before the next pick is gated, the old wiring counted the same spread twice
— once in `get_live_spreads()` (D22) and once in `opened_this_cycle` — so
on multi-pick cycles the concurrent cap bound one slot early. Evidence:
cycle 413 (2026-10-01 14:02Z) had two slots genuinely free; SPY opened and
was recorded, then the judge's self-declared standout TLT pick was rejected
with `open_count_used: 8` on a seven-row live book. The cap itself is
untouched and still binds at exactly 8 real spreads (control tests); the
one case where `opened_this_cycle` carried information the DB lacked — a
DB write failing after the order reached the broker — still occupies a
gate slot via the new counter, which only decrements on a successful
write. Same doctrine as D22, pointed the other way: the gate must see
every real position, and no position twice.

## D25 — Stacked identical verticals are one bet taken N times (2026-10-08, nightly engineer)

New count cap in both gates: at most `MAX_PER_UNDERLYING_DIRECTION` (=2)
LIVE spreads on the same (underlying, direction) pair. The existing dollar
concentration cap (20% of equity) structurally cannot catch this — four
1-contract IWM bull puts are ~$1.7k of max loss against a ~$19.5k cap, yet
on the 2026-10-07 gap open all four stopped out inside an hour (−$344,
tripping the stop-streak breaker for the rest of the session). Same-
direction verticals on one name share a single underlying path; their
"diversification" is zero and their stops cascade together. Replay of the
whole live book (09-21→10-08) at cap=2: the blocked entries would have
been IWM id 67/70/71 and XLE bear call id 56 — every one a realized
stop-out (−$428 total, −$345 under chained counting) — and not one winner
would have been blocked (both profitable TLT 2-stacks and the 10-08 XLE
add survive at 2). The backtest lab models no book state, so this live
replay is the only replay possible for a concurrency rule. Enforced
pre-LLM in `bot.py` (counts from the D22 live-rows read, so the menu and
shadow books see the same universe) and re-checked post-LLM in
`pretrade_gate.py` from fresh live rows. Tightening only; omitting the new
kwarg leaves `check_new_spread` byte-identical for existing callers.

**Erratum (2026-10-14, nightly engineer).** The pre-LLM half of this
decision never fired: `bot.py` keyed the live-count lookup by
`sig.direction` ('long'/'short') against a dict keyed by the DB's
vocabulary ('bull_put'/'bear_call'), so `same_direction_count` was always
0 and only the post-LLM `pretrade_gate.py` re-check enforced the cap —
on 2026-10-14 a 3rd XLE bull_put reached the judge four cycles running
while the counterfactual gate rejected it at the cap every time. Fixed
(lookup now uses `plan.direction`); pinned by
`tests/test_direction_cap_vocabulary.py`.

## Open questions

- [x] Final scrub before submission — DONE 2026-09-04 (third-party identifiers neutralized; history verified secret-free before going public)
- [ ] Submission format — Guillaume asking lablab Discord / community@lablab.ai; capture exact quotes for each rule
- [ ] Spike results (D0) — blocked on local credentials
- [ ] MCP multi-leg path works in our client? (day-1 test)
- [ ] IV history source decision (own snapshots vs skip IV-rank facts)
- [ ] Earnings calendar Aug 28–Sep 4 → event sleeve go/no-go
- [ ] LLM tiers + daily token budget (after spike cost measurement)

## Key references

[Agentic Trading survey](https://arxiv.org/html/2605.19337v1) · [TradingAgents](https://arxiv.org/abs/2412.20138) · [FinMem](https://suchow.io/assets/docs/yu2024finmem.pdf) · [ContestTrade](https://arxiv.org/pdf/2508.00554) · [FinCon] · [KTD-Fin](https://arxiv.org/abs/2605.28359) · [TradeTrap](https://arxiv.org/html/2512.02261v1) · [Standard Benchmarks Fail](https://arxiv.org/abs/2502.15865) · [MAST](https://arxiv.org/pdf/2503.13657) · [Profit Mirage](https://arxiv.org/pdf/2510.07920) · [Constrained LLM agents](https://arxiv.org/html/2604.26747v1) · [Agent Trading Arena](https://arxiv.org/pdf/2502.17967) · [AgentAbstain] · [Alpaca MCP server](https://github.com/alpacahq/alpaca-mcp-server) · [Alpaca options docs](https://docs.alpaca.markets/docs/options-trading) · [Alpaca data plans](https://alpaca.markets/data)

## D26 — The cap suppresses execution, not evidence (2026-10-09, nightly engineer)

At-cap cycles now run menu-only screening: the full funnel (screening,
trend/vol filters, protections, spread builder, sizing, risk gate) executes
with ONLY the concurrent-cap check waived (`find_candidates(...,
capacity_waived=True)` zeroes the count feeding that one reason; circuit
breaker, per-spread loss, DTE, concentration, cluster, and the D25
per-direction cap all still see real inputs), and survivors are tracked
virtually in the menu book. No LLM call (budget 0 — nothing to select, no
paid call for a hypothetical), no shadow/random picks (the policy arms stay
matched: neither could trade those cycles), and the order path stays
unreachable (`remaining_budget > 0` still guards it), so no risk limit
changed. Evidence: on 2026-10-09 the book hit the 8-cap at 15:00Z and 11 of
16 market cycles skipped screening entirely (same on 2026-09-15) — the
evidence engine went dark exactly when the book was fullest, and the cap's
opportunity cost was unmeasurable in principle. A skipped cycle WITH
journaled candidates is the queryable signature of this path;
`evening_context.py` uses it to route those menu rows into new
`cap_window_*` fields instead of the judge's `dropped_*` regret stats (the
judge never saw those menus — they price the cap, not the judge), and
`credit_forecasts` records nothing on these cycles ("declined" must keep
meaning the judge declined).

## D27 — Legs with a working close order are off-limits to new opens (2026-10-12, nightly engineer)

The spread builder's held-leg collision logic (09-18) deliberately allowed
stacking the identical spread — "re-adding on the SAME side keeps matching
open intents." That exemption has a hole: once the position's CLOSE order is
working at the broker (status `pending_close`), the close is buying the old
short and selling the old long, so a new open that sells that short or buys
that long is opposite-side orders on one contract — Alpaca 403-rejects it as
a potential wash trade (code 40310000). Live, cycle 536 (2026-10-12): the
15:30:08Z profit-target close for XLF 54/49 rested; at 15:31:51Z the judge's
XLF add rebuilt the identical 54/49 legs and the submit was rejected,
recording the judged arm's pick as decision `error` — the fourth
infrastructure erasure of a judged pick (c413 phantom cap, c431 dedup
window, c449 audit mis-pair). It was also economically incoherent: $0.23
debit to close while re-selling the same spread at a $0.21 minimum credit.
The same shape appeared in the menu at c533 (XLE 64/59 rebuilt while that
spread's close rested) and in the 10-02 c431 incident (IWM identical-leg
re-propose) — the builder re-proposes the legs it already holds whenever
the underlying barely moves between cycles. Fix: `bot.find_candidates`
collects the legs of `pending_close` rows into `closing_short_symbols` /
`closing_long_symbols` and `spread_builder` skips any pair whose short leg
has a working buy-to-close or whose long leg has a working sell-to-close,
falling through to the next short in delta order (c538's 55/50, which
filled cleanly, is exactly that fallback). The merely-open identical
restack stays allowed — the cycle-267 exemption is unchanged. Construction-
time narrowing only; no risk limit or executor path touched; defaults keep
`build_spread` byte-identical for the lab and existing callers.

## D28 — The judge prices the exits it actually gets (2026-11-16, nightly engineer)

The system prompt asked for `p_win` = P(profit target before stop) but never
told the judge what the exits are. It filled the gap with hold-to-expiry
arithmetic against MAX_LOSS: c964 "a ~3.5% return on risk, requiring a ~96%
win rate just to break even", c962 "a ~27:1 loss-to-gain profile", c963
"~3% reward for real tail risk" — the same credit-to-max-loss framing in 10+
abstentions across 2026-11-09..11-16. In code (`risk_gate.should_close`,
unchanged since D21) a winner books ≈ +0.5x credit (50% capture target) and a
stop books ≈ −1x credit (2x cost-to-close), so break-even is ~2/3 for every
candidate regardless of credit size; max loss realizes only on gaps through
the stop or unclosable quotes. The menu book shows the cost both ways: ~35
dropped thin-credit bear calls in the window closed ≈ +$370 net (small, but
one-signed), while the one pick praised for "best risk/reward ~21%" (c959 QQQ
bull put, near the money) marks worst of the day's opens. Fix: SYSTEM_PROMPT
now carries an exit-discipline paragraph INTERPOLATED from
`config.risk.profit_target_pct` / `stop_loss_multiple` (prompt can never
contradict live exits), framing MAX_LOSS as tail severity, warning that fat
credit = closer to the money, and steering derived exit numbers into
credit-multiples so the rhetoric audit's `number [FACT_ID]` check (c601
class) can't false-block them. Prompt + tests only; no gate, limit, or exit
parameter changed.

## D29 — The halt suppresses execution, not evidence (2026-11-27, nightly engineer)

D26's doctrine, extended to the account-drawdown halt. The halt
(`protections.global_halt`) measures SHARED-account equity, so another
sleeve's marks can bench this sleeve for whole days — 10-19, 11-23, and
11-27 each produced ZERO menu rows while the killswitch sleeve's marks set
both ends of the drawdown fraction, leaving the standing sleeve-scoped-halt
proposal (o) with no data behind it, in principle. Now a drawdown-halted
market cycle runs menu-only screening: the full funnel executes with ONLY
the shared-account daily-loss INPUT zeroed (`find_candidates(...,
breaker_waived=True)` feeds `daily_pl_pct=0.0` to the gate — `risk_gate.py`
itself is untouched, the same input-substitution technique as D26's cap
waiver; the breaker and the halt trip on the same cross-sleeve marks, so
without this the probe records nothing on exactly the days it exists to
measure), and survivors are tracked virtually in the menu book. Guards:
probe only when the halt is PURELY `drawdown:` (`bot._drawdown_only_halt` —
a stop_streak is the sleeve's own record and would bench a sleeve-scoped bot
too; the drawdown fail-closed error means the halt's cause is unknown), only
with `remaining_budget > 0` (the cap check sees real inputs — this is not a
cap waiver), no LLM call, no shadow/random picks (arms stay matched), order
path unreachable, real entries still halted — no risk limit changed.
`evening_context._split_probe_cycles` tells halt probes from D26 cap probes
by `_skip_reasoning`'s journaled protections prefix and routes the rows into
new `halt_window_*` fields, apart from both `cap_window_*` and the judge's
`dropped_*` regret stats: they price the halt coupling, not the cap and not
the judge. `credit_forecasts` records nothing on these cycles (menu_only).

## D30 — The judge sees WHICH spreads it holds, not just how many (2026-12-02, nightly engineer)

Extends D21/D22's book-state facts with strike-level detail. On the first
judged day after the five-day halt (12-02), the judge twice wrote "I am
deliberately adding to the 1 open spread" and both times the add was the
IDENTICAL vertical — IWM 264/260 12-14 at cycles 1170→1171, XLE 62.5/57.5
12-18 at 1169→1173 — because `{T}_OPEN_SPREADS`/`{T}_OPEN_MAX_LOSS` carry a
count and a dollar sum but no strikes, and the builder deterministically
regenerates the same best plan while a signal persists. D25 already
established that identical verticals are one bet taken N times (stops
cascade together; cap=2 bounds the damage), but the cap is a backstop, not
information: inside it, the judge was reasoning about "adding to exposure"
while structurally unable to distinguish a diversifying add (different
strikes/expiry) from doubling one short strike. Two new facts from the same
D22 live-rows read: `{T}_OPEN_POSITIONS` (each held spread as "direction
short/long exp date", only when count > 0) and `{T}_DUPLICATE_OF_HELD`
(exact direction+strikes+expiration match of THIS cycle's plan against the
held book). Prompt teaches the distinction: a duplicate needs a distinctly
stronger case than a diversifying add — guidance, not a ban; the gates are
unchanged, and a cited duplicate add remains legal. Lineage: same failure
family as 2026-09-02 (six identical QQQ 725/730, fixed with counts) and
2026-09-25 (understated counts, fixed with live-rows semantics) — each fix
gave the judge exactly the exposure information whose absence that day's
stack exploited; this one ends the series at strike identity.

*Addendum (2026-12-03, nightly engineer).* Day 1 validated both halves of
D30: the two 12-02 duplicate adds stopped out together on the 12-03 gap-down
open (XLE ×2 −$202, IWM −$24 — the D25 cascade, priced), and the judge used
the new facts correctly all day (1187's add cited `[IWM_DUPLICATE_OF_HELD]`
"not a duplicate, different strikes"; four abstains cited `OPEN_POSITIONS`
to refuse stacks). One integration bug surfaced: `OPEN_POSITIONS` is the
first STRING-valued fact, and the rhetoric auditor's positional pairing
flagged a verbatim strike quote against the adjacent count fact ("615/610
[QQQ_OPEN_POSITIONS][QQQ_OPEN_SPREADS]" → "610 ≠ 1"), zeroing a sound
decision at cycle 1188. Fixed in `rhetoric.py` as the fifth rescue of the
false-block family (c449/c552/c601/c1028/c1188): a quoted number appearing
inside a string fact cited in the same citation group quotes that fact;
numeric-only groups stay strict, fabricated numbers still flag.

## D31 — The expired deadline suppresses execution, not evidence (2026-12-08, nightly engineer)

D26/D29's doctrine, third application: the permanent post-deadline entry
latch. `CONTEST_END_UTC` expired 2026-12-06T17:58Z and
`in_contest_close_window` never un-latches (by design — the 09-04 churn
incident), but because `screening_ok` requires `not close_window` and the
D29 halt probe requires it too, the latch was ALSO killing screening, every
virtual book and the whole evidence engine: 12-07 and 12-08 produced zero
menu rows, so the operator's extend-or-stop decision (flagged 12-07) had no
data on what the darkness costs, and every future nightly session would
have had nothing to analyze. Now a latched market cycle runs menu-only
screening gated on `risk_gate.contest_deadline_passed()` — strictly
post-deadline, so the intentional 2-hour pre-deadline quiet never probes —
with REAL gate inputs (no waiver: the latch lives in bot.py, not in
`check_new_spread`; `breaker_waived` only when the account is
simultaneously on the pure drawdown halt, D29's own case, via
`breaker_waived=not prot.allowed`). Survivors are tracked virtually in the
menu book; to make their outcomes meaningful, `should_force_close` gains a
`contest_trigger=True` opt-out used ONLY by `shadow_book.manage_open` and
only for rows whose `opened_at` is post-deadline (`_opened_after_deadline`;
missing/unparseable opened_at reads pre-deadline, keeping the flush) — the
DTE trigger is never disabled, normal profit/stop exits stay live, rows
opened before the deadline keep the 12-07 flush, and no real-book caller
passes the flag. No LLM call, no shadow/random picks (arms stay matched),
the order path is unreachable (`screening_ok` still requires
`not close_window`), and no risk limit changed: real entries stay off until
the operator moves the deadline. `evening_context._split_probe_cycles` now
routes three ways by journaled prefix (deadline > halt > cap, matching
`_skip_reasoning` precedence) into new `deadline_window_*` regret fields,
apart from the cap, the halt and the judge's `dropped_*` stats: they price
the latch darkness — exactly the number the operator alarm was missing.

## D32 — A virtual stop needs the mid to agree (2026-12-09, nightly engineer)

The D31 probe worked on its first day — all 13 market-hours cycles journaled
menu-only screening, rows survived past one cycle (no `closed_expiry` flush)
— but the number it exists to produce was immediately contaminated: 4 of the
5 same-day closures were stops booked at −$194.5..−$264.5, −8x..−10x their
credit, versus a historical virtual-stop cluster of −1x..−2.25x, on spreads
whose short strikes were never within ~3% of spot all session (SPY 693/690P
"stopped" near full width while SPY never traded below ~717 on a +0.01%
day; IWM 283/288C booked −$231 with IWM's high ~274). Mechanism: the mark
is the marketable cost to close (short ask − long bid), the stop fires at
`stop_loss_multiple` × credit, and the 2026-09-25 `two_sided` guard only
requires a NONZERO short bid — a token bid under a junk ask sails through,
so on far-OTM small-credit spreads the stop measures bid/ask width, not
price. `deadline_window_total_usd` read −$815 on day one mostly from this.

Fix, measurement-side only (same doctrine family as the ask-only guard
09-25, the after-hours guard 10-21, and the probe flush carve-out 12-08):
`executor_mcp.get_spread_close_quotes` now also returns a mid-based cost
(None on a bid-less short; the long leg's mid falls back to its bid when
its ask is empty, which can only overstate the mid cost — confirmation can
only get EASIER, bounded by the old always-confirm behavior), and
`shadow_book.manage_open` realizes a virtual stop only when that mid also
breaches the same threshold; otherwise the row holds and the last honest
mark stands. A confirmed stop still books the MARKETABLE cost (real closes
pay the spread too), the profit target and DTE/expiry settlement never
require confirmation, and `get_spread_mark_detail` keeps its exact 2-tuple
contract — the REAL book (bot.py, emergency_flatten) is byte-for-byte
untouched: its stop submits a live order that fills at a traded price, not
a mark. No risk limit changed. Tests: `test_virtual_stop_mid_confirmation.py`
(11 cases); the two shadow-book harnesses now stub `get_spread_close_quotes`
with mid = mark so they keep measuring their own guards.

Open (proposal only, real-money path, not touched): the real book fires the
same ask-based stop and pays real fills for it — if the live-vs-lab gap
(lab L4 rule +$12.9/trade vs live shadow −$20.1) is partly this, the fix is
a lab experiment on mid-confirmed real stops, not a quiet edit. Also: the
four 12-09 bogus bookings remain in `shadow_positions` history; tonight's
`deadline_window_*` must be read as inflated (honest from 12-10 onward).

## D33 — The darkness headline splits its eras (2026-12-10, nightly engineer)

D32's first stress day validated it in both directions: on a real −3% session
(SPY −2.92%, QQQ −3.27%) the probe's SPY bull puts stopped at sane multiples
(e.g. 690/685P, $53 credit, booked −$78 — cost-to-close ≈ 2.5× credit, right
at the trigger), while the far-OTM IWM/QQQ bear calls — which the fake-stop
mechanism would have "stopped" on width any wide-quote cycle — held open at
−$6.5..+$15 marks. Genuine breaches book, width-only breaches hold.

But D32's own closing caveat stayed true: the four 12-09 width-artifact
stops (−$194.5..−$264.5, 8–10× credit) live permanently inside
`deadline_window_total_usd`, the single number the operator's extend-or-stop
decision reads, and the regret rows carried no `closed_at` — so tonight's
review could not even tell FROM THE EVENING CONTEXT which stops were booked
under the old measurement. Fix, reporting-only, in `regret_summary`:
each row now carries `closed_at`; a module constant
`MID_CONFIRM_STOPS_LIVE_DATE = 2026-12-10` marks the D32 era boundary; the
deadline summary adds `deadline_window_pre_mid_confirm_stop_{count,usd}`
(the suspect stops alone — closed_stop before the boundary, missing
closed_at = legacy = pre) and `deadline_window_total_mid_confirm_usd`
(the headline with them removed — the honest operator input). Profit and
expiry closes are never split: width inflation can only delay a profit
booking, not fake one. The raw total is unchanged for continuity; nothing
in the live path moved (`manage_open` untouched; `regret_summary` is only
called by `evening_context.py`). Test: era-split case in
`test_deadline_probe.py` pinning totals, the subtotal, the missing-
closed_at=pre rule, and the per-row `closed_at` passthrough.

## D34 — The floor is priced before it filters; the dark ledger must not truncate (2026-12-30, nightly engineer)

Two days of journaled real entry widths (12-29/12-30) put numbers on the
12-14 lab finding: small-credit candidates pay 25–50% of their credit in
quoted round-trip spread (SPY $4–9 credits vs $2–4 width, TLT likewise) and
GLD pays 30–86% (median width $21/contract on 12-30, confirming 12-29's $18
— two thin-volume days, still unrefuted). The obvious response — a candidate
viability floor, credit ≥ k × round-trip width — was tried TWO ways tonight,
neither touching live code:

1. **Lab F rungs** (`backtest_lab.py`): same L3 events as the W section,
   same width physics, mid-confirmed stops, skipping candidates whose MID
   credit (the live CREDIT_EST semantics) is under k × entry round-trip
   width. VERDICT: not adopted. At w5%/.02, k=3 keeps 59/116 trades and cuts
   total loss/drawdown roughly in proportion to volume (−$1,249/−$1,424 vs
   baseline −$2,061/−$2,419) but WORSENS avg/trade (−$21.17 vs −$17.77):
   with synthetic width ∝ price, the floor's survivors are just the
   nearer-the-money bigger-stop candidates. The lab cannot express
   cross-underlying liquidity (GLD $21 vs SPY $2 at similar credits), which
   is the actual live question — so the lab is the wrong judge here.
2. **Forward A/B on real quotes** (`shadow_book.regret_summary`): new
   `deadline_window_floor_*` fields partition the width-priced dark-window
   rows by `CREDIT_TO_WIDTH_FLOOR = 3.0` (pass = booked mid credit ≥ 3 ×
   round-trip width) and report each side's count, mid total, and touch
   total. Analysis-only; accrues daily while the latch keeps the books dark.
   Adopt a live filter only if the fail side is persistently the loser at
   touch pricing over ≥ a week of rows; rows also now carry `credit_usd`.

Separately, a measurement bug the same review caught: `evening_context.py`
fetched menu rows with `limit 100`, and on 12-30 the dark ledger hit it
(~35 menu opens/day since widths made strikes shift intraday) — the oldest
rows, including every pre-D32 stop, silently fell out, and the
extend-or-stop headline swung +$470 → −$233 partly from survivorship
truncation (its era-split read 0 BECAUSE the suspect rows were the oldest).
Limit raised to 500; the dropped rows are still in the DB, so the 12-31
context self-heals and its headline will jump back — read 12-30's numbers
as clipped, and anchor the query on CONTEST_END_UTC if the latch outlives
~2 more weeks. Tests: `tests/test_credit_width_floor.py` (9 cases: lab
helper math, floor boundary, split classification/exclusions, credit
passthrough).

## D35 — Floor adoption will be judged on per-day MID persistence, not the cumulative touch gap (2026-12-31, nightly engineer)

First unclipped read of the D34 floor A/B (329 dark rows, limit-500 fix
confirmed: pre-D32 stop split back to 4 / −$716): pass side 236 rows,
+$296 mid / −$738 touch; fail side 82 rows, −$179 mid / −$1,115 touch.
Looks damning for the fail side, but two defects in that reading:

1. **The touch pass-vs-fail comparison is partly mechanical.** Fail rows by
   definition carry a large width relative to credit, and touch subtracts
   exactly that width — the fail side would look worse at touch even if its
   mid outcomes matched the pass side. The unbiased selection signal is the
   MID column (fail −$2.18/row vs pass +$1.26/row tonight — that part is
   genuine). Touch quantifies economic magnitude, not selection quality.
2. **A cumulative total can be one early cluster.** The adoption rule D34
   set is *persistence* ("fail side the loser over ≥ a week"), which a
   single running total cannot show.

So `regret_summary` now re-cuts the same partition as
`deadline_window_floor_daily` (keyed by entry day — rows now carry
`opened_at`, ending cycle-id-range guessing) and
`deadline_window_floor_by_underlying` (is the floor a viability signal or
just a GLD detector? Tonight's per-underlying mid P&L: GLD +$437 and TLT
+$60 vs SPY −$233/IWM +$84 net of suspect stops — the dark window's mid
profit sits exactly in the widest-quoted name, the tension the split will
price daily). Analysis-only; no live path reads any of it. Adoption rule
restated: adopt the live floor only if the fail side's MID average is
persistently negative across ≥ a week of per-day buckets AND the touch
magnitude stays material; a fail side that wins at mid means the floor is
discarding real edge and the right fix is sizing or exit, not exclusion.
Tests: `tests/test_credit_width_floor.py` +5 (opened_at passthrough, daily
grouping/reconciliation, per-underlying split, unknown-day bucket,
exclusion symmetry).

## D36 — Credit-to-width floor: NOT adopted; the dark window's edge is GLD concentration, not floor selection (2027-01-01, nightly engineer)

First full read of the D35 re-cuts (market holiday, zero cycles — evidence
is the re-cut of the existing 331 dark rows, now 320 width-classified).
The D35 adoption test fails on all three of its own prongs:

1. **No per-day MID persistence.** Of the 10 day-buckets with fail_n ≥ 5,
   the pass side wins per-row at mid on 7, the fail side on 3 (12-21,
   12-24, 12-29) — a 7/10 sign test is noise, not "fail side persistently
   the loser." The fail side's cumulative −$103.5 mid is two days' doing
   (12-16 −$135.5, 12-30 −$230.5); excluding 12-30 alone it is +$127, and
   it was consistently positive at mid through the 12-17..12-24 stretch.
2. **The pass-side edge is one ticker.** By-underlying: GLD pass +$429 mid
   of a +$208 pass total — ex-GLD the pass side is −$221 at mid. The floor
   is a GLD detector, exactly the failure mode D35 flagged.
3. **The GLD question resolved against the filter framing.** GLD's profit
   sits on the PASS side at mid (+$429 vs +$98.5 fail) and — the surprise —
   its pass rows are positive even at the worst-case touch bound (+$125 on
   GLD's own measured widths; the median fallback is per-underlying, so no
   cross-ticker dilution). The floor isn't discarding uncapturable paper
   edge; there is capturable GLD edge and a rest-of-universe that loses
   ~$424 at mid in the dark window.

Decision: the credit-to-width floor stays analysis-only — no live filter
(consistent with the lab's F-rung rejection on synthetic widths, now
confirmed forward on real ones). Per D35's own rule, a fail side that wins
mid days means exclusion is the wrong tool. The real dark-window signal is
GLD concentration; any response to THAT (universe scoring, sizing) needs a
lab hypothesis first, not a one-regime live edit — and it is moot while
the latch holds entries at zero anyway.

So the A/B keeps accruing, but the nightly read is now mechanical:
`regret_summary` adds `deadline_window_floor_persistence` (per scored day
with fail_n ≥ FLOOR_PERSISTENCE_MIN_FAIL_N = 5, which side's per-row MID
average won; ties score neither — tonight: 10 scored, 7 pass / 3 fail) and
`deadline_window_floor_pass_concentration` (largest per-underlying pass
contributor and the pass total ex-top — tonight: GLD, +$429, ex-top
−$221). Re-open the floor question only if fail_better_days dominates over
a sustained stretch AND the pass edge survives ex-top. Analysis-only; no
live path reads any of it. Tests: `tests/test_credit_width_floor.py` +4
(persistence scoring incl. min-n and no-pass exclusions, tie day,
concentration math, empty-pass None).
