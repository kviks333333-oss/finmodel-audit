"""Exercise sheet choice with deliberately misleading names and no provider connection."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.sheet_navigation import choose_sheet, profile, similar_sheets
from finmodel_audit.workbook import Cell, Sheet


class NavigationTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory()))
        wb = Workbook()
        wb.active.title = "Actual"
        wb.create_sheet("Archive")
        for ws in wb:
            ws["A1"] = "Asset"
            ws["B2"] = "East"
            ws["B10"] = "West"
            ws["C3"] = ws["C11"] = "Amount"
            ws["Q1"] = "Return"
            ws["Q3"] = "=D3-E3"
            ws["Q11"] = "=D11-E11"
            ws["B14"] = 46000
            ws["B14"].number_format = "dd/mm/yyyy"
            ws["A15"] = False
        wb["Archive"]["D3"] = 90
        wb["Archive"]["E3"] = 30
        wb["Archive"]["D11"] = 0
        wb["Archive"]["E11"] = 0
        wb.save(path / "input.xlsx")
        self.tools = ResearchTools(path / "input.xlsx", path)
        self.book = self.tools._book("main")
        self.functions = [{"name": "inspect_answer_context"}]
        self.model = Mock()
        self.model.publication = SimpleNamespace(tools=self.tools, goal="Compare returns")
        meter = self.model.meter
        meter.mode = "audit"
        meter.max_calls = 36
        meter.reason.return_value = None
        meter.final_due.return_value = False
        meter.summary.return_value = {"requests": 1}

    def test_numeric_activity_distinguishes_dates_zeros_and_unknown_results(self):
        rows = self.tools.call("overview", {})["sheets"]
        blank, actual = [r["numeric_profile"] for r in rows]
        self.assertEqual((blank["nonzero_inputs"], blank["dates"], blank["missing_results"]), (0, 1, 2))
        self.assertEqual((actual["nonzero_inputs"], actual["zero_inputs"]), (2, 2))
        self.assertEqual(actual["zero_results"], 0)
        sample = Sheet(
            "Cached",
            cells={"D2": Cell("D2", 0, "=D1", "normal"), "D3": Cell("D3", "#REF!", "=D1", "normal", "e")},
        )
        self.assertEqual(profile(sample)["zero_results"], 1)
        self.assertEqual(profile(sample)["errors"], 1)
        self.assertFalse(self.tools.ledger())

    def test_real_choice_executes_scoped_transposed_read_and_can_keep_real_zero(self):
        def answer(model, prompt, payload, limit, *, function):
            self.assertEqual({s["sheet"] for s in payload["profiles"]}, {"Archive", "Actual"})
            self.assertFalse(self.tools.ledger())
            profiles = {s["sheet"]: s for s in payload["profiles"]}
            self.assertEqual(profiles["Archive"]["input_where_peer_blank"]["Actual"], 4)
            self.assertTrue(
                any(
                    r["caption"] == "Return" and r["addresses"]["Archive"] == "Q1"
                    for r in payload["captions"]
                )
            )
            return {"sheet": "Archive", "caption": "Return", "axis": "column"}, "revision"

        self.model._synthesis_action.side_effect = lambda n, args, r, tag: self.tools.call(n, args)
        with patch("finmodel_audit.question_review._ask", side_effect=answer) as ask:
            result = choose_sheet(self.model, [], self.functions)
            self.assertIsNone(choose_sheet(self.model, [{"generation": "sheet_choice"}], self.functions))
            self.assertEqual(ask.call_count, 1)
        cells = {r["cell"]: r for r in result["cells"]}
        self.assertTrue({"Q1", "Q3", "Q11", "C3", "C11", "B2", "B10"} <= set(cells))
        self.assertTrue(all(r["sheet"] == "Archive" and self.tools.lookup(r["id"]) for r in cells.values()))
        self.assertEqual(result["focus"]["numeric_profile"]["zero_inputs"], 2)

        from finmodel_audit.sheet_navigation import restore_choice
        from langchain_core.messages import ToolMessage
        import json

        def replay(data):
            tools = ResearchTools(self.tools.paths["main"], self.tools.state)
            msg = ToolMessage(content=json.dumps(data), name="inspect_answer_context", tool_call_id="prior")
            restore_choice(
                SimpleNamespace(tools=tools, messages=[msg]),
                [{"generation": "sheet_choice", "tool": "inspect_answer_context"}],
            )
            return getattr(tools, "navigation_target", None)

        self.assertEqual(replay(result), self.tools.navigation_target)
        self.assertIsNone(replay({**result, "source_version": "older"}))
        self.assertIsNone(replay({**result, "focus": {**result["focus"], "sheet": "Actual"}}))

    def test_wide_rows_keep_anchors_and_mark_sampling(self):
        sheet = self.book.sheets["Actual"]
        sheet.cells["A31"] = Cell("A31", "Result")
        from openpyxl.utils import get_column_letter

        for n in range(2, 109):
            key = get_column_letter(n) + "31"
            sheet.cells[key] = Cell(key, n)
        result = self.tools.call(
            "inspect_answer_context", {"anchors": [{"sheet": "Actual", "cell": "A31"}], "axis": "row"}
        )
        self.assertTrue(result["focus"]["line_sampled"])
        self.assertTrue({"A31", "DD31"} <= {r["cell"] for r in result["cells"]})
        self.assertLessEqual(len(result["cells"]), 120)

    def test_adjacent_caption_finds_offset_values_in_both_orientations(self):
        sheet = self.book.sheets["Archive"]
        for root, label, amount, total, stray in [
            ("K27", "K28", "M28", "N28", "M26"),
            ("AA11", "AB11", "AB13", "AB14", "Z13"),
        ]:
            with self.subTest(root=root):
                sheet.cells[root] = Cell(root, "Change")
                sheet.cells[label] = Cell(label, "Adjustment")
                sheet.cells[amount] = Cell(amount, 0)
                sheet.cells[total] = Cell(total, 12, f"=12-{amount}")
                sheet.cells[stray] = Cell(stray, 93)
                args = {"anchors": [{"sheet": sheet.name, "cell": root}]}
                result = self.tools.call("inspect_answer_context", args)
                found = {c["cell"]: c for c in result["cells"]}
                self.assertTrue({root, label, amount, total} <= set(found))
                self.assertEqual(found[amount]["value"], 0)
                self.assertEqual(found[total]["formula"], f"=12-{amount}")
                self.assertNotIn(stray, found)
                self.assertTrue(
                    all(c["sheet"] == sheet.name and self.tools.lookup(c["id"]) for c in found.values())
                )
                self.assertLessEqual(len(found), 120)

    def test_extra_context_stops_at_next_label_and_respects_explicit_axis(self):
        sheet = self.book.sheets["Archive"]
        sheet.cells.pop("B2")
        for key, value in [("A1", "Group"), ("A2", "Value"), ("C2", 7), ("D2", "Next"), ("E2", 84)]:
            sheet.cells[key] = Cell(key, value)
        args = {"anchors": [{"sheet": sheet.name, "cell": "A1"}]}
        result = self.tools.call("inspect_answer_context", args)
        found = [c["cell"] for c in result["cells"]]
        self.assertIn("C2", found)
        self.assertNotIn("E2", found)
        self.assertEqual(len(found), len(set(found)))
        focused = self.tools.call("inspect_answer_context", {**args, "axis": "row"})
        self.assertNotIn("C2", {c["cell"] for c in focused["cells"]})

    def test_sampled_axis_keeps_contiguous_heading_qualifiers_and_neighbouring_labels(self):
        from openpyxl.utils import get_column_letter
        from finmodel_audit.sheet_navigation import aligned_cells

        for axis in ("row", "column"):
            def address(n, level=8):
                x, y = (n, level) if axis == "row" else (level, n)
                return get_column_letter(x) + str(y)

            sheet = self.book.sheets["Actual"]
            sheet.cells.clear()
            for n in range(1, 202):
                key = address(n)
                sheet.cells[key] = Cell(key, "Caption" if n <= 5 else n)
            for n in (4, 5, 6):
                key = address(n, 9)
                sheet.cells[key] = Cell(key, "Neighbour" if n < 6 else 42)
            keys, sampled = aligned_cells(sheet, address(1), axis)
            self.assertTrue(sampled)
            self.assertTrue({address(4), address(5), address(4,9), address(5,9)} <= set(keys))
            self.assertNotIn(address(6,9), keys)
            self.assertEqual(len(set(keys)), len(keys))
            self.assertLessEqual(len(keys), 40)

    def test_group_heading_cannot_replace_the_requested_metric(self):
        from finmodel_audit.sheet_navigation import matches_focus

        target = {"sheet": "Archive", "axis": "column", "cell": "Q1", "caption": "Return"}
        common = {"source": "main", "sheet": "Archive"}
        heading = {**common, "cell": "Q1", "value": "Return"}
        value = {**common, "cell": "Q11"}
        self.assertTrue(matches_focus(target, value, [heading]))
        for wrong in ({"source": "other"}, {"sheet": "Actual"}, {"cell": "P11"}):
            self.assertFalse(matches_focus(target, {**value, **wrong}, [heading]))
        self.assertFalse(matches_focus(target, value, [{**heading, "value": "Margin"}]))
        self.assertFalse(matches_focus(target, value, []))

    def test_skip_unknown_key_invalid_axis_and_small_budget_do_not_read(self):
        for result in [
            {"caption": "skip"},
            {"caption": "c9999", "axis": "row"},
            {"caption": "c1", "axis": "sheet"},
        ]:
            with patch("finmodel_audit.question_review._ask", return_value=(result, "rev")):
                self.assertIsNone(choose_sheet(self.model, [], self.functions))
        self.model.meter.max_calls = 15
        with patch("finmodel_audit.question_review._ask") as ask:
            self.assertIsNone(choose_sheet(self.model, [], self.functions))
            ask.assert_not_called()
        self.model._synthesis_action.assert_not_called()
        self.assertFalse(self.tools.ledger())

    def test_no_parallel_layout_no_prompt(self):
        del self.book.sheets["Actual"]
        self.assertFalse(similar_sheets(self.book))
        with patch("finmodel_audit.question_review._ask") as ask:
            self.assertIsNone(choose_sheet(self.model, [], self.functions))
            ask.assert_not_called()
