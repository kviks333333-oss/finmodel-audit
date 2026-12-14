import sqlite3
import tempfile
import unittest
from pathlib import Path

from finmodel_audit.observed_citations import ObservedCitations
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from test_workbook import write_fixture


class ObservedCitationsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        book = root / "main.xlsx"
        write_fixture(book, '<row r="2"><c r="A2" t="inlineStr"><is><t>Output</t></is></c>'
                      '<c r="B2"><v>36</v></c><c r="C2"><f>B2-19</f><v>17</v></c></row>')
        self.tools = ResearchTools(book, root, attachments={"second.xlsx": book})
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.history = ObservedCitations(self.db)
        self.report = ResearchReport(root, self.tools.version, self.tools.lookup)

    def read(self, source="main"):
        page = self.tools.call("read_range", {"source": source, "sheet": "Model", "range": "A2:B2"})
        self.history.remember("read_range", page)
        return page

    def tool(self, method):
        return self.history.report_tool(method, self.tools.lookup, self.report.question_operands)

    def test_repeated_path_reuses_versioned_result_with_actual_adjacent_cells(self):
        from finmodel_audit.autonomous import _ReadHistory
        history = _ReadHistory(self.db, "audit")
        first = history.call(self.tools, "inspect_calculation_path", {"sheet": "Model", "cell": "C2"})
        second = history.call(self.tools, "inspect_calculation_path", {"sheet": "Model", "cell": "$C$2", "source": "main"})
        self.assertEqual(second["status"], "already_inspected_path")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["inputs"][0]["cell"], "B2")
        other = history.call(self.tools, "inspect_calculation_path", {"sheet": "Model", "cell": "C2", "source": "second.xlsx"})
        self.assertNotEqual(other["id"], first["id"])

    def test_addresses_observed_in_selected_source_and_reopen(self):
        self.read(source="second.xlsx")
        self.assertIsNone(self.history.resolve("Model!B2", self.tools.lookup))
        self.assertIsNone(self.history.resolve("[second.xlsx]Model!C2", self.tools.lookup))
        identifier = self.history.resolve("'[second.xlsx]Model'!$b$2", self.tools.lookup)
        self.assertEqual(self.tools.lookup(identifier)["source"], "second.xlsx")
        self.assertIsNone(self.history.resolve("[second.xlsx]Model!B2", lambda _: None))
        self.assertEqual(ObservedCitations(self.db).resolve("[second.xlsx]Model!B2", self.tools.lookup), identifier)

    def test_valid_numeric_finding_reuses_original_cells_only(self):
        page = self.read()
        save_number = self.tool(self.report.record_cell_value)
        number = save_number.invoke({"section": "business","value_id": "Model!B2","label_ids": ["Model!A2"]})
        self.assertEqual(number["status"], "recorded")
        observation = {"section": "audit", "kind": "fact", "title": "Итог", "detail": "Значение 36.",
                       "decision_relevance": "Проверяем величину строки.", "period": "период неизвестен",
                       "unit": "единица неизвестна", "evidence_ids": [number["finding_id"]]}
        call = self.tool(self.report.record_finding)
        saved = call.invoke(observation)
        self.assertEqual(saved["status"], "recorded")
        original = [page["cells"][1]["id"], page["cells"][0]["id"]]
        self.assertEqual(self.report.record_finding(**(observation | {"evidence_ids": original}))["finding_id"],
                         saved["finding_id"])
        mismatch = call.invoke(observation | {"detail":"Значение 300."})
        self.assertEqual(mismatch["status"], "needs_revision")
        self.assertEqual(mismatch["unresolved_citations"], [])
        self.assertIn("Model!A2", {x["address"] for x in mismatch["observed_cells"]})
        self.assertEqual(call.invoke(observation | {"evidence_ids":[saved["finding_id"]]})["status"], "needs_revision")

    def test_invalid_choice_returns_menu_while_accepted_sibling_survives(self):
        self.read()
        call = self.tool(self.report.record_cell_values)
        result = call.invoke({"section":"business","values":[{"value_id":"Model!B2","label_ids":["Model!A2"]},
                              {"value_id":"val_imagined","label_ids":["Model!A2"]}]})
        self.assertEqual(len(result["accepted_findings"]), 1)
        self.assertEqual(result["unresolved_citations"], ["val_imagined"])
        self.assertEqual({r["address"] for r in result["observed_cells"]}, {"Model!A2", "Model!B2"})
