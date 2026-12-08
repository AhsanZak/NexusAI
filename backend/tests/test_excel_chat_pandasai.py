"""Excel chat runs PandasAI over every row, and the code it writes cannot leave the sheets."""

import asyncio
import uuid
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from openpyxl import Workbook
from pandasai.llm.base import LLM

from app.documents import excel_chat
from app.documents.excel_book import read_workbook
from app.documents.excel_chat import (
    CodeBlocked,
    WorkbookAgent,
    ask_workbook,
    check_generated_code,
    comparable,
    markdown_table,
    number_text,
    table_name,
    workbook_tables,
)
from app.models.upload import UploadedDocument
from app.services import library
from app.services.answer_steps import StepLog
from app.services.excel_notes import NoteSelection

ORDERS = [
    ("O-1", "C-1", 10.5, "Delivered"),
    ("O-2", "C-2", 20, "Returned"),
    ("O-3", "C-1", 30, "Delivered"),
    ("O-4", "C-3", None, "Delivered"),
    ("O-5", "C-3", 0, "Delivered"),
]
CUSTOMERS = [("C-1", "Gold"), ("C-2", "Silver"), ("C-3", "Gold"), ("C-3", "Gold")]


def _workbook(hidden: bool = False) -> bytes:
    book = Workbook()
    orders = book.active
    orders.title = "Customer Orders"
    orders.append(["Status", "Amount", "Customer ID", "Order ID"])
    for order_id, customer, amount, status in ORDERS:
        orders.append([status, amount, customer, order_id])
    customers = book.create_sheet("Customers")
    customers.append(["Tier", "Customer ID"])
    for customer, tier in CUSTOMERS:
        customers.append([tier, customer])
    notes = book.create_sheet("Notes")
    notes.append(["Mixed", "Tag"])
    for value, tag in ((1, "a"), ("n/a", "b"), (3, "c"), (None, "d")):
        notes.append([value, tag])
    if hidden:
        book.create_sheet("Archive").sheet_state = "hidden"
        book["Archive"].append(["Code"])
        book["Archive"].append(["X"])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def _book(hidden: bool = False):
    return read_workbook("orders.xlsx", _workbook(hidden))


class ScriptedLLM(LLM):
    def __init__(self, replies: list[str]) -> None:
        super().__init__()
        self.replies = list(replies)
        self.prompts: list[str] = []

    @property
    def type(self) -> str:
        return "scripted"

    def call(self, instruction: Any, context: Any = None) -> str:
        self.prompts.append(instruction.to_string())
        return f"```python\n{self.replies.pop(0)}\n```"


def _ask(
    monkeypatch, replies: list[str], question: str = "q", prior=None, rules=None, on_step=None
):
    llm = ScriptedLLM(replies)
    monkeypatch.setattr(excel_chat, "ChatLiteLLM", lambda **_: llm)
    answer = ask_workbook(
        _book(),
        question,
        prior,
        base_url="http://x",
        model="m",
        timeout=5,
        rules=rules,
        on_step=on_step,
    )
    return answer, llm


_ESCAPE = (
    "import os\n"
    "df = execute_sql_query('select 1 as n')\n"
    "result = {'type': 'string', 'value': os.getcwd()}"
)


def _sql(query: str, kind: str, value: str) -> str:
    return (
        f'sql_query = """{query}"""\n'
        "df = execute_sql_query(sql_query)\n"
        f"result = {{'type': '{kind}', 'value': {value}}}"
    )


@pytest.mark.parametrize(
    "code",
    [
        "import os\nresult = os.listdir('/')",
        "from os import path",
        "import subprocess",
        "import pandas.io.common",
        "open('/etc/passwd').read()",
        "exec('1')",
        "eval('1')",
        "x = getattr(pd, 'read_csv')",
        "pd.read_csv('/etc/passwd')",
        "pd.read_excel('x.xlsx')",
        "dfs[0].to_csv('/tmp/x.csv')",
        "dfs[0].to_pickle('/tmp/x')",
        "np.load('x.npy')",
        "np.save('x', [1])",
        "().__class__.__bases__",
        "dfs[0].__dict__",
        "'{0.__class__}'.format(1)",
        "plt.plot([1])",
        "type(1)",
        "__import__('os')",
        "globals()",
    ],
)
def test_generated_code_that_reaches_outside_the_sheets_is_blocked(code: str) -> None:
    with pytest.raises(CodeBlocked):
        check_generated_code(code)


