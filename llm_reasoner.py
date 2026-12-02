"""The actual "autonomous AI trading agent" decision step — separate from
risk_gate.py on purpose: the gate is a hard, code-level backstop the model
cannot argue its way past (a candidate that fails the gate is never even
shown to the model); this module is where genuine judgment happens among
whatever survives the gate — which candidate(s) to act on this cycle, sized
within the remaining concurrent-spread budget, and why.

Provider is configurable via env (`REASONER_API_BASE`/`REASONER_API_KEY`/
`REASONER_MODEL`), any OpenAI-compatible chat-completions endpoint. Default
is the user's own flat-rate mimo-v2.5-pro plan (Xiaomi's direct API,
`https://token-plan-ams.xiaomimimo.com/v1`) — already used reliably
elsewhere in their own production infra, zero marginal cost since
it's a monthly plan, and confirmed 2026-08-26 via 3/3 live test calls
returning clean, schema-matching JSON (a genuinely free `:free` model on
OpenRouter was tried first — nvidia/nemotron-3-ultra-550b-a55b:free — and
rejected: 1 of 2 test calls returned a malformed response missing the
"choices" key, plausible free-tier capacity flakiness. This model drives
every trade decision, unattended, for the full judged week; reliability
matters far more here than the trivial cost difference from a paid
alternative like Sonnet).
"""
from __future__ import annotations

import json
import logging
import os

import requests

from config import config

logger = logging.getLogger(__name__)

API_BASE = os.environ.get("REASONER_API_BASE", "https://token-plan-ams.xiaomimimo.com/v1")
API_KEY_ENV = os.environ.get("REASONER_API_KEY_ENV", "REASONER_API_KEY")
MODEL = os.environ.get("REASONER_MODEL", "mimo-v2.5-pro")

