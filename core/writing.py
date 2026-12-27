"""
core/writing.py: a style check on the words Claude writes. No AI here.

Code already checks every number (core/provenance.py). This file checks the
writing against the house style that makes a report read like an analyst
wrote it, not a chatbot:

  - no first person ("I could not run...", "we found", "my analysis")
  - no "% of the change" for a segment's part of a change (it goes past 100%
    when segments move in opposite directions). Say "of the revenue lost, 95%
    came from Pune" (share of losses) or "Pune cut revenue by 9.9%" (effect on
    the total) instead
  - no "pts" shorthand, and no double negatives ("fell -6.4%")
  - no names from the code or the data (mix_vs_rate, bed_bath_table)
  - abbreviations in capitals: MRR, never "Mrr" or "mrr" (core/naming.py)
  - none of the filler phrases that make text sound machine-written
  - short: every part of a report has a word limit (LIMITS)

style_problems() returns one plain sentence per problem. The analytics agent
gets them back with its findings and one chance to rewrite; the report agent gets them in its retry. Anything
left is shown to the reviewer, who decides.

Length has a second safety net. If a text is still too long after the rewrite, short() keeps
its first whole sentences in the report and on the slide, and the full text moves out of the way
(under "More detail and sources" in the report, into the speaker notes in the deck).

Analogy: the style guide an editor checks a board paper against before it goes out.
"""

import re

from core.naming import wrong_case

FIRST_PERSON = re.compile(r"\b(I|I'm|I've|I'd|I'll|me|my|mine|myself|we|we're|we've|our|us)\b")
SHARE_OF_CHANGE = re.compile(r"\d[\d.,]*\s?%\s+of\s+the\s+(?:net\s+|total\s+|overall\s+)?(?:change|drop|decline|fall|"
                             r"increase|rise|growth|movement)", re.IGNORECASE)
SHARE_PLACEHOLDER = re.compile(r"\{n\d+\}\s+of\s+the\s+(?:net\s+|total\s+|overall\s+)?(?:change|drop|decline|fall|"
                               r"increase|rise|growth|movement)", re.IGNORECASE)
JARGON = re.compile(r"(\{n\d+\}|\d)\s*pts\b", re.IGNORECASE)
DOUBLE_NEGATIVE = re.compile(r"\b(fell|dropped|declined|decreased|lost|down)\s+(by\s+)?-", re.IGNORECASE)
CODE_NAME = re.compile(r"\b[A-Za-z]{2,}(?:_[A-Za-z]{2,})+\b")   # mix_vs_rate, bed_bath_table
FILLER = ["it is worth noting", "it's worth noting", "it is important to note", "it's important to note",
          "notably", "interestingly", "in conclusion", "delve", "overall,", "as an ai", "tool call", "tool result"]


MAX_FINDINGS = 6

# The most words each part may have. The prompts ask for a little less, so a text that is one or two
# words over is not sent back.
LIMITS = {"headline": 20, "detail": 40, "next check": 25, "answer": 50,
          "title": 14, "takeaway": 15, "summary": 45, "recommendation": 25,
          "story summary": 60, "lead-in": 25}

# A sentence ends at . ! or ? before a capital, a digit, a quote or a placeholder, but not after "vs." or "e.g."
SENTENCE_END = re.compile(r"(?<=[.!?])(?<!vs\.)(?<!e\.g\.)(?<!i\.e\.)\s+(?=[A-Z0-9\"'({])")


def too_long(text: str, part: str) -> list[str]:
    """A problem if the text is over the limit for that part of the report (a placeholder counts as one word)."""
    count, limit = len((text or "").split()), LIMITS[part]
    return [f"The {part} is {count} words long; the limit is {limit}. Keep the point, cut the rest."] if count > limit else []


