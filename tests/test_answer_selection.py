"""An original question is closed only by a bound, reviewed answer. No external model requests."""

from copy import deepcopy
import json
import sqlite3
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from finmodel_audit.answer_selection import review_whole_answer
from finmodel_audit.autonomous import _ReadHistory
from finmodel_audit.autonomous_model import _continue_repeated_range
from finmodel_audit.metric_focus import navigate_result
from finmodel_audit.research_report import PublicationError, ResearchReport
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.workbook import Cell


class WholeAnswerTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wb = Workbook()
        ws = wb.active
        ws.title = "Channels"
        for row in [["Office", "Expense"], ["Old", 95], ["New", 77], ["Residual", 18]]:
            ws.append(row)
        for col in ("A", "B"):
            for i in range(1, 4):
                ws.cell(i, 4 if col == "A" else 5, ws[f"{col}{i}"].value)
        ws["B6"] = 2032
        for addr in ("B2", "B3", "B4"):
            ws[addr].number_format = '"$"0.00'
        wb.save(path / "test.xlsx")
        self.tools = ResearchTools(path / "test.xlsx", path)
        self.cells = self.tools._book("main").sheets[ws.title].cells
        self.cells["B4"] = Cell("B4", 18, "=$B2-B$3", "normal", style_id=self.cells["B2"].style_id)
        self.report = ResearchReport(path, self.tools.version, self.tools.lookup)
        self.read = self.tools.call("read_range", {"sheet": ws.title, "range": "A1:B6"})
        self.ids = {c["cell"]: c["id"] for c in self.read["cells"]}
        self.goal = "Покажи остаток за 2032 год и проверь, из каких сумм он складывается."
        self.report.set_question_plan(self.goal, [], require_kinds=True)
        self.messages = [{"role": "function", "name": "read_range", "content": json.dumps(self.read)}]
        self.context = {"inspected_cells": []}
        self.aliases = {}
        self.model = Mock()
        self.model.publication = SimpleNamespace(
            report=self.report, tools=self.tools, uninspected=set(), goal=self.goal
        )
        self.model.meter.max_calls = 36
        self.model.meter.summary.return_value = {"requests": 12}
        self.model.meter.final_due.return_value = False
        self.model.meter.reason.return_value = None
        self.model._synthesis_action.side_effect = lambda *args: args
        self.approve = {"supported": True, "reason": "Все части сверены.", "missing": []}

    def spec(self):
        def op(i):
            return {"value_id": self.ids[f"B{i}"], "label_ids": [self.ids[f"A{i}"]]}

        return {"id": "q1", "kind": "value", "left": op(4), "components": [op(2), op(3)]}

    def handle(self, trace=()):
        return review_whole_answer(
            self.model, trace, self.messages, (self.context, self.aliases), self.report.question_review()
        )

    def formula(self, model, prompt, payload, limit, **kw):
        item = payload["options"]["c1"]
        names = {r["cell"]: a for a, r in item["cells"].items()}
        return dict(
            key="c1",
            result_header=names["A4"],
            first_header=names["A2"],
            second_header=names["A3"],
            conclusion="Остаток положителен.",
        ), "proposed"

    @patch("finmodel_audit.answer_selection._ask")
    def test_numeric_answer_reconciles_source_order_and_carries_evidence(self, ask):
        def choose(*args, **kwargs):
            if "options" in args[2]:
                return self.formula(*args, **kwargs)
            preview = args[2]["answer"]
            self.assertIn("2032", preview)
            self.assertIn("Остаток положителен.", preview)
            return self.approve, "checked"

        ask.side_effect = choose
        self.assertTrue(self.handle())
        review = self.report.question_review()
        self.assertTrue(review["complete"])
        self.assertEqual(review["items"][0]["value"], 18)
        self.assertEqual(
            {r["cell"] for r in review["items"][0]["evidence"]}, {"B6", "A2", "B2", "A3", "B3", "A4", "B4"}
        )
        self.assertFalse(self.handle())
        self.assertEqual(ask.call_count, 2)

    @patch("finmodel_audit.answer_selection._ask")
    def test_whole_answer_requires_distinct_verbatim_support_for_separate_questions(self, ask):
        self.report = ResearchReport(self.report.directory / "another", self.tools.version, self.tools.lookup)
        self.model.publication.report = self.report
        self.goal = "Покажи остаток за 2032 год? Он положителен?"
        self.report.set_question_plan(self.goal, [], require_kinds=True)

        def check(*args, **kwargs):
            if "options" in args[2]:
                return self.formula(*args, **kwargs)
            self.assertEqual(args[2]["explicit_questions"]["p2"], "Он положителен?")
            self.assertIn("coverage", kwargs["function"]["parameters"]["required"])
            rows = [dict(part="p1", id="q1", quote=args[2]["answer"].split(".")[0])]
            if full:
                rows.append(dict(part="p2", id="q1", quote="Остаток положителен."))
            return {**self.approve, "coverage": rows}, "judge"

        ask.side_effect = check
        full = False
        self.assertFalse(self.handle())
        self.assertEqual(self.report.question_review()["items"], [])
        full = True
        self.assertTrue(self.handle())
        self.assertTrue(self.report.question_review()["complete"])

    @patch("finmodel_audit.answer_selection._ask")
    def test_declined_missing_or_malformed_verdict_does_not_replace_planning(self, ask):
        for verdict in [
            dict(supported=False, reason="другой объект", missing=[]),
            dict(supported=True, reason="ответ", missing=["период"]),
            dict(supported=True, reason="ответ"),
        ]:
            ask.side_effect = lambda *a, **kw: self.formula(*a, **kw) if "options" in a[2] else (verdict, "v")
            self.assertFalse(self.handle())
            self.assertEqual(self.report.question_review()["items"], [])
        ask.reset_mock()
        self.assertFalse(self.handle([{"generation": "answer_selection"}]))
        ask.assert_not_called()

    @patch("finmodel_audit.answer_selection._ask")
    def test_only_a_new_calculation_reopens_selection_with_a_hard_limit(self, ask):
        ask.return_value = ({"key": "skip"}, "v")
        self.assertFalse(self.handle())
        first = {"generation": self.model.meter.record_action.call_args[0][-1]}
        self.assertTrue(first["generation"].startswith("answer_selection:"))
        # Reordering the same evidence and changing temporary aliases is not a new calculation.
        original = json.loads(self.messages[0]["content"])
        original["cells"].reverse()
        self.messages[0]["content"] = json.dumps(original)
        self.assertFalse(self.handle([first]))
        self.assertEqual(ask.call_count, 1)
        for address, formula in (("B5", "=B2+B3"), ("B7", "=B3-B2")):
            row = int(address[1:])
            self.cells["A" + str(row)] = Cell("A" + str(row), "Another metric")
            self.cells[address] = Cell(
                address, 172 if row == 5 else -18, formula, "normal", style_id=self.cells["B2"].style_id
            )
            page = self.tools.call("read_range", {"sheet": "Channels", "range": f"A{row}:B{row}"})
            self.messages.append({"role": "function", "name": "read_range", "content": json.dumps(page)})
            if row == 5:
                self.assertFalse(self.handle([first]))
                self.assertEqual(ask.call_count, 2)
                second = {"generation": self.model.meter.record_action.call_args[0][-1]}
                self.assertNotEqual(first, second)
                self.assertEqual(len(ask.call_args[0][2]["options"]), 1)
            else:
                self.assertFalse(self.handle([first, second]))
                self.assertEqual(ask.call_count, 2)

    def test_reversed_duplicate_unrelated_or_disguised_inputs_are_not_accepted(self):
        for change in ("reverse", "duplicate", "unrelated", "malformed", "calculation"):
            spec = self.spec()
            a, b = spec["components"]
            if change == "reverse":
                spec["components"] = [b, a]
            if change == "duplicate":
                spec["components"] = [b, b]
            if change == "unrelated":
                spec["components"] = [a, spec["left"]]
            if change == "malformed":
                spec["components"] = [a]
            if change == "calculation":
                spec["components"] = [a, {"calculation_id": self.ids["A2"]}]
            with self.assertRaises(PublicationError, msg=change):
                self.report.preview_whole_answer(self.goal, spec)

    def test_changed_evidence_during_verification_cannot_install_a_plan(self):
        preview = self.report.preview_whole_answer(self.goal, self.spec())
        original = self.report.lookup
        for address, field, changed in (
            ("B4", "value", 900),
            ("B3", "number_format", '"€"0'),
            ("B4", "formula", "=B3-B2"),
            ("B3", "sheet", "Annex"),
            ("B2", "formula", "=84+11"),
        ):

            def lookup(identifier):
                r = deepcopy(original(identifier))
                if identifier == self.ids[address]:
                    r[field] = changed
                return r

            with patch.object(self.report, "lookup", lookup), self.assertRaises(PublicationError):
                self.report.commit_whole_answer(self.goal, self.spec(), preview)
            self.assertEqual(self.report.question_review()["items"], [])

    def test_prior_item_is_preserved_including_when_added_during_review(self):
        preview = self.report.preview_whole_answer(self.goal, self.spec())
        self.report.set_question_plan(
            self.goal, [dict(question="Достаточно ли средств?", kind="explanation")]
        )
        with self.assertRaises(PublicationError):
            self.report.commit_whole_answer(self.goal, self.spec(), preview)
        self.assertEqual(self.report.question_review()["items"][0]["status"], "pending")

    @patch("finmodel_audit.answer_selection._ask")
    def test_comparison_needs_semantic_acceptance_and_live_receipt(self, ask):
        self.report = ResearchReport(self.report.directory / "second", self.tools.version, self.tools.lookup)
        self.model.publication.report = self.report
        self.goal = "Which office is cheaper and by how much? Give both values."
        self.report.set_question_plan(self.goal, [], require_kinds=True)
        receipt = self.tools.call(
            "inspect_decision_table",
            dict(
                sheet="Channels", axis_header="D1", metric_headers=["E1"], data_range="D1:E3", objective="min"
            ),
        )["comparison"]
        self.assertTrue(receipt["complete"])
        self.context["observed_calculations"] = [dict(ref="a1", kind="decision", complete=True)]
        self.aliases["a1"] = receipt["id"]
        self.assertFalse(self.handle())
        ask.assert_not_called()
        ask.side_effect = [({"key": "c1"}, "picked"), (self.approve, "checked")]
        trace = [{"generation": "scenario_finding:" + receipt["id"]}]
        self.assertTrue(self.handle(trace))
        answer = self.report.question_review()["items"][0]
        self.assertEqual(answer["value"], 18)
        self.assertIn("У «New»", answer["answer"])
        self.assertIn("ниже, чем у «Old»", answer["answer"])
        self.assertIn(receipt["statement"], answer["answer"])
        self.report.exclude_comparison(receipt["id"])
        self.assertFalse(self.report.question_review()["complete"])

    def test_pagination_is_limited_to_a_duplicate_of_the_same_implicit_range(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        history = _ReadHistory(db, "test")
        args = dict(sheet="Channels", range="A1:E6", mode="populated", limit=3)
        first = history.call(self.tools, "read_range", args)

        def again(page, **changes):
            messages = [dict(role="function", name="read_range", content=json.dumps(page))]
            return _continue_repeated_range(messages, {**args, **changes}, history)

        self.assertIsNone(again(first))
        repeat = history.call(self.tools, "read_range", args)
        self.assertEqual(again(repeat), {**args, "offset": 3})
        for edit in (
            dict(range="B1:E6"),
            dict(source="alt"),
            dict(sheet="Other"),
            dict(mode="dense"),
            dict(offset=0),
            dict(limit=7),
        ):
            self.assertIsNone(again(repeat, **edit))
        history.call(self.tools, "read_range", again(repeat))
        self.assertIsNone(again(repeat))
        self.assertEqual(again(history.call(self.tools, "read_range", args))["offset"], 6)

    @patch("finmodel_audit.answer_selection._ask")
    def test_table_heading_must_be_bound_to_the_actual_comparison(self, ask):
        for addr, value in {
            "D8": "Net outflows",
            "D9": "Option",
            "E9": "PV",
            "D10": "X",
            "D11": "Y",
            "E10": 31,
            "E11": 42,
        }.items():
            self.cells[addr] = Cell(addr, value)
        self.report = ResearchReport(self.report.directory / "another", self.tools.version, self.tools.lookup)
        self.model.publication.report = self.report
        self.goal = "Which option has the lowest PV of net outflows and by how much?"
        self.report.set_question_plan(self.goal, [], require_kinds=True)
        receipt = self.tools.call(
            "inspect_decision_table",
            dict(
                sheet="Channels",
                axis_header="D9",
                metric_headers=["E9"],
                data_range="D9:E11",
                objective="min",
            ),
        )["comparison"]
        self.assertEqual(self.tools.lookup(receipt["table_heading_id"])["cell"], "D8")
        self.context["observed_calculations"] = [dict(ref="a1", kind="decision", complete=True)]
        self.aliases["a1"] = receipt["id"]
        ask.side_effect = [({"key": "c1"}, "picked"), (self.approve, "checked")]
        trace = [{"generation": "scenario_finding:" + receipt["id"]}]
        self.assertTrue(self.handle(trace))
        item = self.report.question_review()["items"][0]
        self.assertIn("Net outflows", item["answer"])
        self.assertIn("D8", [r["cell"] for r in item["evidence"]])
        self.assertIn("D8", [r["cell"] for r in ask.call_args.args[2]["sources"]])
        self.cells["E8"] = Cell("E8", "Other column")
        second = self.tools.call(
            "inspect_decision_table",
            dict(
                sheet="Channels",
                axis_header="D9",
                metric_headers=["E9"],
                data_range="D9:E11",
                objective="min",
            ),
        )["comparison"]
        self.assertNotIn("table_heading_id", second)

    @patch("finmodel_audit.metric_focus._ask")
    def test_one_handle_identifies_both_numeric_result_and_heading(self, ask):
        for i in range(10, 110):
            self.cells[f"G{i}"] = Cell(f"G{i}", i)

        def select(_, prompt, payload, limit, *, function):
            labels = payload["index"][0]["labels"]
            handle = next(a[0] for _, _, _, near in labels for a in near if len(a) == 3 and a[1] == "B4")
            self.assertIn(handle, function["parameters"]["properties"]["target"]["enum"])
            return dict(target=handle, inspect=[], meaning="Формула остатка."), "r"

        ask.side_effect = select
        tool, params, _, _ = navigate_result(self.model, [{"tool": "read_range"}], self.tools.schemas())
        self.assertEqual(tool, "inspect_answer_context")
        self.assertEqual(params["anchors"][0], {"sheet": "Channels", "cell": "B4"})
