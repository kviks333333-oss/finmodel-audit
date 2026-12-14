"""Selected static paths stay connected, versioned and honest across layouts."""
import tempfile
import unittest
from pathlib import Path

from finmodel_audit.calculation_path import build_path
from finmodel_audit.references import DependencyGraph
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.workbook import Cell
from test_references import workbook
from test_workbook import write_fixture


class CalculationPathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.file = self.root / "source.xlsx"

    def test_receipt_points_forward_and_back_binds_versions_and_checks_independent_cache(self):
        rows = ('<row r="1"><c r="A1" t="inlineStr"><is><t>Projection</t></is></c>'
                '<c r="C1"><v>9</v></c><c r="F1"><v>4</v></c></row>'
                '<row r="8"><c r="A8" t="inlineStr"><is><t>Available</t></is></c>'
                '<c r="G8"><f>C1-F1</f><v>6</v></c></row>'
                '<row r="20"><c r="D20"><f>G8*2</f><v>12</v></c></row>'
                '<row r="25"><c r="N25"><f>D20+1</f><v>13</v></c></row>')
        write_fixture(self.file, rows)
        state = self.root / "state"
        tools = ResearchTools(self.file, state, attachments={"other": self.file})
        reply = tools.call("inspect_calculation_path", {"source": "other", "sheet": "Model", "cell": "$G$8"})
        self.assertEqual(reply["anchor"]["cell"], "G8")
        self.assertIn("Available", [label["value"] for label in reply["anchor"]["nearby_labels"]])
        nodes = [n["cell"] for n in reply["nodes"]]
        self.assertEqual({(nodes[e["from"]], nodes[e["to"]]) for e in reply["edges"]},
                         {("C1", "G8"), ("F1", "G8"), ("G8", "D20"), ("D20", "N25")})
        self.assertEqual(reply["reconciliation"]["status"], "differs_from_cache")
        self.assertEqual(reply["reconciliation"]["recomputed"], 5)
        record = ResearchTools(self.file, state, attachments={"other": self.file}).lookup(reply["id"])
        self.assertTrue(record["complete"])
        self.assertEqual(record["path"]["edges"], reply["edges"])
        self.assertEqual(record["result"], {"saved_value": 6})
        self.assertIn("A8", {r["cell"] for r in record["evidence"]})
        self.assertTrue(all(r["source"] == "other" and r["source_version"] == tools.version for r in record["evidence"]))
        self.assertNotEqual(tools.call("inspect_calculation_path", {"sheet":"Model","cell":"G8"})["id"], reply["id"])
        write_fixture(self.file, rows.replace("<v>9</v>", "<v>10</v>"))
        self.assertIsNone(ResearchTools(self.file, state, attachments={"other": self.file}).lookup(reply["id"]))
        self.assertIn("changed", tools.call("inspect_calculation_path", {"sheet":"Model","cell":"G8"})["limitations"][0])

    def test_ranges_names_dynamic_and_disconnected_are_not_implied_complete(self):
        cells = [Cell("A1", 4), Cell("A2", 6), Cell("B4", 10, "=SUM(A1:A3)", "normal"),
                 Cell("B7", 3, '=B4+INDIRECT("D1")', "normal"), Cell("G9", 4, "=Price", "normal")]
        wb = workbook({"Main": cells, "Exit tab": [Cell("K50", 20, "=Main!B4*2", "normal")]},
                      names=[{"name": "Price", "value": "Main!$A$1"}])
        graph = DependencyGraph(wb)
        def path(cell):
            return build_path(graph, ("Main", cell), lambda sheet, addr: {"cell": addr, "sheet": sheet})
        linked = path("B4")
        self.assertEqual(linked["reconciliation"]["status"], "matches_cache")
        self.assertEqual(linked["reconciliation"]["input_count"], 2)
        self.assertIn({"sheet": "Exit tab", "cell": "K50"}, linked["nodes"])
        self.assertFalse(linked["coverage"]["consumers"]["complete"])
        self.assertIn("unresolved_formulas_elsewhere_may_reference_this_cell", linked["coverage"]["consumers"]["limits"])
        dynamic = path("B7")
        self.assertIn("dynamic_reference", {i["code"] for i in dynamic["coverage"]["inputs"]["issues"]})
        self.assertEqual(dynamic["reconciliation"]["status"], "not_recomputed")
        named = path("G9")
        self.assertIn({"sheet":"Main", "cell":"A1"}, named["nodes"])
        self.assertEqual(named["reconciliation"]["status"], "not_recomputed")
        self.assertFalse(path("Z90")["edges"])
        self.assertIn({"sheet": "Main", "cell": "B4"}, path("A3")["nodes"])

    def test_scalar_subset_declines_spills_cycles_cacheless_and_missing_sources(self):
        formulas = [Cell("B3", 8, "=A1:A2+3", "normal"), Cell("C3", None, "=A1+2", "normal"),
                    Cell("D3", 9, "=C3+1", "normal"), Cell("F3", 1, "=F3+1", "normal"),
                    Cell("E3", 0, "=1/0", "normal")]
        graph = DependencyGraph(workbook({"Numbers":[Cell("A1", 2), Cell("A2", 3), *formulas]}))
        def status(addr):
            return build_path(graph, ("Numbers", addr), lambda ws, a: {"cell": a})["reconciliation"]
        self.assertEqual(status("B3")["reason"], "range_outside_sum")
        self.assertEqual(status("C3")["status"], "no_numeric_cache")
        self.assertEqual(status("C3")["recomputed"], 4)
        for addr in ("D3", "F3", "E3"):
            self.assertEqual(status(addr)["status"], "not_recomputed")

    def test_high_fanout_returns_a_connected_sample_and_discloses_omissions(self):
        graph = DependencyGraph(workbook({"Wide": [Cell("C1", 4), *[
            Cell(f"E{i}", 5, "=C1+1", "normal") for i in range(1, 145)
        ]]}))
        data = build_path(graph, ("Wide", "C1"), lambda ws, a: {"cell": a})
        self.assertLessEqual(len(data["nodes"]), 8)
        self.assertTrue(all(e["from"] == 0 for e in data["edges"]))
        self.assertEqual({e["to"] for e in data["edges"]}, set(range(1,len(data["nodes"]))))
        self.assertTrue({"display_sample", "node_limit"}.issubset(data["coverage"]["consumers"]["limits"]))

    def test_report_reopens_only_observed_paths_and_escapes_workbook_content_in_html(self):
        from finmodel_audit.research_report import ResearchReport
        from finmodel_audit.report import render_html

        rows = ('<row r="1"><c r="A1" t="inlineStr"><is><t>&lt;script&gt;probe&lt;/script&gt;</t></is></c>'
                '<c r="B1"><v>2</v></c><c r="C1"><f>B1*3</f><v>6</v></c>'
                '<c r="D1"><f>C1+1</f><v>7</v></c><c r="E1"><f>D1*2</f><v>14</v></c></row>')
        write_fixture(self.file, rows)
        state = self.root / "state"
        tools = ResearchTools(self.file, state)
        contract = ResearchReport(self.root / "unexplored", tools.version, tools.lookup, observed_path_ids=tools.observed_path_ids)
        empty = contract.publish_partial("Остановлен исследовательский прогон.")
        self.assertNotIn("calculation_paths", empty)
        self.assertNotIn("Цепочки расчётов", render_html({**empty, "engine":"deepagents"}))
        # No result is displayed until at least one real edge was observed for an agent-chosen anchor.
        for cell in ("Z100", "C1", "D1", "E1"):
            tools.call("inspect_calculation_path", {"sheet":"Model", "cell":cell})
        fresh = ResearchTools(self.file, state)
        contract = ResearchReport(self.root / "published", fresh.version, fresh.lookup, observed_path_ids=fresh.observed_path_ids)
        contract.publish_partial("Остановлен исследовательский прогон.")
        saved = contract.load_report()
        paths = saved["calculation_paths"]
        self.assertEqual([p["anchor"]["cell"] for p in paths], ["C1", "D1"])
        self.assertEqual([paths[0]["nodes"][i]["cell"] for i in paths[0]["chain"]], ["C1", "D1", "E1"])
        html = render_html({**saved, "engine": "deepagents"})
        self.assertIn("Цепочки расчётов", html)
        self.assertIn("Model!C1 → Model!D1 → Model!E1", html)
        self.assertIn("=B1*3", html)
        self.assertIn("&lt;script&gt;probe", html)
        self.assertNotIn("<script>probe", html)
