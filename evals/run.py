"""
evals/run.py: gives the app the exam.

    python -m evals.run --check         # free: get the data and prove every figure of the answer key with SQL
    python -m evals.run --test-marker   # a cent or two: does the marker pass right answers and fail wrong ones?
    python -m evals.run                 # paid, about $0.50 to $0.70: 8 questions, twice each, on Haiku

It asks before it spends anything. If it stops halfway (internet, credits, Ctrl+C), run the same
command again: it carries on with the runs that are missing. --new starts a new round instead.

The app is run through run_demo.run_pipeline, which approves every checkpoint, so the score shows
how the app does without anyone correcting it along the way.
"""

import argparse
import contextlib
import io
import json
import subprocess
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path

import config
import orchestrator
import run_demo
from agents.report_agent import fill
from core import database, ingestion
from core.llm import LLM, LLMError
from evals import get_data, scorecard
from evals.marker import MARKS, Answer, Marked, mark, mark_numbers
from evals.questions import BY_ID, QUESTIONS, Question
from evals.samples import SAMPLES

MODEL = "claude-haiku-5-5"
RUNS_PER_QUESTION = 2
RUN_CAP_USD = 0.10       # the most one run of the app may cost
MARKING_CAP_USD = 0.05   # the most marking one answer may cost
ROUND_CAP_USD = 2.00     # no new run starts once a round has cost this much


# ---------------------------------------------------------------------------
# Free: is the answer key right?
# ---------------------------------------------------------------------------

def check_key(questions: list[Question]) -> bool:
    """Load each dataset the way the app does, run every figure's SQL and compare it with the key."""
    all_right = True
    for dataset in dict.fromkeys(q.dataset for q in questions):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "check.duckdb"
            ingestion.load_csvs(get_data.get(dataset), db_path=db)
            with database.get_reader(db) as con:
                for q in (q for q in questions if q.dataset == dataset):
                    for figure in [f for options in q.figures for f in options] + q.wrong_figures:
                        found = con.execute(figure.sql).fetchone()[0]
                        # The key is written rounded, so it may differ by half of its last digit.
                        decimals = len(str(figure.value).split(".")[1]) if isinstance(figure.value, float) else 0
                        right = abs(found - figure.value) <= max(0.5 * 10 ** -decimals, figure.tolerance)
                        all_right = all_right and right
                        print(f"  {'ok   ' if right else 'WRONG'} {q.id}: {figure.label}, key {figure.value:,g}, data {found:,.2f}")
    return all_right


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------

def what_the_reader_sees(state) -> Answer:
    """The findings page and the report's words as plain text, which is what gets marked."""
    result = state.analysis.result
    lines = ["ANSWER", result.answer, "", "FINDINGS"]
    for n, f in enumerate(result.findings, start=1):
        lines.append(f"{n}. {f.headline} {f.detail} (Confidence: {f.confidence.replace('_', ' ')})")
        lines += [f"   - {number.label}: {number.value:,.10g}" for number in f.numbers]
    if result.causes:
        lines += ["", "CAUSES TESTED"] + [f"- {c.cause}: {c.verdict.replace('_', ' ')}. {c.reason}" for c in result.causes]
    for title, items in (("DATA NOTES", result.caveats), ("NOT ESTABLISHED", result.not_established)):
        if items:
            lines += ["", title] + [f"- {i}" for i in items]
    draft = state.report_draft
    if draft:
        words = [draft.title, *draft.key_takeaways, draft.executive_summary, *draft.recommendations]
        lines += ["", "REPORT (title, takeaways, summary, recommendations)"] + [f"- {fill(w, state.report_numbers)}" for w in words]
    values = [n.value for f in result.findings for n in f.numbers] + [n.value for n in result.other_numbers]
    return Answer(result.answer, "\n".join(lines), values)


def _log_events(folder: Path) -> list[dict]:
    return [json.loads(line) for path in folder.glob("*/log.jsonl") for line in path.read_text(encoding="utf-8").splitlines()]