def test_ordinary_pandas_code_is_allowed() -> None:
    check_generated_code(
        "import pandas as pd\nimport numpy as np\nfrom datetime import date\n"
        "df = execute_sql_query('select 1 as a')\n"
        "df['b'] = np.where(df['a'] > 0, 'x', 'y')\n"
        "result = {'type': 'dataframe', 'value': df.groupby('b').sum().reset_index()}"
    )


def test_a_bypassed_check_still_cannot_import_or_open(monkeypatch) -> None:
    namespace = {"__builtins__": excel_chat._safe_builtins()}
    with pytest.raises(CodeBlocked):
        exec("import os", namespace)
    with pytest.raises(NameError):
        exec("open('/etc/passwd')", namespace)
    exec("import pandas as pd\nvalue = len(pd.DataFrame({'a': [1, 2]}))", namespace)
    assert namespace["value"] == 2


def test_sql_cannot_read_files_attach_databases_or_reach_other_tables() -> None:
    frames, _, _, _ = workbook_tables(_book())
    agent = WorkbookAgent(frames, config={"llm": ScriptedLLM([]), "save_logs": False})
    assert (
        int(agent._execute_sql_query("select count(*) as n from customer_orders").iloc[0, 0]) == 5
    )
    for statement in (
        "select * from read_csv('/etc/passwd')",
        "copy customer_orders to '/tmp/leak.csv'",
        "attach '/tmp/leak.db'",
        "set enable_external_access=true",
        "select * from some_other_documents_table",
    ):
        with pytest.raises(Exception):  # noqa: B017
            agent._execute_sql_query(statement)


def test_every_readable_sheet_becomes_a_table_with_every_row() -> None:
    frames, names, counts, unread = workbook_tables(_book(hidden=True))
    assert names == {
        "Customer Orders": "customer_orders",
        "Customers": "customers",
        "Notes": "notes",
        "Archive": "archive",
    }
    assert counts == {"Customer Orders": 5, "Customers": 4, "Notes": 4, "Archive": 1}
    assert unread == []
    assert [len(frame) for frame in frames] == [5, 4, 4, 1]


def test_table_names_are_safe_and_unique() -> None:
    used: set[str] = set()
    assert table_name("Q1 Sales!", used) == "q1_sales"
    assert table_name("q1 sales", used) == "q1_sales_2"
    assert table_name("2025", used) == "sheet_2025"
    assert table_name("###", used) == "sheet"


def test_a_failed_sheet_is_reported_and_not_dropped_silently() -> None:
    book = _book()
    book.sheets[1].error = "corrupt"
    _, names, counts, unread = workbook_tables(book)
    assert unread == ["Customers"]
    assert "Customers" not in names and "Customers" not in counts


def test_a_mixed_column_keeps_every_value_and_missing_stays_missing() -> None:
    notes = _book().frame("Notes")
    result = comparable(notes)
    assert [None if pd.isna(v) else v for v in result["Mixed"].tolist()] == ["1", "n/a", "3", None]
    orders = comparable(_book().frame("Customer Orders"))
    amounts = orders["Amount"].tolist()
    assert pd.isna(amounts[3]) and amounts[4] == 0


def test_a_number_result_is_calculated_over_every_row(monkeypatch) -> None:
    code = _sql(
        'SELECT SUM(o."Amount") AS total FROM customer_orders o '
        'JOIN (SELECT DISTINCT "Customer ID", "Tier" FROM customers) c '
        'ON o."Customer ID" = c."Customer ID" '
        "WHERE o.\"Status\" = 'Delivered' AND c.\"Tier\" = 'Gold'",
        "number",
        "float(df['total'].iloc[0])",
    )
    answer, llm = _ask(monkeypatch, [code], "Delivered Gold total?")
    expected = sum(
        a for _, c, a, s in ORDERS if s == "Delivered" and a is not None and c in ("C-1", "C-3")
    )
    assert answer.ok and answer.kind == "number"
    assert answer.text == number_text(expected) == "40.5"
    assert answer.sheets == {"Customer Orders": 5, "Customers": 4, "Notes": 4}
    assert "customer_orders" in llm.prompts[0] and "Customer Orders" in llm.prompts[0]


