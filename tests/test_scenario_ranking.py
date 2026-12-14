import sqlite3
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from finmodel_audit.observed_citations import ObservedCitations
from finmodel_audit.research_tools import ResearchTools


class ScenarioRankingTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.directory / "fixture.xlsx"
        self.book = Workbook()
        self.sheet = self.book.active
        self.sheet.title = "Options"
        self.sheet.append(["Load", "Income", "Volume"])
        for step, income, volume in [(0.1, 21, 1000), (0.25, 30, 2000), (0.4, 17, 3000)]:
            self.sheet.append([step, income, volume])
            self.sheet.cell(self.sheet.max_row, 1).number_format = "0%"
        self.args = {"sheet": "Options", "axis_header": "A1", "metric_headers": ["B1"],
                     "data_range": "A1:B4", "objective":"max"}

    def compare(self, **args):
        self.book.save(self.file)
        self.tools = ResearchTools(self.file, self.directory)
        return self.tools.call("inspect_decision_table", {**self.args, **args})

    def test_gap_is_computed_before_rounding_and_rates_use_points(self):
        for i, val in enumerate([0.05392, 0.07907, 0.0841], 2):
            point = self.sheet[f"B{i}"]
            point.value = val
            point.number_format = "0.00%"
        proof = self.compare(objective="min")["comparison"]
        self.assertAlmostEqual(proof["gap"], 2.515)
        self.assertEqual(proof["gap_unit"], "п.п.")

    def test_tied_second_is_explicit(self):
        self.sheet["B4"] = 21
        comparison = self.compare()["comparison"]
        self.assertTrue(comparison["runner_up_tied"])
        self.assertIn("Один из вариантов", comparison["statement"])

    def test_selects_all_rows_version_binds_and_stores_statement(self):
        page = self.compare()
        compare = page["comparison"]
        self.assertEqual(compare["status"], "unique")
        self.assertEqual([(c["scenario_cell"], c["value_cell"]) for c in compare["candidates"]],
                         [("A2","B2"),("A3","B3"),("A4","B4")])
        self.assertEqual(compare["winner"]["scenario"], .25)
        self.assertEqual(compare["winner"]["value"], 30)
        self.assertEqual(compare["runner_up"]["scenario_cell"], "A2")
        self.assertIn("25%", compare["statement"])
        receipt = self.tools.lookup(compare["id"])
        self.assertEqual(receipt["result"]["statement"], compare["statement"])
        self.assertEqual({"A1","B1","A2","B2","A3","B3","A4","B4"},
                         {c["cell"] for c in receipt["evidence"]})
        self.assertEqual(self.tools.lookup(receipt["winner"]["value_id"])["value"],30)
        self.sheet["B3"] = 31
        other = self.compare()
        self.assertNotEqual(other["id"], page["id"])
        self.assertIsNone(self.tools.lookup(page["id"]))

    def test_ranked_cells_can_be_reused_by_exact_address(self):
        page = self.compare()
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        seen = ObservedCitations(database)
        seen.remember("inspect_decision_table", page)
        winner = page["comparison"]["winner"]
        self.assertEqual(seen.resolve("Options!A3", self.tools.lookup), winner["scenario_id"])
        self.assertEqual(seen.resolve("Options!B3", self.tools.lookup), winner["value_id"])
        self.assertIsNone(seen.resolve("Options!C3", self.tools.lookup))

    def test_transposed_minimum(self):
        self.sheet["B9"] = "Fleet"
        self.sheet["B12"] = "Maintenance per vehicle"
        for col, option, cost in [("C","Old", 35),("D","New",17),("E","Lease",24)]:
            self.sheet[col+"9"] = option
            self.sheet[col+"12"] = cost
        compare = self.compare(axis_header="B9", metric_headers=["B12"], data_range="B9:E12", objective="min")["comparison"]
        self.assertEqual(compare["winner"]["scenario"], "New")
        self.assertEqual(compare["runner_up"]["value_cell"], "E12")

    def test_numeric_period_as_single_fixed_metric_heading(self):
        self.sheet["B1"] = 2032
        self.sheet["E10"] = "thousand USD"
        result = self.compare(context_cells=["E10"])["comparison"]
        self.assertIn("2032", result["statement"])
        self.assertEqual(result["winner"]["value_cell"], "B3")
        self.assertEqual(len(result["context_ids"]), 1)

    def test_no_winner_with_incomplete_scope(self):
        for rectangle in ("A1:B3", "A3:B4"):
            with self.subTest(rectangle=rectangle):
                r = self.compare(data_range=rectangle)["comparison"]
                self.assertIn("selected_range_cuts_contiguous_scenarios", r["limitations"])
                self.assertIsNone(r["winner"])
        self.assertIn("2 to 64", self.compare(data_range="A1:B130")["limitations"][0])
        self.sheet["A5"] = .9
        self.assertIn("selected_range_cuts_contiguous_scenarios", self.compare()["comparison"]["limitations"])

    def test_no_winner_on_tie_duplicate_missing_or_mixed_units(self):
        for addr, value, fmt, reason in [
            ("B2",30,"General","no_unique_winner"), ("A3",.1,"0%","duplicate_scenario_label"),
            ("B3",None,"General","missing_scenario_or_numeric_value"), ("B3",30,"0%","incompatible_units_or_scales")
        ]:
            with self.subTest(reason=reason):
                cell = self.sheet[addr]
                saved = (cell.value, cell.number_format)
                cell.value, cell.number_format = value, fmt
                compare = self.compare()["comparison"]
                self.assertIn(reason, compare["limitations"])
                self.assertFalse(compare["complete"])
                self.assertFalse(compare["statement"])
                cell.value, cell.number_format = saved

    def test_ratios_at_exact_common_selector_and_ambiguous_match(self):
        self.book.create_sheet("Control")["D9"] = .25
        self.book["Control"]["D9"].number_format = "0%"
        self.sheet["B1"] = "Build"
        self.sheet["C1"] = "Buy"
        args = dict(selector_sheet="Control", selector_cell="D9", metric_headers=["B1","C1"],data_range="A1:C4")
        page = self.compare(**args)
        r = page["comparison"]
        self.assertEqual(r["winner"]["scenario_cell"], "C1")
        self.assertEqual(r["winner"]["value_cell"], "C3")
        self.assertEqual(r["selector_id"], page["selector"]["id"])
        self.assertIn(page["rows"][0]["axis_value"]["id"], r["context_ids"])
        self.assertIn("25%",r["statement"])
        self.sheet["A4"] = .25
        ambiguous = self.compare(**args)["comparison"]
        self.assertFalse(ambiguous["complete"])
        self.assertIn("selector_not_unique_in_table", ambiguous["limitations"])
