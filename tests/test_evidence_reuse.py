"""Re-associate previously read cells and independently verify the signed business answer."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from langchain_core.messages import ToolMessage
from openpyxl import Workbook

from finmodel_audit.direct_answer import review_direct_answer
from finmodel_audit.late_review import review_last_evidence, revisit_observations
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.workbook import Cell


class ReuseTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wb = Workbook()
        ws = wb.active
        ws.title = "Store"
        for row in [
            ["Period", 2036, 2037],
            ["Collected", 990, 431],
            ["Cost", 670, 568],
            ["Surplus", 320, -137],
        ]:
            ws.append(row)
        for key in ["B2", "B3", "B4", "C2", "C3", "C4"]:
            ws[key].number_format = '#,##0 "RUB"'
        wb.save(path / "source.xlsx")
        self.tools = ResearchTools(path / "source.xlsx", path)
        self.cells = self.tools._book("main").sheets[ws.title].cells
        for col in ("B", "C"):
            key = col + "4"
            self.cells[key] = Cell(key, self.cells[key].value, f"={col}2-{col}3", "normal",
                                   style_id=self.cells[key].style_id)
        self.report = ResearchReport(path, self.tools.version, self.tools.lookup)
        self.goal = "Поступления в 2037 году превысили затраты? Подтверди обе суммы и разницу."
        self.items = [
            {"question": "Поступления", "kind": "value"},
            {"question": "Затраты", "kind": "value"},
            {"question": "Поступления минус затраты", "kind": "difference", "depends_on": ["q1", "q2"]},
        ]
        self.report.set_question_plan(self.goal, self.items, require_kinds=True)
        self.report.record_question_answers([
            {"id": f"q{n}", "kind": "unresolved", "text": "Требуется сверка."} for n in range(1, 4)
        ])
        self.messages, self.ids = [], {}
        for region in ("A1:C1", "C2:C4", "A2:B4"):
            page = self.tools.call("read_range", {"sheet": ws.title, "range": region})
            self.ids.update({row["cell"]: row["id"] for row in page["cells"]})
            self.messages.append(ToolMessage(
                content=json.dumps(page), name="read_range", tool_call_id=region
            ))
        self.trace = [{"generation": "question_verify", "call": 19}]
        self.meter = meter = Mock()
        meter.mode, meter.max_calls, meter.max_tokens, meter.max_seconds = "audit", 36, 650000, 1200
        meter.trace.return_value = self.trace
        meter.reason.return_value = None
        meter.final_due.return_value = False
        meter.summary.return_value = dict(requests=19, elapsed=45, total_tokens=80000, estimated_tokens=0)
        meter.record_action.side_effect = lambda *args: self.trace.append({"generation": args[-1]})
        self.model = SimpleNamespace(
            publication=SimpleNamespace(
                tools=self.tools, goal=self.goal, report=self.report, messages=self.messages,
                uninspected=set(), material=lambda: ({"inspected_cells": []}, {}),
            ), meter=meter, model_name="test"
        )
        self.chosen = dict(calculation="main:Store!C4", q1="first", q2="second", q3="first-second")
        self.verdict = dict(q1="verified", q2="verified", q3="verified", reason="Сверено.", missing=[])

    def bind(self):
        with patch("finmodel_audit.late_review._ask",
                   side_effect=[(self.chosen, "selection"), (self.verdict, "verification")]) as ask:
            # The provider's recent window is empty. The audit still has the original tool receipts.
            revisit_observations(self.model, self.trace, [])
            self.requests = ask.call_args_list
        return self.report.question_review()

    def test_selects_current_period_from_old_tool_replies_once(self):
        before = self.tools.ledger()
        result = self.bind()
        self.assertTrue(result["complete"], result)
        self.assertEqual(self.tools.ledger(), before)
        self.assertEqual([x.get("value") for x in result["items"]], [431, 568, -137])
        self.assertEqual(list(self.requests[0].args[2]["calculations"]), ["main:Store!C4"])
        self.assertEqual(self.requests[1].kwargs["function"]["name"], "verify_observed_answers")
        self.assertIn("C1", {s["cell"] for s in result["items"][2]["evidence"]})
        self.assertNotIn("B3", {s["cell"] for s in result["items"][2]["evidence"]})
        self.bind()
        self.assertFalse(self.requests)

    def test_reversed_difference_needs_an_explicit_request_but_keeps_both_values(self):
        self.chosen["q3"] = "second-first"
        self.verdict["reverse_q3"] = "Не существующая в вопросе цитата"
        result = self.bind()
        self.assertIn("reverse_q3", self.requests[1].kwargs["function"]["parameters"]["required"])
        self.assertEqual([i.get("value") for i in result["items"]], [431, 568, None])
        self.assertFalse(result["complete"])

    def test_explicit_reverse_is_preserved_and_explained(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.goal = "Покажи за 2037 год разницу в порядке затраты минус поступления."
        self.report = ResearchReport(root, self.tools.version, self.tools.lookup)
        self.model.publication.report = self.report
        self.model.publication.goal = self.goal
        self.items[2]["question"] = "Затраты минус поступления"
        self.report.set_question_plan(self.goal, self.items, require_kinds=True)
        self.chosen["q3"] = "second-first"
        self.verdict["reverse_q3"] = "затраты минус поступления"
        result = self.bind()
        self.assertTrue(result["complete"])
        self.assertEqual(result["items"][2]["value"], 137)
        self.assertIn("порядок вычитания обратный", result["items"][2]["answer"])

    def test_resumed_and_low_budget_audits_preserve_the_final_reserve(self):
        self.meter.summary.return_value["requests"] = 27
        self.bind()
        self.assertFalse(self.requests)
        self.meter.summary.return_value["requests"] = 20
        self.model.publication.uninspected = {"terms"}
        self.bind()
        self.assertFalse(self.requests)
        self.model.publication.uninspected.clear()
        self.trace.append({"generation": "revisit_calculation"})
        self.bind()
        self.assertFalse(self.requests)

    def test_private_receipts_and_unseen_period_cannot_be_substituted(self):
        self.messages.pop(0)
        self.assertFalse(self.bind()["complete"])
        self.assertEqual(self.requests, [])

    def test_reviewer_can_reject_one_parent_without_erasing_its_sibling(self):
        self.verdict["q2"] = "reject"
        result = self.bind()
        self.assertEqual([x["status"] for x in result["items"]], ["answered", "unresolved", "unresolved"])
        self.assertFalse(result["complete"])
        self.verdict["q2"] = "verified"
        self.assertEqual(self.bind(), result)
        self.assertFalse(self.requests)

    def test_approved_parent_is_preserved(self):
        self.report.record_question_answers([{"id": "q1", "kind": "value",
            "left": {"value_id": self.ids["C2"], "label_ids": [self.ids["A2"], self.ids["C1"]]}}])
        previous = self.report.question_review()["items"][0]
        self.assertEqual(previous["status"], "answered")
        result = self.bind()
        self.assertEqual(result["items"][0], previous)
        self.assertEqual(self.requests[0].args[2]["open_ids"], ["q2", "q3"])
        self.assertTrue(result["complete"])

    def test_wrong_period_invented_by_model_cannot_reach_review(self):
        self.chosen["calculation"] = "main:Store!B4"
        self.assertFalse(self.bind()["complete"])
        self.assertEqual(len(self.requests), 1)

    def test_recomputed_total_is_required(self):
        self.cells["C4"].value = 100
        self.messages[1] = ToolMessage(
            content=json.dumps(self.tools.call("read_range", {"sheet": "Store", "range": "C2:C4"})),
            name="read_range", tool_call_id="update"
        )
        self.assertFalse(self.bind()["complete"])

    def test_open_question_hides_protocol_diagnostics(self):
        self.report.add_question_items(["Обоснование вывода"])
        item = self.report.question_review()["items"][-1]
        self.assertEqual(item["status"], "unresolved")
        self.assertNotIn("difference", item["answer"])

    def scalar_review(self, *, repeated=False, reject=(), skip=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report = ResearchReport(root, self.tools.version, self.tools.lookup)
        goal = "Покажи поступления и затраты за 2037 год." if not repeated else "Какая комиссия за 2037 год?"
        titles = ["Комиссия", goal] if repeated else ["Поступления", "Затраты"]
        report.set_question_plan(goal, [{"question": t, "kind": "value"} for t in titles], require_kinds=True)
        self.model.publication.report = report
        self.model.publication.goal = goal
        self.trace.insert(0, {"generation": "search_recovery:empty:formula"})

        def respond(model, prompt, payload, limit, *, function):
            if function["name"] == "verify_final_answers":
                self.assertFalse(repeated)
                self.assertIn("same_measure_q2", function["parameters"]["required"])
                return {"reason": "Проверено", "missing": [], "supported": ["q1", "q2"],
                        "same_measure_q1": "q1" not in reject, "same_measure_q2": "q2" not in reject}, "v"
            self.assertEqual(function["name"], "match_requested_measures")
            self.assertNotIn("431", json.dumps(payload))
            self.assertNotIn("568", json.dumps(payload))
            rows = {}
            for qid, label in (("q1", "Collected"), ("q2", "Cost")):
                key = next(k for k, v in payload["choices"].items() if label in v["labels"])
                rows[qid] = {"key": "skip" if skip else key, "caption": label,
                             "requested": "комиссия" if repeated else payload["items"][qid]}
            return rows, "s"

        with patch("finmodel_audit.late_review._ask", side_effect=respond) as ask:
            revisit_observations(self.model, self.trace, [])
            ask.assert_not_called()
            self.meter.summary.return_value["requests"] = 29
            review_last_evidence(self.model, [], self.model.publication.material())
            self.assertEqual(ask.call_count, 1 if repeated else 2)
        return report.question_review()

    def test_duplicate_measure_cannot_bypass_blind_check_or_bind_different_results(self):
        result = self.scalar_review(repeated=True)
        self.assertFalse(result["complete"])
        self.assertTrue(all(i["status"] == "unresolved" for i in result["items"]))
        self.assertTrue(all(not i["evidence_ids"] for i in result["items"]))

    def test_skipped_duplicate_items_stay_open(self):
        result = self.scalar_review(repeated=True, skip=True)
        self.assertFalse(result["complete"])
        self.assertTrue(all("не удалось подтвердить" in i["answer"] for i in result["items"]))

    def test_two_distinct_metrics_support_independent_confirmation(self):
        result = self.scalar_review(reject={"q2"})
        self.assertEqual([i.get("value") for i in result["items"]], [431, None])
        self.assertFalse(result["complete"])

    def test_two_distinct_metrics_can_both_be_published(self):
        result = self.scalar_review()
        self.assertTrue(result["complete"])
        self.assertEqual([i.get("value") for i in result["items"]], [431, 568])

    def conclude(self, changes=None, check=None):
        rule = dict(id="q3", yes_when="positive", above="Поступления выше затрат.",
                    equal="Поступления равны затратам.", below="Затраты превысили поступления.")
        votes = dict(operator=">")
        verified = dict(answer="no", supported=True, reason="Проверено.")
        with patch("finmodel_audit.direct_answer._ask", side_effect=[
            ({**rule, **(changes or {})}, "rule"), ({**votes, **(check or {})}, "cases"),
            ({**verified, **(check or {})}, "checked"),
        ]) as ask:
            review_direct_answer(self.model)
            review_direct_answer(self.model)
            self.direct = ask.call_args_list
        return self.report.question_review()

    def test_two_blind_checks_then_verify_the_exact_text_and_sources(self):
        self.bind()
        result = self.conclude()
        self.assertEqual(len(self.direct), 3)
        first, cases, second = [call.args[2] for call in self.direct]
        self.assertEqual(set(cases), {"question", "expression"})
        self.assertNotIn("expression", second)
        self.assertEqual(list(first["operations"]), ["q3"])
        self.assertEqual([x["cell"] for x in first["operations"]["q3"]["inputs"]], ["C2", "C3"])
        for value in ("431", "568", "-137"):
            self.assertNotIn(value, json.dumps(first, ensure_ascii=False))
            self.assertNotIn(value, json.dumps(cases, ensure_ascii=False))
        self.assertNotIn("yes_when", second)
        self.assertEqual(second["calculation"]["signed_result"], -137)
        self.assertEqual(second["conclusion"], "Нет. Затраты превысили поступления.")
        self.assertEqual(result["items"][2]["conclusion"], second["conclusion"])

    def test_disagreeing_or_unverified_rule_keeps_exact_numeric_answer(self):
        previous = self.bind()
        frozen = self.trace.copy()
        for change in ({"operator": ">="}, {"supported": False}, {"operator": "<"}, {"operator": "skip"},
                       {"answer": "yes"}, {"answer": "skip"}):
            self.trace[:] = frozen
            self.assertEqual(self.conclude(check=change), previous)
        for change in ({"id": "q1"}, {"yes_when": "skip"}, {"below": "Результат 99."}):
            self.trace[:] = frozen
            self.assertEqual(self.conclude(changes=change), previous)
            self.assertEqual(len(self.direct), 1)

    def test_three_calls_preserve_the_final_publication_reserve(self):
        before = self.bind()
        self.meter.summary.return_value["requests"] = 31
        self.assertEqual(self.conclude(), before)
        self.assertFalse(self.direct)

    def test_pair_without_a_total_uses_the_same_year_and_both_labels(self):
        limited = self.tools.call("read_range", {"sheet": "Store", "range": "A1:C3"})
        self.messages[:] = [ToolMessage(
            content=json.dumps(limited), name="read_range", tool_call_id="without-total"
        )]
        self.chosen = {"q1": "C2", "q2": "C3", "q3": "C2-C3"}
        result = self.bind()
        self.assertTrue(result["complete"], result)
        self.assertEqual(self.requests[0].kwargs["function"]["name"], "select_line_answers")
        self.assertEqual(set(self.requests[0].args[2]["options"]), {"C2", "C3"})
        self.assertEqual(result["items"][2]["value"], -137)

    def test_stale_question_cannot_supply_a_new_rule(self):
        old = self.bind()
        self.report.add_question_items([{"question": "Ещё один пункт", "kind": "value"}])
        self.assertEqual(self.report.question_operations(old), {})

    def unplanned(self, *, change=None, goal=None, alter=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        goal = goal or self.goal
        self.report = ResearchReport(root, self.tools.version, self.tools.lookup)
        self.model.publication.report = self.report
        self.model.publication.goal = goal
        self.report.set_question_plan(goal, [], require_kinds=True)
        self.trace[:] = [{"generation": "question_plan_retry:abc", "call": 13}]
        result = dict(id="op1", yes_when="positive", above="Получено больше затрат.",
                      equal="Поступления равны затратам.", below="Затраты превысили поступления.")
        check = dict(operator=">", answer="no",
                     supported=True, reason="Проверено.", missing=[])

        def answer(model, prompt, payload, *args, **kwargs):
            if "operations" in payload:
                options = payload["operations"]
                self.assertEqual(set(options), {"op1"})
                self.assertEqual(options["op1"]["conditions"]["positive"], "«Collected» > «Cost»")
                self.assertNotIn("431", json.dumps(options, ensure_ascii=False))
                return result, "selected"
            if "expression" in payload:
                self.assertEqual(set(payload), {"question", "expression"})
                return {**check, **(change or {})}, "cases"
            self.assertEqual(payload["observed"], ["«Collected» < «Cost»"])
            self.assertIn("missing", kwargs["function"]["parameters"]["required"])
            self.assertNotIn("yes_when", payload)
            if alter:
                alter()
            return {**check, **(change or {})}, "checked"

        with patch("finmodel_audit.direct_answer._ask", side_effect=answer) as ask:
            revisit_observations(self.model, self.trace, [])
            revisit_observations(self.model, self.trace, [])
            self.attempts = ask.call_count
        return self.report.question_review()

    def test_failed_plan_can_be_replaced_by_one_fully_checked_operation(self):
        result = self.unplanned()
        self.assertTrue(result["complete"], result)
        self.assertEqual(self.attempts, 3)
        item, = result["items"]
        self.assertEqual(item["conclusion"], "Нет. Затраты превысили поступления.")
        self.assertEqual(item["value"], -137)
        self.assertTrue({"C1","C2","C3","C4"} <= {r["cell"] for r in item["evidence"]})

    def test_missing_parts_and_changed_direction_block_single_answer(self):
        for change in ({"missing": ["Ещё один показатель"]}, {"supported": False}, {"operator": "<"},
                       {"operator": ">="}, {"missing": None}):
            with self.subTest(change=change):
                result = self.unplanned(change=change)
                self.assertFalse(result["complete"])
                self.assertEqual(result["items"], [])
                self.assertEqual(self.attempts, 2 if "operator" in change else 3)

    def test_failed_whole_then_new_review_recovers_only_independently_confirmed_figures(self):
        self.assertFalse(self.unplanned(change={"operator": "<"})["complete"])
        self.report.add_question_items(self.items)
        self.trace.insert(0, {"generation": "question_verify"})
        self.bind()
        self.assertFalse(self.requests, "an older review cannot authorize a second pass")
        self.trace.append({"generation": "question_verify"})
        self.verdict["q3"] = "reject"
        result = self.bind()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual([i.get("value") for i in result["items"]], [431, 568, None])
        self.assertFalse(any(i.get("conclusion") for i in result["items"]))
        self.trace.append({"generation": "question_verify"})
        self.bind()
        self.assertFalse(self.requests)

    def test_failed_whole_then_itemized_calculation_can_have_its_own_checked_conclusion(self):
        self.unplanned(change={"missing": ["Суммы"]})
        self.report.add_question_items(self.items)
        self.trace.append({"generation": "question_verify"})
        self.meter.summary.return_value["requests"] = 27
        self.bind()
        self.assertFalse(self.requests)
        self.meter.summary.return_value["requests"] = 24
        self.assertTrue(self.bind()["complete"])
        self.assertEqual(self.conclude()["items"][2]["conclusion"], "Нет. Затраты превысили поступления.")

    def test_older_whole_attempt_and_later_verification_without_items_do_not_loop(self):
        self.unplanned(change={"supported": False})
        self.trace.append({"generation": "question_verify"})
        with patch("finmodel_audit.direct_answer._ask") as ask:
            revisit_observations(self.model, self.trace, [])
        ask.assert_not_called()
        self.assertEqual(self.report.question_review()["items"], [])

    def test_no_single_formula_shortcut_for_multiple_questions_or_rankings(self):
        for goal in ("Кто лучший в 2037 году?", "Откуда пришли деньги? Чем их подтвердить?"):
            self.assertFalse(self.unplanned(goal=goal)["complete"])
            self.assertEqual(self.attempts, 0)

    def test_changed_plan_during_second_check_wins(self):
        def change():
            self.report.add_question_items([{"kind": "value", "question": "Другой показатель"}])
        result = self.unplanned(alter=change)
        self.assertEqual(result["items"][0]["question"], "Другой показатель")
        self.assertFalse(result["complete"])