@pytest.mark.parametrize(
    ("label", "value", "kind", "text"),
    [
        ("int", "int(df['n'].iloc[0])", "number", "5"),
        ("str", "str(df['n'].iloc[0])", "string", "5"),
    ],
)
def test_a_result_with_an_unknown_type_label_is_typed_from_its_value(
    monkeypatch, label: str, value: str, kind: str, text: str
) -> None:
    code = _sql("SELECT COUNT(*) AS n FROM customer_orders", label, value)
    answer, llm = _ask(monkeypatch, [code])
    assert answer.ok and answer.kind == kind and answer.text == text
    assert len(llm.prompts) == 1


def test_a_label_that_contradicts_its_value_is_still_rejected(monkeypatch) -> None:
    code = _sql("SELECT COUNT(*) AS n FROM customer_orders", "number", "'five'")
    answer, _ = _ask(monkeypatch, [code] * 6)
    assert answer.ok is False and answer.text == ""


def test_a_table_result_lists_every_matching_row(monkeypatch) -> None:
    code = _sql(
        'SELECT "Order ID", "Amount" FROM customer_orders '
        "WHERE \"Status\" = 'Delivered' ORDER BY 1",
        "dataframe",
        "df",
    )
    answer, _ = _ask(monkeypatch, [code])
    assert answer.ok and answer.kind == "table" and answer.rows == 4
    lines = answer.table.splitlines()
    assert lines[0] == "| Order ID | Amount |"
    assert lines[2:] == ["| O-1 | 10.5 |", "| O-3 | 30 |", "| O-4 |  |", "| O-5 | 0 |"]


def test_no_matching_row_is_an_empty_table_and_not_a_failure(monkeypatch) -> None:
    code = _sql(
        'SELECT "Order ID" FROM customer_orders WHERE "Status" = \'Lost\'', "dataframe", "df"
    )
    answer, _ = _ask(monkeypatch, [code])
    assert answer.ok and answer.rows == 0


def test_blocked_code_is_sent_back_to_the_model_and_the_corrected_code_runs(monkeypatch) -> None:
    evil = _ESCAPE
    good = _sql("SELECT COUNT(*) AS n FROM customer_orders", "number", "int(df['n'].iloc[0])")
    answer, llm = _ask(monkeypatch, [evil, good])
    assert answer.ok and answer.text == "5"
    assert len(llm.prompts) == 2
    assert "Importing 'os' is not allowed" in llm.prompts[1]


def test_code_that_never_becomes_safe_fails_without_a_made_up_result(monkeypatch) -> None:
    evil = _ESCAPE
    answer, _ = _ask(monkeypatch, [evil] * 6)
    assert answer.ok is False and answer.text == "" and answer.table == ""
    assert answer.error


def test_the_earlier_turns_and_confirmed_rules_reach_the_model_as_chat_messages(
    monkeypatch,
) -> None:
    code = _sql("SELECT COUNT(*) AS n FROM customer_orders", "number", "int(df['n'].iloc[0])")
    sent: list[list[dict[str, str]]] = []

    def completion(model: str, messages: list[dict[str, str]], **params: Any) -> Any:
        sent.append(messages)
        reply = SimpleNamespace(content=f"```python\n{code}\n```")
        return SimpleNamespace(choices=[SimpleNamespace(message=reply)])

    monkeypatch.setattr(excel_chat, "completion", completion)
    prior = [
        {"role": "user", "content": "How many Delivered orders are there?"},
        {"role": "assistant", "content": "There are 4 Delivered orders."},
    ]
    answer = ask_workbook(
        _book(),
        "and returned?",
        prior,
        base_url="http://x",
        model="m",
        timeout=5,
        rules=["Customer Orders.Amount: net of tax"],
    )
    assert answer.ok and answer.text == "5"
    assert len(sent) == 1
    messages = sent[0]
    assert "Generate python code and return full updated code" in messages[-1]["content"]
    assert messages[0]["role"] == "system" and "net of tax" in messages[0]["content"]
    assert [m["content"] for m in messages[1:3]] == [
        "How many Delivered orders are there?",
        "There are 4 Delivered orders.",
    ]
    assert messages[-1]["role"] == "user" and "and returned?" in messages[-1]["content"]
    assert "customer_orders" in messages[-1]["content"]


