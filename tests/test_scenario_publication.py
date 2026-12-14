import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.scenario_claims import has_unproven_choice


class ScenarioPublicationTests(unittest.TestCase):
    def test_credit_threshold_and_scenario_winner_in_the_same_paragraph(self):
        bound = "Обязательный минимум соблюдается."
        self.assertFalse(has_unproven_choice(bound, []))
        self.assertFalse(has_unproven_choice("Исправление меняет оценку соблюдения минимума.", []))
        self.assertTrue(has_unproven_choice(bound + " Вариант Б даёт максимальную выручку.", []))
        self.assertTrue(has_unproven_choice("Доходность проекта выше минимума среди всех альтернатив.", []))

    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        book = Workbook()
        ws = book.active
        ws.title = "Options"
        for row in [["Capacity", "Benefit 2030", "Capex"], ["Low", 48, 10], ["Medium", 55, 20], ["High", 47, 30]]:
            ws.append(row)
        ws["F1"] = 2031
        ws["B8"] = 2032
        for addr, value in {"A9":"Method","B9":"Yield","A10":"Lease","B10":13,"A11":"Buy","B11":17}.items():
            ws[addr] = value
        path = directory / "grid.xlsx"
        book.save(path)
        self.tools = ResearchTools(path, directory)
        self.report = ResearchReport(directory, self.tools.version, self.tools.lookup)
        cells = self.tools.call("read_range", {"sheet": "Options", "range": "A1:F4", "limit": 24})
        self.ids = {r["cell"]: r["id"] for r in cells["cells"]}
        self.args = {"sheet": "Options", "axis_header": "A1", "metric_headers": ["B1"],
                     "data_range": "A1:B4", "objective": "max"}
        self.proof = self.comparison()

    def comparison(self, **args):
        return self.tools.call("inspect_decision_table", {**self.args, **args})["comparison"]

    def test_second_place_and_gap_must_use_runners_up_of_same_period(self):
        self.report.set_question_plan("Кто даёт максимум в 2030 году?", [
            {"question": "Кто на втором месте?", "kind": "value", "requires_decision": True},
            {"question": "Чему равен разрыв?", "kind": "difference", "requires_decision": True}])
        for cell, accepted in (("B2", True), ("B3", False), ("B4", False)):
            result = self.report.preview_question_answer(self.value(cell, decision_id=self.proof["id"]))
            self.assertEqual(result["status"] == "answered", accepted, result)
            pair = {**self.value("B3", decision_id=self.proof["id"]), "kind": "difference",
                    "id": "q2", "right": self.value(cell)["left"]}
            self.assertEqual(self.report.preview_question_answer(pair)["status"] == "answered", accepted)
        self.assertEqual(self.proof["gap"], 7)
        self.assertIn("Разрыв — 7", self.proof["statement"])

    def test_bad_range_returns_real_headings_without_publishing_a_recommendation(self):
        bad = self.tools.call("inspect_decision_table", {**self.args, "axis_header": "Capacity", "data_range": None})
        self.assertFalse(bad["complete"])
        self.assertNotIn("comparison", bad)
        self.assertTrue(any(x["axis_header"] == "A1" and x["metric_headers"] == ["B1"]
                            and x["data_range"] == "A1:B4" for x in bad["possible_ranges"]))

    def test_explicit_option_in_a_subquestion_is_not_necessarily_the_winner(self):
        self.report.set_question_plan("Найди максимум и разрыв в 2030 году", [
            {"question":"Какова выгода (Medium)?","kind":"value"},
            {"question":"Какова выгода (Low)?","kind":"value"},
            {"question":"Каков разрыв?","kind":"difference","requires_decision":True,"depends_on":["q1","q2"]}])
        first=self.value("B3",decision_id=self.proof["id"])
        second={**self.value("B2",decision_id=self.proof["id"]),"id":"q2"}
        self.assertEqual(self.report.preview_question_answer(second)["status"],"needs_revision")
        first["left"]["label_ids"].append(self.ids["A3"])
        second["left"]["label_ids"].append(self.ids["A2"])
        wrong={**first, "id":"q2"}
        self.assertEqual(self.report.preview_question_answer(wrong)["status"],"needs_revision")
        gap={**first,"id":"q3","kind":"difference","right":second["left"]}
        result=self.report.record_question_verdict([first,second,gap],[])
        self.assertEqual(result["accepted"],["q1","q2","q3"],result)
        self.assertEqual([x["value"] for x in self.report.question_review()["items"]],[55,48,7])

    def test_reworded_questions_cannot_reverse_places_without_a_receipt(self):
        self.report.set_question_plan("Найди максимальную выгоду в 2030 году", [
            {"question":"Выгода для первого участника", "kind":"value"},
            {"question":"Выгода для второго участника", "kind":"value"}])
        for qid, correct, wrong in (("q1","B3","B2"), ("q2","B2","B3")):
            for cell, proof, status in ((wrong, {}, "needs_revision"), (wrong, {"decision_id":self.proof["id"]}, "needs_revision"),
                                        (correct, {"decision_id":self.proof["id"]}, "answered")):
                self.assertEqual(self.report.preview_question_answer({**self.value(cell, **proof), "id": qid})["status"], status)

    def test_price_claims_in_unresolved_answers_are_not_unchecked_advice(self):
        self.report.set_question_plan("Какой вариант выбрать?", ["Определить выбор?"])
        for phrase in ("Самая низкая стоимость у High.", "Low — самый дешёвый.", "На втором месте Low."):
            result = self.report.preview_question_answer({"kind":"unresolved","id":"q1","text":phrase})
            self.assertNotIn(phrase, result["answer"])

    def value(self, cell, header="B1", **extra):
        return {"id": "q1", "kind": "value", "left": {"value_id": self.ids[cell], "label_ids": [self.ids[header]]}, **extra}

    def finding(self, detail, refs):
        return {"kind": "fact", "title": "Сопоставление вариантов", "detail": detail, "decision_relevance": "Обосновывает выбор.",
                "period": "период книги", "unit": "в единицах книги", "evidence_ids": refs}

    def test_numeric_optimum_requires_winning_cell_and_metric_before_judgement(self):
        goal = "Какова максимальная величина Benefit в 2030?"
        self.report.set_question_plan(goal, [goal, "Значение Low?"])
        wrong = self.value("B2")
        sibling = {**wrong, "id": "q2"}
        result = self.report.record_question_verdict([wrong, sibling], [])
        self.assertEqual(result["accepted"], ["q2"])
        self.assertEqual(result["question_review"]["items"][0]["status"], "unresolved")
        for spec in (self.value("B2", decision_id=self.proof["id"]),
                     self.value("C3", "C1", decision_id=self.proof["id"]),
                     self.value("B3", "A3", decision_id=self.proof["id"]),
                     self.value("B3", decision_id=self.ids["B3"]),
                     self.value("B4", decision_id=self.comparison(objective="min")["id"])):
            self.assertEqual(self.report.preview_question_answer(spec)["status"], "needs_revision", spec)
        result = self.report.record_question_verdict([self.value("B3", decision_id=self.proof["id"])], [])
        self.assertTrue(result["question_review"]["complete"])
        winner = result["question_review"]["items"][0]
        self.assertEqual(winner["value"], 55)
        self.assertIn(self.proof["statement"], winner["answer"])
        self.assertIn(self.proof["id"], winner["artifact_ids"])
        reread = ResearchReport(self.report.directory, self.tools.version, self.tools.lookup)
        self.assertEqual(reread.question_review(), result["question_review"])

    def test_real_receipt_does_not_authorize_another_period_or_unrelated_numbers(self):
        goal = "Какова максимальная величина Benefit в 2031?"
        self.report.set_question_plan(goal, [goal])
        proof = self.comparison(context_cells=["F1"])
        result = self.report.preview_question_answer(self.value("B3", decision_id=proof["id"]))
        self.assertEqual(result["status"], "needs_revision")
        self.assertIn("период", result["error"])
        claim = self.finding("Порог составляет 48.", [self.proof["id"]])
        self.assertEqual(self.report.record_finding("business", **claim)["status"], "needs_revision")

    def test_repair_keeps_sibling_and_requires_exact_statement_for_scenario_assertion(self):
        receipt = self.proof["id"]
        false = self.finding("Вариант Low выгоднее всех. Его результат равен 48.", [receipt, self.ids["B2"]])
        true = self.finding(self.proof["statement"], [receipt])
        self.assertEqual(self.report.record_finding("business", **false)["status"], "needs_revision")
        mixed = self.report.retain_candidates([{"section":"business","findings":[false,true]}])
        self.assertEqual(len(mixed), 1)
        self.assertEqual(mixed[0]["index"], 1)
        view = self.report.publish_partial("Остаётся проверить предпосылки.")
        self.assertEqual(view["research"]["completion"], "partial")
        stages = self.report.load_report()["stages"]
        shown = next(s for s in stages if s["id"] == "business")["observations"]
        self.assertEqual(len(shown), 1)
        self.assertIn(self.proof["statement"], shown[0]["detail"])
        self.assertEqual(shown[0]["artifact_ids"], [receipt])

    def test_canonical_evidence_and_unranked_purpose_have_different_obligations(self):
        purpose = "Модель помогает выбрать оптимальную структуру капитала."
        self.assertEqual(self.report.record_verified_purpose(purpose, [self.ids["A1"]])["status"], "recorded")
        self.assertEqual(self.report.record_verified_purpose("Оптимальный вариант — Low.", [self.ids["A2"]])["status"], "needs_revision")
        self.report.set_question_plan("Выбор", [{"question":"Кого взять?", "kind":"explanation", "requires_decision":True}])
        good = {"id":"q1", "kind":"explanation", "text":self.proof["statement"], "evidence_ids":[self.proof["id"]]}
        unsafe = {**good, "text": good["text"] + " Используем Low."}
        self.assertEqual(self.report.preview_question_answer(unsafe)["status"], "needs_revision")
        self.assertEqual(self.report.record_question_verdict([good], [])["accepted"], ["q1"])

    def test_rank_gap_cannot_stand_in_for_headroom_against_a_contractual_limit(self):
        self.report.set_question_plan("Проверьте соответствие нормативу", [
            {"question":"Каково отклонение от порога?", "kind":"difference"}])
        gap = {**self.value("B3"), "kind":"difference", "right":self.value("B2")["left"]}
        for item in (gap, {**gap, "decision_id":self.proof["id"]}):
            self.assertEqual(self.report.preview_question_answer(item)["status"], "needs_revision")

    def test_declared_benchmark_and_actual_share_period_but_have_distinct_roles(self):
        book = Workbook()
        book.active.title = "Fees"
        book.active.append(["Year", "Contract ceiling", "Position"])
        book.active.append([2035, 65, 77])
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "counterparty.xlsx"
        book.save(path)
        tools = ResearchTools(path, folder)
        report = ResearchReport(folder, tools.version, tools.lookup)
        report.set_question_plan("Check a bound", [{"question":"Excess over the limit?", "kind":"difference"}])
        cells = tools.call("read_range", {"sheet":"Fees", "range":"A1:C2"})
        refs = {r["cell"]:r["id"] for r in cells["cells"]}
        result = report.preview_question_answer({"id":"q1", "kind":"difference",
            "left":{"value_id":refs["C2"],"label_ids":[refs["C1"]]},
            "right":{"value_id":refs["B2"],"label_ids":[refs["B1"]]}})
        self.assertEqual(result["status"], "answered", result)
        self.assertEqual(result["value"], 12)

    def test_ordinary_comparison_cannot_inherit_unrelated_winner(self):
        self.report.set_question_plan("Как изменилась величина?", [
            {"question":"Изменение между двумя вариантами", "kind":"difference"}])
        spec = {**self.value("B3"), "kind":"difference", "right":self.value("B2")["left"]}
        self.assertEqual(self.report.preview_question_answer(spec)["value"], 7)
        spec["decision_id"] = self.proof["id"]
        self.assertEqual(self.report.preview_question_answer(spec)["status"], "needs_revision")

    def test_numeric_difference_requires_both_operands_from_same_decision(self):
        self.report.set_question_plan("Сравните", [{"question":"Преимущество?", "kind":"difference", "requires_decision":True}])
        spec = {**self.value("B3", decision_id=self.proof["id"]), "kind":"difference", "right":self.value("C4","C1")["left"]}
        self.assertEqual(self.report.preview_question_answer(spec)["status"], "needs_revision")
        spec["right"] = self.value("B2")["left"]
        self.assertEqual(self.report.preview_question_answer(spec)["value"], 7)

    def test_explicit_goal_survives_paraphrase_and_checks_stacked_period_and_named_metric(self):
        r = self.report
        r.set_question_plan("Каков максимум показателя «Yield» в 2032?", ["Укажите величину."])
        proof = self.comparison(axis_header="A9", metric_headers=["B9"], data_range="A9:B11", context_cells=["B8"])
        winner = proof["winner"]
        spec = {"id":"q1", "kind":"value", "left":{"value_id":winner["value_id"], "label_ids":proof["metric_header_ids"]}}
        self.assertEqual(r.preview_question_answer(spec)["status"], "needs_revision")
        self.assertEqual(r.preview_question_answer({**spec, "decision_id":proof["id"]})["value"], 17)
        other = ResearchReport(r.directory / "another", self.tools.version, self.tools.lookup)
        other.set_question_plan("Максимум показателя «Profit» в 2032?", ["Укажите величину."])
        self.assertEqual(other.preview_question_answer({**spec, "decision_id":proof["id"]})["status"], "needs_revision")