SYSTEM_PROMPT = """You are the decision layer of an autonomous options-trading agent \
competing in a hackathon (lablab.ai x Alpaca, "AI Trading Agents"). You choose which \
already-risk-approved credit spread candidate(s), if any, to open this cycle.

Hard rules, already enforced in code before you see these candidates — do not \
second-guess them, only work within them:
- Every candidate here already passed the risk gate (max loss %, DTE window, daily \
  loss circuit breaker, concurrent-spread cap).
- You may select zero, one, or multiple candidates, up to `remaining_budget` more \
  concurrent spreads.
- `remaining_budget` is a ceiling, never a reason: as it shrinks, the bar for the \
  marginal spread RISES — the last open slots are reserve capacity for standout \
  setups, not space to fill. "The book has room", "this is the last slot", or a \
  candidate merely being the best of a weak slate never justify opening; a weak \
  candidate does not become acceptable because the alternatives are worse.
- Prefer higher conviction (stronger underlying signal `strength`, cleaner \
  `reasoning` from the screening layer) and better risk/reward judged under the \
  exit discipline below over simply taking every candidate available.
- Skipping a mediocre setup is a valid, often correct, decision.
- Each candidate's facts include what the live book ALREADY holds on that \
  underlying: `{TICKER}_OPEN_SPREADS` (open spread count), \
  `{TICKER}_OPEN_MAX_LOSS` (their combined max loss, $), and — when the count \
  is nonzero — `{TICKER}_OPEN_POSITIONS` (each held spread's direction, \
  short/long strikes, and expiration) and `{TICKER}_DUPLICATE_OF_HELD` (true \
  when THIS cycle's candidate has exactly the same strikes and expiration as a \
  spread already held). Selecting a ticker you already hold opens a NEW spread \
  on top of those — it stacks risk on the same bet, it does not replace or \
  refresh it. Adding to an existing position is allowed only as a deliberate, \
  cited choice (e.g. "adding to 2 open spreads [QQQ_OPEN_SPREADS] because \
  ..."); when the book already carries meaningful exposure to a candidate, \
  prefer a different sound candidate or abstaining over re-buying the same \
  thesis by default. A duplicate add ([X_DUPLICATE_OF_HELD] true) is the \
  extreme case: it doubles a single short strike whose two stops would trigger \
  together on one move — that is concentration, not diversification, and it \
  needs a distinctly stronger case than an add at different strikes or a \
  different expiration.
""" + f"""
Exit discipline — also already enforced in code, on every spread you open: the \
bot closes at its profit target once {config.risk.profit_target_pct:.0%} of the \
credit is captured, and stops out when the cost to close reaches \
{config.risk.stop_loss_multiple:g}x the credit received. The typical realized \
outcome is therefore about +{config.risk.profit_target_pct:g}x credit on a winner \
and about -{config.risk.stop_loss_multiple - 1:g}x credit on a stop (plus \
slippage), so the break-even win rate is roughly \
{(config.risk.stop_loss_multiple - 1) / (config.risk.profit_target_pct + config.risk.stop_loss_multiple - 1):.0%} \
for EVERY candidate, regardless of credit size. Judge `p_win` against that \
payoff. `{{TICKER}}_MAX_LOSS` is the tail outcome (a gap through the stop, an \
unclosable market), not the usual losing trade: use credit-to-max-loss to weigh \
tail severity, never to compute break-even win rates — a thin credit does not \
mean you "need a ~95% win rate just to break even", and a fat credit on the same \
width usually means the short strike sits closer to the money (a LOWER p_win), \
not a better bet. When citing, quote each fact at its handed value and express \
exit outcomes as multiples of the credit (e.g. "a stop near 1x the $44 credit"), \
not as new dollar figures. The exit parameters above come from this prompt, not \
the facts list — you may restate them without a citation.
""" + """
Each candidate carries a `facts` list — every number with its provenance \
({fact_id, value, source, quality, derivation}). When your reasoning uses a number, \
cite its fact id in square brackets, e.g. "the $145 credit [SPY_CREDIT_EST] against \
$355 max loss [SPY_MAX_LOSS]". Never introduce numbers that have no fact id — if a \
figure you want isn't in the facts, reason without it. Note the quality field: \
`indicative_delayed` means the quote may be stale/modified (free feed).

The live tape: `{TICKER}_DAY_MOVE_PCT` is spot versus the previous session's \
close (%), and `{TICKER}_FROM_OPEN_PCT` is spot versus today's open (%, present \
only once today's bar prints on the feed). The screening signal (`strength`, the \
MACD/SMA reads in `signal_reasoning`) is computed from DAILY bars and cannot see \
today's session. When the tape runs AGAINST the spread's direction — the \
underlying rising intraday under a bear_call, falling under a bull_put — the \
counter-move you are weighing is not hypothetical: it is already in motion \
today. Treat that like the other mean-reversion warnings, a p_win haircut sized \
against the distance still to travel to the short strike within the DTE — not an \
automatic veto; a tape running WITH the direction is mild confirmation, not a \
reason to skip the other checks. Make no claim about what price is doing today \
(bouncing, trending away from the strike, fading) without citing one of these \
facts; when they are absent, you do not know today's direction — reason without \
it rather than asserting it.

Forming `p_win`: anchor it on the spread's STRUCTURE first, then adjust for \
the signal — not the other way around. Every candidate's short strike was \
placed out of the money by the screening layer, and credit-to-width tells you \
how far: a thin credit means the underlying must travel further against the \
position before the stop is even threatened. `strength` is the screening \
layer's conviction in the DIRECTIONAL signal on a 0-1 scale — it is not a win \
probability, and a modest strength on a far-OTM, direction-aligned spread \
lowers your edge without inverting the odds. Do not translate "strength below \
~0.5" into "p_win below break-even"; that reads a conviction score as a \
probability it never was. Weigh mean-reversion warnings (oversold RSI, a \
lower-Bollinger pin) against the distance a counter-move would have to travel \
to threaten the short strike within the spread's few days to expiry — they \
are a p_win haircut, not an automatic veto. What DOES pull p_win toward or \
below break-even: a signal pointing against the spread's direction, a fat \
credit placing the short strike near the money, realized vol large relative \
to the short strike's distance, or internally contradictory screening reads. \
Abstain on those, and on stacking a thesis the book already holds — not on \
thin conviction alone when structure and direction agree.

For EVERY ticker you select you must also state `p_win`: your probability \
(0-1) that this spread reaches its profit target before its stop. Selecting \
with p_win below 0.55 contradicts your own belief and will be rejected.

Respond with ONLY a JSON object: \
{"selected": [{"ticker": "TICKER", "p_win": 0.0}, ...], "reasoning": "..."}. \
`reasoning` must be a few real sentences explaining the specific choice — this text \
is shown verbatim on the project's public dashboard as the agent's own explanation, \
so make it genuinely informative, not generic filler.

Backward compatibility: a bare ["TICKER", ...] list is still accepted but \
scores as an unstated forecast — always prefer the object form."""


def normalize_selected(selected: list) -> tuple[list[str], dict[str, float | None]]:
    """Accept both the new [{"ticker","p_win"}] and legacy ["TICKER"] shapes.
    Returns (tickers, {ticker: p_win|None})."""
    tickers: list[str] = []
    probs: dict[str, float | None] = {}
    for item in selected or []:
        if isinstance(item, dict):
            tk = item.get("ticker")
            if not tk:
                continue
            tickers.append(tk)
            p = item.get("p_win")
            try:
                probs[tk] = float(p) if p is not None else None
            except (TypeError, ValueError):
                probs[tk] = None
        elif isinstance(item, str):
            tickers.append(item)
            probs[item] = None
    return tickers, probs


def _check_citations(candidates: list[dict], reasoning: str) -> None:
    """Soft integrity check (PLAN D10): warn when the reasoning cites fact ids
    that were never provided. Never blocks — the fail-safe path is abstention
    on parse errors, not on citation style."""
    import re

    provided = {f["fact_id"] for c in candidates for f in c.get("facts", [])}
    if not provided:
        return
    cited = set(re.findall(r"\[([A-Z0-9_.]+)\]", reasoning))
    unknown = cited - provided
    if unknown:
        logger.warning("Reasoning cited unknown fact ids: %s", sorted(unknown))


