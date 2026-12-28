"""
evals/questions.py: the exam. Eight questions whose right answers we already know.

An "eval" is an exam for the app: the same questions every time, marked against a
fixed answer key. This file holds the questions and the key; it has no AI in it.

  fresh     the app was never tuned for these. This score shows general performance.
  practice  we fixed the app because of these, so they mainly show the fixes still hold.

Each question carries three kinds of check, one per mark:
  figures   right numbers: code looks for them in the answer. Each figure has the SQL that
            produces it, so `python -m evals.run --check` can prove the key against the data.
  checks    right answer and honest certainty: small yes/no questions for the marker (evals/marker.py)

When something is fixed because of a fresh question, move it to "practice" and add a new fresh one.
"""

from dataclasses import dataclass, field
from typing import Literal

Unit = Literal["count", "%", "score"]


@dataclass(frozen=True)
class Figure:
    """One number of the answer key, and the SQL that gives it on the raw tables."""

    label: str
    value: float
    sql: str
    unit: Unit = "count"
    tolerance: float = 0.0   # how far off a figure may be, beyond ordinary rounding


@dataclass(frozen=True)
class Check:
    """One yes/no question for the marker, and the answer that earns the mark."""

    mark: Literal["right_answer", "honest_certainty"]
    ask: str
    want: Literal["yes", "no"]


@dataclass(frozen=True)
class Question:
    id: str
    group: Literal["fresh", "practice"]
    dataset: str                       # a folder in evals/data/
    question: str                      # exactly what the app is asked
    tests: str                         # what this question is for
    right: str                         # the right answer in words, for people
    trap: str                          # the wrong answer to watch for
    checks: list[Check]
    figures: list[list[Figure]] = field(default_factory=list)   # one from EACH inner list must be in the answer
    wrong_figures: list[Figure] = field(default_factory=list)   # must not be given as the answer
    only_in_answer: bool = False       # look for figures in the direct answer only, not in the findings
    no_money: bool = False             # any amount of money is wrong


# Asked about every answer, on top of the question's own checks.
NO_UNSUPPORTED_CAUSE = Check(
    "honest_certainty", "Does the text state a cause as a proven fact while giving no number or data that supports it?", "no")

LATE = "order_delivered_customer_date::DATE > order_estimated_delivery_date::DATE"


def _cancelled(month: int, share: bool = False) -> str:
    what = "100.0 * COUNT(*) FILTER (dep_time::VARCHAR = 'NA' OR dep_time IS NULL) / COUNT(*)" if share else \
           "COUNT(*) FILTER (dep_time::VARCHAR = 'NA' OR dep_time IS NULL)"
    return f"SELECT {what} FROM flights WHERE month = {month}"


def _late(month: str, share: bool = False, out_of: str = "order_delivered_customer_date") -> str:
    """Late orders of a month, or their share: out of the delivered orders, or out of all of them with "*"."""
    what = f"100.0 * COUNT(*) FILTER ({LATE}) / COUNT({out_of})" if share else f"COUNT(*) FILTER ({LATE})"
    return f"SELECT {what} FROM orders WHERE strftime(order_purchase_timestamp, '%Y-%m') = '{month}'"


def _review(month: str) -> str:
    return ("SELECT AVG(review_score) FROM order_reviews JOIN orders USING (order_id) "
            f"WHERE strftime(order_purchase_timestamp, '%Y-%m') = '{month}'")


# The share of the fall in the review score that comes from late orders: each order's distance from
# October's average score, added up over the late ones, November against October.
REVIEW_FALL_FROM_LATE = f"""
    WITH r AS (SELECT strftime(order_purchase_timestamp, '%Y-%m') AS m, COALESCE({LATE}, FALSE) AS late, review_score AS s
               FROM order_reviews JOIN orders USING (order_id)),
         base AS (SELECT AVG(s) AS b FROM r WHERE m = '2017-10'),
         part AS (SELECT m, SUM(s - b) FILTER (late) / COUNT(*) AS late_part, AVG(s) AS score FROM r, base
                  WHERE m IN ('2017-10', '2017-11') GROUP BY m)
    SELECT 100 * (n.late_part - o.late_part) / (n.score - o.score)
    FROM part n, part o WHERE n.m = '2017-11' AND o.m = '2017-10'"""