def test_a_workbook_without_rows_is_refused_not_answered(monkeypatch) -> None:
    book = _book()
    for sheet in book.sheets:
        sheet.frame = sheet.frame.iloc[0:0]
    monkeypatch.setattr(excel_chat, "ChatLiteLLM", lambda **_: ScriptedLLM([]))
    answer = ask_workbook(book, "q", None, base_url="http://x", model="m", timeout=5)
    assert answer.ok is False and answer.error == "The workbook has no rows."


def test_figures_and_cells_keep_their_values() -> None:
    assert number_text(40.5) == "40.5"
    assert number_text(1234567.0) == "1,234,567"
    assert number_text(42693961.76) == "42,693,961.76"
    assert number_text(0) == "0"
    assert number_text(0.30000000000000004) == "0.3"
    frame = pd.DataFrame(
        {"a": ["x|y", None], "b": [2026.0, 1.25], "c": [pd.Timestamp("2026-03-01"), pd.NaT]}
    )
    lines = markdown_table(frame).splitlines()
    assert lines[2] == "| x\\|y | 2026 | 2026-03-01 |"
    assert lines[3] == "|  | 1.25 |  |"


def _document() -> UploadedDocument:
    return UploadedDocument(
        id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        filename="orders.xlsx",
        space="excel",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        storage_name="orders.xlsx",
        extracted_text="workbook",
        extractor="excel",
        embedding_kind="bge-m3",
        created_at=datetime.now(),
    )


def _route(monkeypatch, intent_name: str, needs: bool):
    document = _document()
    seen: list[str] = []

    async def allowed(user, document_id):
        return None

    async def get(document_id):
        return document

    async def ready(doc):
        return None

    async def workbook(doc, question, prior, chat, conversation_id, trail):
        seen.append("pandasai")
        return "pandasai"

    async def chunks(doc, settings):
        seen.append("chunks")
        raise RuntimeError("stop before the model")

    monkeypatch.setattr(library, "ensure_can_view", allowed)
    monkeypatch.setattr(library, "get_document", get)
    monkeypatch.setattr(library, "_excel_unready", ready)
    monkeypatch.setattr(library, "_excel_answer", workbook)
    monkeypatch.setattr(library, "_current_chunks", chunks)
    intent = SimpleNamespace(
        name=intent_name, label=intent_name, needs_documents=needs, instruction=""
    )
    try:
        result = asyncio.run(
            library.ask_document(
                SimpleNamespace(id=document.owner_id), document.id, "q", intent=intent
            )
        )
    except RuntimeError:
        result = None
    return seen, result


@pytest.mark.parametrize("name", ["lookup", "analytics", "record", "follow_up"])
def test_a_workbook_question_goes_to_pandasai(monkeypatch, name: str) -> None:
    seen, result = _route(monkeypatch, name, True)
    assert seen == ["pandasai"] and result == "pandasai"


@pytest.mark.parametrize("name", ["summary", "access", "clarify", "translate"])
def test_summaries_and_explanations_use_the_stored_passages(monkeypatch, name: str) -> None:
    seen, _ = _route(monkeypatch, name, True)
    assert seen == ["chunks"]


def test_a_general_question_in_a_workbook_chat_is_not_run_on_the_sheets(monkeypatch) -> None:
    seen, _ = _route(monkeypatch, "new_topic", False)
    assert seen == []


