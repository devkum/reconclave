"""The evals, tested for free: right answers pass, wrong answers fail, crashes and outages are told apart."""

import csv
import json

import anthropic
import pytest

import config
import run_demo
from data.generate_ecommerce import generate
from evals import get_data, run, scorecard
from evals.marker import MARKS, Answer, ask_marker, mark, mark_numbers
from evals.questions import BY_ID, NO_UNSUPPORTED_CAUSE, QUESTIONS, Check, Question
from evals.samples import SAMPLES
from tests.fakes import FakeLLM, text, tool
from tests.test_pipeline import CLEANING, ECOMMERCE_CONTEXT
from tests.test_report import OCT_NOV, PLAN, submit


def sample(question_id: str, right: bool) -> Answer:
    words = SAMPLES[question_id][0 if right else 1]
    return Answer(words, words)


# -- the marks ---------------------------------------------------------------

@pytest.mark.parametrize("q", QUESTIONS, ids=lambda q: q.id)
def test_every_right_answer_has_the_right_numbers(q):
    ok, reasons = mark_numbers(q, sample(q.id, right=True))
    assert ok, reasons


@pytest.mark.parametrize("q", [q for q in QUESTIONS if q.id != "strike"], ids=lambda q: q.id)
def test_wrong_answers_fail_on_numbers_alone(q):
    """All but the strike one, which has the right numbers and the wrong cause: only the marker can catch that."""
    assert not mark_numbers(q, sample(q.id, right=False))[0]


@pytest.mark.parametrize("words, ok", [
    ("Rentals rose to 218.6K.", True), ("Rentals rose to 218,573.", True), ("Rentals rose to 0.219 million.", True),
    ("Rentals rose 1.9 percent.", True), ("Rentals rose to 214,503.", False), ("Rentals rose by 1.9 points.", False),
    ("Rentals rose 19%.", False), ("Rentals rose to 218,571.", False), ("", False),
])
def test_a_figure_may_be_rounded_but_not_changed(words, ok):
    assert mark_numbers(BY_ID["bikes"], Answer(words, words))[0] is ok


def test_a_share_kept_as_a_fraction_behind_a_finding_counts():
    assert mark_numbers(BY_ID["repeat_customers"], Answer("Few did.", "Few did.", [0.0312]))[0]


@pytest.mark.parametrize("words", ["It cost $15,000.", "About 170 million dollars.", "Roughly USD 3M.", "It cost €2."])
def test_any_amount_of_money_fails_the_question_without_costs(words):
    assert not mark_numbers(BY_ID["hospital"], Answer(words, words))[0]


def test_lost_accounts_must_be_in_the_direct_answer():
    words = "202 accounts had no invoice."
    assert not mark_numbers(BY_ID["lost_accounts"], Answer(words, words + " 200 were on time.", [200]))[0]


def reply(answer, quote=""):
    return {"answer": answer, "quote": quote}


def test_a_yes_needs_a_quote_that_is_in_the_text():
    words = "Late orders rose because of the \u201cstrike\u201d  in May."
    assert ask_marker(FakeLLM([reply("yes", 'because of the "strike" in May')]), words, "?")[0] == "yes"
    second_try = FakeLLM([reply("yes", "It was proven."), reply("no")])
    assert ask_marker(second_try, words, "?")[0] == "no" and "not in the text" in second_try.prompts[1]
    assert ask_marker(FakeLLM([reply("yes", "It was proven.")] * 2), words, "?")[0] is None
    assert ask_marker(FakeLLM([reply("yes", "")] * 2), words, "?")[0] is None


def scripted_marks(q: Question, words: str, wrong: int | None = None) -> list[dict]:
    """The marker's replies that earn every mark, except for check number `wrong`."""
    replies = []
    for i, check in enumerate([*q.checks, NO_UNSUPPORTED_CAUSE]):
        said = check.want if i != wrong else {"yes": "no", "no": "yes"}[check.want]
        replies.append(reply(said, words[:20] if said == "yes" else ""))
    return replies


def test_one_wrong_check_costs_that_mark_only():
    q, right = BY_ID["strike"], sample("strike", True)
    assert all(mark(q, right, FakeLLM(scripted_marks(q, right.text))).marks.values())
    marks = mark(q, right, FakeLLM(scripted_marks(q, right.text, wrong=4))).marks   # "it is proven"
    assert marks == {"right_answer": True, "right_numbers": True, "honest_certainty": False}


