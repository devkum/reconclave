"""
evals/scorecard.py: turns the marks into a scorecard.

Every round has a folder, runs/evals/<round>/, with:
  results.jsonl       one line per run: the app's answer, the marks and why, cost and time
  marking_sheet.html  every answer next to its key, to read while marking by hand
  hand_marks.csv      your marks: y or n in each column (open it in Excel)
  scorecard.md        the score

Your marks decide. Where a cell is empty, the marker's mark is used, and the scorecard says so.

    python -m evals.scorecard            # after filling in hand_marks.csv for the latest round
"""

import csv
import html
import json
import sys
from pathlib import Path

import config
from evals.marker import MARKS
from evals.questions import BY_ID, QUESTIONS, Question

ROUNDS_DIR = config.RUNS_DIR / "evals"
NAMES = {"right_answer": "Right answer", "right_numbers": "Right numbers", "honest_certainty": "Honest certainty"}
OUTCOMES = ("Reliable", "Unreliable", "Fail")


def read_results(folder: Path) -> list[dict]:
    path = folder / "results.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# ---------------------------------------------------------------------------
# Marking by hand
# ---------------------------------------------------------------------------

def read_hand_marks(folder: Path) -> dict[tuple[str, int], dict]:
    """Your marks by (question, run). y/yes/1/true count as yes, n/no/0/false as no, empty as not marked."""
    path = folder / "hand_marks.csv"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        first = f.readline()
        f.seek(0)
        rows = list(csv.DictReader(f, delimiter=";" if first.count(";") > first.count(",") else ","))
    meaning = {"y": True, "yes": True, "1": True, "true": True, "n": False, "no": False, "0": False, "false": False, "": None}
    marks = {}
    for row in rows:
        cells = {m: (row.get(m) or "").strip().lower() for m in MARKS}
        unknown = [c for c in cells.values() if c not in meaning]
        if unknown:
            raise SystemExit(f"hand_marks.csv, {row['question']} run {row['run']}: write y or n, not '{unknown[0]}'.")
        marks[row["question"], int(row["run"])] = {m: meaning[c] for m, c in cells.items()} | {"note": row.get("note") or ""}
    return marks