def test_a_figure_is_stated_only_when_the_model_kept_it_exact(monkeypatch) -> None:
    found = excel_chat.WorkbookAnswer(True, "number", text="40.5", code="select 1")

    def reply(text: str, status: str = "success"):
        async def complete(messages, **_):
            return SimpleNamespace(response_text=text, status=status, error_message=None)

        return complete

    chat = SimpleNamespace()
    monkeypatch.setattr(library, "complete", reply("Gold customers delivered 40.5 in total."))
    assert (
        asyncio.run(library._excel_text("q", found, chat))
        == "Gold customers delivered 40.5 in total."
    )
    monkeypatch.setattr(library, "complete", reply("Gold customers delivered 41 in total."))
    assert asyncio.run(library._excel_text("q", found, chat)) == "The result is 40.5."
    monkeypatch.setattr(library, "complete", reply("", "error"))
    assert asyncio.run(library._excel_text("q", found, chat)) == "The result is 40.5."


def test_an_empty_table_and_a_table_are_worded_from_the_result() -> None:
    chat = SimpleNamespace()
    none = excel_chat.WorkbookAnswer(True, "table", table="", rows=0)
    assert "No row" in asyncio.run(library._excel_text("q", none, chat))
    one = excel_chat.WorkbookAnswer(True, "table", table="| a |\n|---|\n| 1 |", rows=1)
    assert asyncio.run(library._excel_text("q", one, chat)).startswith("1 row match.")


def _stored_workbook(monkeypatch, tmp_path, answer: excel_chat.WorkbookAnswer):
    document = _document()
    (tmp_path / document.storage_name).write_bytes(_workbook())
    recorded: list[tuple[Any, ...]] = []

    async def knowledge(doc, data):
        return {
            "rules": [
                {
                    "sheet": "Customer Orders",
                    "column_name": "Amount",
                    "statement": "net of tax",
                    "confirmation_status": "confirmed",
                },
                {
                    "sheet": "Customer Orders",
                    "column_name": "Status",
                    "statement": "draft",
                    "confirmation_status": "proposed",
                },
            ]
        }

    async def record(*args: Any) -> None:
        recorded.append(args)

    seen: dict[str, Any] = {}

    def ask(book, question, prior, **kwargs):
        seen.update(kwargs, question=question, sheets=book.names())
        return answer

    from app.repositories import excel_knowledge

    async def no_notes(document_id, question):
        return NoteSelection()

    monkeypatch.setattr(library, "_upload_dir", lambda: tmp_path)
    monkeypatch.setattr(library, "ask_workbook", ask)
    monkeypatch.setattr(library, "select_notes", no_notes)
    monkeypatch.setattr(excel_knowledge, "ensure_knowledge", knowledge)
    monkeypatch.setattr(excel_knowledge, "record_execution", record)
    return document, recorded, seen


def _answer(document, conversation_id):
    async def run():
        return await library._excel_answer(
            document, "q", None, _chat_settings(), conversation_id, StepLog()
        )

    return asyncio.run(run())


def _chat_settings():
    return SimpleNamespace(
        ollama_base_url="http://ollama:11434", ollama_chat_model="the-model", llm_timeout_seconds=7
    )


def test_a_failed_calculation_shows_plain_wording_and_keeps_the_detail_in_the_audit(
    monkeypatch, tmp_path
) -> None:
    failed = excel_chat.WorkbookAnswer(
        False,
        error="InvalidOutputValueMismatch: Invalid output type: int",
        code="x = 1",
        sheets={"Customer Orders": 5},
        tables={"Customer Orders": "customer_orders"},
    )
    document, recorded, _ = _stored_workbook(monkeypatch, tmp_path, failed)
    reply = _answer(document, uuid.uuid4())
    assert reply.status == "error"
    assert reply.answer == reply.error_message
    assert "InvalidOutputValueMismatch" not in reply.answer
    assert recorded[0][-1] == "failed"
    assert recorded[0][-2]["error"].startswith("InvalidOutputValueMismatch")
    last = reply.steps[-1]
    assert last.title == "Calculation failed" and last.status == "failed"
    assert last.detail.startswith("InvalidOutputValueMismatch")


