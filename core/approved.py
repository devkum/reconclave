"""
core/approved.py: remembers what you approved, so the same question can be asked again in the same way. No AI here.

Claude's plan for a question is a little different every time, and so is its semantic layer. That is fine while you
explore, and a nuisance for a number you report every month. So what you approve at checkpoints 1 and 3 is kept in
runs/_approved/, one file per dataset layout (its tables, columns and types). Load the same kind of files again, and the
app offers your definitions and your plan instead of asking Claude for new ones.

  - The numbers are never kept. Every query runs again on the data you load.
  - A plan is only offered with the definitions it was approved with, because "revenue" in it means those.
  - What was approved automatically (the evals, run_demo.py) is not kept: nobody looked at it.

Analogy: the saved query behind a monthly report. The figures change every month, the way they are counted doesn't.
"""

import hashlib
import json
import re
from pathlib import Path

from pydantic import ValidationError

import config
from schemas.analysis import AnalysisPlan
from schemas.context import DatasetContext, TableProfile


def layout(profiles: list[TableProfile]) -> str:
    """A short code for a dataset's tables, columns and types. The rows don't count: next month's file has the same code."""
    shape = sorted((p.table_name, sorted((c.name, c.data_type) for c in p.columns)) for p in profiles)
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()[:16]


def _file(profiles: list[TableProfile]) -> Path:
    return Path(config.RUNS_DIR) / "_approved" / f"{layout(profiles)}.json"


def _read(profiles: list[TableProfile]) -> dict:
    try:
        return json.loads(_file(profiles).read_text(encoding="utf-8"))
    except (OSError, ValueError):   # nothing saved yet, or the file is damaged: then there is nothing to offer
        return {}


def _write(profiles: list[TableProfile], saved: dict) -> None:
    path = _file(profiles)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, indent=1, ensure_ascii=False), encoding="utf-8")


def _code(context: DatasetContext) -> str:
    return hashlib.sha256(context.model_dump_json().encode()).hexdigest()[:16]


def _same(question: str) -> str:
    """Capitals, spaces and the last question mark make no difference."""
    return re.sub(r"\s+", " ", question).strip().rstrip("?.! ").lower()


def save_definitions(profiles: list[TableProfile], context: DatasetContext) -> None:
    _write(profiles, {"plans": {}, **_read(profiles), "definitions": context.model_dump(mode="json")})


def saved_definitions(profiles: list[TableProfile]) -> DatasetContext | None:
    try:
        return DatasetContext.model_validate(_read(profiles)["definitions"])
    except (KeyError, ValidationError):   # nothing saved, or saved by an older version of the app
        return None


def save_plan(profiles: list[TableProfile], context: DatasetContext, question: str, plan: AnalysisPlan) -> None:
    saved = _read(profiles)
    plans = saved.setdefault("plans", {})
    plans[_same(question)] = {"question": question, "definitions": _code(context), "plan": plan.model_dump(mode="json")}
    _write(profiles, saved)


def saved_plan(profiles: list[TableProfile], context: DatasetContext, question: str) -> AnalysisPlan | None:
    """The plan you approved for this question, if it was approved with the definitions in use now."""
    found = _read(profiles).get("plans", {}).get(_same(question))
    if not found or found["definitions"] != _code(context):
        return None
    try:
        return AnalysisPlan.model_validate(found["plan"])
    except ValidationError:
        return None
