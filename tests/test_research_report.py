"""Autonomous publication and revision rules using service-issued evidence records."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from finmodel_audit.research_report import (
    PublicationError,
    SECTIONS,
    ResearchReport,
    read_publication,
    read_replies,
)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.source = "version-a"
        self.receipts = {}
        self.cell("src-n", "F7", 85)
        self.cell("src-unit", "E7", "млн руб.")
        self.cell("src-year", "F1", 2028)
        self.report = ResearchReport(self.output, self.source, self.receipts.get)

    def cell(self, identifier, address, value, **overrides):
        self.receipts[identifier] = {
            "id": identifier,
            "kind": "cell",
            "workbook_version": self.source,
            "sheet": "Потоки",
            "cell": address,
            "value": value,
            "formula": None,
            "complete": True,
            **overrides,
        }

    def fact(self, **overrides):
        args = {
            "section": "business",
            "kind": "fact",
            "title": "Остаток денежных средств",
            "detail": "На конец периода остаток составляет 85 млн руб.",
            "decision_relevance": "Определяет запас ликвидности.",
            "period": "2028",
            "unit": "млн руб.",
            "basis": "forecast",
            "evidence_ids": ["src-n", "src-year", "src-unit"],
        }
        return self.report.record_finding(**{**args, **overrides})

    def specs(self, ids):
        findings = []
        for section, summary in {
            "audit": "Сумма взята из итоговой строки.",
            "assumptions": "Даты поступлений ожидают подтверждения.",
            "quality": "Проверен только указанный остаток.",
            "business": "Запас ликвидности определяет доступный остаток.",
        }.items():
            extra = []
            if section != "business":
                result = self.report.record_finding(
                    section,
                    "limitation",
                    summary,
                    summary,
                    "Вывод ограничен доступной частью данных.",
                    [],
                    limitation="Нужна расшифровка платежей.",
                )
                extra.append(result["finding_id"])
            findings.append({"section": section, "summary": summary, "finding_ids": [*ids, *extra]})
        return findings

    def publish(self):
        fact = self.fact()["finding_id"]
        self.assertEqual(
            self.report.publish_report("Проверка ликвидности", self.specs([fact]))["status"], "published"
        )
        return fact

    def test_accepts_arbitrary_sheet_and_anchors_fact_to_version(self):
        finding = self.publish()
        snapshot = read_publication(self.output)
        self.assertEqual([s["id"] for s in snapshot["stages"]], list(SECTIONS))
        bullet = snapshot["stages"][3]["observations"][0]
        self.assertEqual(bullet["finding_id"], finding)
        self.assertEqual(
            bullet["evidence"][0],
            {"sheet": "Потоки", "cell": "F7", "source": "main", "source_version": "version-a"},
        )
        self.assertEqual(bullet["basis"], "forecast")
        self.assertEqual(
            self.report.publish_report("Проверка ликвидности", self.specs([finding]))["revision"], 1
        )
        self.assertIsNone(read_publication(self.output, revision=2))

    def test_returns_specific_corrections_for_missing_or_reversed_findings_and_source_numbers(self):
        fact = self.fact()["finding_id"]
        self.assertEqual(self.fact(detail="Остаток равен 850.")["status"], "needs_revision")
        self.assertEqual(self.fact(evidence_ids=["ghost"])["status"], "needs_revision")
        self.cell("foreign", "F7", 85, workbook_version="version-b")
        self.assertEqual(self.fact(evidence_ids=["foreign"])["status"], "needs_revision")
        self.assertEqual(self.fact()["finding_id"], fact)
        limit = self.report.record_finding(
            "assumptions",
            "limitation",
            "Финансирование",
            "По этим данным не удалось подтвердить график платежей.",
            "Срок дефицита зависит от даты погашения.",
            [],
            limitation="Требуется договор с датой погашения.",
        )["finding_id"]
        draft = self.specs([fact])
        draft[2]["summary"] = "Остаток 850."
        issues = self.report.publish_report("Проверка", draft)["issues"]
        self.assertIn(limit, str(issues))
        self.assertIn("850", str(issues))
        self.assertIsNone(self.report.load_report())

    def test_sampled_cells_cannot_establish_calculation_absence_across_a_workbook(self):
        claim = ("В книге не рассчитан «Net return to operator» для Flexible Cash Rent в базовом варианте; "
                 "есть только входные параметры (ячейки I38:I40).")
        for text, refs in [
            (claim, ["src-n"]), ("В модели отсутствует расчёт остатка.", []),
            ("В модели отсутствует долг.", ["src-n"]),
            ("По пояснению автора, в модели отсутствует расчёт возврата.", ["src-n"]),
        ]:
            result = self.report.record_finding("audit", "limitation", "Проверка расчёта", text,
                                                "Требуется уточнение.", refs, limitation="Проверить другие листы.")
            issue, = result["finding_issues"]
            self.assertEqual((issue["code"], issue["fields"]), ("workbook_absence_scope", ["detail", "evidence_ids"]))
            self.assertIn("диапазон", issue["reason"])
        self.assertFalse(self.report.list_findings()["findings"])

        self.cell("blank", "A3", None, present=False)
        self.receipts["checked"] = {"id": "checked", "kind": "script", "workbook_version": self.source,
                                    "complete": True, "declared_inputs_reproduced": True, "result": -17,
                                    "evidence": [{"sheet": "Потоки", "cell": "F7"}]}
        self.assertEqual(self.fact(detail="В книге отсутствует расчёт платежа.", evidence_ids=["checked"])
                         ["finding_issues"][0]["code"], "workbook_absence_scope")
        for text, refs in [
            ("В проверенном диапазоне не удалось подтвердить итог.", ["blank"]),
            ("В модели не рассчитан результат в ячейке A3.", ["blank"]),
            ("По прочитанным данным не удалось подтвердить условия внешнего договора.", []),
            ("В модели отсутствует расчёт возврата?", []),
            ("Независимый расчёт по выбранным входам дал −17.", ["checked"]),
        ]:
            self.assertEqual(self.report.record_finding("audit", "limitation", "Область проверки", text,
                             "Уточняет границы решения.", refs, limitation="Сверить остальные данные.")["status"],
                             "recorded", text)

    def test_workbook_absence_requires_a_matching_source_in_summary_or_finding(self):
        fact = self.fact()["finding_id"]
        sections = self.specs([fact])
        claim = "В модели отсутствует расчёт возврата."
        sections[0]["summary"] = claim
        rejected = self.report.publish_report("Аудит", sections)
        self.assertIsNone(self.report.load_report())
        issue, = rejected["finding_issues"]
        self.assertEqual((issue["section"], issue["code"], issue["fields"]),
                         ("audit", "workbook_absence_scope", ["summary", "evidence_ids"]))
        self.cell("note", "A7", "В модели отсутствует расчёт скидки.")
        self.assertEqual(self.fact(detail=claim, evidence_ids=["note"])["status"], "needs_revision")
        self.cell("note", "A7", claim.rstrip(".") + "?")
        self.assertEqual(self.fact(detail=claim, evidence_ids=["note"])["status"], "needs_revision")
        self.cell("note", "A7", claim, present=True)
        quoted = "По пояснению автора, " + claim
        sections[0]["summary"] = quoted
        cited = self.report.record_finding("audit", "fact", "Комментарий автора книги", quoted,
                                          "Определяет границы модели.", ["note"])["finding_id"]
        sections[0]["finding_ids"].append(cited)
        self.assertEqual(self.report.publish_report("Аудит", sections)["status"], "published")

    def test_formula_literals_only_belong_to_the_exact_cited_formula(self):
        self.cell("ratio", "F9", 0.0958, formula="=IFERROR(F7/F8,0)")
        self.cell("total", "F7", 85, formula="=SUM(B7:E7)")
        self.cell("zero", "F8", 0)
        self.cell("other", "A8", 7)
        args = {"evidence_ids": ["ratio", "total"], "period": "план", "unit": "проценты"}
        detail = "Доля 9.58%. Формула F9 = IFERROR(F7/F8,0). F7 = SUM(B7:E7)."
        self.assertEqual(self.fact(detail=detail, **args)["status"], "recorded")
        for changed in (
            detail.replace("0)", "7)"), detail.replace("F9 =", "D1 ="),
            detail.replace("IFERROR(F7/F8,0)", "IFERROR(F7/F8,0)+7"),
            detail.replace("IFERROR(F7/F8,0)", "IFERROR(F7/F8,7+0)"),
            detail.replace("SUM(B7:E7)", "SUM(7,0)"),
            detail.replace("SUM(B7:E7)", "B7*7"),
        ):
            issue, = self.fact(detail=changed, **{**args, "evidence_ids": [*args["evidence_ids"], "other", "zero"]})["finding_issues"]
            self.assertEqual(issue["code"], "formula_evidence", changed)
        for extra in (" Итог равен 0.", " Другой результат равен 77."):
            issue, = self.fact(detail=detail + extra, **args)["finding_issues"]
            self.assertEqual(issue["code"], "value_evidence")
        self.receipts["ratio"]["complete"] = False
        self.assertEqual(self.fact(detail=detail, **args)["finding_issues"][0]["code"], "formula_evidence")

    def test_scope_receipt_supports_literal_observation_only(self):
        statement = "В сохранённых текстовых ячейках листа «Потоки» в диапазоне A1:F9 буквальный поиск «Узел» не дал совпадений."
        receipt = {"id": "scope", "kind": "scope_check", "complete": True, "workbook_version": self.source,
                   "result": {"outcome": "not_found", "statement": statement, "text_cells_checked": 77},
                   "evidence": [{"sheet": "Потоки", "cell": "E7"}]}
        self.receipts["scope"] = receipt
        args = {"evidence_ids": ["scope", "src-n"], "period": "проверенный период", "unit": "единицы книги"}
        self.assertEqual(self.fact(detail=statement, **args)["status"], "recorded")
        for detail in (
            "В формуле F7 не учитывается узел.",
            "Расчёт выполнен без учёта узла.",
            "В книге альтернативные варианты не представлены.",
            "В модели нет входных предпосылок.",
            "В расчёте F7 отсутствует узел.",
            "По проверенным данным не удалось подтвердить знак, однако узел не включён.",
            "По проверенным данным не удалось подтвердить знак и узел не включён.",
            statement + " Следовательно, в книге нет узла.",
            statement.replace("A1:F9", "A1:F10"), statement.replace("Узел", "Термин"),
        ):
            self.assertEqual(self.fact(detail=detail, **args)["finding_issues"][0]["code"],
                             "workbook_absence_scope", detail)
        self.assertEqual(self.fact(detail="По проверенным данным не удалось подтвердить влияние узла.", **args)
                         ["status"], "recorded")
        self.assertEqual(self.fact(detail="Остаток равен 77.", **args)["finding_issues"][0]["code"], "value_evidence")
        # A text label and even a successful script returning that sentence cannot certify the search scope.
        self.cell("label", "A3", statement)
        self.receipts["script"] = {**receipt, "kind": "script", "id": "script", "result": statement}
        for refs in (["label"], ["script"]):
            self.assertEqual(self.fact(detail=statement, evidence_ids=refs)["finding_issues"][0]["code"],
                             "workbook_absence_scope")
        receipt["result"]["outcome"] = "found"
        self.assertEqual(self.fact(detail=statement, **args)["status"], "needs_revision")
        receipt["result"]["outcome"] = "not_found"
        receipt["complete"] = False
        self.assertEqual(self.fact(detail=statement, **args)["status"], "needs_revision")

    def test_absence_cannot_be_promoted_via_report_or_chat_metadata(self):
        claim = "В модели сценарии не представлены."
        for field in ("title", "decision_relevance", "limitation", "period", "unit"):
            result = self.fact(**{field: claim})
            self.assertEqual(result["finding_issues"][0]["fields"][0], field)
        finding = self.fact()["finding_id"]
        self.assertEqual(self.report.publish_report(claim, self.specs([finding]))["status"], "needs_revision")
        plan = self.report.set_question_plan("Нужна проверка.", ["Сценарии отсутствуют. Нужно проверить?"])
        self.assertEqual(plan["status"], "needs_revision")
        self.assertEqual(self.report.set_question_plan("Нужна проверка.", ["Действительно ли сценарии отсутствуют?"])
                         ["status"], "recorded")
        for spec in ({"kind": "explanation", "evidence_ids": ["src-n"]}, {"kind": "unresolved"}):
            result = self.report.preview_question_answer({"id": "q1", "text": claim, **spec})
            self.assertEqual(result["status"], "needs_revision")
        report = self.report.publish_partial(claim, [claim, "Проверить заголовок."])
        self.assertNotIn(claim, json.dumps(report, ensure_ascii=False))
        self.assertIn("Проверить заголовок.", report["research"]["open_questions"])
        chat = ResearchReport(self.output, self.source, self.receipts.get, request_id="test")
        self.assertEqual(chat.answer_followup(claim, ["src-n"])["status"], "needs_revision")
        self.assertEqual(chat.answer_followup("См. источник.", ["src-n"], limitation=claim)["status"], "needs_revision")
        self.assertNotIn(claim, json.dumps(chat.publish_partial_answer(claim), ensure_ascii=False))

    def test_bound_conditional_decision_preserves_calculation_and_rechecks_evidence(self):
        question = "Как изменится остаток и какое условие надо согласовать?"
        self.report.set_question_plan(question, [], require_kinds=True)
        ref = {"sheet": "Потоки", "cell": "F7", "source": "main", "source_version": self.source}
        target = {"sheet": "Потоки", "cell": "F7", "saved": 85, "before": 85, "after": 93,
                  "delta": 8, "baseline_matches": True}
        self.receipts["whatif"] = {
            "id": "whatif", "kind": "scenario", "workbook_version": self.source, "complete": True,
            "result": {"targets": [target], "changes": [{"sheet": "Потоки", "cell": "F4", "old": 8, "new": 0}]},
            "evidence": [ref],
        }
        self.receipts["check"] = {
            "id": "check", "kind": "script", "workbook_version": self.source, "complete": True,
            "result": {"net": 93}, "evidence": [{**ref, "cell": "F4"}],
        }
        args = dict(kind="scenario", detail="Перенос платежа увеличивает остаток.",
                    evidence_ids=["src-n", "src-year", "src-unit", "whatif", "check"],
                    measurement={"sheet": "Потоки", "cell": "F7", "scenario_id": "whatif",
                                 "check_id": "check", "compare": "after", "check_field": "net",
                                 "method": "Независимая сверка сумм за период."})
        first = self.fact(**args)
        revised = self.fact(**args, supersedes=first["finding_id"],
                            decision_relevance="При этом изменении согласовать перенос платежа.")
        entry = self.report.measured_finding(revised["finding_id"])
        spec = dict(id="q1", kind="explanation", text=self.report.measured_answer(entry),
                    finding_id=entry["finding_id"], evidence_ids=entry["evidence_ids"])
        preview = self.report.preview_whole_answer(question,spec)
        self.assertIn("Условный сценарий",preview[0]["answer"])
        self.assertIn("изменение +8",preview[0]["answer"])
        with self.assertRaises(PublicationError):
            self.report.preview_whole_answer(question,{**spec,"text":"Платёж уже перенесён."})
        self.report.commit_whole_answer(question,spec,preview)
        self.assertTrue(self.report.question_review()["complete"])
        self.receipts["check"]["result"]["net"] = 97
        self.assertFalse(self.report.question_review()["complete"])

    def test_prevents_unsupported_effect_and_attaches_a_reproducible_scenario(self):
        target = {
            "sheet": "Потоки",
            "cell": "F7",
            "saved": 85,
            "before": 85,
            "after": 93,
            "delta": 8,
            "baseline_matches": True,
        }
        ref = {"sheet": "Потоки", "cell": "F7", "source": "main", "source_version": self.source}
        self.receipts["scenario-x"] = {
            "id": "scenario-x",
            "kind": "scenario",
            "workbook_version": self.source,
            "complete": True,
            "result": {"targets": [target], "changes": [{"sheet": "Потоки", "cell": "F4", "old": 8, "new": 0}]},
            "evidence": [ref],
        }
        self.receipts["script-x"] = {
            "id": "script-x",
            "kind": "script",
            "workbook_version": self.source,
            "complete": True,
            "result": {"replayed": {"change": 8}},
            "evidence": [{**ref, "cell": "F4"}],
        }
        measure = {
            "sheet": "Потоки",
            "cell": "F7",
            "scenario_id": "scenario-x",
            "check_id": "script-x",
            "compare": "delta",
            "check_field": "replayed.change",
            "method": "Сумма погашений по графику.",
        }
        args = {
            "kind": "scenario",
            "detail": "Сверка с графиком выявила расхождение.",
            "evidence_ids": ["src-n", "src-year", "src-unit", "scenario-x", "script-x"],
            "measurement": measure,
        }
        confirmed = self.fact(**args)
        self.assertEqual(confirmed["status"], "recorded")
        self.assertEqual(
            self.fact(**{**args, "measurement": {**measure, "compare": "before"}})["status"], "needs_revision"
        )
        self.receipts["script-x"]["evidence"] = [ref]
        self.assertEqual(self.fact(**args)["status"], "needs_revision")
        self.receipts["script-x"]["evidence"] = [{**ref, "cell": "F4"}]
        self.receipts["script-x"]["result"]["replayed"]["change"] = 80
        self.assertEqual(self.fact(**args)["status"], "needs_revision")
        self.receipts["script-x"]["result"]["replayed"]["change"] = 8
        target["baseline_matches"] = False
        self.assertEqual(self.fact(**args)["status"], "needs_revision")
        target["baseline_matches"] = True
        self.report.publish_report("Контроль сценария", self.specs([confirmed["finding_id"]]))
        item = self.report.load_report()["stages"][0]["observations"][0]
        self.assertEqual(item["artifact_ids"], ["scenario-x", "script-x"])
        self.assertEqual(item["measurement"]["checked_value"], 8)
        self.assertIn("+8", item["impact"])
        # A later summary can omit the receipt but must not silently drop a verified effect.
        other = self.fact()["finding_id"]
        specs = self.specs([other])
        self.assertEqual(self.report.publish_report("Контроль сценария", specs)["status"], "published")
        kept = self.report.load_report()["stages"][-1]["observations"]
        self.assertEqual([x["finding_id"] for x in kept if x.get("measurement")], [confirmed["finding_id"]])
        self.receipts["scenario-x"]["result"]["changes"].append(
            {"sheet": "Потоки", "cell": "G4", "old": 9, "new": 8}
        )
        self.assertEqual(self.fact(**{**args, "kind": "issue"})["status"], "needs_revision")
        joint = {**measure, "scope": "joint", "joint_reason": "Обе формулы содержат одинаковый пропуск."}
        result = self.fact(**{**args, "kind": "issue", "measurement": joint})
        self.assertEqual(result["status"], "recorded")
        joint_item = self.report.publish_partial("Проверена часть книги.")["stages"][-1]["observations"][-1]
        self.assertEqual(joint_item["measurement"]["scope"], "joint")
        self.assertIn("Совместный эффект", joint_item["impact"])
        self.assertIn("Потоки!G4", joint_item["impact"])

    def test_partial_report_restores_progress_and_lists_unchecked_scope(self):
        fact = self.fact()["finding_id"]
        restarted = ResearchReport(self.output, self.source, self.receipts.get)
        report = restarted.publish_partial("Достигнут лимит шагов.", ["Проверить график долга."])
        self.assertEqual(report["research"]["finding_ids"], [fact])
        self.assertEqual(report["research"]["completion"], "partial")
        self.assertEqual(report["research"]["open_questions"], ["Проверить график долга."])
        self.assertTrue(all(s["completion"] == "incomplete" for s in report["stages"]))
        self.assertEqual(restarted.publish_partial("Достигнут лимит шагов."), report)
        self.assertFalse(read_replies(self.output))

    def test_revised_chat_findings_commit_atomically_and_link_the_previous_report(self):
        old = self.publish()
        first = copy.deepcopy(self.report.load_report())
        chat = ResearchReport(self.output, self.source, self.receipts.get, request_id="q1")
        self.cell("note", "B3", "Финансирование согласовано", source="appendix", source_version="version-b")
        new = chat.record_finding(
            "business",
            "fact",
            "Обязательство подтверждено",
            "Соглашение подписано.",
            "График обеспечен.",
            ["note"],
            supersedes=old,
        )["finding_id"]
        answer = "Соглашение по финансированию подписано."
        self.assertEqual(chat.answer_followup(answer, ["note"])["status"], "needs_revision")
        self.assertEqual(
            chat.answer_followup(
                answer, ["note"], affected_finding_ids=[old], revised_sections=self.specs([new])
            )["status"],
            "published",
        )
        self.assertEqual(read_publication(self.output, revision=1), first)
        self.assertEqual(chat.load_report()["research"]["previous_revision"], 1)
        data = chat.last_answer("q1")
        self.assertEqual(data["evidence"][0]["source"], "appendix")
        self.assertEqual(data["affected_finding_ids"], [old])
        self.assertIn(first["stages"][0]["observations"][0]["title"], data["answer"])
        self.assertEqual(chat.answer_followup(answer, ["note"])["revision"], 2)
        self.assertIsNone(read_publication(self.output, revision=3))

    def test_failed_chat_draft_does_not_change_another_question(self):
        old = self.publish()
        first = ResearchReport(self.output, self.source, self.receipts.get, request_id="interrupted")
        first.record_finding(
            "business",
            "hypothesis",
            "Проверить дату",
            "Дата может сместиться.",
            "Потребность в финансировании зависит от даты.",
            ["src-year"],
            limitation="Нужна расшифровка.",
            supersedes=old,
        )
        second = ResearchReport(self.output, self.source, self.receipts.get, request_id="other")
        self.assertEqual(
            {f["finding_id"] for f in second.list_findings()["findings"]},
            set(second.load_report()["research"]["finding_ids"]),
        )
        result = second.answer_followup("Показатель неизвестен.", [], limitation="Требуется график платежей.")
        self.assertEqual(result["status"], "published")
        self.assertEqual(second.last_answer("other")["evidence"], [])
        self.assertEqual(second.load_report()["research"]["revision"], 1)

    def test_incomplete_coverage_cannot_pass_as_four_independent_answers(self):
        fact = self.fact()["finding_id"]
        result = self.report.publish_report(
            "Анализ", [{"section": k, "summary": "Остаток есть.", "finding_ids": [fact]} for k in SECTIONS]
        )
        self.assertEqual(result["status"], "needs_revision")
        self.assertIn("резюме повторяет", str(result))
        self.assertIn("основной вывод", str(result))

    def test_followup_cannot_invent_thousands_from_accounting_format_and_a_year(self):
        self.publish()
        self.cell("lease-year", "A5", 1, sheet="Operating Leases")
        self.cell(
            "lease",
            "B5",
            24,
            sheet="Operating Leases",
            number_format='_("$"* #,##0.00_);_("$"* \\(#,##0.00\\);_("$"* "-"??_);_(@_)',
        )
        chat = ResearchReport(self.output, self.source, self.receipts.get, request_id="leases")
        for text in (
            "В первом прогнозном году (Year 1) обязательство 24 (тыс. долл.).",
            "Обязательство (тыс. долл.) — 24.",
            "В графике записано $24,000.00.",
            "Обязательство 24 рубля.",
        ):
            with self.subTest(text=text):
                result = chat.answer_followup(text, ["lease", "lease-year"])
                self.assertEqual(result["status"], "needs_revision", result)
                self.assertIn("масштаб", str(result))
        good = chat.answer_followup(
            "В Year 1 в графике указано $24. Масштаб в книге не обозначен.", ["lease", "lease-year"]
        )
        self.assertEqual(good["status"], "published", good)
        self.assertEqual(chat.last_answer("leases")["evidence"][0]["cell"], "B5")

    def test_unit_field_scale_currency_and_exact_conversions_follow_the_labeled_value(self):
        self.cell("lease", "B5", 24, sheet="Lease", number_format='"$"#,##0.00')
        args = {"evidence_ids": ["lease", "src-year"], "detail": "Платёж равен 24.", "unit": "тыс. долл."}
        self.assertEqual(self.fact(**args)["status"], "needs_revision")
        self.assertEqual(self.fact(**{**args, "unit": "долл."})["status"], "recorded")
        self.assertEqual(self.fact(**{**args, "detail": "Платёж равен 0,024 тыс. долл."})["status"], "recorded")
        self.cell("text-receipt", "C9", "По графику предусмотрен платёж 24 тыс. долл.", sheet="Lease")
        self.assertEqual(
            self.fact(**{**args, "evidence_ids": ["text-receipt", "src-year"]})["status"], "recorded"
        )
        self.cell("scale", "A5", "Обязательства, тыс. долл.", sheet="Lease")
        self.assertEqual(
            self.fact(**{**args, "evidence_ids": ["lease", "src-year", "scale"]})["status"], "recorded"
        )
        self.cell("scaled", "C5", 24000, sheet="Lease", number_format='#,##0.0, "тыс. $"')
        self.assertEqual(self.fact(**{**args, "evidence_ids": ["scaled", "src-year"]})["status"], "recorded")
        self.assertEqual(
            self.fact(**{**args, "evidence_ids": ["scaled", "src-year"], "unit": "тыс. руб."})["status"],
            "needs_revision",
        )
        self.assertEqual(
            self.fact(**{**args, "unit": "в единицах книги; масштаб не указан"})["status"], "recorded"
        )

    def test_declared_script_output_can_have_a_different_scale_from_input_cells(self):
        self.cell("dollars", "B5", 24000, sheet="Lease", number_format='"$"0.00')
        self.cell("currency", "A5", "Денежные единицы: долл.", sheet="Lease")
        self.receipts["computed"] = {
            "id": "computed",
            "workbook_version": self.source,
            "kind": "script",
            "complete": True,
            "declared_inputs_reproduced": True,
            "result": {"amount": 24, "unit": "тыс. долл."},
            "evidence": [{"sheet": "Lease", "cell": "B5", "source": "main", "source_version": self.source}],
        }
        args = {
            "detail": "Расчёт по графику даёт 24 тыс. долл.",
            "unit": "тыс. долл.",
            "evidence_ids": ["computed", "currency", "src-year"],
        }
        self.assertEqual(self.fact(**args)["status"], "recorded")
        self.receipts["computed"]["complete"] = False
        self.assertEqual(self.fact(**args)["status"], "needs_revision")

    def test_partial_salvage_only_keeps_model_items_that_independently_pass(self):
        good = {
            "kind": "fact",
            "title": "Указан остаток.",
            "detail": "Остаток составляет 85 млн руб.",
            "decision_relevance": "Виден остаток.",
            "period": "2028",
            "unit": "млн руб.",
            "evidence_ids": ["src-n", "src-unit", "src-year"],
        }
        bad = {**good, "detail": "Остаток составляет 850 млн руб."}
        sections = [
            {"section": "business", "summary": "Непроверенное резюме, 999 млн.", "findings": [good, bad]}
        ]
        payload = self.report.salvage_partial("Лимит вызовов.", sections)
        self.assertEqual(payload["research"]["completion"], "partial")
        self.assertEqual(len(payload["research"]["finding_ids"]), 1)
        self.assertEqual(payload["stages"][-1]["summary"], good["title"])
        self.assertTrue(any("пункт 2" in reason for reason in payload["research"]["open_questions"]))
        self.assertEqual(self.report.salvage_partial("Повтор запроса.", sections), payload)

    def test_supported_input_cannot_masquerade_as_quantified_effect(self):
        for kind in ("issue", "scenario", "fact", "assumption", "hypothesis"):
            with self.subTest(kind=kind):
                finding = self.fact(
                    kind=kind,
                    detail="После исправления остаток вырастет на 85 млн руб.",
                    limitation="Нужен график.",
                )
                self.assertEqual(finding["status"], "needs_revision")

    def test_numeric_display_precision_and_targeted_feedback_on_missing_period(self):
        self.cell("rounded", "F8", 7.18784027)
        self.cell("rate", "F9", 0.00000034)
        ids = ["rounded", "rate", "src-year", "src-unit"]
        self.assertEqual(self.fact(detail="Остаток 7,19 млн руб.", evidence_ids=ids)["status"], "recorded")
        self.assertEqual(self.fact(detail="Остаток 7,18 млн руб.", evidence_ids=ids)["status"], "needs_revision")
        for text in ("Изменение 0%.", "Изменение 0,00%."):
            self.assertEqual(self.fact(detail=text, evidence_ids=ids)["status"], "needs_revision")
        self.cell("rounded-percent", "F10", 0.0718784027)
        self.assertEqual(
            self.fact(detail="Доля 7,19%.", evidence_ids=ids + ["rounded-percent"])["status"], "recorded"
        )
        missing = self.fact(evidence_ids=["src-n", "src-unit"])
        self.assertIn("search(query='2028'", str(missing["issues"]))
        issue = missing["finding_issues"][0]
        self.assertEqual((issue["code"], issue["fields"]), ("period_evidence", ["period", "evidence_ids"]))
        self.assertEqual((issue["section"], issue["index"], issue["title"]),
                         ("business", None, "Остаток денежных средств"))
        self.assertEqual(issue["reason"], missing["issues"][0])

    def test_rejected_batch_identifies_separate_missing_support_without_selecting_receipts(self):
        def finding(title, evidence):
            return {
                "kind": "fact", "title": title, "detail": "Остаток 85 млн руб.",
                "decision_relevance": "Определяет доступные средства.",
                "period": "2028", "unit": "млн руб.", "evidence_ids": evidence,
            }

        sections = [
            {"section": section, "summary": section, "findings": [finding(section, ["src-n", "src-year", "src-unit"])]}
            for section in ("audit", "assumptions", "quality", "business")
        ]
        sections[0]["findings"].append(finding("Первый пробел", ["src-n", "src-unit"]))
        sections[3]["findings"] = [finding("Второй пробел", ["src-n", "src-year"])]
        result = self.report.publish_report("Устойчивость", sections)
        self.assertEqual(result["status"], "needs_revision")
        self.assertEqual(
            [(d["section"], d["index"], d["title"], d["code"], d["fields"]) for d in result["finding_issues"]],
            [("audit", 1, "Первый пробел", "period_evidence", ["period", "evidence_ids"]),
             ("business", 0, "Второй пробел", "unit_evidence", ["unit", "evidence_ids"])],
        )
        accepted = result["accepted_findings"]
        self.assertEqual([(item["section"], item["index"]) for item in accepted],
                         [("audit", 0), ("assumptions", 0), ("quality", 0)])
        self.assertIsNone(read_publication(self.output))
        self.report = ResearchReport(self.output, self.source, self.receipts.get)
        self.assertEqual(self.report.publish_report("Устойчивость", sections)["accepted_findings"], accepted)
        self.assertEqual([r["finding_id"] for r in self.report.list_findings()["findings"]],
                         [r["finding_id"] for r in accepted])
        sections[0]["findings"][1]["evidence_ids"].append("src-year")
        sections[3]["findings"][0]["evidence_ids"].append("src-unit")
        del sections[0]["findings"][0]
        sections[1]["findings"] = []
        sections[2]["findings"] = []
        for _ in range(2):
            self.assertEqual(self.report.publish_report("Устойчивость", sections),
                             {"status": "published", "revision": 1})
        final = read_publication(self.output)
        self.assertEqual(len(final["research"]["finding_ids"]), 5)
        for row in accepted:
            stage = next(s for s in final["stages"] if s["id"] == row["section"])
            self.assertIn(row["finding_id"], [finding["finding_id"] for finding in stage["observations"]])

    def test_period_and_unit_gaps_are_distinct_for_the_same_finding(self):
        common = dict(kind="fact", title="Остаток за 2028 год", detail="Остаток составляет 85 млн руб.",
                      period="2028", unit="млн руб.", decision_relevance="Виден доступный остаток.",
                      evidence_ids=["src-n"])
        sections = [{"section": s, "summary": s, "findings": [common]} for s in ("audit", "assumptions", "quality", "business")]
        rejected = self.report.publish_report("Проверка", sections)
        self.assertEqual(
            [(i["index"], i["code"]) for i in rejected["finding_issues"] if i["section"] == "audit"],
            [(0, "period_evidence"), (0, "unit_evidence")],
        )
        self.assertEqual(self.report.list_findings(), {"findings": []})
        for added, remaining in (("src-year", "unit_evidence"), ("src-unit", "period_evidence")):
            one_gap = self.fact(**{**common, "evidence_ids": ["src-n", added]})
            self.assertEqual([i["code"] for i in one_gap["finding_issues"]], [remaining])
        self.assertEqual(self.fact(**{**common, "evidence_ids": ["src-n", "src-unit", "src-year"]})["status"], "recorded")

    def test_section_kind_and_basis_rejections_name_the_field(self):
        for key, value, code in (("basis", "formula", "invalid_basis"), ("section", "result", "invalid_section"),
                                 ("kind", "formula", "invalid_kind")):
            rejected = self.fact(**{key: value})
            issue = rejected["finding_issues"][0]
            self.assertEqual((issue["code"], issue["fields"]), (code, [key]))
            if key == "basis":
                for allowed in ("actual", "forecast", "scenario", "unknown"):
                    self.assertIn(allowed, issue["reason"])
        self.assertEqual(self.report.list_findings(), {"findings": []})

    def test_revision_is_atomic_and_accepts_cross_references_without_a_roundtrip(self):
        summaries = {
            "audit": "Итог прочитан из строки остатка.",
            "assumptions": "Период задан в шапке расчёта.",
            "quality": "Проверен только остаток.",
            "business": "Остаток определяет доступные средства.",
        }
        sections = []
        for section, summary in summaries.items():
            sections.append(
                {
                    "section": section,
                    "summary": summary,
                    "finding_ids": ["@primary"] if section == "audit" else [],
                    "findings": [
                        {
                            "kind": "fact",
                            "title": summary,
                            "detail": summary,
                            "decision_relevance": "Позволяет оценить доступные средства.",
                            "evidence_ids": ["src-n"],
                            "key": "primary" if section == "business" else section,
                        }
                    ],
                }
            )
        last = sections[-1]["findings"][0]
        last["evidence_ids"] = ["unread-cell"]
        bad = self.report.publish_report("Проверка ликвидности", sections)
        self.assertEqual(bad["status"], "needs_revision")
        self.assertIn("business.findings[0]", str(bad["issues"]))
        self.assertEqual([x["section"] for x in bad["accepted_findings"]], ["audit", "assumptions", "quality"])
        self.assertIsNone(self.report.load_report())
        last["evidence_ids"] = ["src-n"]
        self.assertEqual(self.report.publish_report("Проверка ликвидности", sections)["status"], "published")
        report = self.report.load_report()
        self.assertEqual(len(report["research"]["finding_ids"]), 4)
        self.assertEqual(len(report["stages"][0]["observations"]), 2)
        self.assertEqual(self.report.publish_report("Проверка ликвидности", sections)["revision"], 1)

    def test_partial_preserves_earlier_supported_items_when_later_draft_drops_them(self):
        fact = {"kind": "fact", "title": "Остаток.", "detail": "Остаток 85 млн руб.",
                "decision_relevance": "Показывает доступные средства.", "evidence_ids": ["src-n", "src-year", "src-unit"],
                "period": "2028", "unit": "млн руб."}
        first = [{"section": "business", "findings": [fact, {**fact, "evidence_ids": ["@nonexistent"]}]}]
        saved = self.report.retain_candidates(first)
        self.assertEqual(len(saved), 1)
        self.assertEqual(self.report.retain_candidates(first), saved)
        revised = [{**first[0], "summary": "Недоказанный вывод 123 млн руб.", "findings": [
            {**fact, "supersedes": saved[0]["finding_id"], "title": "Предлагаемая замена."},
            {**fact, "detail": "Остаток равен 123 млн руб."},
        ]}]
        rejected = self.report.publish_report("Не завершено", revised)
        self.assertEqual(rejected["status"], "needs_revision")
        self.assertNotIn("accepted_findings", rejected)
        self.assertIsNone(self.report.load_report())
        resumed = ResearchReport(self.output, self.source, self.receipts.get)
        final = resumed.salvage_partial("Исчерпан лимит.", revised)
        self.assertEqual(final["research"]["completion"], "partial")
        self.assertEqual(final["research"]["finding_ids"], [saved[0]["finding_id"]])
        self.assertEqual(final["stages"][3]["observations"][0]["title"], fact["title"])
        self.assertEqual(final["stages"][3]["summary"], fact["title"])
        self.assertEqual(resumed.retain_candidates(first), [])
        self.assertEqual(resumed.salvage_partial("Повтор.", first), final)

    def test_bad_summary_retains_new_facts_without_committing_a_proposed_replacement(self):
        previous = self.fact()["finding_id"]
        sections = self.specs([previous])
        item = {"kind": "fact", "title": "Отдельное наблюдение.", "detail": "В книге указан остаток.",
                "decision_relevance": "Используется в анализе.", "evidence_ids": ["src-n"]}
        sections[3]["findings"] = [item, {**item, "title": "Пересмотр остатка.", "supersedes": previous}]
        sections[2]["summary"] = "Ошибка 123456."
        result = self.report.publish_report("Контроль", sections)
        self.assertEqual(result["status"], "needs_revision")
        self.assertEqual([x["title"] for x in result["accepted_findings"]], [item["title"]])
        active = self.report.list_findings()["findings"]
        self.assertIn(previous, [x["finding_id"] for x in active])
        self.assertNotIn("Пересмотр остатка.", [x["title"] for x in active])
        self.assertIsNone(self.report.load_report())

    def test_malformed_cell_item_does_not_mask_an_independent_value(self):
        self.cell("currency", "E7", "Остаток", present=True)
        self.cell("balance", "F7", 85, present=True)
        direct = {"value_id": "balance", "label_ids": ["currency"]}
        rows = [{**direct, "section": "audit", "detail": "Не проверено"}, direct]
        accepted = self.report.retain_candidates([{"section": "business", "findings": rows}])
        self.assertEqual([item["index"] for item in accepted], [1])
        final = self.report.publish_partial("Достигнут лимит.")
        points = final["stages"][3]["observations"]
        self.assertEqual([item["finding_id"] for item in points], [accepted[0]["finding_id"]])
        self.assertEqual(points[0]["evidence_ids"], ["balance", "currency"])

    def test_cell_fact_is_rendered_from_its_own_value_and_same_sheet_labels(self):
        self.cell("ratio", "B7", 0.22573515, present=True, number_format="0.00%")
        self.cell("metric", "A7", "Доходность капитала", present=True)
        self.cell("variant", "B2", "Сценарий с индексацией 3%", present=True)
        result = self.report.record_cell_value("business", "ratio", ["metric", "variant"])
        self.assertEqual(result["status"], "recorded")
        self.assertEqual(result, self.report.record_cell_value("business", "ratio", ["metric", "variant"]))
        self.cell("unrelated", "C2", "Другой раздел", present=True)
        self.cell("other-file", "B2", "Другая книга", present=True, source="annex")
        self.cell("boolean", "B7", True, present=True)
        self.cell("unavailable", "B7", 0, present=False)
        self.cell("date", "B7", 45292, present=True, number_format="yyyy-mm-dd")
        for value, labels in [
            ("ratio", ["unrelated"]), ("ratio", ["other-file"]), ("ratio", []),
            ("boolean", ["metric"]), ("date", ["metric"]), ("unavailable", ["metric"]),
        ]:
            with self.subTest(value=value, labels=labels):
                self.assertEqual(self.report.record_cell_value("business", value, labels)["status"], "needs_revision")
        report = self.report.publish_partial("Исследование остановлено.")
        point, = report["stages"][3]["observations"]
        self.assertEqual(point["detail"], "22,57%")
        self.assertEqual(point["title"], "Доходность капитала · Сценарий с индексацией 3%")
        self.assertEqual([x["cell"] for x in point["evidence"]], ["B7", "A7", "B2"])

    def test_unavailable_source_becomes_explicit_partial_limitation(self):
        self.fact()
        del self.receipts["src-n"]
        output = self.report.publish_partial("Нет доступа к части источников.")
        obs = output["stages"][-1]["observations"][0]
        self.assertEqual(obs["kind"], "limitation")
        self.assertEqual(obs["evidence"], [])
        self.assertNotIn("85", obs["detail"])

    def test_batch_of_cell_values_commits_valid_siblings_and_keeps_stable_ids(self):
        self.cell("metric", "A7", "Результат", present=True)
        for address, value in [("B7", 1.234), ("C7", 7.89)]:
            self.cell(address, address, value, present=True)
        first = {"value_id": "B7", "label_ids": ["metric"]}
        second = {"value_id": "C7", "label_ids": ["metric"]}
        items = [first, {"value_id": "ghost", "label_ids": ["metric"]}, {}, {**first, "detail": "Ошибка"}, second]
        for invalid in ([], [first] * 13):
            self.assertEqual(self.report.record_cell_values("business", invalid)["accepted_findings"], [])
        self.assertEqual(self.report.list_findings()["findings"], [])
        verdict = self.report.record_cell_values("business", items)
        self.assertEqual(verdict["status"], "needs_revision")
        self.assertEqual([item["index"] for item in verdict["finding_issues"]], [1, 2, 3])
        left, right = verdict["accepted_findings"]
        self.assertEqual((left["index"], right["index"]), (0, 4))
        self.assertEqual(right["evidence"][0], {"source": "main", "sheet": "Потоки", "cell": "C7"})
        resumed = ResearchReport(self.output, self.source, self.receipts.get)
        self.assertEqual(resumed.record_cell_values("business", items), verdict)
        self.assertEqual(resumed.record_cell_value("business", **first)["finding_id"], left["finding_id"])
        self.assertEqual(resumed.publish_partial("Только эти наблюдения.")["research"]["finding_ids"],
                         [left["finding_id"], right["finding_id"]])
        self.assertEqual(resumed.record_cell_values("business", [first])["status"], "needs_revision")

    def test_cell_display_preserves_legacy_receipt_identity_and_does_not_guess_a_currency(self):
        self.cell("metric", "A7", "Сумма", present=True)
        amount = -1234567.875
        formats = {
            "B7": r'_("$"* #,##0_);_("$"* \(#,##0\);_("$"* "-"??_);_(@_)',
            "C7": '[$€-407]#,##0.00',
            "D7": '$#,##0,,',
            "E7": '[$-409]#,##0',
            "F7": '[>=100]$0;€0',
        }
        for address, fmt in formats.items():
            self.cell(address, address, amount, number_format=fmt, present=True)
        items = [{"value_id": address, "label_ids": ["metric"]} for address in formats]
        selected = self.report.record_cell_values("business", items)["accepted_findings"]
        self.assertEqual(selected[0]["detail"], "-1\u202f234\u202f567,88 $")
        self.assertEqual(selected[1]["detail"], "-1\u202f234\u202f567,88 €")
        self.assertEqual([x["detail"] for x in selected[2:]], ["-1\u202f234\u202f567,88 (в единицах книги)"] * 3)
        path = self.output / "research-publication.json"
        old_detail = "-1234567,875 (сохранённое значение в единицах книги)"
        prior = json.loads(path.read_text())
        old_finding = prior["findings"][selected[0]["finding_id"]]
        self.assertEqual(old_finding["detail"], old_detail)
        reopened = ResearchReport(self.output, self.source, self.receipts.get)
        report = reopened.publish_partial("Лимит.")
        obs = report["stages"][3]["observations"][0]
        self.assertEqual((obs["kind"], obs["finding_id"], obs["detail"]),
                         ("fact", selected[0]["finding_id"], selected[0]["detail"]))
        # Saved snapshots from an earlier service keep their original presentation on read.
        old_revision = json.loads(path.read_text())
        old_revision["revisions"][0]["stages"][3]["observations"][0]["detail"] = old_detail
        path.write_text(json.dumps(old_revision))
        self.assertEqual(reopened.load_report(1)["stages"][3]["observations"][0]["detail"], old_detail)

    def test_partial_chat_does_not_publish_a_pending_new_conclusion(self):
        self.publish()
        chat = ResearchReport(self.output, self.source, self.receipts.get, request_id="capped")
        chat.record_finding(
            "quality",
            "limitation",
            "Неизвестен срок",
            "Договор отсутствует.",
            "Дата платежа требует подтверждения.",
            [],
            limitation="Требуется договор.",
        )
        first = chat.publish_partial_answer("Достигнут лимит.")
        self.assertEqual(first["report_revision"], 1)
        self.assertEqual(chat.publish_partial_answer("Повторная попытка."), first)
        self.assertIsNone(chat.load_report(2))