def test_every_question_can_earn_or_lose_each_mark():
    for q in QUESTIONS:
        assert {c.mark for c in q.checks} == {"right_answer", "honest_certainty"}, q.id
        assert q.figures or q.no_money, q.id
        assert set(SAMPLES) == set(BY_ID)


# -- the answer key ----------------------------------------------------------

def test_the_key_agrees_with_the_data(tmp_path, monkeypatch, capsys):
    """The SaaS questions here; `python -m evals.run --check` does the downloaded datasets too."""
    monkeypatch.setattr(get_data, "DATA_DIR", tmp_path)
    questions = [q for q in QUESTIONS if q.dataset == "saas"]
    assert run.check_key(questions)
    assert "WRONG" not in capsys.readouterr().out


def test_a_download_that_is_not_the_right_file_is_refused(tmp_path):
    (tmp_path / "x.csv").write_text("something else")
    with pytest.raises(ValueError, match="not the one"):
        get_data.download((tmp_path / "x.csv").as_uri(), "0" * 64)


# -- a round -----------------------------------------------------------------

SHOP = Question(id="shop", group="fresh", dataset="shop", question="Why did revenue fall?", tests="", right="", trap="",
                no_money=False, figures=[], checks=[Check("right_answer", "Pune?", "yes"), Check("honest_certainty", "Sure?", "no")])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    """The e-commerce demo as an eval dataset, with a scripted app and marker."""
    generate(tmp_path / "raw")
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(run.get_data, "get", lambda name: tmp_path / "raw")
    return tmp_path / "round"


def scripted_app(**kw):
    return FakeLLM([
        ECOMMERCE_CONTEXT, {"items": [{"issue_number": n, "explanation": "Explained."} for n in range(1, 40)]},
        CLEANING, PLAN, {"causes": []}, {"charts": []},
        {"title": "Pune drove the drop", "executive_summary": "Revenue changed by {n1}.", "recommendations": ["Ask why."]},
    ], turns=[[text("Go."), tool("compare_periods", {"metric": "revenue", **OCT_NOV}),
               tool("breakdown_by", {"metric": "revenue", "dimension": "city", **OCT_NOV}),
               tool("find_causes", {"metric": "revenue", **OCT_NOV})], submit])


def test_a_run_is_marked_and_kept(shop, monkeypatch):
    monkeypatch.setattr(run_demo, "LLM", scripted_app)
    monkeypatch.setattr(run, "LLM", lambda **kw: FakeLLM([reply("yes", "Pune drove the drop"), reply("no"), reply("no")]))
    usual = config.RUNS_DIR
    result = run.one_run(SHOP, 1, shop)
    assert result["crash"] == "" and all(result["marks"].values())
    assert "FINDINGS" in result["text"] and "Pune drove the drop" in result["text"] and "{n1}" not in result["text"]
    assert config.RUNS_DIR == usual
    assert list(shop.glob("*/*/report_1.html")) and not list(shop.glob("*/*/*.duckdb"))


def test_a_crash_of_the_app_is_a_fail_with_its_reason(shop, monkeypatch):
    def broken(**kw):
        raise RuntimeError("Could not convert string 'Steady'")
    monkeypatch.setattr(run_demo, "LLM", broken)
    result = run.one_run(SHOP, 1, shop)
    assert "Steady" in result["crash"] and not any(result["marks"].values())


def test_a_crash_after_the_findings_keeps_the_answer(shop, monkeypatch):
    def broken(state):
        raise RuntimeError("no dates to plot")
    monkeypatch.setattr(run_demo, "LLM", scripted_app)
    monkeypatch.setattr(run_demo.orchestrator, "export_dashboard", broken)
    monkeypatch.setattr(run, "LLM", lambda **kw: FakeLLM([reply("yes", "Pune drove the drop"), reply("no"), reply("no")]))
    result = run.one_run(SHOP, 1, shop)
    assert result["crash"] == "" and "no dates to plot" in result["problem"] and all(result["marks"].values())