def one_run(question: Question, run: int, round_dir: Path) -> dict | None:
    """
    Ask the app one question and mark its answer. Returns the result, or None if something outside the app
    (the key, credits, the internet, an outage) got in the way: that says nothing about the app.
    """
    folder = round_dir / f"{question.id}_{run}_{datetime.now():%H%M%S}"
    folder.mkdir(parents=True)
    data = get_data.get(question.dataset)
    started, screen, state, crash = time.perf_counter(), io.StringIO(), None, ""
    usual_runs_dir, config.RUNS_DIR = config.RUNS_DIR, folder   # keep this run's log and report with the round
    try:
        with contextlib.redirect_stdout(screen):
            state = orchestrator.start_run(data)
            crash = run_demo.run_pipeline(state, question.question, MODEL, RUN_CAP_USD)
    except Exception:   # any crash of the app is a result, not the end of the round
        crash = traceback.format_exc()
    finally:
        config.RUNS_DIR = usual_runs_dir
    (folder / "screen.txt").write_text(screen.getvalue() + crash, encoding="utf-8")
    for database_file in folder.glob("*/*.duckdb*"):   # up to 100 MB a run, and easy to make again
        database_file.unlink()

    events = _log_events(folder)
    outside = [e for e in events if e["event"] == "llm_error" and e.get("service")]
    if outside:
        print(f"    stopped: the Claude service was not available ({outside[0]['error']})")
        return None
    # The answer is there even if only the charts or the report failed afterwards.
    finished = state is not None and state.analysis is not None and state.analysis.result is not None
    seconds = round(time.perf_counter() - started)
    result = {
        "question": question.id, "run": run, "model": MODEL, "version": _version(), "seconds": seconds,
        "cost_usd": round(sum(e.get("est_cost_usd", 0) for e in events if e["event"] == "llm_call"), 4),
        "marker_cost_usd": 0.0, "crash": "" if finished else crash.strip().splitlines()[-1] if crash.strip() else "No findings.",
        "problem": crash if finished else "", "text": "", "marks": dict.fromkeys(MARKS, False), "reasons": [],
        "folder": folder.name,
    }
    if finished:
        answer = what_the_reader_sees(state)
        llm = LLM(budget_usd=MARKING_CAP_USD)
        try:
            marked = mark(question, answer, llm)
        except LLMError as e:   # keep the paid-for answer; a person can still mark it
            numbers_ok, reasons = mark_numbers(question, answer)
            marked = Marked({m: numbers_ok if m == "right_numbers" else None for m in MARKS},
                            [*reasons, f"The marker stopped: {e}"])
        result |= {"text": answer.text, "marks": marked.marks, "reasons": marked.reasons,
                   "marker_cost_usd": round(llm.total_cost_usd, 4)}
    return result


