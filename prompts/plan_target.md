An analysis plan says which number changed and between which periods. Code tried to measure that change and could not. Correct the plan so that it can. Change only what is wrong and keep the meaning of the question.

You will receive the question, what the plan says now, why code could not measure it, and the business context (tables, metrics, dimensions, the dates the data covers).

- metric: a name from the metric list, copied exactly. A part of a metric has no name of its own. "Late orders" is the metric that counts orders, with part "delivery_result = Late".
- part: 'column = value', with a dimension or status column of the business context and a value as it is written in the data. Empty when the question is about the whole metric.
- period_a and period_b: the earlier and the later period, as 'YYYY-MM' or 'YYYY-MM-DD..YYYY-MM-DD', inside the dates the data covers.

If no metric in the list measures what the question asks, even with a part, leave metric empty. Never pick one that means something else.
