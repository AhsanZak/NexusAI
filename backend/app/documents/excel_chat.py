"""Answer questions about a stored workbook with PandasAI, over every row of every worksheet."""

import ast
import builtins
import os
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

os.environ.setdefault("SCARF_NO_ANALYTICS", "true")

import duckdb  # noqa: E402
import pandas as pd  # noqa: E402
import pandasai as pai  # noqa: E402
import pandasai.agent.state as agent_state  # noqa: E402
from litellm import completion  # noqa: E402
from pandasai.agent import Agent  # noqa: E402
from pandasai.core.code_execution.code_executor import CodeExecutor  # noqa: E402
from pandasai.core.response import DataFrameResponse, ErrorResponse  # noqa: E402
from pandasai.query_builders.sql_parser import SQLParser  # noqa: E402
from pandasai_litellm.litellm import LiteLLM  # noqa: E402

from app.documents.excel_book import WorkbookData  # noqa: E402

agent_state.DEFAULT_CHART_DIRECTORY = os.path.join(tempfile.gettempdir(), "nexusai_pandasai")

CONTEXT_TOKENS = 16384
MAX_RETRIES = 3
MEMORY_TURNS = 6
MEMORY_CHARS = 1500

_ALLOWED_MODULES = {
    "pandas",
    "numpy",
    "math",
    "datetime",
    "re",
    "statistics",
    "collections",
    "itertools",
    "decimal",
}
_BUILTINS = (
    "abs all any bool dict divmod enumerate filter float int isinstance len list map max min "
    "pow print range repr reversed round set slice sorted str sum tuple zip "
    "Exception ValueError KeyError TypeError IndexError ZeroDivisionError StopIteration"
).split()
_BLOCKED_NAMES = {
    "open",
    "exec",
    "eval",
    "compile",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "input",
    "breakpoint",
    "type",
    "plt",
}
_BLOCKED_ATTRIBUTES = {
    "io",
    "os",
    "sys",
    "testing",
    "ctypeslib",
    "f2py",
    "system",
    "popen",
    "open",
    "eval",
    "show",
    "savefig",
    "save",
    "savez",
    "savez_compressed",
    "savetxt",
    "load",
    "loadtxt",
    "genfromtxt",
    "fromfile",
    "fromregex",
    "tofile",
    "memmap",
    "DataSource",
    "to_csv",
    "to_excel",
    "to_parquet",
    "to_pickle",
    "to_sql",
    "to_hdf",
    "to_feather",
    "to_orc",
    "to_clipboard",
    "to_json",
    "to_xml",
    "to_stata",
    "to_html",
    "to_latex",
    "to_markdown",
    "to_gbq",
}


class CodeBlocked(Exception):
    """The generated code reaches outside the worksheet frames."""


@dataclass
class WorkbookAnswer:
    ok: bool
    kind: str = "error"
    text: str = ""
    table: str = ""
    code: str = ""
    rows: int | None = None
    error: str | None = None
    sheets: dict[str, int] = field(default_factory=dict)
    tables: dict[str, str] = field(default_factory=dict)
    unread: list[str] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)


