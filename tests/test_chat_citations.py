import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from finmodel_audit.observed_citations import ObservedCitations
from finmodel_audit.publication_repair import repair_answer_citations
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from test_workbook import write_fixture


class ChatCitationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        book = root / "example.xlsx"
        write_fixture(book, '<row r="2"><c r="B2" t="inlineStr"><is><t>Затраты 2031, руб.</t></is></c>'
                            '<c r="C2" t="inlineStr"><is><t>Продажи 2031, USD</t></is></c></row>'
                            '<row r="3"><c r="B3"><v>54</v></c></row>')
        tools = ResearchTools(book, root)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        citations = ObservedCitations(db)
        page = tools.call("read_range", {"sheet": "Model", "range": "B2:C3"})
        citations.remember("read_range", page)
        ResearchReport(root, tools.version, tools.lookup).publish_partial("Проверены не все листы.")
        chat = ResearchReport(root, tools.version, tools.lookup, request_id="turn1")
        self.action = citations.report_tool(chat.answer_followup, tools.lookup)
        self.model = Mock()
        self.model.meter.trace.return_value = [{"tool": "answer_followup"}]
        self.model.publication.tools = tools
        self.model.publication.goal = "Какие затраты?"
        self.model.history.citations = citations
        self.args = {"answer": "Затраты составляют 54 руб.", "evidence_ids": ["Model!B3"]}
        rejected = self.action.invoke(self.args)
        self.assertEqual(rejected["status"], "needs_revision")
        self.outgoing = [{"role": "assistant", "function_call": {"name": "answer_followup", "arguments": self.args}},
                         {"role": "function", "name": "answer_followup", "content": json.dumps(rejected)}]

    def choose(self, address):
        def answer(model, prompt, payload, *args, **kwargs):
            key = next(k for k, v in payload["options"].items() if v["address"] == address)
            return {"add": [key]}, "r"
        with patch("finmodel_audit.question_review._ask", side_effect=answer):
            repair_answer_citations(self.model, self.outgoing)
        name, args, _, generation = self.model._synthesis_action.call_args.args
        self.assertEqual((name, generation), ("answer_followup", "chat_citations"))
        self.assertEqual(args["answer"], self.args["answer"])
        self.assertEqual(self.args["evidence_ids"], ["Model!B3"])
        return self.action.invoke(args)["status"]

    def test_selected_label_validated_in_original_chat(self):
        self.assertEqual(self.choose("Model!B2"), "published")

    def test_different_column_currency_does_not_authorise_claim(self):
        self.assertEqual(self.choose("Model!C2"), "needs_revision")

    @patch("finmodel_audit.question_review._ask", return_value=({"add": ["unseen"]}, "r"))
    def test_never_invents_cells_or_repeats_repair(self, ask):
        repair_answer_citations(self.model, self.outgoing)
        self.model.meter.record_action.assert_called_once()
        self.model.meter.trace.return_value = [{"tool": "answer_followup", "generation": "chat_citations"}]
        repair_answer_citations(self.model, self.outgoing)
        ask.assert_called_once()
        self.model._synthesis_action.assert_not_called()
