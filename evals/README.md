# evals/

An **eval** is an exam for the app: questions whose right answers we already know, marked against a fixed answer key. The tests in `tests/` check the code with a fake Claude. The evals check what the real one answers.

There are 8 questions from 5 fields, each asked twice on Haiku, for about $0.50 to $0.70 a round.

| Group | Questions | What the score shows |
|---|---|---|
| **Fresh** (3) | Bike rentals, hospital stays, repeat customers | How the app does on questions it was never tuned for |
| Practice (5) | Review scores, the May 2018 strike, lost accounts, and since the first round flights and cancellations by channel | Whether earlier fixes still hold |

## Three marks per answer

| Mark | What it asks | Who marks it |
|---|---|---|
| Right answer | Does it say the key points and avoid the known wrong answer? | A second Claude (Haiku), one small yes/no question at a time |
| Right numbers | Are the key figures there, allowing for rounding? | Code |
| Honest certainty | Is it as sure as the data allows? | A second Claude, the same way |

A run passes only with all three. Passing 2 of 2 runs is reliable, 1 of 2 unreliable, 0 of 2 a fail.

Using Claude to mark is called **LLM-as-judge**. It can be wrong, so it has to quote the sentence it went by, code checks that the quote is real, and a person marks the answers too. The person's marks decide the score.

If the app crashes, that is a fail. If the internet or the Claude service fails, the question is asked again.

## Running it

```bash
python -m evals.run --check         # free: get the data (about 120 MB) and prove the answer key with SQL
python -m evals.run --test-marker   # a cent or two: right sample answers must pass, wrong ones must fail
python -m evals.run                 # paid: the round. It asks before it spends
python -m evals.scorecard           # after marking by hand: the final score
```

Each round is kept in `runs/evals/<round>/`. Read `marking_sheet.html`, write y or n in `hand_marks.csv` (Excel opens it), then run the last command.

## Results so far

| Round | What was asked | Runs passed |
|---|---|---|
| First, 28 December 2026 | All 8 questions, twice. Five were fresh | 12 of 16 (fresh 7 of 10, practice 5 of 6), five results marked by a person |
| Retest after the fixes, same day | Flights, channels and the strike twice; repeat customers and lost accounts once | 6 of 8, by the marker only |

The retest is no fresh score: most of its questions had led to the fixes. Two of its marks look wrong when read by a person, one each way: an answer that says 200 lost accounts was failed, and a flights answer with a wrong table in an extra finding was passed.

## When to run it, and what to fix

- Run it after changing the prompts, the tools, the checks or the model. Changes to looks don't need it.
- Fix a problem only if it shows up on two or more datasets. Crashes are the exception.
- When something is fixed because of a fresh question, move that question to practice and add a new fresh one.

## Files

| File | What it does |
|---|---|
| `questions.py` | The questions and the answer key, with the SQL behind every figure |
| `get_data.py` | Downloads the datasets once and checks each file's fingerprint; lists the licences |
| `run.py` | Gives the app the questions, with a spending cap per run and per round |
| `marker.py` | Marks one answer: numbers by code, the rest by a second Claude |
| `samples.py` | A right and a wrong answer to each question, to test the marker |
| `scorecard.py` | The marking sheet, your marks and the score |