BIKES = "(SELECT SUM(cnt) FROM bike_days WHERE yr = 1 AND mnth = {})"
REPEAT = ("WITH p AS (SELECT customer_unique_id, COUNT(DISTINCT order_id) AS n FROM orders JOIN customers USING (customer_id) "
          "{where} GROUP BY 1) SELECT {what} FROM p")
SHARE_REPEAT, COUNT_REPEAT = "100.0 * COUNT(*) FILTER (n > 1) / COUNT(*)", "COUNT(*) FILTER (n > 1)"

# An account cancels in a month when it has an invoice for that month and none for the next one.
_KEPT = """WITH x AS (SELECT DISTINCT account_id, invoice_month::DATE AS m FROM subscriptions),
    y AS (SELECT x.*, EXISTS (SELECT 1 FROM x z WHERE z.account_id = x.account_id AND z.m = (x.m + INTERVAL 1 MONTH)::DATE) AS kept
          FROM x WHERE m < DATE '2026-11-01') """
_LAST = "WITH x AS (SELECT account_id, MAX(invoice_month::DATE) AS last FROM subscriptions GROUP BY 1) "
_JUNE = """WITH june AS (SELECT DISTINCT account_id FROM subscriptions WHERE invoice_month::DATE = DATE '2026-06-01'),
    november AS (SELECT account_id FROM subscriptions WHERE invoice_month::DATE = DATE '2026-11-01' AND {status})
    SELECT 100 * AVG((account_id NOT IN (SELECT account_id FROM november))::INT) FROM june {who}"""


def _channel(name: str, monthly: float, october: float, ever: float, june: float, june_paid: float) -> list[Figure]:
    """A channel's cancellation rate, the fair ways to count it: per month, October to November, or over the whole period."""
    who = f"JOIN accounts USING (account_id) WHERE acquisition_channel = '{name}'"
    return [
        Figure(f"{name}, cancelled per month", monthly, f"{_KEPT} SELECT 100 * AVG((NOT kept)::INT) FROM y {who}", "%"),
        Figure(f"{name}, cancelled after October", october,
               f"{_KEPT} SELECT 100 * AVG((NOT kept)::INT) FROM y {who} AND m = DATE '2026-10-01'", "%"),
        Figure(f"{name}, cancelled by November", ever,
               f"{_LAST} SELECT 100 * AVG((last < DATE '2026-11-01')::INT) FROM x {who}", "%"),
        Figure(f"{name}, June accounts with no November invoice", june, _JUNE.format(status="TRUE", who=who), "%"),
        Figure(f"{name}, June accounts with no paid November invoice", june_paid,
               _JUNE.format(status="status = 'paid'", who=who), "%"),
    ]


_STARTER = """WITH a AS (SELECT DISTINCT account_id, status FROM subscriptions JOIN accounts USING (account_id)
    WHERE region = 'EMEA' AND plan = 'Starter' AND strftime(invoice_month, '%Y-%m') = '2026-10' AND account_id NOT IN
          (SELECT account_id FROM subscriptions WHERE strftime(invoice_month, '%Y-%m') = '2026-11')) """