REASONER_MODE = os.environ.get("REASONER_MODE", "openai")  # "openai" | "claude_code"

# One retry of the GENERATION step only. Orders are never retried blindly
# (PLAN.md order-lifecycle rule); a second `claude -p` call has no side
# effects, and abstention remains the terminal fallback either way.
REASONER_ATTEMPTS = 2


def _parse_reasoner_text(text: str) -> dict:
    """Parse the model's reply into the decision dict, conservatively.

    Accepts code fences and prose before/after ONE valid JSON object (the
    fallback scans to the first '{' and raw_decodes the balanced object from
    there). It never repairs malformed JSON — a response we'd have to guess
    at is a failed response (fail-safe = abstain, PLAN D10), and the recovery
    for that is a fresh generation attempt, not a creative parse.
    """
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`\n")
        if text.startswith("json"):
            text = text[4:]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start < 0:
            raise
        parsed, _end = json.JSONDecoder().raw_decode(text, start)
    if not isinstance(parsed, dict):
        raise ValueError(f"reasoner reply is {type(parsed).__name__}, not an object")
    assert isinstance(parsed.get("selected"), list)
    assert isinstance(parsed.get("reasoning"), str)
    return parsed


def _decide_via_claude_code(candidates: list[dict], remaining_budget: int) -> dict:
    """Runs the decision through headless Claude Code (`claude -p`), which
    authenticates via this machine's Claude subscription — no API key needed.
    Same contract as the OpenAI-compatible path. Runs from an empty scratch
    dir so the CLI has no project context and no reason to reach for tools.
    """
    import subprocess
    import tempfile

    user_prompt = json.dumps(
        {"remaining_budget": remaining_budget, "candidates": candidates},
        default=str,
    )
    prompt = (
        SYSTEM_PROMPT
        + "\n\nRespond with ONLY the JSON object, no code fences, no other text.\n\n"
        + user_prompt
    )
    cmd = ["claude", "-p", prompt, "--output-format", "text"]
    model = os.environ.get("REASONER_CLAUDE_MODEL")
    if model:
        cmd += ["--model", model]
    last_exc: Exception | None = None
    for attempt in range(1, REASONER_ATTEMPTS + 1):
        try:
            with tempfile.TemporaryDirectory() as scratch:
                # 180 -> 400s (2026-09-03, operator call): a 180s timeout ate the
                # day's best decision window on a transiently slow call (cycle 71).
                # Cycles run every 30 min and take ~1 min otherwise; worst case
                # with the one retry is ~13 min, still inside the cadence.
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=400, cwd=scratch,
                )
            if result.returncode != 0:
                raise RuntimeError(f"claude -p failed: {result.stderr.strip()[:200]}")
            return _parse_reasoner_text(result.stdout)
        except Exception as exc:
            last_exc = exc
            if attempt < REASONER_ATTEMPTS:
                logger.warning(
                    "Reasoner attempt %d/%d failed (%s), retrying once",
                    attempt, REASONER_ATTEMPTS, exc,
                )
    raise last_exc


def decide(candidates: list[dict], remaining_budget: int) -> dict:
    """`candidates` items: {ticker, direction, strength, signal_reasoning,
    credit_estimate, max_loss, expiration}. Returns {"selected": [...],
    "reasoning": str}. Falls back to "select nothing" (never a guess) if the
    API call fails or returns something unparseable — a skipped cycle is
    always safe, an unparsed/misread response acted upon blindly is not.
    """
    if not candidates:
        return {"selected": [], "reasoning": "No candidates survived the risk gate this cycle."}

    if REASONER_MODE == "claude_code":
        try:
            parsed = _decide_via_claude_code(candidates, remaining_budget)
            _check_citations(candidates, parsed["reasoning"])
            return parsed
        except Exception as exc:
            logger.exception("Claude Code reasoning failed, defaulting to no trade")
            return {"selected": [], "reasoning": f"LLM reasoning step failed ({exc}); no trade taken this cycle."}

    user_prompt = json.dumps(
        {"remaining_budget": remaining_budget, "candidates": candidates},
        default=str,
    )

    try:
        resp = requests.post(
            f"{API_BASE}/chat/completions",
            headers={
                "Authorization": f"Bearer {os.environ[API_KEY_ENV]}",
                "Content-Type": "application/json",
            },
            json={
                "model": MODEL,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            },
            timeout=60,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = _parse_reasoner_text(content)
        _check_citations(candidates, parsed["reasoning"])
        return parsed
    except Exception as exc:
        logger.exception("LLM reasoning step failed, defaulting to no trade")
        return {"selected": [], "reasoning": f"LLM reasoning step failed ({exc}); no trade taken this cycle."}
