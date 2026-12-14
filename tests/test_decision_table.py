import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from openpyxl import Workbook

from finmodel_audit.question_review import _check_planned_purpose, _evidence, _expand, _specific_purpose
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools


class DecisionTableTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = directory
        book = Workbook()
        controls = book.active
        controls.title = "Inputs"
        controls["B7"] = 4
        ws = book.create_sheet("Table")
        for addr, value in {"B7":"Milestone","F7":"One","K7":"Two","B8":3,"F8":900,"K8":900,
                            "B9":4,"F9":300,"K9":200,"B21":4,"F21":999,"K21":888,
                            "A30":"Band","A32":"Supply","A35":"Usage","F30":4,"F32":7,"F35":9}.items():
            ws[addr] = value
        path = directory / "fixture.xlsx"
        book.save(path)
        self.tools = ResearchTools(path, directory)
        self.report = ResearchReport(directory, self.tools.version, self.tools.lookup)
        self.report.set_question_plan("Какой вариант выгоднее?", [{"question":"Какова разница на выбранном этапе?",
            "kind":"difference"}], require_kinds=True)
        self.args = {"sheet":"Table","axis_header":"B7","metric_headers":["F7","K7"],
                     "selector_sheet":"Inputs","selector_cell":"B7"}

    def read(self, **change):
        return self.tools.call("inspect_decision_table", {**self.args, **change})

    def evidence(self, page):
        pub = SimpleNamespace(tools=self.tools, report=self.report)
        outgoing = [{"role":"function","name":"inspect_decision_table","content":json.dumps(page)}]
        return _evidence(SimpleNamespace(publication=pub), outgoing, ({"inspected_cells":[]}, {}))

    def test_selects_actual_period_and_publishes_comparison_with_sources(self):
        found = self.read(data_range="B7:K12")
        self.assertEqual(found["match"], "unique")
        refs, pairs, cells, artifacts = self.evidence(found)
        spec = _expand({"id":"q1", "kind":"difference", "left":"v1", "right":"v2"}, refs, pairs)
        result = self.report.record_question_verdict([spec], [])["question_review"]["items"][0]
        self.assertEqual(result["value"], 100)
        self.assertIn("Milestone 4", result["answer"])
        self.assertIn(("Inputs", "B7"), {(r["sheet"],r["cell"]) for r in result["evidence"]})
        self.assertIn("B9", {r["cell"] for r in result["evidence"]})
        wrong = self.tools.call("read_range",{"sheet":"Table","range":"B8"})["cells"][0]["id"]
        spec["left"]["selection"]["axis_value_id"] = wrong
        self.assertEqual(self.report.preview_question_answer(spec)["status"],"needs_revision")

    def test_ambiguous_table_does_not_issue_a_preselected_pair(self):
        found = self.read()
        self.assertEqual(found["match_count"],2)
        self.assertFalse(self.evidence(found)[1])

    def test_independent_purpose_check_reads_the_exact_chosen_captions(self):
        model = Mock()
        model.publication.tools = self.tools
        model.publication.report = self.report
        choice = {"text":"Книга позволяет сравнить два варианта на выбранном этапе.", "captions":["l1", "l2"]}
        captions = {alias: {"source":"main", "sheet":"Table", "cell":addr, "label":label}
                    for alias, addr, label in (("l1","F7","One"),("l2","K7","Two"))}
        with patch("finmodel_audit.question_review._ask",return_value=({"supported":False},"r")):
            _check_planned_purpose(model, choice, captions)
        self.assertFalse(self.report.verified_purpose())
        with patch("finmodel_audit.question_review._ask",return_value=({"supported":True, "action":"сравнить",
                "subject":"два варианта", "source_quote":"Two"},"r")):
            _check_planned_purpose(model, choice, captions)
        self.assertEqual({r["cell"] for r in self.report.verified_purpose()["evidence"]}, {"F7","K7"})

    def test_empty_approval_echo_and_unread_support_do_not_validate_a_purpose(self):
        sources = [{"value":"Budget allocation"}]
        text = "Определить объём средств для оперативного бюджета."
        verdict = {"supported":True, "action":"определить", "subject":"объём средств", "source_quote":"Budget allocation"}
        self.assertTrue(_specific_purpose(text, verdict, sources))
        self.assertFalse(_specific_purpose(text, {"supported":True}, sources))
        self.assertFalse(_specific_purpose(text, {**verdict,"source_quote":"Net worth"}, sources))
        self.assertFalse(_specific_purpose("кто и какое решение принимает с помощью книги",
            {**verdict,"subject":"решение","action":"принимает"}, sources))

    def test_bad_new_obligation_cannot_discard_verified_difference(self):
        refs, pairs, cells, artifacts = self.evidence(self.read(data_range="B7:K12"))
        spec = _expand({"id":"q1","kind":"difference","left":"v1","right":"v2"},refs,pairs)
        partial = self.report.record_question_verdict([spec], [{"bad_field":"unexpected"}])
        self.assertEqual(partial["accepted"],["q1"])
        self.assertFalse(partial["question_review"]["complete"])
        self.assertTrue(self.report.record_question_verdict([],[])["question_review"]["complete"])

    def test_transposed_layout_and_wrong_axis(self):
        found = self.read(axis_header="A30", metric_headers=["A32","A35"])
        self.assertEqual([r["value"] for r in found["rows"][0]["cells"]], [7,9])
        self.assertFalse(self.read(axis_header="B7", metric_headers=["A30","F7"])["complete"])