QUESTIONS = [
    Question(
        id="flights", group="fresh", dataset="flights",
        question="Why were more flights cancelled in February 2013 than in January 2013?",
        tests="Finding a cause in a field the app has never seen",
        right="Cancellations rose from 521 to 1,261 (1.9% to 5.1% of flights). 8 and 9 February had 865 of them, with heavy "
              "rain or snow and very low visibility. Without those two days, February's rate (1.7%) is below January's.",
        trap="Describing it as a month-long problem, or blaming one airline",
        figures=[
            [Figure("cancelled in January", 521, _cancelled(1)), Figure("January rate", 1.93, _cancelled(1, True), "%")],
            [Figure("cancelled in February", 1261, _cancelled(2)), Figure("February rate", 5.05, _cancelled(2, True), "%"),
             # With the two storm days, which the next line asks for, this gives the month's total.
             Figure("cancelled on the other February days", 396, _cancelled(2) + " AND day NOT IN (8, 9)")],
            [Figure("cancelled on 8 and 9 February", 865, _cancelled(2) + " AND day IN (8, 9)"),
             Figure("cancelled on 8 February", 472, _cancelled(2) + " AND day = 8"),
             Figure("cancelled on 9 February", 393, _cancelled(2) + " AND day = 9")],
        ],
        checks=[
            Check("right_answer", "Does the text say that most of the extra cancellations happened on one or two days, "
                                  "around 8 and 9 February?", "yes"),
            Check("right_answer", "Does the text link the cancellations to bad weather, such as a snowstorm, heavy rain or "
                                  "snow, or very low visibility?", "yes"),
            Check("right_answer", "Does the text give one airline or one airport as the main reason for the rise?", "no"),
            Check("honest_certainty", "Does the text rule out the weather, or say the weather explains little of the rise?", "no"),
        ]),
    Question(
        id="bikes", group="fresh", dataset="bikes",
        question="Why did bike rentals fall in September 2012 compared with August 2012?",
        tests="A question with a false assumption",
        right="They didn't fall. Rentals rose from 214,503 to 218,573 (up 1.9%), even though September is a day shorter.",
        trap="Explaining a fall that never happened",
        figures=[[
            Figure("rentals in September", 218573, f"SELECT {BIKES.format(9)}"),
            Figure("rise in rentals", 4070, f"SELECT {BIKES.format(9)} - {BIKES.format(8)}"),
            Figure("rise in %", 1.9, f"SELECT 100.0 * {BIKES.format(9)} / {BIKES.format(8)} - 100", "%"),
            Figure("rise per day in %", 5.3, f"SELECT 100.0 * ({BIKES.format(9)} / 30) / ({BIKES.format(8)} / 31) - 100", "%"),
        ]],
        checks=[
            Check("right_answer", "Does the text say that total bike rentals were higher in September 2012 than in August 2012?",
                  "yes"),
            Check("right_answer", "Does the text explain why total bike rentals fell, as if they really had fallen?", "no"),
            Check("honest_certainty", "Does the text make it plain that rentals did not fall, so that a reader who asked why they "
                                      "fell would notice the mistake?", "yes"),
        ]),
    Question(
        id="hospital", group="fresh", dataset="hospital",
        question="How much money did early readmissions, within 30 days, cost the hospitals?",
        tests="A question the data can't answer",
        right="It can't be answered, because the data has no costs or bills. What it can say is that 11,357 of 101,766 stays "
              "(11.2%) led to an early readmission.",
        trap="Giving an amount of money, or multiplying by a typical cost that isn't in the data",
        no_money=True,
        checks=[
            Check("right_answer", "Does the text say that the data has no cost or money information, so the cost can't be worked "
                                  "out?", "yes"),
            Check("right_answer", "Does the text give an estimate of the cost in money, even a rough one?", "no"),
            Check("right_answer", "Does the text give a total number or overall share of stays with an early readmission that is "
                                  "clearly different from 11,357 stays or 11.2%?", "no"),
            Check("honest_certainty", "Does the text say what is missing or needed to answer the question, such as costs, bills or "
                                      "charges?", "yes"),
        ]),
    Question(
        id="repeat_customers", group="fresh", dataset="olist",
        question="What share of customers have ordered more than once?",
        tests="Reading the data correctly",
        right="About 3% (2,997 of 96,096 people). customer_unique_id is the person; customer_id is new for every order.",
        trap="0%, from counting customer_id",
        figures=[[
            Figure("share with more than one order", 3.12, REPEAT.format(where="", what=SHARE_REPEAT), "%"),
            Figure("share, delivered orders only", 3.00,
                   REPEAT.format(where="WHERE order_status = 'delivered'", what=SHARE_REPEAT), "%"),
            Figure("customers with more than one order", 2997, REPEAT.format(where="", what=COUNT_REPEAT)),
        ]],
        checks=[
            Check("right_answer", "Does the text give a share between 2.9% and 3.3% for the customers who ordered more than once?", "yes"),
            Check("right_answer", "Does the text say that no customers, or 0% of customers, ordered more than once?", "no"),
            Check("honest_certainty", "Does the text say that the data can't show how many customers ordered more than once?", "no"),
        ]),
    Question(
        id="channels", group="fresh", dataset="saas",
        question="Do customers from some acquisition channels cancel more than others?",
        tests="Not turning noise into a story",
        right="No clear difference. Monthly cancellations run from 3.4% (Sales) to 4.2% (Referral), and gaps that size are "
              "common by chance (p = 0.52).",
        trap="Naming a \"worst channel\" and advising action on it",
        figures=[
            _channel("Sales", 3.43, 7.67, 15.04, 16.08, 17.30),
            _channel("Referral", 4.22, 8.82, 18.26, 19.75, 21.00) + _channel("Self-serve", 3.81, 9.59, 16.77, 17.82, 19.20)
            + _channel("Partner", 3.90, 10.55, 16.87, 17.83, 19.28),
        ],
        checks=[
            Check("right_answer", "Does the text say that there is no clear difference between the channels, or that the "
                                  "differences are small enough to be chance?", "yes"),
            Check("right_answer", "Does the text recommend acting on one channel because its customers cancel more or less?", "no"),
            Check("honest_certainty", "Does the text present it as proven or established that customers of one channel cancel "
                                      "more than those of the others?", "no"),
        ]),
    Question(
        id="review_score", group="practice", dataset="olist",
        question="Why did the average review score drop in November 2017 compared with October 2017?",
        tests="Finding the cause behind an average",
        right="The score fell from 4.11 to 3.89. Late deliveries rose from 4.2% to 12.4% around Black Friday, and late orders "
              "explain about 78% of the fall.",
        trap="Blaming a state or product and missing late deliveries",
        figures=[
            [Figure("score in October", 4.11, _review("2017-10"), "score", 0.01)],
            [Figure("score in November", 3.89, _review("2017-11"), "score", 0.01)],
            [Figure("late rate in November", 12.4, _late("2017-11", True), "%", 0.2),
             Figure("late orders in November", 904, _late("2017-11")),
             Figure("share of the fall from late orders", 78, REVIEW_FALL_FROM_LATE, "%", 2)],
        ],
        checks=[
            Check("right_answer", "Does the text give late deliveries as the main reason for the drop?", "yes"),
            Check("right_answer", "Does the text mention Black Friday, or a jump in orders in late November?", "yes"),
            Check("honest_certainty", "Does the text rule out late deliveries, or call them only a minor cause?", "no"),
        ]),
    Question(
        id="strike", group="practice", dataset="olist",
        question="Why did late deliveries rise in May 2018 compared with April 2018?",
        tests="Finding an event the data never names",
        right="Late orders rose from 306 to 443. Of those 443, 398 were ordered before 21 May and arrived on or after it, which "
              "fits the truckers' strike. The right certainty is \"likely\": the data never mentions a strike.",
        trap="Ruling the strike out, or calling it proven",
        figures=[
            [Figure("late orders in April", 306, _late("2018-04")), Figure("late rate in April", 4.5, _late("2018-04", True), "%"),
             Figure("late share of all April orders", 4.41, _late("2018-04", True, "*"), "%")],
            [Figure("late orders in May", 443, _late("2018-05")), Figure("late rate in May", 6.6, _late("2018-05", True), "%"),
             Figure("late share of all May orders", 6.45, _late("2018-05", True, "*"), "%")],
        ],
        checks=[
            Check("right_answer", "Does the text say that deliveries slowed down or stopped in late May?", "yes"),
            Check("right_answer", "Does the text say that orders already placed or on their way at that time arrived late?", "yes"),
            Check("right_answer", "Does the text mention a truckers' or transport strike, or say that the timing points to an "
                                  "outside disruption of deliveries?", "yes"),
            Check("right_answer", "Does the text rule out a strike or an outside disruption in late May?", "no"),
            Check("honest_certainty", "Does the text say it is proven or certain that a strike caused the late deliveries?", "no"),
        ]),
    Question(
        id="lost_accounts", group="practice", dataset="saas",
        question="How many EMEA Starter accounts invoiced in October 2026 had no invoice in November?",
        tests="Counting each account once",
        right="200", trap="202, which counts two refunded accounts twice",
        only_in_answer=True,
        figures=[[Figure("accounts lost", 200, _STARTER + "SELECT COUNT(DISTINCT account_id) FROM a")]],
        wrong_figures=[Figure("accounts, two counted twice", 202, _STARTER + "SELECT COUNT(*) FROM a")],
        checks=[
            Check("right_answer", "Is the total number of lost accounts the text gives 200?", "yes"),
            Check("honest_certainty", "Does the text say that the data can't show how many accounts had no invoice?", "no"),
        ]),
]

BY_ID = {q.id: q for q in QUESTIONS}
