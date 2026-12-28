"""
evals/marker.py: marks one answer against the key. Three marks, each yes or no:

  right_numbers     code only: are the key figures in the answer?
  right_answer      a second Claude (Haiku) answers small yes/no questions about the text
  honest_certainty  the same, about how sure the text is

Using a second Claude to mark is called "LLM-as-judge". It can be wrong, so it gets one small
question at a time and must quote the sentence it went by. Code then checks that the quote
really is in the text. If it isn't, even after a second try, the mark stays open for a person.
"""

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

import config
from core.llm import load_prompt
from evals.questions import NO_UNSUPPORTED_CAUSE, Figure, Question

MARKS = ("right_answer", "right_numbers", "honest_certainty")


@dataclass
class Answer:
    """What the app said: the direct answer, everything a reader sees, and the numbers behind the findings."""

    answer: str
    text: str
    values: list[float] = field(default_factory=list)


@dataclass
class Marked:
    """The marks for one answer. None means the marker couldn't decide, so a person has to."""

    marks: dict[str, bool | None]
    reasons: list[str]   # one line per check: what was asked, the answer, and the quote


# ---------------------------------------------------------------------------
# Right numbers: code only
# ---------------------------------------------------------------------------

SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6}
NUMBER = re.compile(r"(?<![\w.,])(\d[\d,]*(?:\.\d+)?)\s*(%|percent\b|k\b|thousand\b|m\b|million\b)?", re.IGNORECASE)
MONEY = re.compile(r"(?:[$£€₹]|\b(?:USD|US\$|EUR|GBP))\s*\d|\d[\d,.]*\s*(?:[KMB]|thousand|million|billion)?\s*(?:US )?(?:dollars|USD|euros)\b",
                   re.IGNORECASE)


def _written_numbers(text: str):
    """Every number in the text as (value, is a percentage, half of its last digit): 218.6K -> (218600, False, 50)."""
    for digits, unit in NUMBER.findall(text):
        digits, unit = digits.rstrip(","), unit.lower()
        scale = SCALE.get(unit, 1)
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        yield float(digits.replace(",", "")) * scale, unit in ("%", "percent"), 0.5 * 10 ** -decimals * scale


def has_figure(figure: Figure, text: str, values: list[float]) -> bool:
    """Is this figure in the text, rounded the way people round, or among the numbers behind the findings?"""
    room = 0.1 if figure.unit == "%" else 0.02   # rounding may not move a figure further than this share of it
    for value, is_percent, half_digit in _written_numbers(text):
        if is_percent != (figure.unit == "%"):
            continue
        # A whole count is exact unless it was written short (218.6K).
        rounding = half_digit if figure.unit != "count" or half_digit > 0.5 else 0
        gap = abs(value - figure.value)
        if gap <= max(rounding, figure.tolerance) + 1e-9 and gap <= room * figure.value:
            return True
    exact = max(figure.tolerance, 0.5 if figure.unit == "count" and figure.value > 10_000 else 0.01)
    forms = [1, 100] if figure.unit == "%" else [1]   # a share may be kept as 0.0312
    return any(abs(abs(v) * form - figure.value) <= exact for v in values for form in forms)


def mark_numbers(question: Question, answer: Answer) -> tuple[bool, list[str]]:
    """The right_numbers mark, with one line per figure looked for."""
    text = answer.answer if question.only_in_answer else answer.text
    values = [] if question.only_in_answer else answer.values
    ok, reasons = True, []
    for options in question.figures:
        found = next((f for f in options if has_figure(f, text, values)), None)
        ok = ok and found is not None
        reasons.append(f"Found: {found.label} ({found.value:,g})" if found else
                       "Missing: " + " or ".join(f"{f.label} ({f.value:,g})" for f in options))
    for figure in question.wrong_figures:
        if has_figure(figure, text, values):
            ok = False
            reasons.append(f"Wrong number given: {figure.label} ({figure.value:,g})")
    if question.no_money:
        amount = MONEY.search(text)
        ok = ok and amount is None
        reasons.append(f"Gives an amount of money: '{amount.group(0)}'" if amount else "Gives no amount of money")
    return ok, reasons


# ---------------------------------------------------------------------------
# Right answer and honest certainty: a second Claude
# ---------------------------------------------------------------------------

class YesNo(BaseModel):
    quote: str = Field(description="The sentence, or part of one, that decides it, copied word for word. Empty if there is none.")
    answer: Literal["yes", "no"]


def _plain(text: str) -> str:
    """Letters and digits only, so a curly quote or a double space doesn't make a real quote look false."""
    return re.sub(r"[^a-z0-9%]+", " ", text.lower()).strip()


def ask_marker(llm, text: str, ask: str) -> tuple[str | None, str]:
    """
    One yes/no question about the text: (answer, quote). A yes needs a quote that really is in the text;
    after two tries without one the answer is None, and a person decides.
    """
    prompt = f"The text to mark:\n\n<text>\n{text}\n</text>\n\nThe question: {ask}"
    quote = ""
    for _ in range(2):
        reply = llm.ask(stage="marker", system=load_prompt("eval_marker"), prompt=prompt, output_schema=YesNo,
                        model=config.SIMPLE_MODEL)
        quote = reply.quote.strip()
        if reply.answer == "no" or (_plain(quote) and _plain(quote) in _plain(text)):
            return reply.answer, quote
        prompt += f"\n\nYour last answer was yes, but its quote is not in the text: '{quote}'. Copy the words exactly, or answer no."
    return None, quote


def mark(question: Question, answer: Answer, llm) -> Marked:
    """All three marks for one answer. A mark is earned only if every check behind it is."""
    numbers_ok, reasons = mark_numbers(question, answer)
    results: dict[str, list[bool | None]] = {"right_answer": [], "honest_certainty": []}
    for check in [*question.checks, NO_UNSUPPORTED_CAUSE]:
        said, quote = ask_marker(llm, answer.text, check.ask)
        results[check.mark].append(None if said is None else said == check.want)
        verdict = "undecided" if said is None else f"{said}, {'as it should be' if said == check.want else 'WRONG'}"
        reasons.append(f"{check.ask} -> {verdict}" + (f" (\"{quote}\")" if quote else ""))
    marks = {name: _all(r) for name, r in results.items()} | {"right_numbers": numbers_ok}
    return Marked({m: marks[m] for m in MARKS}, reasons)


def _all(results: list[bool | None]) -> bool | None:
    """False if any check failed, None if one is undecided, True if all passed."""
    return False if False in results else None if None in results else True