def test_a_calculation_is_sent_to_ollama_with_the_confirmed_rules_and_reports_what_it_read(
    monkeypatch, tmp_path
) -> None:
    found = excel_chat.WorkbookAnswer(
        True,
        "table",
        table="| a |\n| --- |\n| 1 |",
        code="SELECT a FROM customer_orders",
        rows=1,
        sheets={"Customer Orders": 5, "Customers": 4},
        tables={"Customer Orders": "customer_orders", "Customers": "customers"},
        unread=["Broken"],
    )
    document, recorded, seen = _stored_workbook(monkeypatch, tmp_path, found)
    reply = _answer(document, None)
    assert reply.status == "success" and reply.intent == "analytics"
    assert seen["base_url"] == "http://ollama:11434" and seen["model"] == "the-model"
    assert seen["timeout"] == 7
    assert seen["rules"] == ["Customer Orders.Amount: net of tax"]
    assert "Read in full: Customer Orders (5 rows)." in reply.answer
    assert "Customers (4 rows)" not in reply.answer
    assert "Could not be read: Broken." in reply.answer
    assert recorded[0][-1] == "ok"


def test_a_missing_stored_file_asks_for_a_new_upload(monkeypatch, tmp_path) -> None:
    document = _document()
    monkeypatch.setattr(library, "_upload_dir", lambda: tmp_path)
    reply = _answer(document, None)
    assert reply.status == "error" and "upload it again" in reply.answer


def test_every_step_of_a_calculation_is_reported_in_the_order_it_happens(monkeypatch) -> None:
    delivered = len([order for order in ORDERS if order[3] == "Delivered"])
    code = _sql(
        "SELECT COUNT(*) AS n FROM customer_orders WHERE status = 'Delivered'",
        "number",
        "int(df['n'].iloc[0])",
    )
    live: list[dict[str, Any]] = []
    answer, _ = _ask(monkeypatch, [code], on_step=live.append)
    assert answer.ok and answer.text == str(delivered)
    assert answer.steps == live
    titles = [step["title"] for step in live]
    assert titles == [
        "Worksheets loaded as tables",
        "SQL query over the worksheets ran",
        "Generated code, attempt 1, ran",
    ]
    assert "Customer Orders as customer_orders (5 rows)" in live[0]["detail"]
    assert "Notes as notes (4 rows)" in live[0]["detail"]
    assert live[1]["detail"] == "1 row returned." and live[1]["language"] == "sql"
    assert "customer_orders" in live[1]["code"]
    assert live[2]["language"] == "python" and "execute_sql_query" in live[2]["code"]
    assert all(step["status"] == "done" for step in live)


def test_a_rejected_attempt_is_reported_and_the_corrected_attempt_follows(monkeypatch) -> None:
    good = _sql("SELECT COUNT(*) AS n FROM customer_orders", "number", "int(df['n'].iloc[0])")
    live: list[dict[str, Any]] = []
    answer, _ = _ask(monkeypatch, [_ESCAPE, good], on_step=live.append)
    assert answer.ok and answer.text == str(len(ORDERS))
    attempts = [step for step in live if step["title"].startswith("Generated code")]
    assert [step["status"] for step in attempts] == ["failed", "done"]
    assert attempts[0]["title"] == "Generated code, attempt 1, was rejected"
    assert attempts[0]["detail"] == "Importing 'os' is not allowed."
    assert "import os" in attempts[0]["code"]
    assert attempts[1]["title"] == "Generated code, attempt 2, ran"


def test_a_sql_error_is_reported_as_a_failed_step(monkeypatch) -> None:
    broken = _sql("SELECT nothing FROM customer_orders", "number", "1")
    live: list[dict[str, Any]] = []
    answer, _ = _ask(monkeypatch, [broken] * 6, on_step=live.append)
    assert answer.ok is False
    failed = [step for step in live if step["status"] == "failed"]
    assert any(step["language"] == "sql" and "nothing" in step["code"] for step in failed)


def test_owner_notes_reach_the_model_beside_the_rules(monkeypatch) -> None:
    code = _sql("SELECT COUNT(*) AS n FROM customer_orders", "number", "int(df['n'].iloc[0])")
    sent: list[list[dict[str, str]]] = []

    def completion(model: str, messages: list[dict[str, str]], **params: Any) -> Any:
        sent.append(messages)
        reply = SimpleNamespace(content=f"```python\n{code}\n```")
        return SimpleNamespace(choices=[SimpleNamespace(message=reply)])

    monkeypatch.setattr(excel_chat, "completion", completion)
    answer = ask_workbook(
        _book(),
        "net amount?",
        None,
        base_url="http://x",
        model="m",
        timeout=5,
        rules=["Customer Orders.Amount: net of tax"],
        notes=["[Calculation] Net amount: Amount * 0.9 for Delivered orders"],
    )
    assert answer.ok
    system = sent[0][0]
    assert system["role"] == "system"
    assert "net of tax" in system["content"]
    assert "Net amount: Amount * 0.9 for Delivered orders" in system["content"]
    assert system["content"].index("net of tax") < system["content"].index("Net amount")


