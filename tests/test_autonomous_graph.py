"""The real compiled SDK graph with a scripted transport; no provider requests."""

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from finmodel_audit.autonomous import continue_autonomous, run_autonomous
from finmodel_audit.pipeline import AnalysisCancelled


class TestTools:
    def __init__(self, path, state, *, attachments):
        self.state = Path(state)

    def schemas(self):
        return [
            {
                "name": "inspect_sheet",
                "description": "Read the supplied workbook.",
                "parameters": {
                    "type": "object",
                    "properties": {"sheet": {"type": "string"}},
                    "required": ["sheet"],
                },
            }
        ]

    def call(self, name, args):
        log = self.state / "reads"
        with log.open("a") as handle:
            handle.write(args["sheet"] + "\n")
        return {"sheet": args["sheet"], "cell": "D7", "value": 42}

    def lookup(self, evidence_id):
        return None

    def observed_path_ids(self):
        return []


class TestReport:
    def __init__(self, out, version, lookup, *, request_id, attachment_names=(), observed_path_ids=None):
        self.out, self.request_id = Path(out), request_id

    def load_report(self, revision=None):
        path = self.out / "test-report"
        return json.loads(path.read_text()) if path.exists() else None

    def last_answer(self, request):
        path = self.out / ("answer-" + request)
        return json.loads(path.read_text()) if path.exists() else None

    def publish_report(self, summary: str):
        """Publish the report with the validated summary."""
        (self.out / "test-report").write_text(json.dumps({"summary": summary}))
        return {"status": "published"}

    def answer_followup(self, answer: str):
        """Return the verified answer to the analyst."""
        (self.out / ("answer-" + self.request_id)).write_text(
            json.dumps({"answer": answer})
        )
        return {"status": "published"}

    def publish_partial(self, reason, open_questions):
        self.publish_report("partial")
        return self.load_report()

    def agent_tools(self, mode):
        return [self.publish_report if mode == "audit" else self.answer_followup]


class Script:
    model = "test-model"

    def __init__(self):
        self.calls = []
        self.steps = []

    def chat(self, messages, functions=None, **kwargs):
        names = [f["name"] for f in functions or []]
        self.calls.append((messages, names))
        step = self.steps.pop(0)
        action = step(messages) if callable(step) else step
        if functions is None:
            assert kwargs.get("function_call") is None
            content = (
                json.dumps(
                    {"name": action[0], "arguments": action[1]}, ensure_ascii=False
                )
                if isinstance(action, tuple)
                else action
            )
            return {
                "usage": {"total_tokens": 100},
                "model": self.model + ":1.2.3",
                "choices": [{"message": {"content": content}}],
            }
        name, args = action
        assert name in names, (name, names)
        return {
            "model": self.model + ":1.2.3",
            "usage": {"total_tokens": 100},
            "choices": [
                {
                    "message": {
                        "function_call": {"name": name, "arguments": args},
                        "functions_state_id": "test-state",
                    }
                }
            ],
        }


class GraphTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "example.xlsx"
        self.path.write_bytes(b"unit fixture")
        self.out = root / "output"
        self.client = Script()
        self.enterContext(
            patch.dict(
                "sys.modules",
                {
                    "finmodel_audit.research_tools": types.SimpleNamespace(
                        ResearchTools=TestTools
                    ),
                    "finmodel_audit.research_report": types.SimpleNamespace(
                        ResearchReport=TestReport, REPORT_INSTRUCTIONS=""
                    ),
                },
            )
        )

    def test_one_graph_plan_read_publish_and_same_thread_chat(self):
        self.client.steps = [
            (
                "write_todos",
                {"todos": [{"content": "Check cash", "status": "in_progress"}]},
            ),
            ("inspect_sheet", {"sheet": "Ledger"}),
            ("publish_report", {"summary": "Cash verified"}),
        ]
        report = run_autonomous(
            self.path, self.out, goal="Which payment?", client=self.client
        )
        self.assertEqual(report["summary"], "Cash verified")
        self.assertEqual(report["usage"]["total_tokens"], 300)
        self.assertEqual(
            report["provider"], {"model": "test-model", "version": "test-model:1.2.3"}
        )
        self.assertEqual(
            report["research_actions"][0]["response_model"], "test-model:1.2.3"
        )
        self.assertEqual(
            [step["tool"] for step in report["research_actions"]],
            ["write_todos", "inspect_sheet", "publish_report"],
        )
        self.assertEqual(
            report["research_actions"][0]["plan"][0]["content"], "Check cash"
        )
        self.assertNotIn("task", self.client.calls[0][1])
        self.assertNotIn("execute", self.client.calls[0][1])
        self.assertTrue(
            {"ls", "glob", "grep", "delete"}.isdisjoint(self.client.calls[0][1])
        )
        prompt = self.client.calls[0][0][0]["content"]
        self.assertIn("Заметки этого исследования", prompt)
        self.assertNotIn("memory_guidelines", prompt)
        self.client.steps = [("answer_followup", {"answer": "42"})]
        result = continue_autonomous(
            self.path,
            self.out,
            client=self.client,
            question="What was cash?",
            request_id="abc",
        )
        self.assertEqual(result, {"answer": "42"})
        text = json.dumps(self.client.calls[-1][0], ensure_ascii=False)
        self.assertIn("Which payment?", text)
        self.assertIn("Check cash", text)
        self.assertIn("D7", text)
        repeated = continue_autonomous(
            self.path,
            self.out,
            client=self.client,
            question="What was cash?",
            request_id="abc",
        )
        self.assertEqual(result, repeated)
        self.assertEqual(len(self.client.calls), 4)

    def test_interrupt_after_tool_resumes_without_repeating_the_read(self):
        self.client.steps = [
            ("inspect_sheet", {"sheet": "Ledger"}),
            ("publish_report", {"summary": "Recovered"}),
        ]
        with self.assertRaises(AnalysisCancelled):
            run_autonomous(
                self.path,
                self.out,
                client=self.client,
                cancel_check=lambda: len(self.client.calls) > 0,
            )
        result = run_autonomous(self.path, self.out, client=self.client)
        self.assertEqual(result["summary"], "Recovered")
        self.assertEqual(
            (self.out / "investigation" / "reads").read_text().splitlines(), ["Ledger"]
        )

    def test_step_limit_publishes_partial_and_preserves_usage(self):
        self.client.steps = [("inspect_sheet", {"sheet": "Ledger"})]
        with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "1"}):
            result = run_autonomous(self.path, self.out, client=self.client)
        self.assertEqual(result["summary"], "partial")
        self.assertEqual(result["usage"]["requests"], 1)
        self.path.write_bytes(b"another version")
        with self.assertRaisesRegex(ValueError, "версии"):
            run_autonomous(self.path, self.out, client=self.client)

    def test_published_audit_interrupted_before_checkpoint_accepts_new_question(self):
        self.client.steps = [("publish_report", {"summary": "Verified"})]
        with self.assertRaises(AnalysisCancelled):
            run_autonomous(
                self.path,
                self.out,
                client=self.client,
                cancel_check=lambda: (self.out / "test-report").exists(),
            )
        cached = run_autonomous(self.path, self.out, client=self.client)
        self.assertEqual(cached["summary"], "Verified")
        with self.assertRaisesRegex(ValueError, "новый каталог"):
            run_autonomous(self.path, self.out, client=self.client, resume=False)
        self.client.steps = [("answer_followup", {"answer": "Rechecked"})]
        reply = continue_autonomous(
            self.path, self.out, client=self.client, question="Explain", request_id="q1"
        )
        self.assertEqual(reply["answer"], "Rechecked")
        self.assertEqual(len(self.client.calls), 2)

    def test_working_note_survives_graph_recreation_without_using_a_host_file(self):
        self.client.steps = [
            (
                "write_file",
                {
                    "file_path": "/research-notes.md",
                    "content": "Проверить дату погашения.",
                },
            ),
            ("publish_report", {"summary": "Submitted"}),
        ]
        run_autonomous(self.path, self.out, client=self.client)
        self.client.steps = [
            ("read_file", {"file_path": "/research-notes.md"}),
            ("answer_followup", {"answer": "Нашёл дату."}),
        ]
        continue_autonomous(
            self.path,
            self.out,
            client=self.client,
            question="Что ещё проверить?",
            request_id="q",
        )
        self.assertIn(
            "Проверить дату погашения", self.client.calls[-1][0][-1]["content"]
        )
        # On opening chat, the edited note already appears in the real system
        # prompt, before the model chooses to issue its first read_file call.
        self.assertIn("Проверить дату погашения", self.client.calls[2][0][0]["content"])
        self.assertFalse((self.out / "research-notes.md").exists())

    def test_changed_attachment_invalidates_resume(self):
        attachment = self.path.with_name("appendix.xlsx")
        attachment.write_bytes(b"old appendix")
        inputs = {"support.xlsx": attachment}
        self.client.steps = [("publish_report", {"summary": "Submitted"})]
        run_autonomous(self.path, self.out, client=self.client, attachments=inputs)
        attachment.write_bytes(b"new appendix")
        with self.assertRaisesRegex(ValueError, "версии"):
            continue_autonomous(
                self.path,
                self.out,
                client=self.client,
                attachments=inputs,
                question="What changed?",
                request_id="q",
            )


