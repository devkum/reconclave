"""
core/ingestion.py: load CSV files into DuckDB and profile every column.

No AI here. Reading a file and counting empty cells has exactly one correct
answer, so plain code does it. This is the "first look at the data" an analyst
does before any analysis: how many rows, what types, how many blanks, what
range of values.
"""

from pathlib import Path

import duckdb

import config
from core.database import TIME_ZONE, connect, get_reader
from schemas.context import ColumnProfile, TableProfile


def table_name_from_file(path: Path) -> str:
    """orders.csv -> orders. Spaces and dashes become underscores so SQL accepts the name."""
    name = path.stem.lower().replace(" ", "_").replace("-", "_")
    return "".join(ch for ch in name if ch.isalnum() or ch == "_")


def load_csvs(csv_dir: Path, db_path: Path | None = None, logger=None) -> list[str]:
    """
    Load every .csv file in csv_dir into its own table. Returns the table names.

    Loading replaces any table of the same name, so re-running is safe.
    DuckDB's read_csv_auto looks at the file and guesses each column's type
    (number, date, text) on its own. sample_size=-1 makes it read the whole file
    before guessing. By default it reads only about the first 20,000 rows, and a
    different kind of value further down then stops the load (D70).
    """
    db_path = Path(db_path or config.DATABASE_PATH)
    csv_files = sorted(Path(csv_dir).glob("*.csv"))
    if not csv_files:
        raise FileNotFoundError(f"No CSV files found in {csv_dir}. Did you run the data generator?")

    loaded = []
    # "with" closes the connection automatically at the end of the block.
    with connect(str(db_path)) as con:
        for csv_path in csv_files:
            table = table_name_from_file(csv_path)
            # The "?" is a placeholder: DuckDB inserts the file path safely.
            con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM read_csv_auto(?, sample_size=-1)", [str(csv_path)])
            rows = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            loaded.append(table)
            if logger:
                logger.log("table_loaded", table=table, file=csv_path.name, rows=rows)
        settle_time_zones(con, loaded, logger)
    return loaded


# ---------------------------------------------------------------------------
# Times that carry a time zone
# ---------------------------------------------------------------------------
# '2013-02-09T01:00:00Z' is the evening of 8 February in New York. DuckDB shows such a time in the time zone of
# the computer it runs on, so the same file gave other days on another laptop. Each one is turned into a plain
# time once, here, and every later step reads the same date.

# Tried in this order, so the best-known name wins where several zones have the same clock.
USUAL_ZONES = ["UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "America/Sao_Paulo",
               "Europe/London", "Europe/Paris", "Europe/Athens", "Asia/Dubai", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo",
               "Australia/Sydney"]
ZONE_SAMPLE = 5000
ZONE_MATCH = 0.99


def local_zone(con, table: str, columns: dict[str, str]) -> str:
    """
    The time zone in which a time agrees with the table's own year, month and day columns, or '' if there are no such
    columns or no zone fits. The file then says itself what the local date was.
    """
    names = {c.lower(): c for c in columns}
    parts = [names.get(p) for p in ("year", "month", "day")]
    if not all(parts):
        return ""
    year, month, day = (f'TRY_CAST("{p}" AS INTEGER)' for p in parts)
    zones = USUAL_ZONES + [z for (z,) in con.execute("SELECT name FROM pg_timezone_names() WHERE name LIKE '%/%' "
                                                     "AND name NOT LIKE 'Etc/%' ORDER BY 1").fetchall() if z not in USUAL_ZONES]
    for column in [c for c, kind in columns.items() if kind == "TIMESTAMP WITH TIME ZONE"]:
        con.execute(f'CREATE OR REPLACE TEMP TABLE zone_sample AS SELECT "{column}" AS moment, {year} AS y, {month} AS m, {day} AS d '
                    f'FROM {table} WHERE "{column}" IS NOT NULL AND {day} IS NOT NULL USING SAMPLE reservoir({ZONE_SAMPLE} ROWS) '
                    "REPEATABLE (1)")
        for zone in zones:
            fits, rows = con.execute(
                "SELECT COUNT(*) FILTER (YEAR(t) = y AND MONTH(t) = m AND DAY(t) = d), COUNT(*) "
                f"FROM (SELECT moment AT TIME ZONE '{zone}' AS t, y, m, d FROM zone_sample)").fetchone()
            if rows and fits >= ZONE_MATCH * rows:
                return zone
    return ""


