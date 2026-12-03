"""Rhetoric audit — shared by BOTH sleeves (adapted from Autobelay's citations.py
idea, MIT, re-implemented): beyond checking that cited fact-ids EXIST
(the credit bot's check), verify (a) the VALUES the model quotes next to a
citation match the fact it was handed, and (b) the ACTION aligns with the
model's own stated probability. Violations downgrade the pick to abstention
and are journaled — a judge that misquotes its evidence doesn't trade."""
from __future__ import annotations

import re


# A citation group is a run of slash-separated numbers followed by a run of
# fact tags — adjacent brackets ("$85.5/$414.5 [X_CREDIT_EST][X_MAX_LOSS]")
# or a comma list in one bracket ("$10/$490 [X_CREDIT_EST, X_MAX_LOSS]").
# Pairing nearest-number-to-each-tag mis-read these (c449 2026-10-05: the
# correct quote 85.5/414.5 was flagged because 414.5 sat nearest the first
# tag) — numbers and tags pair POSITIONALLY within a group.
_NUM = r"-?\$?\d+(?:,\d{3})*(?:\.\d+)?"
_TAG = r"[A-Z][A-Z0-9_]*"
_CITE_GROUP = re.compile(
    rf"({_NUM}(?:\s*/\s*{_NUM})*)\s*(%?)\s*"
    rf"((?:\[{_TAG}(?:\s*,\s*{_TAG})*\])+)"
)
_TAG_RE = re.compile(_TAG)
_NUM_RE = re.compile(_NUM)
# Sentence/clause boundary for the lookbehind rescue below — dot must be
# followed by whitespace so decimals ("0.141") never split a clause.
_CLAUSE_BREAK = re.compile(r"[.;!?]\s")


def _clause_quotes_fact(text: str, group_start: int, actual: float, close, window: int = 80) -> bool:
    """True if a number matching `actual` appears earlier in the SAME clause.
    Clause-level tags ("strength 0.141, ADX=9.52 [SPY_SIGNAL_STRENGTH]",
    c552 2026-10-13) put the bracket next to the wrong number while the fact
    itself is quoted correctly a few words back — that is sloppy placement,
    not fabricated evidence, and must not zero a selection."""
    seg = text[max(0, group_start - window):group_start]
    breaks = list(_CLAUSE_BREAK.finditer(seg))
    if breaks:
        seg = seg[breaks[-1].end():]
    for n in _NUM_RE.findall(seg):
        if close(float(n.replace("$", "").replace(",", "")), actual):
            return True
    return False


def audit_values(candidates: list[dict], reasoning: str, tolerance: float = 0.05) -> list[str]:
    """Find `number(s) [FACT_ID...]` citation groups; flag quotes deviating
    >tolerance (relative) from the supplied fact value."""
    facts = {}
    for c in candidates:
        for f in c.get("facts", []):
            facts[f["fact_id"]] = f.get("value")
    flags = []

    def close(quoted: float, actual: float) -> bool:
        return abs(quoted - actual) / max(abs(actual), 1e-9) <= tolerance

    for m in _CITE_GROUP.finditer(reasoning):
        nums = [float(n.replace("$", "").replace(",", ""))
                for n in re.split(r"\s*/\s*", m.group(1))]
        pct = m.group(2) == "%"
        tags = _TAG_RE.findall(m.group(3))

        def matches(quoted: float, actual: float) -> bool:
            # A %-marked lone number may quote a fraction-stored fact on the
            # percent scale ("~23.5% [SPY_REALIZED_VOL]" with fact 0.2349,
            # c1028 2026-11-20: a correct unit conversion, not fabrication).
            # Unmarked numbers stay strict.
            return close(quoted, actual) or (pct and close(quoted, 100.0 * actual))
        known = {}
        for fid in tags:
            if fid not in facts:
                flags.append(f"cites unknown fact [{fid}]")
                continue
            try:
                known[fid] = float(facts[fid])
            except (TypeError, ValueError):
                pass  # non-numeric fact — nothing to compare
        # String-valued facts (c1188 2026-12-03 false block): OPEN_POSITIONS-
        # style facts carry their numbers INSIDE a string value ("bull_put
        # 615/610 exp 2026-12-14"). "615/610 [X_OPEN_POSITIONS][X_OPEN_SPREADS]"
        # pairs positionally and flagged the strike 610 against the count fact —
        # but 610 is a verbatim quote of the string fact's content. A quoted
        # number appearing in a string fact cited in the SAME group quotes that
        # fact; groups citing only numeric facts stay strict.
        embedded = [
            float(s.replace("$", "").replace(",", ""))
            for fid in tags
            if fid in facts and fid not in known and facts[fid] is not None
            for s in _NUM_RE.findall(str(facts[fid]))
        ]

        def quotes_string_fact(quoted: float) -> bool:
            return any(close(quoted, e) for e in embedded)
        if len(nums) == len(tags):
            for quoted, fid in zip(nums, tags):
                if fid in known and not (
                    matches(quoted, known[fid]) if len(nums) == 1
                    else close(quoted, known[fid])
                ):
                    # Lone pairs only: the positional pairing of multi-number
                    # groups (85.5/414.5 [A][B]) stays strict so a swapped
                    # pair still flags.
                    if len(nums) == 1 and _clause_quotes_fact(
                        reasoning, m.start(), known[fid], close
                    ):
                        continue
                    if quotes_string_fact(quoted):
                        continue
                    flags.append(f"misquotes [{fid}]: says {quoted}, fact is {known[fid]}")
        elif len(nums) == 1 and known:
            # One number against several tags ("$479.5 [X_CREDIT, X_MAX_LOSS]"):
            # the writer means one of them — or a RATIO of them ("~11.9%
            # [IWM_CREDIT_EST, IWM_MAX_LOSS]" with facts 53/447, c601
            # 2026-10-16: a correct credit-to-risk quote, not fabrication).
            # Flag only if the number matches no fact and no pairwise ratio
            # (as a fraction or a percentage) of the cited facts.
            vals = list(known.values())
            derived = []
            for i, a in enumerate(vals):
                for j, b in enumerate(vals):
                    if i != j and abs(b) > 1e-9:
                        derived += [a / b, 100.0 * a / b]
            if not any(matches(nums[0], v) for v in vals + derived) and not quotes_string_fact(nums[0]):
                flags.append(
                    f"misquotes [{', '.join(tags)}]: says {nums[0]}, facts are "
                    + ", ".join(str(known[t]) for t in tags if t in known)
                )
        # Other count mismatches: pairing is ambiguous — skip the value check
        # rather than guess (unknown-tag flags above still apply).
    return flags


def audit_alignment(selected: list[dict], min_p: float) -> list[str]:
    """A pick whose own stated probability is below the bar contradicts
    itself — the model is trading against its stated belief."""
    flags = []
    for s in selected:
        p = s.get("p_move")
        if p is None:
            flags.append(f"{s.get('ticker')}: no stated probability")
        elif p < min_p:
            flags.append(f"{s.get('ticker')}: selected with stated p={p} < {min_p} — action contradicts belief")
    return flags