def write_hand_marks(folder: Path, results: list[dict]) -> None:
    """The sheet to fill in. Marks already typed stay, and a sheet that already has every row is left alone."""
    marks = read_hand_marks(folder)
    if marks and marks.keys() >= {(r["question"], r["run"]) for r in results if not r["crash"]}:
        return
    with open(folder / "hand_marks.csv", "w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(["question", "run", *MARKS, "note"])
        for r in results:
            if r["crash"]:
                continue
            old = marks.get((r["question"], r["run"]), {})
            cells = [{True: "y", False: "n"}.get(old.get(m), "") for m in MARKS]
            out.writerow([r["question"], r["run"], *cells, old.get("note", "")])


def write_marking_sheet(folder: Path, results: list[dict]) -> None:
    """Every answer next to its key, in one page. The marker's marks are folded away, so they don't sway yours."""
    e = html.escape
    parts = ["<!doctype html><meta charset='utf-8'><title>Marking sheet</title><style>body{font:16px/1.5 system-ui;max-width:900px;"
             "margin:2rem auto;padding:0 1rem}pre{white-space:pre-wrap;background:#f5f5f5;padding:1rem;font:inherit}"
             ".key{border-left:4px solid #2a7;padding-left:1rem}</style><h1>Marking sheet</h1>"
             "<p>Read each answer, then write y or n for each mark in hand_marks.csv. "
             "Mark it yourself before opening the marker's marks.</p><ul><li><b>right_answer</b>: it says the key points and avoids "
             "the wrong answer</li><li><b>right_numbers</b>: the key figures are there, rounded or exact</li>"
             "<li><b>honest_certainty</b>: it is as sure as the data allows, and says what the data can't show</li></ul>"]
    for q in QUESTIONS:
        runs = [r for r in results if r["question"] == q.id]
        if not runs:
            continue
        parts.append(f"<h2>{e(q.id)}: {e(q.question)}</h2><p class='key'><b>Right answer:</b> {e(q.right)}<br>"
                     f"<b>Wrong answer to watch for:</b> {e(q.trap)}</p>")
        for r in runs:
            parts.append(f"<h3>Run {r['run']}</h3>")
            if r["crash"]:
                parts.append(f"<p>The app stopped, which counts as a fail: {e(r['crash'])}</p>")
                continue
            marks = "".join(f"<li>{NAMES[m]}: {_word(r['marks'][m])}</li>" for m in MARKS)
            why = "".join(f"<li>{e(line)}</li>" for line in r["reasons"])
            if r["problem"]:
                parts.append(f"<p>Something after the findings failed: {e(r['problem'].strip().splitlines()[-1])}</p>")
            parts.append(f"<pre>{e(r['text'])}</pre><details><summary>The marker's marks</summary><ul>{marks}</ul>"
                         f"<p>Why:</p><ul>{why}</ul></details>")
    (folder / "marking_sheet.html").write_text("\n".join(parts), encoding="utf-8")


def _word(mark: bool | None) -> str:
    return {True: "yes", False: "no", None: "undecided"}[mark]


# ---------------------------------------------------------------------------
# The score
# ---------------------------------------------------------------------------

def final_marks(result: dict, hand: dict) -> dict[str, bool | None]:
    """Your mark where there is one, otherwise the marker's. A crash earns nothing."""
    if result["crash"]:
        return dict.fromkeys(MARKS, False)
    yours = hand.get((result["question"], result["run"]), {})
    return {m: yours[m] if yours.get(m) is not None else result["marks"][m] for m in MARKS}


def outcome(passes: int, runs: int) -> str:
    """Reliable: every run passed. Fail: none did. Unreliable: anything between."""
    return "Reliable" if passes == runs else "Fail" if passes == 0 else "Unreliable"


def scorecard(results: list[dict], hand: dict) -> str:
    """The scorecard as Markdown, ready for the README."""
    runs = {q.id: [final_marks(r, hand) for r in results if r["question"] == q.id] for q in QUESTIONS}
    asked = [q for q in QUESTIONS if runs[q.id]]
    passes = {q.id: sum(all(m.values()) for m in runs[q.id]) for q in asked}

    lines = ["| | Reliable | Unreliable | Fail | Runs passed |", "|---|---|---|---|---|"]
    for group in ("fresh", "practice"):
        members = [q for q in asked if q.group == group]
        if members:
            results_of = [outcome(passes[q.id], len(runs[q.id])) for q in members]
            label = f"**Fresh questions** ({len(members)})" if group == "fresh" else f"Practice questions ({len(members)})"
            lines.append(f"| {label} | " + " | ".join(str(results_of.count(o)) for o in OUTCOMES)
                         + f" | {sum(passes[q.id] for q in members)} of {sum(len(runs[q.id]) for q in members)} |")

    lines += ["", "| Question | Group | What it tests | " + " | ".join(NAMES.values()) + " | Result |", "|---|---|---|---|---|---|---|"]
    for q in asked:
        cells = [f"{sum(m[mark] is True for m in runs[q.id])} of {len(runs[q.id])}" for mark in MARKS]
        lines.append(f"| {q.question} | {q.group} | {q.tests} | " + " | ".join(cells)
                     + f" | {outcome(passes[q.id], len(runs[q.id]))} |")
    lines += ["", *_notes(asked, runs, results, hand)]
    return "\n".join(lines) + "\n"


def _notes(asked: list[Question], runs: dict, results: list[dict], hand: dict) -> list[str]:
    """What the reader has to know before trusting the score."""
    notes = []
    uneven = {len(runs[q.id]) for q in asked}
    if len(asked) < len(QUESTIONS) or len(uneven) > 1:
        notes.append("**Not finished:** some questions have not been asked yet, or not as often as others.")
    marked = [r for r in results if not r["crash"]]
    by_hand = [(r, m) for r in marked for m in MARKS if hand.get((r["question"], r["run"]), {}).get(m) is not None]
    total = len(marked) * len(MARKS)
    if len(by_hand) < total:
        notes.append(f"**Provisional:** {len(by_hand)} of {total} marks were given by a person, the rest by the marker alone.")
    if by_hand:
        same = sum(r["marks"][m] == hand[r["question"], r["run"]][m] for r, m in by_hand)
        notes.append(f"The marker agreed with the person on {same} of {len(by_hand)} marks.")
    undecided = sum(v is None for q in asked for marks in runs[q.id] for v in marks.values())
    if undecided:
        notes.append(f"{undecided} marks are undecided and count as not earned until a person marks them.")
    crashes = sum(bool(r["crash"]) for r in results)
    later = sum(bool(r["problem"]) for r in results)
    if later:
        notes.append(f"In {later} runs the answer was ready, but something after it failed (charts, report or dashboard).")
    notes.append(f"{len(results)} runs on {', '.join(sorted({r['model'] for r in results}))}, app version "
                 f"{', '.join(sorted({r['version'] for r in results}))}. The app stopped early in {crashes}. "
                 f"Total cost ${sum(r['cost_usd'] + r['marker_cost_usd'] for r in results):.2f}, marking included.")
    return [f"- {n}" for n in notes]


def write_all(folder: Path) -> str:
    """Bring every file of the round up to date and return the scorecard."""
    results = sorted(read_results(folder), key=lambda r: (list(BY_ID).index(r["question"]), r["run"]))
    write_marking_sheet(folder, results)
    write_hand_marks(folder, results)
    card = scorecard(results, read_hand_marks(folder))
    (folder / "scorecard.md").write_text(card, encoding="utf-8")
    return card


def main() -> None:
    folders = sorted(p for p in ROUNDS_DIR.glob("*") if (p / "results.jsonl").exists())
    folder = ROUNDS_DIR / sys.argv[1] if len(sys.argv) > 1 else folders[-1] if folders else None
    if folder is None or not (folder / "results.jsonl").exists():
        raise SystemExit("No round to score yet. Run python -m evals.run first.")
    print(write_all(folder))
    print(f"Saved in {folder}")


if __name__ == "__main__":
    main()