def check_generated_code(code: str) -> None:
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _allow_module(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level or node.module is None:
                raise CodeBlocked("Relative imports are not allowed.")
            _allow_module(node.module)
        elif isinstance(node, ast.Name):
            if node.id in _BLOCKED_NAMES or node.id.startswith("__"):
                raise CodeBlocked(f"'{node.id}' is not available. Use only the worksheet frames.")
        elif isinstance(node, ast.Attribute):
            if (
                node.attr.startswith("_")
                or node.attr.startswith("read_")
                or node.attr in _BLOCKED_ATTRIBUTES
            ):
                raise CodeBlocked(f"'.{node.attr}' is not allowed. Read only the worksheet frames.")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value:
            raise CodeBlocked("Strings with double underscores are not allowed.")


_RESULT_TYPES = {"number", "string", "dataframe", "plot"}


def result_with_known_type(result: Any) -> Any:
    """A result labelled with a type PandasAI does not know is typed from its value instead."""
    if not isinstance(result, dict) or "value" not in result:
        return result
    if result.get("type") in _RESULT_TYPES:
        return result
    value = result["value"]
    if isinstance(value, str):
        return {"type": "string", "value": value}
    if isinstance(value, pd.DataFrame | pd.Series):
        return {"type": "dataframe", "value": value}
    if isinstance(value, int | float) or hasattr(value, "item"):
        return {"type": "number", "value": value}
    return result


def _allow_module(name: str) -> None:
    parts = name.split(".")
    if parts[0] not in _ALLOWED_MODULES or any(part in _BLOCKED_ATTRIBUTES for part in parts):
        raise CodeBlocked(f"Importing '{name}' is not allowed.")


def _guarded_import(
    name: str, globals_: Any = None, locals_: Any = None, fromlist: Any = (), level: int = 0
) -> Any:  # noqa: E501
    _allow_module(name)
    return builtins.__import__(name, globals_, locals_, fromlist, level)


def _safe_builtins() -> dict[str, Any]:
    safe = {name: getattr(builtins, name) for name in _BUILTINS}
    safe["__import__"] = _guarded_import
    return safe


class ChatLiteLLM(LiteLLM):
    """LiteLLM that also sends the business rules and the earlier turns as chat messages."""

    def call(self, instruction: Any, context: Any = None) -> str:
        memory = context.memory if context is not None else None
        messages: list[dict[str, str]] = []
        if memory is not None and memory.agent_description:
            messages.append({"role": "system", "content": memory.agent_description})
        if memory is not None:
            for turn in memory.to_json()[:-1]:
                messages.append({"role": turn["role"], "content": turn["message"]})
        messages.append({"role": "user", "content": instruction.to_string()})
        reply = completion(model=self.model, messages=messages, **self.params)
        return reply.choices[0].message.content


class WorkbookAgent(Agent):
    """A PandasAI agent that runs generated code with no file, process or network access."""

    def __init__(
        self, *args: Any, on_step: Callable[[dict[str, Any]], None] | None = None, **kwargs: Any
    ):
        super().__init__(*args, **kwargs)
        self.steps: list[dict[str, Any]] = []
        self._on_step = on_step
        self._attempt = 0
        self._mark = time.monotonic()

    def _report(self, step: dict[str, Any]) -> None:
        now = time.monotonic()
        step["duration_ms"] = int((now - self._mark) * 1000)
        self._mark = now
        self.steps.append(step)
        if self._on_step is not None:
            self._on_step(step)

    def execute_code(self, code: str) -> dict:
        self._attempt += 1
        attempt = self._attempt
        try:
            check_generated_code(code)
            executor = CodeExecutor(self._state.config)
            environment = executor.environment
            environment.pop("plt", None)
            environment["__builtins__"] = _safe_builtins()
            environment["execute_sql_query"] = self._execute_sql_query
            result = result_with_known_type(executor.execute_and_return_result(code))
        except Exception as exc:
            lines = str(exc).strip().splitlines()
            self._report(
                {
                    "title": f"Generated code, attempt {attempt}, was rejected",
                    "detail": (lines[-1] if lines else type(exc).__name__)[:300],
                    "status": "failed",
                    "code": code,
                    "language": "python",
                }
            )
            raise
        self._report(
            {
                "title": f"Generated code, attempt {attempt}, ran",
                "detail": "The code used only the worksheet frames.",
                "status": "done",
                "code": code,
                "language": "python",
            }
        )
        return result

    def _execute_sql_query(self, query: str) -> pd.DataFrame:
        connection = duckdb.connect(
            config={"enable_external_access": False, "lock_configuration": True}
        )
        try:
            for frame in self._state.dfs:
                connection.register(frame.schema.name, frame)
            statement = SQLParser.replace_table_and_column_names(query, {})
            statement = SQLParser.transpile_sql_dialect(statement, to_dialect="duckdb")
            result = connection.sql(statement).df()
        except Exception as exc:
            lines = str(exc).strip().splitlines()
            self._report(
                {
                    "title": "A SQL query over the worksheets failed",
                    "detail": (lines[0] if lines else type(exc).__name__)[:300],
                    "status": "failed",
                    "code": query,
                    "language": "sql",
                }
            )
            raise
        finally:
            connection.close()
        self._report(
            {
                "title": "SQL query over the worksheets ran",
                "detail": f"{len(result):,} row{'s' if len(result) != 1 else ''} returned.",
                "status": "done",
                "code": statement,
                "language": "sql",
            }
        )
        return result


def table_name(sheet: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", sheet.lower()).strip("_") or "sheet"
    if not base[0].isalpha():
        base = f"sheet_{base}"
    name, number = base, 1
    while name in used:
        number += 1
        name = f"{base}_{number}"
    used.add(name)
    return name


def comparable(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep every value. A column that mixes types is held as text so SQL can read it."""
    result = frame.copy()
    for name in result.columns:
        series = result[name]
        if series.dtype != object:
            continue
        if len({_kind(value) for value in series.tolist() if not _blank(value)}) > 1:
            result[name] = series.map(lambda value: value if _blank(value) else str(value))
    return result


def _blank(value: Any) -> bool:
    return value is None or value is pd.NaT or (isinstance(value, float) and value != value)


def _kind(value: Any) -> str:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return "number"
    return type(value).__name__


def _readable_sheets(book: WorkbookData) -> tuple[list[tuple[Any, str]], list[str]]:
    """Each worksheet with rows and its SQL table name, then the worksheets that failed to read."""
    ready: list[tuple[Any, str]] = []
    unread: list[str] = []
    used: set[str] = set()
    for sheet in book.sheets:
        if sheet.error is not None:
            unread.append(sheet.name)
            continue
        if sheet.frame.empty:
            continue
        ready.append((sheet, table_name(sheet.name, used)))
    return ready, unread


def describe_tables(book: WorkbookData) -> tuple[list[dict[str, Any]], list[str]]:
    """The tables the calculation engine reads: worksheet, SQL name, rows and column types."""
    ready, unread = _readable_sheets(book)
    tables: list[dict[str, Any]] = []
    for sheet, name in ready:
        frame = comparable(sheet.frame)
        columns = [{"name": str(column), "dtype": str(frame[column].dtype)} for column in frame]
        tables.append({"sheet": sheet.name, "table": name, "rows": len(frame), "columns": columns})
    return tables, unread


def workbook_tables(
    book: WorkbookData,
) -> tuple[list[Any], dict[str, str], dict[str, int], list[str]]:
    """One frame per readable worksheet, its SQL name, its row count, and unreadable sheets."""
    frames: list[Any] = []
    names: dict[str, str] = {}
    counts: dict[str, int] = {}
    ready, unread = _readable_sheets(book)
    for sheet, name in ready:
        frame = pai.DataFrame(comparable(sheet.frame))
        frame.schema.name = name
        frame.schema.description = (
            f"Worksheet '{sheet.name}' of workbook '{book.filename}', {len(sheet.frame)} rows."
        )
        frames.append(frame)
        names[sheet.name] = name
        counts[sheet.name] = len(sheet.frame)
    return frames, names, counts, unread


def ask_workbook(
    book: WorkbookData,
    question: str,
    prior: list[dict[str, str]] | None,
    *,
    base_url: str,
    model: str,
    timeout: int,
    rules: list[str] | None = None,
    notes: list[str] | None = None,
    on_step: Callable[[dict[str, Any]], None] | None = None,
) -> WorkbookAnswer:
    frames, names, counts, unread = workbook_tables(book)
    base = {"sheets": counts, "tables": names, "unread": unread}
    if not frames:
        return WorkbookAnswer(False, error="The workbook has no rows.", **base)
    llm = ChatLiteLLM(
        model=f"ollama/{model}",
        api_base=base_url,
        temperature=0,
        timeout=timeout,
        num_ctx=CONTEXT_TOKENS,
    )
    sections = []
    if rules:
        sections.append("Confirmed business rules for this workbook:\n" + "\n".join(rules))
    if notes:
        sections.append(
            "Notes from the workbook owner. Use these formulas, definitions and background "
            "whenever the question needs them:\n" + "\n".join(notes)
        )
    agent = WorkbookAgent(
        frames,
        config={"llm": llm, "save_logs": False, "max_retries": MAX_RETRIES},
        description="\n\n".join(sections) or None,
        on_step=on_step,
    )
    loaded = "; ".join(
        f"{sheet} as {names[sheet]} ({rows:,} rows)" for sheet, rows in counts.items()
    )
    if unread:
        loaded += f". Could not be read: {', '.join(unread)}"
    agent._report(
        {
            "title": "Worksheets loaded as tables",
            "detail": loaded,
            "status": "done" if not unread else "failed",
            "code": None,
            "language": None,
        }
    )
    for turn in (prior or [])[-MEMORY_TURNS:]:
        agent.add_message(turn["content"][:MEMORY_CHARS], is_user=turn["role"] == "user")
    try:
        response = agent.follow_up(question)
    except Exception as exc:
        code = agent.last_generated_code or ""
        return WorkbookAnswer(
            False,
            code=code,
            error=f"{type(exc).__name__}: {exc}"[:500],
            steps=agent.steps,
            **base,
        )
    code = agent.last_generated_code or ""
    if isinstance(response, ErrorResponse):
        lines = (response.error or "").strip().splitlines()
        detail = lines[-1] if lines else "The generated code did not run."
        return WorkbookAnswer(False, code=code, error=detail[:500], steps=agent.steps, **base)
    if isinstance(response, DataFrameResponse):
        frame = response.value
        if isinstance(frame, pd.Series):
            frame = frame.to_frame()
        return WorkbookAnswer(
            True,
            "table",
            table=markdown_table(frame),
            code=code,
            rows=len(frame),
            steps=agent.steps,
            **base,
        )
    value = response.value
    if isinstance(value, str):
        return WorkbookAnswer(True, "string", text=value, code=code, steps=agent.steps, **base)
    return WorkbookAnswer(
        True, "number", text=number_text(value), code=code, steps=agent.steps, **base
    )


def number_text(value: Any) -> str:
    """A calculated figure with separators. Whole numbers stay whole."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int) or float(value).is_integer():
        return f"{int(value):,}"
    return format(Decimal(repr(round(float(value), 6))).normalize(), ",f")


def markdown_table(frame: pd.DataFrame) -> str:
    """Every row of the result, with the cell values as they are."""
    header = [_cell(name) for name in frame.columns]
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
    for row in frame.itertuples(index=False):
        lines.append("| " + " | ".join(_cell(value) for value in row) + " |")
    return "\n".join(lines)


def _cell(value: Any) -> str:
    if _blank(value):
        return ""
    if isinstance(value, pd.Timestamp):
        return value.date().isoformat() if value == value.normalize() else value.isoformat()
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(Decimal(repr(round(value, 6))).normalize(), "f")
    return str(value).replace("|", "\\|").replace("\n", " ")
