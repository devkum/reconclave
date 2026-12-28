"""
core/claims.py: does a sentence claim more than the results say? No AI here.

The number checks look at figures. A sentence without a figure can still be wrong:

  "Rio's own score fell most"           Rio pulled the overall score down most, because it is big. Three other
                                        states fell further themselves.
  "Review scores are not in the data"   they are, they just weren't looked at.

Both can be settled by looking: the ranking is in the breakdown, and the columns are in the semantic layer.
"""

import re

import config
from core.formatting import format_change
from core.naming import value_text, words
from schemas.context import DatasetContext
from tools.base import ToolResult

SENTENCE = re.compile(r"(?<=[.!?;])\s+")
FELL_MOST = re.compile(r"\b(fell|dropped|declined|decreased|sank)\s+(by\s+)?(the\s+)?(most|furthest|farthest|hardest|sharpest)\b|"
                       r"\b(biggest|largest|sharpest|steepest|worst|deepest)\s+((own|score|state|single|rate)\s+)*"
                       r"(fall|drop|decline|decrease)\b", re.IGNORECASE)
ROSE_MOST = re.compile(r"\b(rose|grew|increased|climbed|jumped)\s+(by\s+)?(the\s+)?(most|furthest|fastest|sharpest)\b|"
                       r"\b(biggest|largest|sharpest|steepest)\s+((own|score|state|single|rate)\s+)*(rise|increase|gain|jump)\b",
                       re.IGNORECASE)
# What follows a claim and only explains it: "Rio fell most, mainly through late orders" is about Rio, not about orders.
ASIDE = re.compile(r"[,;:(\u2013\u2014]|\b(?:because|mainly|mostly|largely|through|due|driven|as|with|after)\b", re.IGNORECASE)
TIME = re.compile(r"\b(day|days|week|weeks|weekend|month|friday|date|dates)\b", re.IGNORECASE)
NOT_THERE = re.compile(r"\b(?:is|are|was|were)?\s*(?:not|n't)\s+(?:recorded\s+|available\s+|held\s+|present\s+)?in\s+(?:this|the|our)\s+data\b|"
                       r"\bthe data (?:has|have|holds|contains) no\b|\bno data on\b", re.IGNORECASE)
REASON = re.compile(r"^\W*(why|whether|how)\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# "Fell most"
# ---------------------------------------------------------------------------

def own_leader(r: ToolResult, down: bool) -> dict | None:
    """The group whose OWN average moved furthest that way, among groups with enough rows to judge."""
    fit = [x for x in r.rows if min(x.get("rows_a") or 0, x.get("rows_b") or 0) >= config.MIN_SEGMENT_ROWS
           and (x["change"] < 0) == down and x["change"]]
    return max(fit, key=lambda x: abs(x["change"]), default=None)


def ranking_problem(text: str, results: dict[str, ToolResult], context: DatasetContext) -> str:
    """A sentence that says a group fell most, when it only had the largest effect on the total."""
    splits = [r for r in results.values() if r.tool == "breakdown_by" and not r.error and "effect_on_total" in r.columns and r.rows]
    heads = {words(c.column).split()[0].lower() for c in context.columns_with_role("dimension", "status")}
    for sentence in SENTENCE.split(text or ""):
        down = FELL_MOST.search(sentence)
        claim = down or ROSE_MOST.search(sentence)
        if not claim or TIME.search(sentence):
            continue
        aside = ASIDE.search(sentence, claim.end())
        core = sentence[:aside.start()] if aside else sentence
        for r in splits:
            head = words(r.args["dimension"].split(".")[-1]).split()[0].lower()
            said = {h for h in heads if re.search(rf"\b{re.escape(h)}", core, re.IGNORECASE)}
            if said and head not in said:
                continue   # the sentence is about another split
            first, own = r.rows[0], own_leader(r, bool(down))
            if own is None or own["segment"] == first["segment"] or (first["effect_on_total"] < 0) != bool(down):
                continue
            if re.search(rf"\b{re.escape(value_text(own['segment']))}\b", sentence):
                continue
            verb = "fell" if down else "rose"
            return (f"'{claim.group(0)}' is about a group's own change, and by that measure "
                    f"{value_text(own['segment'])} {verb} most ({format_change(own['change'], '')}). "
                    f"{value_text(first['segment'])} ({format_change(first['change'], '')}) had the largest effect on the total. "
                    f"Write that it pulled the total {'down' if down else 'up'} the most, or name the right group.")
    return ""


# ---------------------------------------------------------------------------
# "Not in the data"
# ---------------------------------------------------------------------------

def known_things(context: DatasetContext) -> dict[str, str]:
    """{'review score': 'order_reviews.review_score'}: what the data has, in words. Single words are too vague to match."""
    found = {}
    for c in context.columns_with_role("measure", "dimension", "status"):
        found[words(c.column).lower()] = f"{c.table}.{c.column}"
    for m in context.metrics:
        found.setdefault(re.sub(r"^(avg|average|total|median|p\d+)\s+", "", words(m.name).lower()), m.name)
    return {k: v for k, v in found.items() if len(k.split()) > 1}


DETAIL = r"(?:details?|data|information|info|records)"
LACKS = re.compile(rf"\b(?:lacks?|(?:has|have|holds|contains) no|does not (?:have|hold|contain|include)|no)\s+(?P<what>[\w ,]+?)\s+{DETAIL}\b"
                   r"(?!\s+(?:on|about|for|of|that|to)\b)", re.IGNORECASE)


def lacking_table(sentence: str, context: DatasetContext) -> str:
    """The table a sentence says is missing: "the data lacks carrier and seller detail", with a sellers table there."""
    gap = LACKS.search(sentence)
    named = {w.strip().lower().removesuffix("s") for w in re.split(r",|\band\b|\bor\b", gap["what"])} if gap else set()
    return next((t.table for t in context.tables if t.table.lower().removesuffix("s") in named), "")


def missing_problem(text: str, context: DatasetContext) -> str:
    """A sentence that says something is not in the data, when it is."""
    for sentence in SENTENCE.split(text or ""):
        if table := lacking_table(sentence, context):
            return (f"'{sentence.strip()}' is not right: the data has a table '{table}'. Measure it (find_causes and breakdown_by split by "
                    "it), or say that it was not compared.")
        gap = NOT_THERE.search(sentence)
        if not gap or REASON.search(sentence):
            continue
        before = gap.group(0).lower().lstrip().startswith(("is", "are", "was", "were", "not", "n't"))
        part = sentence[:gap.start()] if before else sentence[gap.end():]
        for name, where in known_things(context).items():
            if re.search(rf"\b{re.escape(name)}s?\b", part, re.IGNORECASE):
                return (f"'{sentence.strip()}' is not right: the data has {where}. Measure it (run_sql can also work out things "
                        "such as a customer's first order), or say that it was not compared.")
    return ""