def short(text: str, sentences: int = 2, max_words: int = LIMITS["detail"], slack: int = 15) -> str:
    """
    The first whole sentences of a text, up to max_words. The first sentence always stays. If it is more
    than slack words too long on its own, it is cut at a clause, but never at "but" or "while": what follows those can
    change the meaning.
    """
    kept = []
    for part in SENTENCE_END.split((text or "").strip())[:sentences]:
        if kept and len(" ".join(kept + [part]).split()) > max_words:
            break
        kept.append(part)
    out = " ".join(kept)
    if len(out.split()) > max_words + slack:
        out = re.split(r";\s+|,\s+(?:and|which)\s+", out)[0].rstrip(".,;") + "."
    return out


def short_check(text: str) -> str:
    """The "To settle it" card: one check. "Ask for the dates, and confirm the rest" keeps the first half."""
    return short(text, 1, LIMITS["next check"], slack=0)


def style_problems(text: str) -> list[str]:
    """Problems with one piece of text, each as a sentence the writer can act on."""
    problems = []
    found = sorted({m.group(0) for m in FIRST_PERSON.finditer(text)
                    if not (m.group(0) == "us" and "U.S" in text) and m.group(0) != "US"})
    if found:
        problems.append(f"Uses the first person ({', '.join(repr(f) for f in found)}). Write in the third person, "
                        f"like a report, and put anything that could not be checked in a short data note.")
    for pattern in (SHARE_OF_CHANGE, SHARE_PLACEHOLDER):
        for m in pattern.finditer(text):
            problems.append(f"'{m.group(0)}' gives a part of the change as a % of the net change, which can pass "
                            f"100%. Say 'Of the revenue lost, 95% came from Pune' (share_of_losses_pct) or "
                            f"'Pune cut revenue by 9.9%' (contribution_pts, the effect on the total).")
    for m in JARGON.finditer(text):
        problems.append(f"'{m.group(0)}' is jargon. Write a segment's effect on the total as a plain %, e.g. "
                        f"'Pune cut revenue by 9.9%' (for a change in a rate, write 'percentage points' in full).")
    for m in DOUBLE_NEGATIVE.finditer(text):
        problems.append(f"'{m.group(0)}' is a double negative. Drop the minus sign after a word like 'fell'.")
    for word in wrong_case(text):
        problems.append(f"'{word}' is an abbreviation: write it in capitals ({word.upper()}).")
    for name in sorted(set(CODE_NAME.findall(text))):
        problems.append(f"'{name}' is a name from the code or the data. Write it in plain words"
                        f" ('{name.replace('_', ' ').lower()}'), and leave out names of tools.")
    lowered = text.lower()
    for phrase in FILLER:
        if phrase in lowered:
            problems.append(f"Filler phrase '{phrase.strip(',')}': cut it and state the point directly.")
    return problems


def finding_problems(result) -> list[tuple[int, str]]:
    """(finding number, problem) for every finding of an AnalysisResult, plus the answer (finding 0)."""
    out = [(0, p) for p in style_problems(result.answer)]
    for n, f in enumerate(result.findings, start=1):
        for part in (f.headline, f.detail, f.next_check):
            out += [(n, p) for p in style_problems(part)]
    for note in [*result.caveats, *result.not_established]:
        out += [(0, p) for p in style_problems(note)]
    return out


def finding_length_problems(result) -> list[tuple[int, str]]:
    """
    (finding number, problem) for every text over its limit; the answer is finding 0. Sent back to Claude
    with the style problems, but not shown to the reviewer: the report shortens what is left (short()).
    """
    out = [(0, p) for p in too_long(result.answer, "answer")]
    if len(result.findings) > MAX_FINDINGS:
        out.append((0, f"There are {len(result.findings)} findings; the limit is {MAX_FINDINGS}. Keep the ones that change "
                       f"what a manager would do. A cause that was ruled out or explains little belongs in `causes`, "
                       f"and a side fact in the data notes."))
    for n, f in enumerate(result.findings, start=1):
        out += [(n, p) for text, part in ((f.headline, "headline"), (f.detail, "detail"), (f.next_check, "next check"))
                for p in too_long(text, part)]
    return out
