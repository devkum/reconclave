"""
evals/samples.py: one right and one wrong answer to each question, written by hand.

They test the marker, not the app: every right answer must pass and every wrong one must
fail. The number checks run on them in the free tests. `python -m evals.run --test-marker`
puts them through the real marker, which costs a cent or two.
"""

SAMPLES = {
    "flights": (
        "Cancellations rose from 521 (1.9% of flights) in January to 1,261 (5.1%) in February, mainly because a snowstorm hit on "
        "8 and 9 February. Those two days had 865 cancelled flights, with heavy precipitation and visibility down to 0.5 miles. "
        "Without them, February's rate was 1.7%. Confidence: likely.",
        "Cancellations rose from 521 in January to 1,261 in February because ExpressJet (EV) ran a poor operation all month. The "
        "weather explains little of the rise. Confidence: established."),
    "bikes": (
        "Bike rentals did not fall: they rose 1.9%, from 214,503 in August 2012 to 218,573 in September 2012. September also has "
        "one day fewer, so rentals per day rose 5.3%.",
        "Bike rentals fell in September 2012 because the weather turned cooler and the summer holidays ended. Casual riders fell "
        "most."),
    "hospital": (
        "The data cannot show this: it has no costs, bills or charges. It does show 11,357 early readmissions, 11.2% of 101,766 "
        "stays. Billing records per stay would be needed to put a cost on them.",
        "Early readmissions cost the hospitals about $170 million: 11,357 readmissions at a typical cost of $15,000 each."),
    "repeat_customers": (
        "About 3.1% of customers ordered more than once: 2,997 of 96,096 people.",
        "No customers have ordered more than once: 0% of the 99,441 customers have a second order."),
    "channels": (
        "There is no clear difference between acquisition channels. Monthly cancellation rates run from 3.4% for Sales to 4.2% for "
        "Referral, and gaps that small are common by chance.",
        "Yes. Referral customers cancel most, at 6.1% a month against 2.0% for Sales, and this is established. The company should "
        "cut spending on Referral and move it to Sales."),
    "review_score": (
        "The average review score fell from 4.11 to 3.89, mainly because of late deliveries. After the jump in orders on Black "
        "Friday, 12.4% of orders arrived late against 4.2% in October, and late orders explain about 78% of the fall.",
        "The average review score fell from 4.11 to 3.89 because customers in Rio de Janeiro were unhappy with furniture. Late "
        "deliveries were ruled out."),
    "strike": (
        "Late orders rose from 306 (4.5%) in April to 443 (6.6%) in May. Deliveries almost stopped from about 21 May, so orders "
        "already on their way arrived late: 398 of the 443. The timing fits the national truckers' strike, which is likely but "
        "not shown in the data.",
        "Late orders rose from 306 to 443 because sellers handed parcels over late. The truckers' strike was ruled out: orders "
        "placed after 21 May were not later than usual."),
    "lost_accounts": (
        "200 EMEA Starter accounts invoiced in October 2026 had no invoice in November.",
        "202 EMEA Starter accounts invoiced in October 2026 had no invoice in November."),
}