class FullStackGraphTests(unittest.TestCase):
    def test_repeated_page_follows_persisted_cursors_to_the_first_unread_page(self):
        import sqlite3
        from contextlib import closing

        from test_workbook import write_fixture

        from finmodel_audit.autonomous import _ReadHistory
        from finmodel_audit.research_tools import ResearchTools

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book, checkpoint = root / "book.xlsx", root / "history.sqlite"
            cells = "".join(f'<c r="{column}1"><v>{i}</v></c>' for i, column in enumerate("ABCDE"))
            write_fixture(book, f'<row r="1">{cells}</row>')
            tools = ResearchTools(book, root)
            args = {"sheet": "Model", "range": "A1:E1", "limit": 1}
            with closing(sqlite3.connect(checkpoint)) as db:
                history = _ReadHistory(db, "audit")
                first = history.call(tools, "read_range", args)["cells"][0]
                for offset in (1, 3, 4):
                    history.call(tools, "read_range", {**args, "offset": offset})

            with closing(sqlite3.connect(checkpoint)) as db:
                history = _ReadHistory(db, "audit")
                with patch.object(tools, "call", wraps=tools.call) as read:
                    duplicate = history.call(tools, "read_range", {**args, "offset": 0})
                    self.assertEqual(duplicate["read_cells"][0]["id"], first["id"])
                    self.assertEqual(duplicate["next_call"], {"name": "read_range", "arguments": {**args, "offset": 2}})
                    read.assert_not_called()

                    cursor = duplicate["next_call"]
                    history.call(tools, cursor["name"], cursor["arguments"])
                    exhausted = history.call(tools, "read_range", args)
                    self.assertIsNone(exhausted["next_call"])
                    self.assertEqual(exhausted["read_cells"], duplicate["read_cells"])
                    read.assert_called_once_with("read_range", {**args, "offset": 2})

    def test_repeat_page_feedback_is_durable_and_preserves_the_requested_offset(self):
        from test_workbook import write_fixture

        def follow_cursor(messages):
            self.assertEqual(messages[-1]["role"], "user")
            self.assertEqual([m["role"] for m in messages], ["system", "user"])
            context = json.loads(messages[-1]["content"])
            page = context["last_result"]
            self.assertIn("read_range", context["available_tools"])
            self.assertIn("уже выполнен", context["last_validation"])
            self.assertEqual(page["read_cells"][0]["value"], 3)
            self.assertEqual(page["status"], "already_read")
            self.assertEqual(page["offset"], 0)
            prompt = messages[0]["content"]
            self.assertIn("Бюджет близок к исчерпанию", prompt)
            self.assertIn("через publish_report", prompt)
            self.assertIn("какой источник или контроль нужен", prompt)
            self.assertIn(page["read_cells"][0]["id"], prompt)
            self.assertEqual(page["read_cells"][0]["cell"], "A1")
            self.assertTrue(page["read_cells"][0]["id"].startswith("cell_"))
            action = page["next_call"]
            self.assertEqual(action["arguments"]["offset"], 1)
            return action["name"], action["arguments"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, out, client = root / "ledger.xlsx", root / "out", Script()
            write_fixture(
                path, '<row r="1"><c r="A1"><v>3</v></c><c r="B1"><v>8</v></c></row>'
            )
            args = {"sheet": "Model", "range": "A1:B1", "limit": 1}
            client.steps = [("read_range", args)]
            with self.assertRaises(AnalysisCancelled):
                run_autonomous(
                    path, out, client=client, cancel_check=lambda: bool(client.calls)
                )
            client.steps = [
                ("read_range", {**args, "source": "main", "offset": 0}),
                ("read_range", {**args, "source": "main", "offset": 0}),
                "a plain answer cannot be dispatched",
                ("read_range", {**args, "offset": True}),
                ("execute", {"command": "none"}),
                ("read_range", args),
                follow_cursor,
                ("list_findings", {}),
            ]
            with (
                patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "9"}),
                patch(
                    "finmodel_audit.autonomous_publication.PublicationContext.material",
                    return_value=None,
                ),
            ):
                result = run_autonomous(path, out, client=client)
            self.assertEqual([tools for _, tools in client.calls[3:-1]], [[]] * 5)
            self.assertEqual(
                [step.get("generation") for step in result["research_actions"][-6:-1]],
                ["recovery_rejected"] * 4 + ["json_recovery"],
            )
            messages, available = client.calls[-1]
            self.assertIn("list_findings", available)
            self.assertEqual(
                json.loads(messages[-1]["content"])["cells"][0]["value"], 8
            )
            self.assertEqual(messages[-2]["function_call"]["arguments"]["offset"], 1)
            self.assertEqual(result["research"]["completion"], "partial")
            from finmodel_audit.research_tools import ResearchTools

            ledger = ResearchTools(path, out / "investigation").ledger()
            self.assertEqual({r["cell"] for r in ledger.values()}, {"A1", "B1"})

    def test_repeated_invalid_recovery_returns_tool_choice_to_model(self):
        from test_workbook import write_fixture

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book, output, client = root / "book.xlsx", root / "out", Script()
            write_fixture(book, '<row r="1"><c r="A1"><v>5</v></c><c r="B1"><v>9</v></c></row>')
            first = ("read_range", {"sheet": "Model", "range": "A1"})
            second = ("read_range", {"sheet": "Model", "range": "B1"})
            client.steps = [first, first, first, first, first, second]
            with self.assertRaises(AnalysisCancelled):
                run_autonomous(book, output, client=client, cancel_check=lambda: len(client.calls) >= 6)
            self.assertEqual([tools for _, tools in client.calls[3:5]], [[], []])
            messages, tools = client.calls[5]
            self.assertIn("read_range", tools)
            self.assertIn("trace", tools)
            self.assertIn("Последняя причина", messages[0]["content"])
            self.assertEqual(messages[-1]["role"], "function")

    def test_four_distinct_read_pages_prompt_a_hypothesis_without_forcing_a_tool(self):
        from test_workbook import write_fixture

        with tempfile.TemporaryDirectory() as tmp:
            root, client = Path(tmp), Script()
            path = root / "book.xlsx"
            write_fixture(
                path,
                '<row r="1"><c r="A1"><v>10</v></c><c r="B1"><v>8</v></c><c r="C1"><v>7</v></c><c r="D1"><v>6</v></c></row>',
            )
            client.steps = [
                ("read_range", {"sheet": "Model", "range": cell})
                for cell in ("A1", "B1", "C1", "D1")
            ]
            client.steps.append(("list_findings", {}))
            with self.assertRaises(AnalysisCancelled):
                run_autonomous(
                    path,
                    root / "out",
                    client=client,
                    cancel_check=lambda: len(client.calls) >= 5,
                )
            self.assertNotIn(
                "Сформулируй одну конкретную гипотезу", client.calls[3][0][0]["content"]
            )
            self.assertIn(
                "Сформулируй одну конкретную гипотезу", client.calls[4][0][0]["content"]
            )
            self.assertIn("read_range", client.calls[4][1])

    def test_receipts_flow_from_excel_through_validation_to_chat(self):
        from test_workbook import write_fixture

        def record_source(messages):
            cell = json.loads(messages[-1]["content"])["cells"][0]
            self.assertEqual(cell["value"], "Payment")
            receipts.append(cell["id"])
            return "record_finding", {
                "section": "audit",
                "kind": "fact",
                "title": "Назначение строки",
                "detail": "Строка содержит платёж.",
                "decision_relevance": "Используем строку для анализа платежей.",
                "evidence_ids": receipts,
            }

        summaries = {
            "audit": "В записях обнаружен платёж.",
            "assumptions": "Условия платежа требуют подтверждения.",
            "quality": "Контроль платежа ограничен источником.",
            "business": "Для решения нужен платёжный календарь.",
        }

        def limit(section):
            return "record_finding", {
                "section": section,
                "kind": "limitation",
                "title": summaries[section],
                "detail": summaries[section],
                "decision_relevance": "Влияние на остаток требует проверки.",
                "evidence_ids": [],
                "limitation": "Требуется график платежей с датами.",
            }

        def submit(messages):
            findings = [
                json.loads(message["content"])["finding_id"]
                for message in messages
                if message.get("name") == "record_finding"
            ]
            self.assertEqual(len(findings), 4)
            return "publish_report", {
                "purpose": "Проверка платежей",
                "sections": [
                    {"section": section, "summary": summary, "finding_ids": [finding]}
                    for (section, summary), finding in zip(
                        summaries.items(), findings, strict=True
                    )
                ],
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, out = root / "ledger.xlsx", root / "out"
            write_fixture(
                path,
                '<row r="1"><c r="A1" t="inlineStr"><is><t>Payment</t></is></c></row>',
            )
            client, receipts = Script(), []
            client.steps = [
                ("read_range", {"sheet": "Model", "range": "A1"}),
                record_source,
                limit("assumptions"),
                limit("quality"),
                limit("business"),
                submit,
            ]
            report = run_autonomous(path, out, client=client)
            self.assertEqual(report["research"]["completion"], "complete")
            self.assertEqual(
                report["stages"][0]["observations"][0]["evidence"][0]["cell"], "A1"
            )
            client.steps = [
                (
                    "answer_followup",
                    {"answer": "В строке указан платёж.", "evidence_ids": receipts},
                )
            ]
            chat = continue_autonomous(
                path, out, client=client, question="Какая строка?", request_id="q1"
            )
            self.assertEqual(chat["evidence"][0]["cell"], "A1")
            self.assertEqual(chat["report_revision"], 1)


class FinalSynthesisTests(unittest.TestCase):
    def test_blank_cross_table_selection_can_be_relocated_by_model_from_actual_captions(self):
        from test_workbook import write_fixture
        from finmodel_audit.research_report import ResearchReport
        from finmodel_audit.research_tools import ResearchTools

        goal = "Compare the two batches in the per-unit table."
        def check_alternatives(messages):
            data = json.loads(messages[-1]["content"])
            self.assertEqual(data["question"], goal)
            candidates = {x["cell"]: x for x in data["intersections"]}
            self.assertEqual(candidates["C11"]["original_blank"], "F3")
            self.assertEqual(candidates["C12"]["original_blank"], "G3")
            self.assertEqual(candidates["C11"]["row_heading"], ["A11", "Batch I"])
            self.assertEqual(candidates["C12"]["column_heading"], ["C3", "Return"])
            self.assertTrue({"F9", "G9"}.intersection(candidates), "competing whole-block values must remain visible")
            return json.dumps({"keep": [candidates[x]["index"] for x in ("C11", "C12")]})

        with tempfile.TemporaryDirectory() as tmp:
            path, out, client = Path(tmp) / "overlap.xlsx", Path(tmp) / "out", Script()
            write_fixture(path, '<row r="2"><c r="A2" t="inlineStr"><is><t>Per unit</t></is></c></row>'
                          '<row r="3"><c r="C3" t="inlineStr"><is><t>Return</t></is></c></row>'
                          '<row r="7"><c r="E7" t="inlineStr"><is><t>Entire batch</t></is></c>'
                          '<c r="F7" t="inlineStr"><is><t>Batch I</t></is></c><c r="G7" t="inlineStr"><is><t>Batch II</t></is></c></row>'
                          '<row r="9"><c r="E9" t="inlineStr"><is><t>Return</t></is></c>'
                          '<c r="F9"><v>440</v></c><c r="G9"><v>760</v></c></row>'
                          '<row r="11"><c r="A11" t="inlineStr"><is><t>Batch I</t></is></c><c r="C11"><v>44</v></c></row>'
                          '<row r="12"><c r="A12" t="inlineStr"><is><t>Batch II</t></is></c><c r="C12"><v>76</v></c></row>')
            client.steps = [("locate_table_labels", {"queries": ["Return", "Batch I", "Batch II"]}),
                            ("read_intersections", {"sheet": "Model", "anchors": [
                                {"row_cell": "C3", "column_cell": "F7"}, {"row_cell": "C3", "column_cell": "G7"}]}),
                            check_alternatives]
            with self.assertRaises(AnalysisCancelled):
                run_autonomous(path, out, client=client, goal=goal, cancel_check=lambda: len(client.calls) == 3)
            tools = ResearchTools(path, out / "investigation")
            report = ResearchReport(out, tools.version, tools.lookup).publish_partial("Проверка завершена.", [])
            seen = {tuple(e["cell"] for e in o["evidence"]) for s in report["stages"] for o in s["observations"]}
            self.assertEqual(seen, {("C11", "A11", "C3"), ("C12", "A12", "C3")})

    def test_table_search_reads_two_previously_unseen_cells_in_the_selected_block(self):
        from test_workbook import write_fixture

        def axes(messages):
            data = json.loads(messages[-1]["content"])
            self.assertIn(["Model", "H3", "North"], data["captions"])
            self.assertIn(["Model", "F10", "Evening"], data["captions"])
            return json.dumps({"sheet": "Model", "anchors": [
                {"row_cell": "F9", "column_cell": "H3"}, {"row_cell": "F10", "column_cell": "H3"},
                {"row_cell": "F19", "column_cell": "H3"}]})

        def verify(messages):
            values = json.loads(messages[-1]["content"])["intersections"]
            self.assertEqual([(r["cell"], r["value"]) for r in values], [("H9", 116), ("H10", 53)])
            self.assertEqual(values[0]["column_heading"], ["H3", "North"])
            return '{"keep":[1,2,99]}'

        with tempfile.TemporaryDirectory() as tmp:
            root, client = Path(tmp), Script()
            book, out = root / "schedules.xlsx", root / "out"
            write_fixture(book, '<row r="3"><c r="B3" t="inlineStr"><is><t>North</t></is></c>'
                          '<c r="H3" t="inlineStr"><is><t>North</t></is></c></row>'
                          '<row r="9"><c r="A9" t="inlineStr"><is><t>Returns</t></is></c><c r="B9"><v>92</v></c>'
                          '<c r="F9" t="inlineStr"><is><t>Morning</t></is></c><c r="H9"><v>116</v></c></row>'
                          '<row r="10"><c r="F10" t="inlineStr"><is><t>Evening</t></is></c><c r="H10"><v>53</v></c></row>')
            client.steps = [("overview", {}), ("read_range", {"sheet": "Model", "range": "A9"}),
                            ("search", {"query": "Returns"}), ("list_findings", {}), ("list_findings", {}),
                            '{"queries":["unknown caption"]}', '{"queries":["north","morning","evening"]}', axes, verify]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "17"}):
                with self.assertRaises(AnalysisCancelled):
                    run_autonomous(book, out, client=client, goal="Compare the two times in the North.",
                                   cancel_check=lambda: len(client.calls) == 9)
            from finmodel_audit.research_tools import ResearchTools
            from finmodel_audit.research_report import ResearchReport
            tools = ResearchTools(book, out / "investigation")
            store = ResearchReport(out, tools.version, tools.lookup)
            report = store.publish_partial("Проверка испытания завершена.", [])
            observations = [o for s in report["stages"] for o in s["observations"]]
            self.assertEqual({o["title"] for o in observations}, {"Morning · North", "Evening · North"})
            self.assertEqual({tuple(e["cell"] for e in o["evidence"]) for o in observations},
                             {("H9", "F9", "H3"), ("H10", "F10", "H3")})

    def test_confirms_both_selected_values_with_previously_unread_headers_before_partial_publication(self):
        from test_workbook import write_fixture

        goal = "Сколько составляет платёж при каждой схеме оплаты?"
        headings = {"E14": ("E5", "Сразу"), "H14": ("H5", "В рассрочку")}

        def select_values(messages):
            payload = json.loads(messages[-1]["content"])
            self.assertEqual(payload["goal"], goal)
            refs = {cell["cell"]: cell["ref"] for sheet in payload["inspected_cells"] for cell in sheet["cells"]}
            self.assertEqual(set(refs), set(headings))
            return json.dumps({"select": [refs["H14"], "invented-cell", refs["E14"], refs["H14"]]})

        def choose_labels(messages):
            payload = json.loads(messages[-1]["content"])
            self.assertEqual({group["cell"] for group in payload["values"]}, set(headings))
            choices = []
            for group in payload["values"]:
                address, expected_text = headings[group["cell"]]
                labels = {label["cell"]: label for label in group["labels"]}
                self.assertEqual(labels[address]["value"], expected_text)
                self.assertEqual(labels["B14"]["value"], "Платёж")
                choices.append({"index": group["index"], "labels": [labels["B14"]["index"], labels[address]["index"]]})
            choices.extend([{"index": 99, "labels": [1]}, {"index": 1, "labels": [99]}])
            return json.dumps({"values": choices})

        def invalid_explanation(messages):
            current = json.loads(messages[-1]["content"])
            if "samples" in current:
                return json.dumps({"items": ["Платёж сразу?", "Платёж в рассрочку?"]}, ensure_ascii=False)
            if "pairs" in current:
                return json.dumps({"answers": []} if "draft" not in current else {"supported": []})
            self.assertCountEqual([item["title"] for item in current["registered_findings"]],
                                  ["Платёж · Сразу", "Платёж · В рассрочку"])
            return json.dumps({"sections": [{"section": "business", "findings": [{
                "kind": "interpretation", "title": "Причина разницы", "detail": "Разница связана со скидкой.",
                "decision_relevance": "Влияет на выбор оплаты.", "evidence_ids": ["invented-cell"],
            }]}]}, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as tmp:
            root, client = Path(tmp), Script()
            book = root / "irregular-layout.xlsx"
            write_fixture(book, '<row r="5"><c r="E5" t="inlineStr"><is><t>Сразу</t></is></c>'
                          '<c r="H5" t="inlineStr"><is><t>В рассрочку</t></is></c></row>'
                          '<row r="14"><c r="B14" t="inlineStr"><is><t>Платёж</t></is></c>'
                          '<c r="E14"><v>37.12</v></c><c r="H14"><v>82.75</v></c></row>')
            client.steps = [("read_range", {"sheet": "Model", "range": ref}) for ref in headings]
            client.steps += [("list_findings", {})] * 4
            client.steps += [select_values, choose_labels, *([invalid_explanation] * 3)]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "11"}):
                report = run_autonomous(book, root / "out", goal=goal, client=client)

        self.assertEqual(report["research"]["completion"], "partial")
        observed = {p["title"]: p for p in report["stages"][3]["observations"]}
        self.assertEqual(set(observed), {"Платёж · Сразу", "Платёж · В рассрочку"})
        for title, value, expected in (("Платёж · Сразу", "37,12", ["E14", "B14", "E5"]),
                                       ("Платёж · В рассрочку", "82,75", ["H14", "B14", "H5"])):
            self.assertIn(value, observed[title]["detail"])
            self.assertEqual([e["cell"] for e in observed[title]["evidence"]], expected)
        actions = [(a["tool"], a["generation"]) for a in report["research_actions"]
                   if a.get("generation") in {"value_selection", "value_labels"}]
        self.assertEqual(actions, [("inspect_value_context", "value_selection"), ("record_cell_values", "value_labels")])
        self.assertEqual(len(client.calls), 11)

    def test_unobserved_selection_does_not_create_a_fact_or_read_unrelated_headers(self):
        from test_workbook import write_fixture

        def skip_known_cell(messages):
            payload = json.loads(messages[-1]["content"])
            self.assertEqual([c["cell"] for c in payload["inspected_cells"][0]["cells"]], ["D9"])
            return '{"select":["nonexistent-ref"]}'

        def invalid_report(messages):
            payload = json.loads(messages[-1]["content"])
            self.assertFalse(payload["registered_findings"])
            return '{"sections":[{"section":"business","findings":[{"value_id":"absent","label_ids":[]}]}]}'

        with tempfile.TemporaryDirectory() as tmp:
            root, client = Path(tmp), Script()
            book = root / "other-metric.xlsx"
            write_fixture(book, '<row r="2"><c r="D2" t="inlineStr"><is><t>Штат</t></is></c></row>'
                          '<row r="9"><c r="D9"><v>12</v></c></row>')
            client.steps = [("read_range", {"sheet": "Model", "range": "D9"}), *([("list_findings", {})] * 5),
                            skip_known_cell, ("list_findings", {}), *([invalid_report] * 3)]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "11"}):
                report = run_autonomous(book, root / "out", goal="Какова ставка кредита?", client=client)

        actions = report["research_actions"]
        self.assertEqual([a.get("generation") for a in actions].count("value_selection_skipped"), 1)
        self.assertTrue({"inspect_value_context", "record_cell_values"}.isdisjoint(a["tool"] for a in actions))
        self.assertFalse(report["research"]["finding_ids"])
        self.assertEqual(report["research"]["completion"], "partial")

    def test_accepted_cell_fact_survives_two_invalid_synthesis_submissions(self):
        from test_workbook import write_fixture

        def proposals(messages):
            payload = json.loads(messages[-1]["content"])
            refs = {item["cell"]: item["ref"] for item in payload["inspected_cells"][0]["cells"]}
            return json.dumps({"sections": [{"section": "business", "findings": [
                {"value_id": refs["B1"], "label_ids": [refs["A1"]]},
                {"value_id": "missing", "label_ids": [refs["A1"]]},
            ]}]})

        def last_attempt(messages):
            saved = json.loads(messages[-1]["content"])["accepted_findings"]
            self.assertEqual([item["title"] for item in saved], ["Платёж"])
            return '{"sections":[{"section":"business","findings":[{"value_id":"absent","label_ids":[]}]}]}'

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book, output, client = root / "book.xlsx", root / "out", Script()
            write_fixture(book, '<row r="1"><c r="A1" t="inlineStr"><is><t>Платёж</t></is></c>'
                          '<c r="B1"><v>432</v></c></row>')
            client.steps = [("read_range", {"sheet": "Model", "range": "A1:B1"}), proposals, last_attempt]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "3"}):
                report = run_autonomous(book, output, client=client)
            self.assertEqual(report["research"]["completion"], "partial")
            point, = report["stages"][3]["observations"]
            self.assertEqual(point["title"], "Платёж")
            self.assertIn("432", point["detail"])
            self.assertEqual([r["cell"] for r in point["evidence"]], ["B1", "A1"])

    def test_sdk_summary_yields_to_publication_only_when_it_would_spend_its_budget(self):
        from test_workbook import write_fixture

        from finmodel_audit.autonomous import _InvestigationSummaries

        class ObservedRequest(BaseException):
            pass

        label = "x" * 720
        for budget, expected_roles in ((18000, ["system", "user"]), (650000, ["user"])):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as tmp:
                root, client = Path(tmp), Script()
                path = root / "book.xlsx"
                rows = "".join(
                    f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>{label}</t></is></c>'
                    f'<c r="B{i}"><v>{i}</v></c></row>' for i in range(1, 21)
                )
                write_fixture(path, rows)
                def inspect_request(messages):
                    self.assertEqual([m["role"] for m in messages], expected_roles)
                    if len(expected_roles) == 2:
                        payload = json.loads(messages[1]["content"])
                        self.assertTrue(payload["inspected_cells"][0]["cells"])
                        self.assertIn("sections", payload["json_shape"])
                    raise ObservedRequest

                client.steps = [("read_range", {"sheet": "Model", "range": "A1:B20", "limit": 40}), inspect_request]
                # Activate the SDK wrapper on a short fixture and use its real summary prompt.
                with (
                    patch.dict("os.environ", {"FINMODEL_AGENT_MAX_TOKENS": str(budget)}),
                    patch.object(_InvestigationSummaries, "_should_summarize", side_effect=lambda msgs, _: len(msgs) > 1),
                    patch.object(_InvestigationSummaries, "_determine_cutoff_index", side_effect=len) as cutoff,
                    self.assertRaises(ObservedRequest),
                ):
                    run_autonomous(path, root / "output", client=client)
                cutoff.assert_called_once()
                self.assertEqual(len(client.calls), 2)
                self.assertEqual(client.calls[1][1], [])

    def test_oversized_next_history_switches_to_a_fitting_evidence_based_report(self):
        from test_workbook import write_fixture

        def publish(messages):
            self.assertEqual([m["role"] for m in messages], ["system", "user"])
            material = json.loads(messages[1]["content"])
            cell = next(c for s in material["inspected_cells"] for c in s["cells"] if c["cell"] == "B1")
            sections = []
            for stage, title in (("audit", "Проверка значения"), ("assumptions", "Основание ввода"),
                                 ("quality", "Границы проверки"), ("business", "Назначение величины")):
                finding = {
                    "title": title, "kind": "limitation", "detail": "Назначение строки требует подтверждения.",
                    "limitation": "Нужна расшифровка назначения строки.",
                    "decision_relevance": "Определяет трактовку показателя.", "evidence_ids": [],
                }
                if stage == "audit":
                    finding.update(kind="fact", detail="В выбранной ячейке сохранено число.",
                                   evidence_ids=[cell["ref"]], period="не установлен",
                                   unit="не установлена", basis="unknown")
                sections.append({"section": stage, "summary": title, "findings": [finding]})
            return json.dumps({"purpose": "Проверка значений книги", "sections": sections}, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book, client = root / "book.xlsx", Script()
            # The first tool reply is large, but the saved evidence digest fits in the turn.
            label = "Описание" + "x" * 720
            rows = "".join(
                f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>{label}</t></is></c>'
                f'<c r="B{i}"><v>{i}</v></c></row>' for i in range(1, 21)
            )
            write_fixture(book, rows)
            client.steps = [("read_range", {"sheet": "Model", "range": "A1:B20", "limit": 40}), publish]
            transport = client.chat
            reservations = []
            def checked(messages, functions=None, **kwargs):
                size = (len(json.dumps(messages, ensure_ascii=False))
                        + len(json.dumps(functions or [], ensure_ascii=False))) // 2
                reservations.append(size + kwargs["max_tokens"] + 100 * len(client.calls))
                return transport(messages, functions=functions, **kwargs)

            with patch.object(client, "chat", new=checked), patch.dict(
                "os.environ", {"FINMODEL_AGENT_MAX_TOKENS": "18000", "FINMODEL_AGENT_MAX_CALLS": "36"}
            ):
                result = run_autonomous(book, root / "out", client=client)
            self.assertEqual(result["research"]["completion"], "complete")
            self.assertEqual([a.get("generation") for a in result["research_actions"]], [None, "final_synthesis"])
            self.assertEqual(result["stages"][0]["observations"][0]["evidence"][0]["cell"], "B1")
            self.assertLessEqual(max(reservations), 18000)
            self.assertEqual(result["usage"]["total_tokens"], 200)
            self.assertEqual(result["usage"]["estimated_tokens"], 0)

    def test_unfit_first_request_without_evidence_preserves_the_budget(self):
        from test_workbook import write_fixture

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"FINMODEL_AGENT_MAX_TOKENS": "1"}):
            root, client = Path(tmp), Script()
            path = root / "book.xlsx"
            write_fixture(path, '<row r="1"><c r="A1"><v>7</v></c></row>')
            result = run_autonomous(path, root / "out", client=client)
            self.assertEqual(result["research"]["completion"], "partial")
            self.assertEqual(result["usage"]["requests"], 0)
            self.assertEqual(client.calls, [])

    def test_model_choices_keep_inspected_inputs_of_rejected_calls_in_a_large_digest(self):
        import sqlite3
        from contextlib import closing

        from langchain_core.messages import AIMessage, ToolMessage
        from test_workbook import write_fixture

        from finmodel_audit.autonomous import _ReadHistory
        from finmodel_audit.autonomous_publication import PublicationContext
        from finmodel_audit.research_tools import ResearchTools

        with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db:
            book = Path(tmp) / "grid.xlsx"
            rows = []
            for i in range(1, 106):
                extra = '<c r="E4"><v>9999</v></c>' if i == 4 else ""
                rows.append(
                    f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>row {i}</t></is></c>'
                    f'<c r="B{i}"><v>{i}</v></c><c r="C{i}"><v>{i * 2}</v></c>{extra}</row>'
                )
            write_fixture(book, "".join(rows))
            tools = ResearchTools(book, Path(tmp))
            history = _ReadHistory(db, "audit")
            messages, read_ids = [], {}
            for i in [*range(1, 106, 10), 1]:
                result = history.call(tools, "read_range", {
                    "sheet": "Model", "range": f"A{i}:C{min(i + 9,105)}", "limit": 30,
                })
                for cell in result.get("cells", []):
                    read_ids[cell["cell"]] = cell["id"]
                messages.append(ToolMessage(content=json.dumps(result), name="read_range", tool_call_id=str(i)))
            report = types.SimpleNamespace(list_findings=lambda: {"findings": []})
            publication = PublicationContext(tools, report, "audit", "", history)
            original, _ = publication.material()
            self.assertNotIn("C99", [c["cell"] for s in original["inspected_cells"] for c in s["cells"]])

            inputs = [
                {"name": "chosen", "sheet": "Model", "cell": "$c$99"},
                {"name": "unseen", "sheet": "Model", "cell": "E4"},
            ]
            args = {"name": "probe", "description": "control", "code": "def check(values, params): return 1",
                    "inputs": inputs, "control_json": '{"values":{},"expected":1}'}
            rejected = tools.call("python_check", args)
            self.assertTrue(rejected.get("error"))
            trace_args = {"sheet": "Model", "cell": "B100", "direction": "precedents"}
            traced = tools.call("trace", trace_args)
            messages.extend([
                AIMessage(content="", tool_calls=[{"name": "python_check", "id": "check", "args": args}]),
                ToolMessage(content=json.dumps(rejected), name="python_check", tool_call_id="check"),
                AIMessage(content="", tool_calls=[{"name": "trace", "id": "trace", "args": trace_args}]),
                ToolMessage(content=json.dumps(traced), name="trace", tool_call_id="trace"),
                AIMessage(content="", tool_calls=[{"name": "record_finding", "id": "finding",
                    "args": {"evidence_ids": [read_ids["A101"], "cell_fabricated"]}}]),
                ToolMessage(content='{"status":"rejected"}', name="record_finding", tool_call_id="finding"),
            ])
            publication.update_working_memory({"messages": messages})
            digest, aliases = publication.material()
            cells = {c["cell"]: c for s in digest["inspected_cells"] for c in s["cells"]}
            self.assertEqual(digest["coverage"]["shown"], 84)
            self.assertGreater(digest["coverage"]["available_cell_records"], 84)
            self.assertEqual(cells["C99"]["selected_by"], "python_check")
            self.assertEqual(cells["C99"]["value"], 198)
            self.assertEqual(aliases[cells["C99"]["ref"]], read_ids["C99"])
            self.assertEqual(cells["A99"]["value"], "row 99")
            self.assertEqual(cells["B100"]["selected_by"], "trace")
            self.assertEqual(cells["A101"]["selected_by"], "record_finding")
            self.assertNotIn("E4", cells)
            self.assertNotIn("cell_fabricated", aliases.values())
            self.assertEqual(digest["observed_calculations"], [])

    def test_adjacent_tables_keep_physical_order_and_citable_neighbours(self):
        import sqlite3
        from contextlib import closing

        from test_workbook import write_fixture

        from finmodel_audit.autonomous import _ReadHistory
        from finmodel_audit.autonomous_publication import PublicationContext
        from finmodel_audit.research_tools import ResearchTools

        with (
            tempfile.TemporaryDirectory() as tmp,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            book = Path(tmp) / "tables.xlsx"
            write_fixture(
                book,
                '<row r="18"><c r="F18" t="inlineStr"><is><t>2025-12-31</t></is></c></row>'
                '<row r="19"><c r="B19" t="inlineStr"><is><t>Аренда</t></is></c><c r="C19"><v>20</v></c>'
                '<c r="E19" t="inlineStr"><is><t>Заём</t></is></c><c r="F19"><f>20+30</f><v>50</v></c>'
                '<c r="I19" t="inlineStr"><is><t>Непрочитанная подпись</t></is></c><c r="J19"><v>5</v></c></row>',
            )
            tools = ResearchTools(book, Path(tmp))
            history = _ReadHistory(db, "audit")
            for area in ("E19:F19", "F18", "B19:C19", "J19"):
                history.call(tools, "read_range", {"sheet": "Model", "range": area})
            report = types.SimpleNamespace(list_findings=lambda: {"findings": []})
            digest, aliases = PublicationContext(
                tools, report, "audit", "", history
            ).material()
            cells = {r["cell"]: r for r in digest["inspected_cells"][0]["cells"]}
            self.assertEqual(list(cells), ["F18", "B19", "C19", "E19", "F19", "J19"])
            for label, amount, text in (
                ("B19", "C19", "Аренда"),
                ("E19", "F19", "Заём"),
            ):
                self.assertEqual(
                    cells[amount]["left_text"],
                    {"cell": label, "ref": cells[label]["ref"], "value": text},
                )
                self.assertEqual(
                    tools.lookup(aliases[cells[amount]["left_text"]["ref"]])["cell"],
                    label,
                )
            self.assertEqual(cells["F19"]["date_above"]["ref"], cells["F18"]["ref"])
            self.assertNotIn("left_text", cells["J19"])

    def test_model_authors_batch_with_checked_handles_and_revises_rejected_amount(self):
        from test_workbook import write_fixture

        def draft(messages, *, value=10, reference=None):
            context = json.loads(messages[-1]["content"])
            row = context["inspected_cells"][0]["cells"][0]
            self.assertEqual(row["value"], 10)
            self.assertNotIn("cell_", row["ref"])
            self.assertEqual(context["goal"], "Проверь величину.")
            coverage = {c["source"]: c for c in context["source_coverage"]}
            self.assertEqual(coverage["main"]["populated_cells_read"], 1)
            self.assertEqual(coverage["Расшифровка.xlsx"]["populated_cells_read"], 0)
            self.assertEqual(
                coverage["Расшифровка.xlsx"]["sheets"],
                [{"sheet": "Model", "used_range": "D3:F7"}],
            )
            self.assertEqual(
                context["working_memory"]["attachments_without_populated_cell_reads"],
                ["Расшифровка.xlsx"],
            )
            self.assertEqual(
                [s["section"] for s in context["json_shape"]["sections"]],
                ["audit", "assumptions", "quality", "business"],
            )
            self.assertIn("summary", context["json_shape"]["sections"][0])
            self.assertIn(
                "limitation", context["json_shape"]["sections"][2]["findings"][0]
            )
            if value == 11:
                self.assertIn("e999", str(context["rejected_proposal"]))
                self.assertIn("e999", str(context["validator_issues"]))
            working = context["working_memory"]
            self.assertEqual(
                working["todos"],
                [{"content": "Проследить платёж", "status": "in_progress"}],
            )
            self.assertTrue(working["research_notes"]["truncated"])
            self.assertTrue(
                working["research_notes"]["end"].endswith("Новая проверенная заметка.")
            )
            self.assertNotIn("Старая гипотеза.", str(working["research_notes"]))
            sections = []
            summaries = {
                "audit": "В книге заполнен показатель.",
                "assumptions": "Источник суммы требует пояснения.",
                "quality": "Полнота входной информации ограничена.",
                "business": "Назначение платежа требует уточнения.",
            }
            for section, summary in summaries.items():
                finding = {
                    "kind": "limitation",
                    "title": summary,
                    "detail": summary,
                    "decision_relevance": "Подтверждение важно для решения.",
                    "evidence_ids": [],
                    "limitation": "Необходима расшифровка назначения платежа.",
                }
                if section == "audit":
                    finding.update(
                        kind="fact",
                        detail=f"Значение равно {value}.",
                        evidence_ids=[reference or row["ref"]],
                        period="Период не подтверждён",
                        unit="Единица не указана",
                        basis="unknown",
                    )
                sections.append(
                    {"section": section, "summary": summary, "findings": [finding]}
                )
            return json.dumps(
                {"purpose": "Проверка платежа", "sections": sections},
                ensure_ascii=False,
            )

        def correct(messages):
            context = json.loads(messages[-1]["content"])
            self.assertIn("11", str(context["validator_issues"]))
            self.assertEqual(len(context["rejected_proposal"]["sections"]), 4)
            proposal = json.loads(draft(messages))
            proposal.update(
                formula_correctness="private-untested-commentary",
                data_adequacy="extra",
                business_outcomes="extra",
                validator_issues=["echoed feedback"],
            )
            # Observed wire variant preserves the actual heading, summary and model-authored findings.
            proposal["sections"] = [
                {item["section"]: item["summary"], "findings": item["findings"]}
                for item in proposal["sections"]
            ]
            return json.dumps({"rejected_proposal": proposal}, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, out, client = root / "book.xlsx", root / "out", Script()
            write_fixture(
                path, '<row r="1"><c r="A1"><v>10</v></c><c r="B1"><v>22</v></c></row>'
            )
            supplement = root / "annex.xlsx"
            write_fixture(
                supplement,
                '<row r="3"><c r="D3" t="inlineStr"><is><t>secret-annex-cell</t></is></c></row>'
                '<row r="7"><c r="F7"><v>94</v></c></row>',
            )
            attachments = {"Расшифровка.xlsx": supplement}
            read = ("read_range", {"sheet": "Model", "range": "A1"})
            client.steps = [
                (
                    "write_todos",
                    {
                        "todos": [
                            {"content": "Проследить платёж", "status": "in_progress"}
                        ]
                    },
                ),
                (
                    "write_file",
                    {
                        "file_path": "/research-notes.md",
                        "content": "Рабочая строка. " * 350 + "Старая гипотеза.",
                    },
                ),
                (
                    "edit_file",
                    {
                        "file_path": "/research-notes.md",
                        "old_string": "Старая гипотеза.",
                        "new_string": "Новая проверенная заметка.",
                    },
                ),
                read,
                read,
                read,
                "invalid recovery response, never executed",
                lambda m: draft(m, reference="e999"),
                lambda m: draft(m, value=11),
                correct,
            ]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "10"}):
                report = run_autonomous(
                    path,
                    out,
                    client=client,
                    goal="Проверь величину.",
                    attachments=attachments,
                )
            initial = json.dumps(client.calls[0][0], ensure_ascii=False)
            self.assertIn("Расшифровка.xlsx", initial)
            self.assertIn("D3:F7", initial)
            self.assertNotIn("secret-annex-cell", str(client.calls))
            self.assertEqual(report["research"]["completion"], "partial")
            self.assertFalse(report["question_review"]["complete"])
            self.assertNotIn("private-untested-commentary", json.dumps(report))
            self.assertEqual(len(report["research"]["finding_ids"]), 4)
            self.assertEqual(
                report["stages"][0]["observations"][0]["evidence"][0]["cell"], "A1"
            )
            self.assertEqual(
                [s.get("generation") for s in report["research_actions"]],
                [None] * 6
                + [
                    "recovery_rejected",
                    "synthesis_rejected",
                    "final_synthesis",
                    "final_synthesis",
                ],
            )
            self.assertEqual(len(client.calls), 10)
            self.assertEqual([fs for _, fs in client.calls[6:]], [[], [], [], []])

            def answer(messages):
                material = json.loads(messages[-1]["content"])
                self.assertEqual(material["goal"], "Что в другой ячейке?")
                self.assertEqual(len(material["previous_sections"]), 4)
                self.assertFalse(
                    material["working_memory"].get(
                        "attachments_without_populated_cell_reads"
                    )
                )
                cell = next(
                    r
                    for sheet in material["inspected_cells"]
                    if sheet["source"] == "Расшифровка.xlsx"
                    for r in sheet["cells"]
                    if r["cell"] == "F7"
                )
                return json.dumps(
                    {"answer": "Там значение 94.", "evidence_ids": [cell["ref"]]}
                )

            client.steps = [
                (
                    "read_range",
                    {"source": "Расшифровка.xlsx", "sheet": "Model", "range": "F7"},
                ),
                answer,
            ]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "2"}):
                reply = continue_autonomous(
                    path,
                    out,
                    client=client,
                    question="Что в другой ячейке?",
                    request_id="follow",
                    attachments=attachments,
                )
            self.assertEqual(reply["evidence"][0]["cell"], "F7")
            self.assertEqual(reply["report_revision"], 1)

    def test_rejected_finding_can_request_an_unread_header_and_attach_its_receipt(self):
        from test_workbook import write_fixture

        wording = "Получено 22 млн руб."

        def first_draft(messages):
            context = json.loads(messages[-1]["content"])
            values = context["inspected_cells"][0]["cells"]
            self.assertNotIn("C9", {cell["cell"] for cell in values})
            sections = context["json_shape"]["sections"]
            for entry in sections:
                section = entry["section"]
                entry["summary"] = "Результат проверки " + section
                entry["findings"] = [
                    {
                        "kind": "limitation",
                        "title": "Требуется сверка " + section,
                        "detail": "Нужна исходная расшифровка.",
                        "decision_relevance": "Период расчёта требует подтверждения.",
                        "limitation": "Требуется первичный реестр.",
                        "evidence_ids": [],
                    }
                ]
            sections[0]["findings"] = [
                {
                    "kind": "fact",
                    "title": "Учтённая сумма",
                    "detail": wording,
                    "period": "2031",
                    "unit": "млн руб.",
                    "basis": "forecast",
                    "decision_relevance": "Подтверждает объём.",
                    "evidence_ids": [values[0]["ref"]],
                }
            ]
            return json.dumps(
                {"purpose": "Проверка учтённой суммы", "sections": sections},
                ensure_ascii=False,
            )

        def choose_read(messages):
            context = json.loads(messages[-1]["content"])
            self.assertTrue(context["validator_issues"])
            self.assertEqual(
                context["rejected_proposal"]["sections"][0]["findings"][0]["detail"],
                wording,
            )
            return json.dumps(
                {
                    "inspect": {
                        "name": "read_range",
                        "arguments": {"sheet": "Model", "range": "B9:C9"},
                    }
                }
            )

        def choose_reference(messages):
            context = json.loads(messages[-1]["content"])
            cells = context["latest_inspections"][-1]["cells"]
            self.assertEqual(
                [(c["cell"], c["value"]) for c in cells],
                [("B9", "млн руб."), ("C9", 2031)],
            )
            self.assertEqual(
                context["rejected_proposal"]["sections"][0]["findings"][0]["detail"],
                wording,
            )
            self.assertNotIn("inspection_tools", context)
            return json.dumps(
                {
                    "citation_edits": [
                        {
                            "section": "audit",
                            "index": 0,
                            "add": [cell["ref"] for cell in cells],
                        }
                    ]
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book, out, client = root / "case.xlsx", root / "out", Script()
            write_fixture(
                book,
                '<row r="1"><c r="B1"><v>22</v></c></row>'
                '<row r="9"><c r="B9" t="inlineStr"><is><t>млн руб.</t></is></c><c r="C9"><v>2031</v></c></row>',
            )
            client.steps = [
                (
                    "write_todos",
                    {"todos": [{"content": "Найти сумму", "status": "in_progress"}]},
                ),
                ("read_range", {"sheet": "Model", "range": "B1"}),
                first_draft,
                choose_read,
                choose_reference,
            ]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "5"}):
                report = run_autonomous(book, out, client=client, goal="Проверь объём.")
            self.assertEqual(
                report["research"]["completion"],
                "partial",
                (report["research"]["open_questions"], report["research_actions"]),
            )
            finding = report["stages"][0]["observations"][0]
            self.assertTrue(finding["detail"].startswith(wording))
            self.assertEqual(
                {r["cell"] for r in finding["evidence"]}, {"B1", "B9", "C9"}
            )
            self.assertEqual(
                [a.get("generation") for a in report["research_actions"][-2:]],
                ["publication_read", "citation_repair"],
            )

    def test_citation_edit_cannot_replace_text_or_create_an_unknown_receipt(self):
        from finmodel_audit.publication_repair import apply_finding_edits

        proposal = {
            "sections": [
                {
                    "section": "business",
                    "findings": [{"detail": "Тезис", "evidence_ids": ["e1"]}],
                }
            ]
        }
        aliases = {"e1": "cell_first", "e2": "cell_second"}
        edit = {"section": "business", "index": 0, "add": ["e2"]}
        repaired = apply_finding_edits(proposal, [edit], aliases)
        self.assertEqual(
            repaired["sections"][0]["findings"][0],
            {"detail": "Тезис", "evidence_ids": ["e1", "e2"]},
        )
        self.assertEqual(proposal["sections"][0]["findings"][0]["evidence_ids"], ["e1"])
        basis_only = {"section": "business", "index": 0, "basis": "forecast"}
        revised = apply_finding_edits(proposal, [basis_only], aliases)
        self.assertEqual(
            revised["sections"][0]["findings"][0],
            {"detail": "Тезис", "evidence_ids": ["e1"], "basis": "forecast"},
        )
        # A model often sends an empty optional add while changing only the basis.
        self.assertEqual(
            apply_finding_edits(proposal, [{**basis_only, "add": []}], aliases),
            revised,
        )
        for invalid in (
            {**edit, "detail": "подмена"},
            {**edit, "add": ["e9"]},
            {**edit, "index": -1},
        ):
            with self.assertRaises(ValueError):
                apply_finding_edits(proposal, [invalid], aliases)
        with self.assertRaises(ValueError):
            apply_finding_edits({"sections": [{}]}, [edit], aliases)

    def test_partial_keeps_valid_authored_finding_when_other_sections_are_malformed(
        self,
    ):
        from test_workbook import write_fixture

        def incomplete(messages):
            evidence = json.loads(messages[-1]["content"])["inspected_cells"][0][
                "cells"
            ][0]["ref"]
            return json.dumps(
                {
                    "notes": "unverified outer commentary",
                    "sections": [
                        {
                            "section": "audit",
                            "findings": [
                                {
                                    "kind": "fact",
                                    "title": "Платёж из реестра",
                                    "detail": "Получено значение 10.",
                                    "decision_relevance": "Подтверждена запись платежа.",
                                    "period": "не определён",
                                    "unit": "не указана",
                                    "evidence_ids": [evidence],
                                }
                            ],
                        },
                        {
                            "section": "business",
                            "summary": "Не подтверждено.",
                            "findings": "invalid section",
                        },
                    ],
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, out, client = root / "book.xlsx", root / "out", Script()
            write_fixture(path, '<row r="1"><c r="A1"><v>10</v></c></row>')
            client.steps = [
                ("read_range", {"sheet": "Model", "range": "A1"}),
                incomplete,
            ]
            with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_CALLS": "2"}):
                report = run_autonomous(path, out, client=client)
            self.assertEqual(report["research"]["completion"], "partial")
            self.assertEqual(len(report["research"]["finding_ids"]), 1)
            found = report["stages"][0]["observations"][0]
            self.assertEqual(found["title"], "Платёж из реестра")
            self.assertEqual(found["evidence"][0]["cell"], "A1")
            self.assertEqual(report["stages"][3]["observations"], [])
            self.assertNotIn("unverified outer commentary", str(report))
