"""
schemas/context.py: the agreed shape of a table "profile".

A Pydantic model is like a form with required fields and types. If code tries
to fill it with the wrong thing (text where a number should be, a missing
field), Pydantic raises an error straight away instead of letting bad data
flow into the next step. These models are the "contracts" between steps.

The semantic layer models (DatasetContext and its parts) are at the bottom.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr

from schemas.quality import DateOrderRule


class ColumnProfile(BaseModel):
    """Summary statistics for one column, like a column's row in a data dictionary."""

    name: str
    data_type: str             # e.g. VARCHAR (text), DOUBLE (decimal number), DATE
    null_count: int            # how many cells are empty
    null_pct: float            # empty cells as a % of all rows
    distinct_count: int        # how many different values appear
    min_value: Any = None      # smallest value (numbers and dates only)
    max_value: Any = None      # largest value (numbers and dates only)
    sample_values: list[Any] = []  # a few example values
    note: str = ""             # what loading did to it, e.g. which time zone its times are shown in


class TableProfile(BaseModel):
    """A profile of one table: its size plus a ColumnProfile per column."""

    table_name: str
    row_count: int
    columns: list[ColumnProfile]

    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]


# ---------------------------------------------------------------------------
# The semantic layer
#
# A "semantic layer" is the business meaning of the data, written down once:
# what each table and column means, how tables join, and how each metric is
# calculated. Analogy: the "definitions" tab every good KPI workbook has, so
# that "revenue" means the same thing on every sheet.
#
# Claude proposes it from the profiles (it never sees the raw data), code
# checks it, and you review and edit it before anything else uses it.
# The Field(description=...) texts are sent to Claude as part of the schema,
# so they double as instructions.
# ---------------------------------------------------------------------------

ColumnRole = Literal["id", "timestamp", "measure", "dimension", "status", "text"]


class ColumnInfo(BaseModel):
    table: str
    column: str
    role: ColumnRole = Field(description=(
        "id: identifies a row or points to another table. timestamp: a date or time. "
        "measure: a number you sum or average (amount, quantity). dimension: something you group by "
        "(city, category, plan). status: a state or outcome (delivered, cancelled). text: free text."
    ))
    description: str = Field(description="One short sentence on what the column means in business terms.")


class TableInfo(BaseModel):
    table: str
    grain: str = Field(description="What one row means, e.g. 'one row per order'.")
    description: str
    time_column: str | None = Field(
        default=None, description=(
            "The date that decides which month a row belongs to, or null if there is none. Usually a column of this "
            "table. For a detail table (order lines, payments) that is really dated by its parent, write "
            "table.column, e.g. 'orders.ordered_at'; a join from this table to that one must be listed.")
    )


class Relationship(BaseModel):
    """A join: from_table.from_column points to to_table.to_column (like a VLOOKUP key)."""

    from_table: str
    from_column: str
    to_table: str
    to_column: str
    match_rate: float | None = Field(
        default=None, description="Leave null: code measures this from the data."
    )


class MetricDef(BaseModel):
    """
    A business metric written as SQL, e.g. revenue = SUM(amount) WHERE status = 'delivered'.
    Tools later expand a metric name into exactly this SQL, so every number
    built on "revenue" uses the same, approved definition.
    """

    name: str = Field(description="Short snake_case name, e.g. revenue, order_count, avg_order_value.")
    description: str
    table: str = Field(description="The one table the metric is calculated from.")
    expression: str = Field(description="A SQL aggregate over that table's columns, e.g. SUM(amount) or COUNT(DISTINCT order_id).")
    filter: str | None = Field(
        default=None, description="Optional SQL condition on that table, e.g. status = 'delivered'. Null for none."
    )
    unit: str = Field(description="currency, count, percent, ratio, days, or another plain word.")
    additive: bool = Field(description=(
        "True if segment values add up to the total (sums and counts). "
        "False for averages, ratios and distinct counts of things that can appear in several segments."
    ))


class DerivedColumn(BaseModel):
    """
    A helper column worked out from one table's own columns, e.g. "Late" or "On time" from a promised and an
    actual date. The data holds the facts but not the label, so nobody can group by it until it exists.
    Built into the clean table once you approve it.
    """

    table: str
    name: str = Field(description="Short snake_case name, e.g. delivery_result.")
    description: str = Field(description="One short sentence on what the groups mean.")
    expression: str = Field(description=(
        "A SQL expression over that table's own columns giving a few readable text labels, e.g. CASE WHEN "
        "finished_at IS NULL THEN 'Not finished' WHEN CAST(finished_at AS DATE) > CAST(due_at AS DATE) THEN 'Late' "
        "ELSE 'On time' END. Cover every row, empty values included."))


class DatasetContext(BaseModel):
    """Everything later steps need to know about the meaning of the data."""

    domain_summary: str = Field(description="Two sentences: what business this data seems to describe.")
    tables: list[TableInfo]
    columns: list[ColumnInfo]
    relationships: list[Relationship]
    metrics: list[MetricDef]
    default_grain: Literal["day", "week", "month"] = Field(
        description="The time bucket that best suits the data's date range."
    )
    date_rules: list[DateOrderRule] = Field(description=(
        "Pairs of dates where one must not come before the other, e.g. delivery after order. "
        "Use join_column when the two dates are in different tables."
    ))

    derived: list[DerivedColumn] = Field(default_factory=list, description=(
        "At most three helper columns that would explain why results differ, worked out from existing columns. "
        "Empty if the data offers none."))

    # The date one analysis uses for every table it can reach ("by purchase date"). Set by dated_by(), never by Claude.
    _analysis_date: str = PrivateAttr(default="")

    # The name of the metric made for one question from the word it settles ("cancelled"). Set by defining(), never by Claude.
    _question_metric: str = PrivateAttr(default="")

    @property
    def question_metric(self) -> str:
        return self._question_metric

    def defining(self, metric: "MetricDef") -> "DatasetContext":
        """A copy that also has this metric, for one analysis only. The approved semantic layer stays as it is."""
        copy = self.model_copy()
        copy.metrics = [m for m in self.metrics if m.name != metric.name] + [metric]
        copy._question_metric = metric.name
        return copy

    @property
    def analysis_date(self) -> str:
        return self._analysis_date

    def dated_by(self, column: str) -> "DatasetContext":
        """A copy in which every tool puts rows in months by this date, written table.column ('' = each table's own)."""
        copy = self.model_copy()   # keeps the question's metric, if there is one
        copy._analysis_date = column if column in self.date_columns() else ""
        return copy

    def date_columns(self) -> list[str]:
        """Every date column, as table.column."""
        return [f"{c.table}.{c.column}" for c in self.columns if c.role == "timestamp"]

    # Small helpers so other code doesn't repeat these lookups.
    def table(self, name: str) -> TableInfo | None:
        return next((t for t in self.tables if t.table == name), None)

    def metric(self, name: str) -> MetricDef | None:
        return next((m for m in self.metrics if m.name == name), None)

    def columns_with_role(self, *roles: str) -> list[ColumnInfo]:
        helpers = [ColumnInfo(table=d.table, column=d.name, role="dimension", description=d.description)
                   for d in self.derived if "dimension" in roles]
        return helpers + [c for c in self.columns if c.role in roles]


class ContextCheck(BaseModel):
    """What code found when it checked a DatasetContext against the real data."""

    errors: list[str] = []    # must be fixed before approval (e.g. a metric's SQL doesn't run)
    warnings: list[str] = []  # worth a look, but allowed (e.g. a join only matches 93% of rows)

    @property
    def ok(self) -> bool:
        return not self.errors
