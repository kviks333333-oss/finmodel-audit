import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from finmodel_audit.research_report import FILENAME, ResearchReport, SECTIONS, read_publication
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.report import render_html


class QuestionAnswersTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = self.root / "Cases.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.title = "Grid"
        rows = [
            ("Indicator", "Base", "Revised"), ("Payment", 127.25, 100.10), ("Yield", .10, .125),
            ("Printed rate", 12, 10), ("Different currencies", 12, 10), ("Without unit", 0, .15),
            ("Author note", "Payment timing follows the contract.", "Calendar"), ("Fee", 100.1, -127.25),
        ]
        for row in rows:
            sheet.append(row)
        for cell in ("B2", "C2", "B8", "C8"):
            sheet[cell].number_format = '"$"#,##0.00;("$"#,##0.00)'
        for cell in ("B3", "C3"):
            sheet[cell].number_format = "0.00%"
        for cell in ("B4", "C4"):
            sheet[cell].number_format = '0"%"'
        sheet["B5"].number_format, sheet["C5"].number_format = '"€"0', '"$"0'
        book.save(path)
        self.tools = ResearchTools(path, self.root)
        points = self.tools.call("read_range", {"sheet": "Grid", "range": "A1:C8", "mode": "dense", "limit": 24})
        self.refs = {row["cell"]: row["id"] for row in points["cells"]}
        self.report = ResearchReport(self.root, self.tools.version, self.tools.lookup)

    def operand(self, col, row):
        return {"value_id": self.refs[f"{col}{row}"], "label_ids": [self.refs[f"A{row}"], self.refs[f"{col}1"]]}

    def sections(self):
        return [{"section": name, "summary": text, "findings": [{
            "kind": "fact", "title": text, "detail": "В книге сохранено числовое значение.",
            "decision_relevance": "Используется при сравнении.", "evidence_ids": [self.refs["B2"]],
        }]} for name, text in zip(SECTIONS, ["Источники формул", "Предпосылки расчёта", "Границы данных", "Решение"])]

    def test_two_explicit_questions_require_proof_even_when_every_planned_value_is_present(self):
        question = "Какова сумма платежа? Что определяет срок оплаты? Укажи источники."
        r=self.report
        r.set_question_plan(question, [dict(question="Сумма",kind="value")], require_kinds=True)
        value=dict(id="q1",kind="value",left=self.operand("B",2))
        first=r.record_question_verdict([value],[],coverage=[])["question_review"]
        self.assertFalse(first["complete"])
        self.assertEqual(first["items"][0]["status"],"answered")
        quote=first["items"][0]["answer"]
        p1=dict(part="p1",id="q1",quote=quote)
        for invalid in [None, [], dict(part="p2",id="q1",quote=quote),
                        dict(part="p2",id="q1",quote="Payment timing follows the contract."),
                        dict(part="p2",id="q9",quote=quote)]:
            review=r.record_question_verdict([],[],coverage=[p1,invalid])["question_review"]
            self.assertFalse(review["complete"])
            self.assertIn("Что определяет срок оплаты?",review["coverage_gap"])
            self.assertNotIn("Какова сумма",review["coverage_gap"])
        restarted=ResearchReport(self.root,self.tools.version,self.tools.lookup)
        self.assertEqual(review,restarted.question_review())
        text="Payment timing follows the contract."
        restarted.record_question_verdict([], [dict(question="Срок оплаты",kind="explanation")],coverage=[p1])
        extra=dict(id="q2",kind="explanation",text=text,evidence_ids=[self.refs["B7"]])
        proof=[p1,dict(part="p2",id="q2",quote=text)]
        final=restarted.record_question_verdict([extra],[],coverage=proof)["question_review"]
        self.assertTrue(final["complete"])
        self.assertEqual(final["items"][0],first["items"][0])

    def test_restarts_use_original_plan_and_partial_updates_keep_valid_siblings(self):
        question = "Каков платёж, как он меняется и почему?"
        parts = ["Каков исходный платёж?", "Какова разница?", "Как объясняется срок оплаты?"]
        r = self.report
        self.assertEqual(r.set_question_plan(question, [])["question_review"]["items"], [])
        self.assertFalse(r.set_question_plan(question, parts)["question_review"]["complete"])
        restarted = ResearchReport(self.root, self.tools.version, self.tools.lookup)
        same = restarted.set_question_plan(question, ["Иное разбиение."])
        self.assertEqual(same["status"], "existing")
        self.assertEqual([item["question"] for item in same["question_review"]["items"]], parts)
        self.assertEqual(r.set_question_plan("Другой вопрос.", parts)["status"], "needs_revision")
        value = {"id": "q1", "kind": "value", "left": self.operand("B", 2)}
        difference = {"id": "q2", "kind": "difference", "left": self.operand("C", 2),
                      "right": self.operand("B", 2), "conclusion": "Разница составляет -27,15 $."}
        mixed = restarted.record_question_answers([value, {**difference, "left": {"id": "ghost"}}])
        self.assertEqual((mixed["status"], mixed["accepted"]), ("needs_revision", ["q1"]))
        self.assertEqual(r.question_review()["items"][0]["value"], 127.25)
        self.assertEqual(r.record_question_answers([{"id": "q1", "kind": "unresolved", "text": "Не найдено."}])
                         ["status"], "needs_revision")
        explanation = {"id": "q3", "kind": "explanation", "text": "Срок определён условиями договора.",
                       "evidence_ids": [self.refs["B7"], self.refs["B2"], self.refs["A2"]]}
        solved = r.record_question_answers([difference, explanation])["question_review"]
        self.assertTrue(solved["complete"])
        delta = solved["items"][1]
        self.assertEqual((delta["value"], delta["unit"]), (-27.15, "$"))
        self.assertIn("Revised", delta["answer"])
        self.assertIn("Base", delta["answer"])
        self.assertIn("-27,15", delta["answer"])
        self.assertEqual({ref["cell"] for ref in delta["evidence"]}, {"B2", "C2", "A2", "B1", "C1"})
        self.assertEqual(restarted.record_question_answers([{**difference, "conclusion": "Разница составляет 99 $."}])
                         ["status"], "needs_revision")
        self.assertEqual(restarted.record_question_answers([difference])["question_review"], solved)
        self.assertEqual(r.publish_report("Проверка", self.sections())["status"], "published")
        snap = read_publication(self.root)
        self.assertEqual((snap["research"]["completion"], snap["question_review"]), ("complete", solved))
        self.assertEqual(r.record_question_answers([value])["status"], "needs_revision")

    def test_percentage_points_and_literal_percentage_masks_are_not_scaled_twice(self):
        r = self.report
        r.set_question_plan("Сверка ставок", ["Ставка?", "Изменение?", "Другая шкала?", "Смешанное представление?"])
        def proposal(qid, leftrow, rightrow=None, **extra):
            return {"id": qid, "kind": "value" if rightrow is None else "difference", "left": self.operand("B", leftrow),
                    **({"right": self.operand("C", rightrow)} if rightrow is not None else {}), **extra}
        result = r.record_question_answers([proposal("q1", 3, scale="percent"), proposal("q2", 3, 3),
                                            proposal("q3", 4, 4, scale="percentage_points"),
                                            proposal("q4", 4, 3, unit="п.п.")])
        items = result["question_review"]["items"]
        self.assertEqual([(i["value"], i["unit"]) for i in items],
                         [(10.0, "%"), (-2.5, "п.п."), (2.0, "п.п."), (-.5, "п.п.")])
        for bad in (proposal("q1", 3, scale="raw"), proposal("q1", 6, scale="percent"),
                    proposal("q2", 3, 3, scale="percent"), proposal("q2", 3, 6), proposal("q2", 5, 5),
                    proposal("q1", 6, unit="тыс. USD")):
            self.assertEqual(r.record_question_answers([bad])["status"], "needs_revision", bad)
        self.assertEqual(r.question_review()["items"], items)

    def test_typed_comparison_and_recommendation_require_supported_operands_in_any_submission_order(self):
        plan = [{"question": "Первый объём?", "kind": "value"}, {"question": "Второй объём?", "kind": "value"},
                {"question": "Какой объём выше?", "kind": "difference", "depends_on": ["q1", "q2"]},
                {"question": "Какой вариант выбрать?", "kind": "explanation", "depends_on": ["q3"]}]
        r = self.report
        r.set_question_plan("Сопоставить объёмы.", plan)
        value_a = {"id": "q1", "kind": "value", "left": self.operand("B", 2)}
        value_b = {"id": "q2", "kind": "value", "left": self.operand("C", 2)}
        diff = {"id": "q3", "kind": "difference", "left": value_a["left"], "right": value_b["left"]}
        comparison = self.tools.call("inspect_decision_table", {"sheet": "Grid", "axis_header": "A1",
            "metric_headers": ["B1", "C1"], "selector_sheet": "Grid", "selector_cell": "A2",
            "data_range": "A1:C8", "objective": "max"})["comparison"]
        advice = {"id": "q4", "kind": "explanation", "text": comparison["statement"],
                  "evidence_ids": [self.refs["B7"], comparison["id"]]}
        fresh = ResearchReport(self.root / "fresh", self.tools.version, self.tools.lookup)
        fresh.set_question_plan("Сопоставить объёмы.", plan)
        fresh_review = fresh.record_question_verdict([advice, diff, value_b, value_a], [])["question_review"]
        self.assertTrue(fresh_review["complete"])
        self.assertEqual([i["status"] for i in fresh_review["items"]], ["answered"] * 4)
        same = fresh.record_question_verdict([advice, diff, {**value_b, "left": value_a["left"]}], [])
        self.assertFalse(same["question_review"]["complete"])
        self.assertEqual(same["accepted"], ["q2"])
        wrong_kind = {**advice, "id": "q1"}
        rejected = r.record_question_verdict([advice, diff, wrong_kind], [])
        self.assertFalse(rejected["accepted"])
        self.assertNotIn(comparison["statement"], rejected["question_review"]["items"][3]["answer"])
        self.assertEqual(r.preview_question_answer(wrong_kind)["status"], "needs_revision")
        wrong_operands = {**diff, "left": self.operand("B", 8)}
        partial = r.record_question_verdict([advice, wrong_operands, value_b, value_a], [])
        self.assertEqual(partial["accepted"], ["q2", "q1"])
        self.assertEqual([i["status"] for i in partial["question_review"]["items"]],
                         ["answered", "answered", "unresolved", "unresolved"])
        solved = r.record_question_verdict([advice, diff, value_b, value_a], [])
        self.assertTrue(solved["question_review"]["complete"])
        third, fourth = solved["question_review"]["items"][2:]
        self.assertEqual((third["required_kind"], third["depends_on"], third["value"]),
                         ("difference", ["q1", "q2"], 27.15))
        self.assertEqual({p["cell"] for p in fourth["evidence"]}, {"A1", "B7", "B2", "C2", "A2", "B1", "C1"})
        self.assertEqual(r.record_question_verdict([value_a], [])["question_review"], solved["question_review"])
        changed = r.record_question_verdict([{**value_b, "left": self.operand("C", 8)}], [])
        self.assertEqual([i["status"] for i in changed["question_review"]["items"]],
                         ["answered", "answered", "unresolved", "unresolved"])
        self.assertNotIn(comparison["statement"], changed["question_review"]["items"][3]["answer"])

    def test_invalid_plan_dependencies_and_missing_type_are_explicit_and_can_be_repaired(self):
        r = self.report
        goal = "Проверить сравнение."
        r.set_question_plan(goal, [], require_kinds=True)
        names = ["База?", "Вариант?", "Пропуск?", "Источник?", "Сопоставление?", "Выбор?"]
        rules = [{"question": names[0], "kind": "value"}, names[1], {"question": names[2]},
                 {"question": names[3], "kind": "explanation", "depends_on": ["q99"]},
                 {"question": names[4], "kind": "difference", "depends_on": ["q6"]},
                 {"question": names[5], "kind": "explanation", "depends_on": ["q5"]}]
        r.set_question_plan(goal, rules)
        value = {"kind": "value", "left": self.operand("B", 2)}
        outcome = r.record_question_verdict([dict(value, id=f"q{i}") for i in range(1, 7)], [])
        self.assertEqual(outcome["accepted"], ["q1"])
        items = outcome["question_review"]["items"]
        self.assertTrue(all(i["status"] == "unresolved" for i in items[1:]))
        self.assertIn("циклическая", items[4]["answer"])
        self.assertEqual(items[1]["required_kind"], None)
        fixed = [{"question": name, "kind": "value"} for name in names]
        r.set_question_plan(goal, fixed)
        self.assertTrue(r.record_question_verdict([dict(value, id=f"q{i}") for i in range(2, 7)], [])
                        ["question_review"]["complete"])
        # A legacy state with no required types or dependency metadata keeps its previous answer.
        old = json.loads((self.root / FILENAME).read_text())
        old["question_plan"].pop("requirements")
        old["question_plan"].pop("require_kinds")
        (self.root / FILENAME).write_text(json.dumps(old))
        legacy = r.question_review()
        self.assertTrue(legacy["complete"])
        self.assertTrue(all(item["required_kind"] is None and not item["depends_on"] for item in legacy["items"]))

    def test_verified_computation_fields_can_support_values_and_difference_but_prose_cannot_replace_them(self):
        source = self.tools.lookup(self.refs["B2"])
        script = {"id": "script-1", "kind": "script", "name": "Проверка вариантов", "complete": True,
                  "declared_inputs_reproduced": True, "workbook_version": self.tools.version,
                  "source": "main", "source_version": self.tools.version, "evidence": source["evidence"],
                  "result": {"cases": [{"score": 7}, {"score": 13}], "description": "Сводка"}}
        r = ResearchReport(self.root, self.tools.version, lambda key: script if key == script["id"] else self.tools.lookup(key))
        r.set_question_plan("Сравните результаты.", [{"question": text, "kind": kind, "depends_on": deps}
                            for text, kind, deps in [("Первый?", "value", []), ("Второй?", "value", []),
                                                     ("Разница?", "difference", ["q1", "q2"])]])
        r.add_question_items([{"question": "Как интерпретировать разницу?", "kind": "explanation", "depends_on": ["q3"]}])
        left, right = [{"calculation_id": "script-1", "result_path": f"cases.{i}.score"} for i in (0, 1)]
        good = [{"id": "q3", "kind": "difference", "left": left, "right": right},
                {"id": "q1", "kind": "value", "left": left}, {"id": "q2", "kind": "value", "left": right},
                {"id": "q4", "kind": "explanation", "text": "Второй вариант больше первого.", "evidence_ids": [self.refs["B7"]]}]
        review = r.record_question_verdict(good, [])["question_review"]
        self.assertTrue(review["complete"])
        self.assertEqual([i["value"] for i in review["items"][:3]], [7, 13, -6])
        self.assertEqual(review["items"][2]["artifact_ids"], ["script-1"])
        self.assertEqual(review["items"][3]["artifact_ids"], ["script-1"])
        self.assertEqual(review["items"][2]["evidence"][0]["cell"], "B2")
        nonnumeric = {**good[1], "left": {**left, "result_path": "description"}}
        self.assertEqual(r.preview_question_answer(nonnumeric)["status"], "needs_revision")
        script["declared_inputs_reproduced"] = False
        self.assertFalse(r.question_review()["complete"])
        self.assertTrue(all(item["status"] == "unresolved" for item in r.question_review()["items"]))

    def test_plan_extension_preserves_ids_answers_and_the_initial_revision(self):
        report = self.report
        report.set_question_plan("Сравнить варианты.", ["Каков платёж?"])
        report.record_question_answers([{"id": "q1", "kind": "value", "left": self.operand("B", 2)}])
        result = report.add_question_items(["Каков платёж?", "Какова разница?", "КАКОВА РАЗНИЦА?"])
        self.assertEqual(result["status"], "recorded")
        items = result["question_review"]["items"]
        self.assertEqual([(i["id"], i["status"]) for i in items], [("q1", "answered"), ("q2", "pending")])
        self.assertEqual(report.add_question_items(["Какова разница?"])["status"], "existing")
        self.assertEqual(report.add_question_items([str(i) for i in range(11)])["status"], "needs_revision")
        self.assertEqual(report.question_review()["items"], items)
        report.publish_partial("Завершение.")
        self.assertEqual(report.add_question_items(["Другой вопрос?"])["status"], "needs_revision")
        chat = ResearchReport(self.root, self.tools.version, self.tools.lookup, request_id="after")
        self.assertEqual(chat.add_question_items(["Почему?"])["status"], "needs_revision")

    def test_whole_verdict_commits_or_rolls_back_across_restart_including_eleventh_question(self):
        parts = [f"Пункт {i}?" for i in range(1, 11)]
        self.report.set_question_plan("Сопоставить варианты.", parts)
        answers = [{"id": f"q{i}", "kind": "value", "left": self.operand("B", 2)} for i in range(1, 11)]
        before = self.report.question_review()
        with patch("finmodel_audit.research_report.atomic_write", side_effect=OSError("interrupted save")), self.assertRaises(OSError):
            self.report.record_question_verdict(answers, ["Какова причина?"])
        resumed = ResearchReport(self.root, self.tools.version, self.tools.lookup)
        self.assertEqual(resumed.question_review(), before)
        committed = resumed.record_question_verdict(answers, ["Какова причина?"])
        self.assertEqual(committed["added"], ["q11"])
        review = self.report.question_review()
        self.assertEqual([i["status"] for i in review["items"]], ["answered"] * 10 + ["pending"])
        self.assertFalse(review["complete"])
        self.assertEqual(resumed.record_question_verdict(answers, ["Какова причина?"])["question_review"], review)
        self.assertEqual(resumed.publish_report("Анализ", self.sections())["status"], "needs_revision")

    def test_excess_questions_remain_visible_even_when_all_numbered_questions_are_supported(self):
        initial = [f"Вопрос {i}?" for i in range(1, 40)]
        plan = self.report.set_question_plan("Проверить все вопросы.", initial)["question_review"]
        self.assertEqual(len(plan["items"]), 39)
        answers = [{"id": f"q{i}", "kind": "value", "left": self.operand("C", 2)} for i in range(1, 40)]
        added = self.report.record_question_verdict(answers, ["Где тариф?", "Кто оплачивает?"])
        self.assertEqual(added["added"], ["q40"])
        value = {"id": "q40", "kind": "value", "left": self.operand("B", 2)}
        frozen = self.report.record_question_verdict([value], ["Кто оплачивает?"])["question_review"]
        self.assertEqual(frozen["unplanned_questions"], ["Кто оплачивает?"])
        self.assertTrue(all(i["status"] == "answered" for i in frozen["items"]))
        self.assertFalse(frozen["complete"])
        self.assertEqual(self.report.publish_report("Анализ", self.sections())["status"], "published")
        report = read_publication(self.root)
        self.assertEqual(report["question_review"], frozen)
        self.assertEqual(report["research"]["completion"], "partial")
        self.assertIn("Кто оплачивает?", report["research"]["open_questions"])
        self.assertIn(frozen["coverage_gap"], report["research"]["open_questions"])
        other = ResearchReport(self.root / "other", self.tools.version, self.tools.lookup)
        first = other.set_question_plan("Исходный план.", [*initial, "Где тариф?", "Кто оплачивает?"])["question_review"]
        self.assertEqual(first["unplanned_questions"], ["Кто оплачивает?"])

    def test_verifier_sees_rendered_sign_and_rejected_evidence_becomes_an_open_gap_in_same_write(self):
        self.report.set_question_plan("Величина и основание?", ["Величина?", "Основание?"])
        delta = {"id": "q1", "kind": "difference", "left": self.operand("B", 3), "right": self.operand("C", 3)}
        before = self.report.question_review()
        preview = self.report.preview_question_answer(delta)
        self.assertEqual((preview["value"], preview["unit"], preview["scale"]), (-2.5, "п.п.", "percentage_points"))
        self.assertIn("-2,5", preview["answer"])
        wrong = {"id": "q2", "kind": "explanation", "text": "Так определён график.", "evidence_ids": ["ghost"]}
        self.assertEqual(self.report.preview_question_answer(wrong)["status"], "needs_revision")
        self.assertEqual(self.report.question_review(), before)
        result = self.report.record_question_verdict([delta, wrong], ["Срок?", "Срок?"])
        self.assertEqual((result["accepted"], result["added"]), (["q1"], ["q3"]))
        items = result["question_review"]["items"]
        self.assertEqual([i["status"] for i in items], ["answered", "unresolved", "pending"])
        self.assertIn("ghost", items[1]["answer"])
        self.assertEqual(items[0]["answer"], preview["answer"])
        self.assertEqual(self.report.question_review()["items"], items)

    def test_offline_html_question_links_resolve_to_escaped_saved_cell_values(self):
        question = "Ответ <в источнике>?"
        self.report.set_question_plan(question, [question, "За какой период?"])
        self.report.record_question_answers([{"id": "q1", "kind": "value", "left": self.operand("B", 2)}])
        snapshot = self.report.publish_partial("Не закончен обзор.")
        html = render_html({**snapshot, "engine": "deepagents"})
        self.assertEqual(html.count('class="question-review"'), 1)
        self.assertIn('href="#question-cell-1">Grid!B2</a>', html)
        self.assertIn('id="question-cell-1"><h3>Grid!B2</h3>', html)
        self.assertIn('Сохранённое значение — 127.25', html)
        self.assertIn("Ожидает проверки", html)
        self.assertIn("Ответ &lt;в источнике&gt;?", html)
        self.assertNotIn("Ответ <в источнике>?", html)
        legacy = {k: v for k, v in snapshot.items() if k != "question_review"}
        self.assertNotIn('class="question-review"', render_html({**legacy, "engine": "deepagents"}))

    def test_unanswered_or_unconfirmed_parts_never_become_a_complete_report(self):
        r = self.report
        r.set_question_plan("Чем отличаются платежи?", [])
        self.assertEqual(r.publish_report("Сверка", self.sections())["status"], "needs_revision")
        r.set_question_plan("Чем отличаются платежи?", ["Платёж?", "Источник расхождения?"])
        value = {"id": "q1", "kind": "value", "left": self.operand("B", 2)}
        r.record_question_answers([value])
        self.assertEqual(r.publish_report("Сверка", self.sections())["status"], "needs_revision")
        explanation = {"id": "q2", "kind": "explanation", "text": "Расхождение составляет 999999.",
                       "evidence_ids": [self.refs["B2"]]}
        self.assertEqual(r.record_question_answers([explanation])["status"], "needs_revision")
        r.record_question_answers([{"id": "q2", "kind": "unresolved", "text": "Нужна расшифровка условий."}])
        self.assertEqual(r.publish_report("Сверка", self.sections())["status"], "published")
        snap = read_publication(self.root)
        self.assertEqual(snap["research"]["completion"], "partial")
        self.assertIn("Источник расхождения?", snap["research"]["open_questions"])
        self.assertEqual(snap["question_review"]["items"][1]["evidence"], [])

    def test_source_disappears_before_partial_publication_and_legacy_reports_have_no_new_fields(self):
        self.assertIsNone(self.report.question_review())
        legacy = ResearchReport(self.root / "legacy", self.tools.version, self.tools.lookup)
        self.assertNotIn("question_review", legacy.publish_partial("Исчерпан бюджет."))
        self.report.set_question_plan("Платёж?", ["Платёж?"])
        self.report.record_question_answers([{"id": "q1", "kind": "value", "left": self.operand("B", 2)}])
        lost = ResearchReport(self.root, self.tools.version,
                              lambda key: None if key == self.refs["B2"] else self.tools.lookup(key))
        recovered = lost.publish_partial("Исчерпан бюджет.")
        unavailable, = recovered["question_review"]["items"]
        self.assertEqual((unavailable["status"], unavailable["evidence"]), ("unresolved", []))
        self.assertNotIn("value", unavailable)
        self.assertEqual(lost.publish_partial("Повтор."), recovered)

    def test_corrected_revision_does_not_preserve_an_obsolete_answer_from_superseded_evidence(self):
        r = self.report
        r.set_question_plan("Базовый платёж?", ["Базовый платёж?"])
        op = self.operand("B", 2)
        first = r.record_cell_value("business", **op)
        self.assertEqual(r.question_operands(), [{**op, "finding_id": first["finding_id"], "title": first["title"]}])
        r.record_question_answers([{"id": "q1", "kind": "value", "left": op}])
        r.publish_report("Проверка", self.sections())
        before = read_publication(self.root)
        self.assertTrue(before["question_review"]["complete"])
        chat = ResearchReport(self.root, self.tools.version, self.tools.lookup, request_id="amend")
        original = first["finding_id"]
        fixed = chat.record_finding("business", "fact", "Пересмотр платежа", "Уточнено назначение строки.",
                                    "Важен график.", [self.refs["C2"]], supersedes=original)
        self.assertEqual(fixed["status"], "recorded")
        sections = [{"section": s["id"], "summary": s["summary"],
                     "finding_ids": [fixed["finding_id"] if o["finding_id"] == original else o["finding_id"]
                                     for o in s["observations"]]} for s in before["stages"]]
        self.assertEqual(chat.answer_followup("Уточнён выбор строки.", [self.refs["C2"]],
                         affected_finding_ids=[original], revised_sections=sections)["status"], "published")
        self.assertEqual(read_publication(self.root, revision=1), before)
        updated = read_publication(self.root)
        self.assertEqual(updated["question_review"]["items"][0]["status"], "unresolved")
        self.assertEqual(updated["research"]["completion"], "partial")
        self.assertFalse(r.question_operands())
