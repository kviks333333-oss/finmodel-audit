from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from finmodel_audit.research_tools import ResearchTools
from test_workbook import write_fixture


class CaptionSearchTests(unittest.TestCase):
    def test_conflicting_choices_for_a_blank_do_not_suppress_independent_valid_values(self):
        from finmodel_audit.table_review import _confirm_table

        def observed(cell, value):
            return {"sheet": "Schedule", "id": cell, "cell": cell, "value": value}

        def item(cell, amount):
            return {"value": observed(cell, amount), "row_heading": observed("A7", "Limit"),
                    "column_heading": observed("B2", "Contract")}

        empty = {**item("B7", None), "index": 0, "alternatives": [item("E9", 11), item("K19", 31)]}
        direct = item("C12", 42)
        with patch("finmodel_audit.table_review._choice", return_value=({"keep": [2, 3, 4, 99]}, "v1")):
            result, _ = _confirm_table(None, "Compare contracts", {"intersections": [empty, direct]})
        self.assertEqual([c["value_id"] for c in result["values"]], ["C12"])

    def test_multiline_labels_separate_periods_and_keep_duplicate_block_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cycles.xlsx"
            write_fixture(path, '<row r="2"><c r="C2" t="inlineStr"><is><t>Plan&#10;A</t></is></c>'
                          '<c r="G2" t="inlineStr"><is><t>Plan A</t></is></c></row>'
                          '<row r="4"><c r="A4" t="inlineStr"><is><t>Cycle 1</t></is></c></row>'
                          '<row r="8"><c r="A8" t="inlineStr"><is><t>Cycle 10</t></is></c></row>')
            tools = ResearchTools(path, Path(tmp) / "receipts")
            result = tools.call("locate_table_labels", {"queries": ["plan a", "cycle 1", "royalty"]})
            self.assertEqual([q["total"] for q in result["queries"]], [2, 1, 0])
            self.assertEqual([m["cell"] for m in result["queries"][0]["matches"]], ["C2", "G2"])
            self.assertEqual(result["queries"][1]["matches"], [{"sheet": "Model", "cell": "A4"}])
            self.assertTrue(all(tools.lookup(c["id"])["value"] == c["value"] for c in result["cells"]))
            self.assertEqual(result["sheets_searched"], 1)
            self.assertEqual(tools.call("locate_table_labels", {"queries": ["---"]})["error"],
                             "tool_request_incomplete")