def settle_time_zones(con, tables: list[str], logger=None) -> None:
    """Turn every time that carries a time zone into a plain one: in the zone the data itself uses, otherwise in UTC."""
    kinds = {t: {name: kind for name, kind, *_ in con.execute(f"DESCRIBE {t}").fetchall()} for t in tables}
    zoned = {t: [c for c, kind in columns.items() if kind == "TIMESTAMP WITH TIME ZONE"] for t, columns in kinds.items()}
    if not any(zoned.values()):
        return
    found = next((zone for t in tables if zoned[t] and (zone := local_zone(con, t, kinds[t]))), "")
    zone = found or TIME_ZONE   # one for the whole dataset, so times in two tables can be compared
    note = f"Shown in the time zone {zone}" + (", which fits the date columns in the same file." if found else ".")
    for t in tables:
        for c in zoned[t]:
            con.execute(f"ALTER TABLE {t} ALTER \"{c}\" TYPE TIMESTAMP USING \"{c}\" AT TIME ZONE '{zone}'")
            con.execute(f"COMMENT ON COLUMN {t}.\"{c}\" IS '{note}'")
    if logger:
        logger.log("time_zone_settled", zone=zone, from_the_data=bool(found), columns={t: c for t, c in zoned.items() if c})


def profile_table(con: duckdb.DuckDBPyConnection, table: str) -> TableProfile:
    """Build a TableProfile: row count, and per column the type, nulls, distinct values, min, max, samples."""
    row_count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    columns = con.execute(f"DESCRIBE {table}").fetchall()  # one row per column: (name, type, ...)

    notes = dict(con.execute("SELECT column_name, comment FROM duckdb_columns() WHERE table_name = ? AND comment IS NOT NULL",
                             [table]).fetchall())
    profiles = []
    for column_name, data_type, *_ in columns:
        col = f'"{column_name}"'  # double quotes let SQL handle any column name safely
        null_count, distinct_count = con.execute(
            f"SELECT COUNT(*) - COUNT({col}), COUNT(DISTINCT {col}) FROM {table}"
        ).fetchone()

        # Min and max only make sense for numbers and dates, not free text.
        min_value = max_value = None
        if is_numeric_type(data_type) or is_date_type(data_type):
            min_value, max_value = con.execute(f"SELECT MIN({col}), MAX({col}) FROM {table}").fetchone()

        samples = [
            row[0]
            for row in con.execute(
                f"SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL LIMIT {config.PROFILE_SAMPLE_VALUES}"
            ).fetchall()
        ]

        profiles.append(
            ColumnProfile(
                name=column_name,
                data_type=data_type,
                null_count=null_count,
                null_pct=round(100 * null_count / row_count, 2) if row_count else 0.0,
                distinct_count=distinct_count,
                min_value=min_value,
                max_value=max_value,
                sample_values=samples,
                note=notes.get(column_name, ""),
            )
        )
    return TableProfile(table_name=table, row_count=row_count, columns=profiles)


def profile_all(db_path: Path | None = None) -> list[TableProfile]:
    """
    Profile every raw table in the database, using a read-only connection.
    Tables made by cleaning (clean_...) are skipped: they are outputs, not inputs.
    """
    with get_reader(db_path) as con:
        tables = [row[0] for row in con.execute("SHOW TABLES").fetchall()]
        return [profile_table(con, t) for t in tables if not t.startswith(config.CLEAN_TABLE_PREFIX)]


# Small helpers to recognise column types by name.
NUMERIC_TYPES = (
    "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "DOUBLE", "FLOAT", "REAL", "DECIMAL",
    "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
)


def is_numeric_type(data_type: str) -> bool:
    return data_type.upper().startswith(NUMERIC_TYPES)


def is_date_type(data_type: str) -> bool:
    return data_type.upper().startswith(("DATE", "TIMESTAMP"))