def _version() -> str:
    """The commit of the app being tested, with '+' if files were changed since."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=config.PROJECT_ROOT, capture_output=True, text=True).stdout.strip()
    try:
        return (git("rev-parse", "--short", "HEAD") or "unknown") + ("+" if git("status", "--porcelain", "-uno") else "")
    except OSError:   # git is not installed
        return "unknown"


# ---------------------------------------------------------------------------
# A round
# ---------------------------------------------------------------------------

def play_round(round_dir: Path, questions: list[Question], runs: int) -> bool:
    """Every question once, then every question again. Saves after each run. True if nothing is missing at the end."""
    round_dir.mkdir(parents=True, exist_ok=True)
    results = scorecard.read_results(round_dir)
    done = {(r["question"], r["run"]) for r in results}
    spent = sum(r["cost_usd"] + r["marker_cost_usd"] for r in results)
    todo = [(q, n) for n in range(1, runs + 1) for q in questions if (q.id, n) not in done]
    for i, (question, n) in enumerate(todo, start=1):
        if spent >= ROUND_CAP_USD:
            print(f"Stopped: this round has cost ${spent:.2f}.")
            return False
        print(f"[{i} of {len(todo)}] {question.id}, run {n}: {question.question}", flush=True)
        result = one_run(question, n, round_dir)
        if result is None:
            print("Run the same command again to carry on from here.")
            return False
        with open(round_dir / "results.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(result, ensure_ascii=False) + "\n")
        spent += result["cost_usd"] + result["marker_cost_usd"]
        marks = result["crash"] or ", ".join(f"{scorecard.NAMES[m]}: {scorecard._word(result['marks'][m])}" for m in MARKS)
        print(f"    {marks}  (${result['cost_usd'] + result['marker_cost_usd']:.3f}, {result['seconds']} s)", flush=True)
    return True


def try_marker(questions: list[Question], llm=None) -> bool:
    """Mark the handwritten right and wrong answers. The marker is fit for use if it gets all of them."""
    llm = llm or LLM(budget_usd=0.10)
    all_right = True
    for q in questions:
        for text, should_pass in zip(SAMPLES[q.id], (True, False)):
            marked = mark(q, Answer(text, text), llm)
            passed = all(marked.marks.values())
            all_right = all_right and passed == should_pass
            print(f"  {'ok   ' if passed == should_pass else 'WRONG'} {q.id}, the {'right' if should_pass else 'wrong'} answer "
                  f"{'passed' if passed else 'failed'}")
            if passed != should_pass:
                print(*[f"          {r}" for r in marked.reasons], sep="\n")
    print(f"Cost: ${llm.total_cost_usd:.3f}")
    return all_right


def _agreed(what: str, yes: bool) -> bool:
    return yes or input(f"{what} Type yes to go on: ").strip().lower() in ("y", "yes")


def main() -> None:
    parser = argparse.ArgumentParser(description="Give the app the exam and mark it.")
    parser.add_argument("--check", action="store_true", help="Free: check the answer key against the data")
    parser.add_argument("--test-marker", action="store_true", help="Mark the handwritten sample answers (a cent or two)")
    parser.add_argument("--only", nargs="+", choices=list(BY_ID), help="Only these questions")
    parser.add_argument("--runs", type=int, default=RUNS_PER_QUESTION, help="Times each question is asked")
    parser.add_argument("--new", action="store_true", help="Start a new round instead of carrying on with the last one")
    parser.add_argument("--yes", action="store_true", help="Don't ask before spending")
    args = parser.parse_args()
    questions = [BY_ID[i] for i in args.only] if args.only else QUESTIONS

    if args.check:
        raise SystemExit(0 if check_key(questions) else "The key and the data disagree.")
    if args.test_marker:
        if _agreed("This costs a cent or two.", args.yes):
            raise SystemExit(0 if try_marker(questions) else "The marker got some wrong. Fix it before a paid round.")
        return

    rounds = sorted(p for p in scorecard.ROUNDS_DIR.glob("*") if p.is_dir())
    round_dir = rounds[-1] if rounds and not args.new else scorecard.ROUNDS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}"
    done = {(r["question"], r["run"]) for r in scorecard.read_results(round_dir)}
    left = sum((q.id, n) not in done for q in questions for n in range(1, args.runs + 1))
    if not left:
        print("This round is finished. Use --new for a new one, or python -m evals.scorecard to score it again.")
        return
    if not _agreed(f"{left} runs, about ${left * 0.035:.2f} to ${left * 0.045:.2f}, stopping at ${ROUND_CAP_USD:.2f}.", args.yes):
        return
    try:
        LLM()   # a missing key would otherwise look like the app failing every question
    except LLMError as e:
        raise SystemExit(str(e))
    print("Checking the answer key against the data first...")
    if not check_key(questions):
        raise SystemExit("The key and the data disagree, so nothing was run.")
    play_round(round_dir, questions, args.runs)
    print("\n" + scorecard.write_all(round_dir))
    print(f"Next: read {round_dir / 'marking_sheet.html'}, fill in hand_marks.csv, then run python -m evals.scorecard")


if __name__ == "__main__":
    main()
