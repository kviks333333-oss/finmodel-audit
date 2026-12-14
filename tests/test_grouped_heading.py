"""Cross-block labels require structural evidence and are rechecked on every read."""

from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook

from finmodel_audit.grouped_heading import grouped_heading
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.workbook import Cell


class GroupProofTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wb = Workbook()
        ws = wb.active
        for address, value in {
            "C2": "East",
            "F2": "West",
            "D3": "Net",
            "G3": "Net",
            "B7": "Cash",
            "D7": 14,
            "G7": 17,
        }.items():
            ws[address] = value
        wb.save(path / "model.xlsx")
        tools = ResearchTools(path / "model.xlsx", path)
        grid = tools._book("main").sheets[ws.title].cells
        for address, value, formula in (("D7", 14, "=D5-D6"), ("G7", 17, "=G5-G6")):
            grid[address] = Cell(address, value, formula, "normal")
        rows = tools.call("read_range", {"sheet": ws.title, "range": "B2:G7"})["cells"]
        self.records = {r["cell"]: tools.lookup(r["id"]) for r in rows if r.get("value") is not None}
        self.report = ResearchReport(path, tools.version, tools.lookup)
        self.report.set_question_plan(
            "Покажи средства на востоке.", [{"kind": "value", "question": "Сумма на востоке"}]
        )
        self.operand = {
            "value_id": self.records["D7"]["id"],
            "label_ids": [self.records[k]["id"] for k in ("B7", "D3")],
        }
        self.group = ["C2", "F2", "G3", "G7"]

    def test_group_disambiguates_identical_subtotals_and_retains_sources(self):
        self.assertEqual(grouped_heading(self.records, "D7", ["B7", "D3"]), self.group)
        self.operand["group_ids"] = [self.records[k]["id"] for k in self.group]
        result = self.report.record_question_answers([{"id": "q1", "kind": "value", "left": self.operand}])
        self.assertEqual(result["status"], "recorded", result)
        item = self.report.question_review()["items"][0]
        self.assertIn("East", item["answer"])
        self.assertNotIn("West", item["answer"])
        self.assertEqual({i["cell"] for i in item["evidence"]}, set(self.records))
        self.operand["group_ids"].reverse()
        self.assertEqual(
            self.report.preview_question_answer({"id": "q1", "kind": "value", "left": self.operand})[
                "status"
            ],
            "needs_revision",
        )

    def test_wrong_metric_source_version_or_formula_never_confirms_group(self):
        for k, change in (
            ("G7", dict(formula="=G6-G5")),
            ("G3", dict(value="Gross")),
            ("F2", dict(source_version="different")),
            ("C2", dict(value="West")),
            ("G3", dict(sheet="Other")),
            ("D7", dict(formula=None)),
            ("C2", dict(cell="B2")),
        ):
            cells = {**self.records, k: {**self.records[k], **change}}
            self.assertIsNone(grouped_heading(cells, "D7", ["B7", "D3"]), change)
        self.assertIsNone(grouped_heading(self.records, "D7", ["D3"]))

    def test_transposed_blocks(self):
        coords = {"C2": "B3", "F2": "B6", "D3": "C4", "G3": "C7", "B7": "G2", "D7": "G4", "G7": "G7"}
        cells = {k: {**r, "cell": coords[k]} for k, r in self.records.items()}
        cells["D7"]["formula"] = "=E4-F4"
        cells["G7"]["formula"] = "=E7-F7"
        self.assertEqual(grouped_heading(cells, "D7", ["C2", "D3"]), None)
        self.assertEqual(grouped_heading(cells, "D7", ["B7", "D3"]), self.group)
