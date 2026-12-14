"""Regression tests for a funded calculation surviving an unrelated publishing failure."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from finmodel_audit.autonomous_publication import PublicationContext
from finmodel_audit.publication_repair import replace_rejected_findings
from finmodel_audit.purpose_review import review_open_purpose
from finmodel_audit.research_report import FILENAME, ResearchReport, read_publication
from finmodel_audit.server import _report_revision
from finmodel_audit.report import render_html


class PublicationItemTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.records = {"cell_1": {"id":"cell_1", "kind":"cell", "workbook_version":"book",
                        "sheet":"Output", "cell":"C5", "value":"Expected distribution to owners", "complete":True}}
        self.report = ResearchReport(self.root, "book", self.records.get)
        self.context = PublicationContext.__new__(PublicationContext)
        self.purpose = "Книга помогает определить доступную выплату собственникам."

    def test_only_verified_versioned_purpose_can_survive_partial_and_restart(self):
        self.assertEqual(self.report.record_verified_purpose(self.purpose, ["cell_1"])["status"], "recorded")
        reopened = ResearchReport(self.root, "book", self.records.get)
        self.assertEqual(reopened.record_verified_purpose("Выплата 500.", ["cell_1"])["status"], "needs_revision")
        self.assertEqual(reopened.record_verified_purpose("Долг отсутствует.", ["cell_1"])["status"], "needs_revision")
        self.assertEqual(reopened.record_verified_purpose("Иное назначение", ["unknown"])["status"], "needs_revision")
        partial = reopened.publish_partial("Лимит.")
        self.assertEqual(partial["research"]["purpose"], self.purpose)
        self.assertEqual(partial["research"]["purpose_evidence"][0]["cell"], "C5")
        html = render_html({**partial, "engine":"deepagents"})
        self.assertIn("Output!C5", html)
        self.assertIn(self.purpose, html)

    def test_rejected_purpose_cannot_be_restated_in_an_otherwise_valid_full_report(self):
        self.report.reject_purpose("Книга нужна для расчёта налога.")
        sections = []
        for section in ("audit", "assumptions", "quality", "business"):
            item = {"kind":"fact", "title":"Выплаты", "detail":"Таблица распределяемых выплат.",
                    "decision_relevance":"Проверка размера.", "evidence_ids":["cell_1"]}
            sections.append({"section":section, "findings":[item], "summary":section})
        self.assertEqual(self.report.publish_report("Книга определяет налог.",sections)["status"],"published")
        report = self.report.load_report()
        self.assertEqual(report["research"]["completion"],"partial")
        self.assertNotIn("налог", report["research"]["purpose"])
        self.assertTrue(all(stage["observations"] for stage in report["stages"]))

    def test_title_template_cannot_enter_the_record_even_if_the_model_verified_it(self):
        for proposed in ("кто и какое решение принимает с помощью книги",
                         "одно предложение: кто и какое решение принимает с помощью книги",
                         "<назначение проверенной книги>", "Укажите, какую задачу решает расчёт.",
                         "Есть ли смысл увеличивать лимит на условиях этой книги?"):
            with self.subTest(proposed=proposed):
                self.assertEqual(self.report.record_verified_purpose(proposed, ["cell_1"])["status"],"needs_revision")
                self.assertIsNone(self.report.verified_purpose())
        purpose = "Определить, кому выдать кредит с учётом доступного лимита."
        self.assertEqual(self.report.record_verified_purpose(purpose, ["cell_1"])["status"],"recorded")
        self.assertTrue(self.report.publish_partial("Лимит.")["research"]["purpose_evidence"])

    def test_historical_publication_and_raw_snapshot_safe_views_preserve_original_files(self):
        template = "кто и какое решение принимает с помощью книги"
        snapshot = {"engine":"deepagents", "job_id":"job", "stages":[], "research":{"purpose":template,
                      "purpose_evidence":[{"sheet":"Output","cell":"C5"}], "purpose_evidence_ids":["cell_1"],
                      "completion":"complete","revision":1,"open_questions":[],"finding_ids":[]}}
        raw = self.root / "original.json"
        raw.write_text(json.dumps(snapshot))
        publication = self.root / FILENAME
        storage = Mock()
        storage.report_path.return_value = raw
        storage.output_dir.return_value = self.root
        original_bytes = raw.read_bytes()
        for saved in (False,True):
            if saved:
                state = {"workbook_version":"book","revisions":[snapshot],"drafts":{},"findings":{},"answers":{},
                         "verified_purpose":{"text":template,"evidence_ids":["cell_1"]}}
                publication.write_text(json.dumps(state))
                evidence_bytes = publication.read_bytes()
                self.assertEqual(read_publication(self.root,revision=1)["research"]["completion"],"partial")
                self.assertIsNone(self.report.verified_purpose())
                self.assertEqual(publication.read_bytes(), evidence_bytes)
            view = _report_revision(storage, "job", 1)
            self.assertNotIn(template, render_html(view))
            self.assertNotIn("purpose_evidence",view["research"])
            self.assertNotIn("purpose_evidence_ids",view["research"])
            self.assertEqual(view["research"]["completion"],"partial")
            self.assertEqual(raw.read_bytes(),original_bytes)
            if saved:
                self.assertEqual(publication.read_bytes(),evidence_bytes)
                self.assertEqual(self.report.publish_partial("Повтор.")["research"]["completion"],"partial")

    def test_stale_purpose_source_is_not_published(self):
        self.report.record_verified_purpose(self.purpose, ["cell_1"])
        self.records["cell_1"]["workbook_version"] = "other"
        self.assertIsNone(self.report.verified_purpose())
        self.assertNotIn("purpose_evidence", self.report.publish_partial("Лимит.")["research"])

    def test_repair_only_the_failing_item_leave_siblings_and_other_sections_intact(self):
        fact = {"kind":"fact", "title":"Выплаты", "detail":"Таблица выплат.", "decision_relevance":"Проверка.",
                "evidence_ids":["e1"]}
        rejected = {**fact, "evidence_ids":["imagined"]}
        draft = {"purpose":"Модель выплат.", "sections":[
            {"section":"business","summary":"Выплаты.", "findings":[fact,rejected]}]}
        aliases = {"e1":"cell_1"}
        _, issues = self.context.resolve_publication_items(draft, aliases)
        self.assertEqual([(i["section"], i["index"]) for i in issues], [("business",1)])
        kept = self.report.retain_candidates([{"section":"business","findings":[{**fact,"evidence_ids":["cell_1"]},rejected]}])
        self.assertEqual(len(kept),1)
        limit = {"kind":"limitation","title":"Источник", "detail":"Требуется сверка выпуска.", "decision_relevance":"Проверка размера.",
                 "limitation":"Запросить решение о выпуске.","evidence_ids":[]}
        patch_item = {"section":"business","index":1,"finding":limit}
        fixed = replace_rejected_findings(draft,[patch_item],issues)
        restored, issues = self.context.resolve_publication_items(fixed,aliases)
        self.assertEqual(issues,[])
        self.assertEqual(restored["sections"][0]["findings"][0]["evidence_ids"],["cell_1"])
        accepted = self.report.retain_candidates(restored["sections"])
        self.assertEqual(len(accepted),2)
        self.assertEqual(kept[0]["finding_id"],accepted[0]["finding_id"])
        for key in (0,2):
            with self.assertRaises(ValueError):
                replace_rejected_findings(draft,[{**patch_item, "index":key}],[{"section":"business","index":1}])

    def test_open_purpose_verifier_rejects_plausible_but_unsupported_conclusion(self):
        model = Mock()
        model.meter.mode = "audit"
        model.publication.goal = ""
        model.publication.report = self.report
        model.meter.max_calls = 36
        model.meter.summary.return_value = {"requests": 10}
        model.meter.reason.return_value = None
        model.meter.trace.return_value = []
        model.publication.material.return_value = ({"inspected_cells":[{"sheet":"Output","source":"main",
                   "cells":[{"ref":"e1","cell":"C5","value":self.records["cell_1"]["value"]}]}]}, {"e1":"cell_1"})
        with patch("finmodel_audit.purpose_review._ask", side_effect=[
            ({"text":"Книга определяет ставку налога.","refs":["e1"]},"r"), ({"supported":False},"v")]):
            review_open_purpose(model,[{"name":"read_range"}])
        self.assertIsNone(self.report.verified_purpose())
        with patch("finmodel_audit.purpose_review._ask", side_effect=[
            ({"text":self.purpose,"refs":["e1"]},"r"), ({"supported":True},"v")]):
            review_open_purpose(model,[{"name":"read_range"}])
        self.assertEqual(self.report.verified_purpose()["text"],self.purpose)