def test_a_workbook_without_notes_or_rules_sends_no_description(monkeypatch) -> None:
    code = _sql("SELECT COUNT(*) AS n FROM customer_orders", "number", "int(df['n'].iloc[0])")
    sent: list[list[dict[str, str]]] = []

    def completion(model: str, messages: list[dict[str, str]], **params: Any) -> Any:
        sent.append(messages)
        reply = SimpleNamespace(content=f"```python\n{code}\n```")
        return SimpleNamespace(choices=[SimpleNamespace(message=reply)])

    monkeypatch.setattr(excel_chat, "completion", completion)
    assert ask_workbook(_book(), "q", None, base_url="http://x", model="m", timeout=5).ok
    assert all(message["role"] != "system" for message in sent[0])


def test_the_listed_calculation_tables_are_the_ones_the_engine_reads() -> None:
    book = _book(hidden=True)
    listed, unread = excel_chat.describe_tables(book)
    _frames, names, counts, engine_unread = workbook_tables(book)
    assert {item["sheet"]: item["table"] for item in listed} == names
    assert {item["sheet"]: item["rows"] for item in listed} == counts
    assert unread == engine_unread
    orders = next(item for item in listed if item["sheet"] == "Customer Orders")
    assert [column["name"] for column in orders["columns"]] == [
        "Status",
        "Amount",
        "Customer ID",
        "Order ID",
    ]


def test_steps_from_a_worker_thread_keep_their_order_with_the_loop_steps() -> None:
    async def run() -> list[str]:
        received: list[dict[str, Any]] = []
        trail = StepLog(sink=received.append)
        trail.add("first")
        await asyncio.to_thread(trail.from_thread, {"title": "second"})
        trail.add("third", status="failed")
        return [step["title"] for step in trail.steps] + [step["title"] for step in received]

    assert asyncio.run(run()) == ["first", "second", "third"] * 2


def test_the_workbook_answer_lists_what_happened_and_which_notes_were_used(
    monkeypatch, tmp_path
) -> None:
    found = excel_chat.WorkbookAnswer(
        True,
        "table",
        table="| a |\n| --- |\n| 1 |",
        code="SELECT a FROM customer_orders",
        rows=1,
        sheets={"Customer Orders": 5},
        tables={"Customer Orders": "customer_orders"},
    )
    document, _recorded, seen = _stored_workbook(monkeypatch, tmp_path, found)
    note = {"kind": "formula", "title": "Net", "body": "Amount * 0.9", "sheet": ""}

    async def three_notes(document_id, question):
        return NoteSelection(used=[note], total=3, unmatched_left_out=2, ranked=True)

    monkeypatch.setattr(library, "select_notes", three_notes)
    prior = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "answer"}]

    async def run():
        trail = StepLog()
        reply = await library._excel_answer(document, "q", prior, _chat_settings(), None, trail)
        return reply, trail

    reply, trail = asyncio.run(run())
    titles = [step.title for step in reply.steps]
    assert titles == [
        "Workbook opened",
        "Rules and notes applied",
        "Earlier turns of this chat",
        "Calculation started",
        "Result checked",
        "Answer written",
    ]
    assert titles == [step["title"] for step in trail.steps]
    context = reply.steps[1].detail
    assert "1 confirmed rule." in context
    assert "1 of 3 notes sent." in context
    assert "closest to the question" in context and "2 did not fit" in context
    assert seen["notes"] == ["[Calculation] Net: Amount * 0.9"]
    assert reply.steps[2].detail == "2 earlier messages sent."
    assert reply.steps[4].detail == "A table of 1 row."
    assert "on_step" in seen and callable(seen["on_step"])
