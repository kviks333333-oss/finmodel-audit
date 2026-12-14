from pathlib import Path
import tempfile
import unittest

from finmodel_audit.research_tools import ResearchTools
from test_workbook import write_fixture


class ClaimScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "scope.xlsx"
        write_fixture(path, '<row r="2"><c r="A2" t="inlineStr"><is><t>Barrier / toll</t></is></c>'
                      '<c r="B2"><v>4</v></c><c r="C2"><f>B2*2</f><v>8</v></c></row>')
        self.tools = ResearchTools(path, Path(tmp.name) / "audit")

    def test_label_and_observed_formula_input(self):
        page = self.tools.call("inspect_claim_scope", {"queries": ["barrier toll", "tolls"],
                               "target_sheet": "Model", "target_cell": "C2"})
        self.assertEqual(page["counts"], {"barrier toll": 1, "tolls": 0})
        values = page["matches"]["barrier toll"][0]["adjacent_values"]
        self.assertTrue(next(v for v in values if v["cell"] == "B2")["observed_as_precedent"])
        self.assertEqual(self.tools.lookup(page["id"])["result"]["statement"], page["statement"])

    def test_literal_absence_and_empty_scope_are_distinct(self):
        call = lambda **args: self.tools.call("inspect_claim_scope", {"queries": ["bar"], "sheet": "Model", **args})
        self.assertEqual(call(range="A2:B2")["outcome"], "not_found")
        self.assertEqual(call(range="B2:C2")["outcome"], "inconclusive")
        self.assertFalse(call(range="B2:C2")["complete"])
        self.assertIn("limitations", call(target_cell="C2"))
