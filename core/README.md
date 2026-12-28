# core/

The engine room, with no AI in it except the one Claude wrapper. Loading, checking, cleaning, statistics and the safety checks all live here.

| File | What it does |
|---|---|
| `database.py` | Opens DuckDB: a read-only reader for analysis, and a gated writer for cleaning |
| `ingestion.py` | Loads CSVs, settles time zones and profiles every column |
| `preview.py` | The raw-data preview: first 100 rows, with filters that search the whole file |
| `dq_checks.py` | The fixed data quality checks and the quality score |
| `issue_actions.py` | Your action per quality issue (exclude, flag, fill, cap, your own SQL) as checked SQL |
| `cleaning.py` | Checks, applies and reverts cleaning steps; raw tables never change |
| `ties.py` | Makes "keep one row per id" pick the same row every time when two rows tie |
| `export_clean.py` | The clean data download: CSVs plus a cleaning log |
| `semantic_checks.py` | Checks Claude's semantic layer against the data, incl. join match rates |
| `sql_guard.py` | Checks every SQL query before it runs |
| `provenance.py` | Matches every number to the tool result it cites, and repeats every calculation |
| `headers.py` | Checks and tidies the column headers of a query result, so tables read like a person made them |
| `unique_counts.py` | Counts again where a total may include the same account, customer or order twice |
| `consistency.py` | Checks that a finding's parts add up, share one date, and that the main cause explains enough |
| `completeness.py` | Finds what an answer leaves out: the numbers before and after, a day, an outside event, an untested gap |
| `approved.py` | Remembers the definitions and plans you approved, to use them again |
| `causes.py` | Checks the list of possible causes, and turns what each one explains into its verdict |
| `events.py` | Makes sure an event that explains most of a change (deliveries that stop for a week) is not left out |
| `claims.py` | Looks up claims without a number: "fell most" and "not in the data" |
| `query_checks.py` | Points Claude's own queries at the cleaned tables, and refuses joins that count something twice |
| `stats.py` | The statistics behind the statistical lens (no extra libraries) |
| `writing.py` | The house style check on Claude's words |
| `formatting.py`, `naming.py` | Numbers, periods and names written the way people write them |
| `glossary.py` | The one-line meanings behind the info icons |
| `llm.py` | The one place that calls Claude: structured replies, retries, cost meter, budget cap, caching |
| `logger.py` | The JSON-lines run log |