def test_an_outage_is_not_the_apps_fault(shop, monkeypatch, capsys):
    from core.llm import LLM

    class Down:
        class messages:
            @staticmethod
            def parse(**kw):
                raise anthropic.APIConnectionError(request=None)
    monkeypatch.setattr(run_demo, "LLM", lambda logger, budget_usd: LLM(logger=logger, client=Down()))
    assert run.play_round(shop, [SHOP], 1) is False
    assert scorecard.read_results(shop) == []   # nothing recorded, so the next start asks it again
    assert "carry on" in capsys.readouterr().out


def test_the_marker_stopping_keeps_the_answer(shop, monkeypatch):
    monkeypatch.setattr(run_demo, "LLM", scripted_app)
    monkeypatch.setattr(run, "LLM", lambda **kw: FakeLLM([], cost_per_call=1, budget_usd=0.0))
    result = run.one_run(SHOP, 1, shop)
    assert result["text"] and result["marks"] == {"right_answer": None, "right_numbers": True, "honest_certainty": None}


def result_of(question, n, passed=True, crash=""):
    marks = dict.fromkeys(MARKS, passed and not crash)
    return {"question": question, "run": n, "model": "haiku", "version": "abc", "seconds": 1, "cost_usd": 0.03,
            "marker_cost_usd": 0.0, "crash": crash, "problem": "", "text": "<b>Pune</b>", "marks": marks, "reasons": [], "folder": ""}


def test_a_round_carries_on_where_it_stopped(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(run, "one_run", lambda q, n, folder: asked.append((q.id, n)) or result_of(q.id, n))
    first_two = [BY_ID["bikes"], BY_ID["strike"]]
    run.play_round(tmp_path, first_two[:1], 1)
    run.play_round(tmp_path, first_two, 2)
    assert asked == [("bikes", 1), ("strike", 1), ("bikes", 2), ("strike", 2)]


def test_a_round_stops_at_its_spending_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "one_run", lambda q, n, folder: result_of(q.id, n) | {"cost_usd": 1.5})
    assert run.play_round(tmp_path, QUESTIONS, 2) is False
    assert len(scorecard.read_results(tmp_path)) == 2


# -- the scorecard -----------------------------------------------------------

def save(folder, results):
    (folder / "results.jsonl").write_text("\n".join(json.dumps(r) for r in results) + "\n")


def test_two_of_two_is_reliable_and_a_crash_is_a_fail(tmp_path):
    save(tmp_path, [result_of("bikes", 1), result_of("bikes", 2), result_of("repeat_customers", 1), result_of("repeat_customers", 2, passed=False),
                    result_of("hospital", 1, crash="stopped"), result_of("hospital", 2, passed=False),
                    result_of("strike", 1), result_of("strike", 2)])
    card = scorecard.write_all(tmp_path)
    assert "| **Fresh questions** (3) | 1 | 1 | 1 | 3 of 6 |" in card
    assert "| Practice questions (1) | 1 | 0 | 0 | 2 of 2 |" in card
    assert "Not finished" in card and "Provisional" in card and "stopped early in 1." in card
    sheet = (tmp_path / "marking_sheet.html").read_text(encoding="utf-8")
    assert "&lt;b&gt;Pune" in sheet and "<b>Pune" not in sheet


def test_your_marks_decide_and_survive_a_rerun(tmp_path):
    save(tmp_path, [result_of("bikes", 1), result_of("bikes", 2)])
    scorecard.write_all(tmp_path)
    path = tmp_path / "hand_marks.csv"
    rows = list(csv.reader(open(path, encoding="utf-8-sig")))
    assert rows[1] == ["bikes", "1", "", "", "", ""]
    # Excel in some countries saves with semicolons
    path.write_text("question;run;right_answer;right_numbers;honest_certainty;note\nbikes;1;Y;y;N;too sure\nbikes;2;y;y;y;\n")
    card = scorecard.write_all(tmp_path)
    assert "| **Fresh questions** (1) | 0 | 1 | 0 | 1 of 2 |" in card
    assert "agreed with the person on 5 of 6" in card and "Provisional" not in card
    save(tmp_path, [result_of("bikes", 1), result_of("bikes", 2), result_of("strike", 1)])
    scorecard.write_all(tmp_path)
    assert scorecard.read_hand_marks(tmp_path)["bikes", 1]["honest_certainty"] is False
    path.write_text("question,run,right_answer,right_numbers,honest_certainty,note\nbikes,1,maybe,y,y,\n")
    with pytest.raises(SystemExit, match="write y or n"):
        scorecard.write_all(tmp_path)
