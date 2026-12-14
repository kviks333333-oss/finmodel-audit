"""Exercise the final handoff with real workbook receipts and a scripted reviewer."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from finmodel_audit.late_review import review_last_evidence
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.workbook import Cell


class FinalChecks(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wb = Workbook()
        ws = wb.active
        ws.title = "Settlement"
        for row in [["Position", "Flow"], ["Received", 31], ["Paid", 52], ["Balance", -21]]:
            ws.append(row)
        ws["B5"] = 2034
        for i in range(1, 4):
            ws[f"D{i}"] = ws[f"A{i}"].value
            ws[f"E{i}"] = ws[f"B{i}"].value
        for address in ("B2", "B3", "B4"):
            ws[address].number_format = '"$"0.00'
        wb.save(path / "input.xlsx")
        self.tools = ResearchTools(path / "input.xlsx", path)
        cells = self.tools._book("main").sheets[ws.title].cells
        cells["B4"] = Cell("B4", -21, "=B2-B3", "normal", style_id=cells["B2"].style_id)
        self.report = ResearchReport(path, self.tools.version, self.tools.lookup)
        self.goal = "Покажи поступления, выплаты и разницу за 2034 год."
        self.items = [
            dict(kind="value", question="Поступления"),
            dict(kind="value", question="Выплаты"),
            dict(kind="difference", question="Поступления минус выплаты", depends_on=["q1", "q2"]),
        ]
        self.plan()
        self.outgoing = []
        self.ids = {}
        for region in ("A1:B2", "A3:B5"):
            result = self.tools.call("read_range", {"sheet": ws.title, "range": region})
            self.ids.update({row["cell"]: row["id"] for row in result["cells"]})
            self.outgoing.append(dict(role="function", name="read_range", content=json.dumps(result)))
        self.model = Mock()
        self.model.publication = SimpleNamespace(
            report=self.report, tools=self.tools, uninspected=set(), goal=self.goal
        )
        self.trace = [{"generation": "question_verify", "call": i} for i in (12, 18, 24)]
        self.meter = self.model.meter
        self.meter.mode = "audit"
        self.meter.max_calls = 36
        self.meter.max_seconds = 1200
        self.meter.max_tokens = 650000
        self.meter.reason.return_value = None
        self.meter.trace.return_value = self.trace
        self.meter.summary.return_value = dict(
            requests=29, total_tokens=200000, estimated_tokens=0, elapsed=100
        )
        self.meter.record_action.side_effect = lambda *a: self.trace.append({"generation": a[-1]})
        self.verdict = dict(supported=["q1", "q2", "q3"], reason="Сверено.", missing=[])
        self.ask = self.enterContext(patch("finmodel_audit.late_review._ask", side_effect=self.choose))

    def plan(self):
        self.report.set_question_plan(self.goal, self.items, require_kinds=True)

    def choose(self, model, prompt, payload, limit, *, function):
        self.assertEqual(payload["question"], self.goal)
        if "options" not in payload:
            self.rendered = payload
            return self.verdict, "checked"
        if function["name"] == "select_line_answers":
            self.assertEqual(set(payload["subtractions"]), {"B2-B3", "B3-B2"})
            return {"q1": "B2", "q2": "B3", "q3": "B2-B3"}, "proposed"
        keys = {item["cell"]: key for key, item in payload["options"].items()}
        self.assertIn("B3", keys)
        bindings = [
            {"id": "q1", "left": keys["B2"]},
            {"id": "q2", "left": keys["B3"]},
            {"id": "q3", "left": keys["B2"], "right": keys["B3"]},
        ]
        return {"bindings": bindings}, "proposed"

    def run_pass(self):
        review_last_evidence(self.model, self.outgoing, ({"inspected_cells": []}, {}))
        return self.report.question_review()

    def test_interpretation_is_checked_against_exact_sources_and_expires_with_them(self):
        from finmodel_audit.direct_answer import review_direct_answer

        before = self.run_pass()
        text = "Нет, выплаты превысили поступления."
        replies = [
            ({"id": "q3", "answer": "no", "yes_when": "positive", "text": text}, "a"),
            ({"answer": "no", "yes_when": "positive", "supported": True, "reason": "Проверено."}, "b"),
        ]
        with patch("finmodel_audit.direct_answer._ask", side_effect=replies) as ask:
            review_direct_answer(self.model)
            review_direct_answer(self.model)
            self.assertEqual(ask.call_count, 2)
            sent = ask.call_args.args[2]
            self.assertEqual(sent["conclusion"], text)
            self.assertTrue({"B2", "B3"} <= {r["cell"] for r in sent["sources"]})
        after = self.report.question_review()
        self.assertTrue(after["items"][2]["answer"].startswith(text))
        self.assertEqual(after["items"][2]["value"], -21)
        self.assertEqual(after["items"][:2], before["items"][:2])
        self.assertEqual(before["complete"], after["complete"])
        self.report.add_question_items([{"kind": "value", "question": "Уточнение отдельного показателя"}])
        self.assertNotIn("conclusion", self.report.question_review()["items"][2])

    def test_rejected_interpretation_preserves_calculation_and_no_new_numbers(self):
        from finmodel_audit.direct_answer import review_direct_answer

        before = self.run_pass()
        for text, expected in (("Да, поступления превысили выплаты.", 2), ("Получено 988 рублей.", 1)):
            self.trace[:] = []
            vote = "yes" if expected == 2 else "comparison"
            replies = [
                ({"id": "q3", "answer": vote, "yes_when": "negative", "text": text}, "a"),
                ({"answer": vote, "yes_when": "negative", "supported": False, "reason": "Знак."}, "b"),
            ]
            with patch("finmodel_audit.direct_answer._ask", side_effect=replies) as ask:
                review_direct_answer(self.model)
                self.assertEqual(ask.call_count, expected)
            self.assertEqual(before, self.report.question_review())

    def test_interpretation_requires_publication_reserve_and_current_answers(self):
        from finmodel_audit.direct_answer import review_direct_answer
        from finmodel_audit.research_report import PublicationError

        self.run_pass()
        self.meter.summary.return_value["requests"] = 32
        with patch("finmodel_audit.direct_answer._ask") as ask:
            review_direct_answer(self.model)
            ask.assert_not_called()
        prior = self.report.question_review()
        prior["items"][2]["value"] = 9999
        with self.assertRaises(PublicationError):
            self.report.confirm_interpretation(prior, "q3", "Подтверждён отток.")

    def test_vote_needs_an_independent_match_and_cannot_repeat_unverified_amounts(self):
        from finmodel_audit.direct_answer import review_direct_answer

        before = self.run_pass()
        for check in ("yes", "no"):
            self.trace[:] = []
            replies = [
                ({"id": "q3", "answer": "no", "yes_when": "positive", "text": "Нет, сумма 99999."}, "a"),
                ({"supported": True, "answer": check, "yes_when": "positive", "reason": "Проверено."}, "b"),
            ]
            with patch("finmodel_audit.direct_answer._ask", side_effect=replies) as ask:
                review_direct_answer(self.model)
                self.assertEqual(ask.call_args.args[2]["conclusion"], "Нет.")
            if check == "yes":
                self.assertEqual(before, self.report.question_review())
        final = self.report.question_review()["items"][2]
        self.assertTrue(final["answer"].startswith("Нет. "))
        self.assertNotIn("99999", final["answer"])

    def test_sign_is_checked_even_if_both_votes_would_have_agreed(self):
        from finmodel_audit.direct_answer import review_direct_answer

        before = self.run_pass()
        with patch(
            "finmodel_audit.direct_answer._ask",
            return_value=({"id": "q3", "yes_when": "positive", "answer": "yes", "text": "Да."}, "a"),
        ) as ask:
            review_direct_answer(self.model)
        ask.assert_called_once()
        self.assertEqual(ask.call_args.args[2]["calculations"]["q3"]["signed_result"], -21)
        self.assertEqual(self.trace[-1]["generation"], "interpret_answer:condition_unconfirmed")
        self.assertEqual(self.report.question_review(), before)

    def test_independent_condition_must_match_even_when_votes_match(self):
        from finmodel_audit.direct_answer import review_direct_answer

        before = self.run_pass()
        replies = [
            ({"id": "q3", "answer": "no", "text": "Нет.", "yes_when": "positive"}, "a"),
            ({"supported": True, "answer": "no", "reason": "Проверено.", "yes_when": "nonnegative"}, "b"),
        ]
        with patch("finmodel_audit.direct_answer._ask", side_effect=replies) as ask:
            review_direct_answer(self.model)
        self.assertNotIn("yes_when", ask.call_args.args[2])
        self.assertEqual(self.trace[-1]["generation"], "verify_interpretation:condition_unconfirmed")
        self.assertEqual(self.report.question_review(), before)

    def test_signed_answer_distinguishes_equality_and_reverse_wording(self):
        from finmodel_audit.direct_answer import _consistent_vote

        for condition, truth in (
            ("positive", False),
            ("negative", False),
            ("nonnegative", True),
            ("nonpositive", True),
            ("zero", True),
            ("nonzero", False),
        ):
            self.assertEqual(_consistent_vote({"yes_when": condition, "answer": "yes"}, 0), truth)
            self.assertEqual(_consistent_vote({"yes_when": condition, "answer": "no"}, 0), not truth)
        self.assertTrue(_consistent_vote({"yes_when": "negative", "answer": "yes"}, -61))
        for invalid in [None, True, float("inf"), float("nan"), "1"]:
            self.assertFalse(_consistent_vote({"yes_when": "positive", "answer": "no"}, invalid))
        for rule in [None, "skip", "unknown", []]:
            self.assertFalse(_consistent_vote({"yes_when": rule, "answer": "no"}, -1))

    def test_explicit_abstention_is_not_retried_during_publication(self):
        from finmodel_audit.direct_answer import review_direct_answer

        before = self.run_pass()
        with patch(
            "finmodel_audit.direct_answer._ask",
            return_value=({"id": "skip", "answer": "skip", "text": ""}, "a"),
        ) as ask:
            review_direct_answer(self.model)
            review_direct_answer(self.model)
            self.assertEqual(ask.call_count, 1)
        self.assertEqual(self.report.question_review(), before)

    def test_negative_reply_cannot_mask_an_absence_claim(self):
        from finmodel_audit.research_report import PublicationError

        before = self.run_pass()
        for text in ("В книге нет выплат.", "Нет, в книге нет выплат.", "Нет выплат за весь период."):
            with self.assertRaises(PublicationError):
                self.report.confirm_interpretation(before, "q3", text)
            self.assertEqual(self.report.question_review(), before)

    def test_components_of_one_total_cannot_be_linked_to_another_total(self):
        from finmodel_audit.question_answers import _check_dependencies
        from finmodel_audit.research_report import PublicationError

        a, b, c, d = ({"value_id": k} for k in ("a", "b", "c", "d"))
        parent = {"kind": "value", "left": a, "components": [b, c]}
        child = {"kind": "value", "left": b, "part_of": {"total": d, "components": [b, c]}}
        plan = {"requirements": {"q2": {"depends_on": ["q1"]}}, "answers": {"q1": {"spec": parent}}}
        with self.assertRaises(PublicationError):
            _check_dependencies(plan, "q2", child, {"q1": "stamp"})
        child["part_of"]["total"] = a
        self.assertEqual(_check_dependencies(plan, "q2", child, {"q1": "stamp"}), {"q1": "stamp"})
        plan["answers"]["q1"]["spec"] = child
        child["part_of"]["components"] = [c, b]
        with self.assertRaises(PublicationError):
            _check_dependencies(plan, "q2", parent, {"q1": "stamp"})

    def test_model_selects_the_formula_and_all_connected_inputs_share_it(self):
        from finmodel_audit.late_review import _linked_calculation

        menu, specs = {}, {}
        for n in ("6", "9"):
            total, first, second = ({"value_id": col + n} for col in "DBC")
            context = {"total": total, "components": [first, second]}
            specs["D" + n] = {"left": total, "components": [first, second]}
            for col, operand in (("B", first), ("C", second)):
                specs[col + n] = {"left": operand, "part_of": context}
            for col in "DBC":
                menu[col + n] = {"source": "main", "sheet": "Budget", "cell": col + n}
        pending = {"q1": "value", "q2": "value", "q3": "difference"}
        items = [{"id": "q1"}, {"id": "q2", "depends_on": ["q1"]}, {"id": "q3", "depends_on": ["q1", "q2"]}]
        args = (self.model, self.report, pending, {"items": items}, menu, specs, ["D6", "D9"])
        self.ask.side_effect = [
            ({"calculation": "main:Budget!D9", "q1": "total", "q2": "second", "q3": "first-second"}, "rev")
        ]
        result = _linked_calculation(*args)
        self.assertEqual(result["q1"]["left"]["value_id"], "D9")
        self.assertEqual(result["q2"]["left"]["value_id"], "C9")
        self.assertEqual(result["q3"]["left"]["value_id"], "B9")
        self.assertEqual(result["q3"]["right"]["value_id"], "C9")
        items[-1]["depends_on"] = []
        self.assertIsNone(_linked_calculation(*args))

    def test_linked_explanation_cites_only_the_recomputed_total_and_inputs(self):
        from finmodel_audit.late_review import _line_answers, _options

        path = self.report.directory / "typed"
        path.mkdir()
        report = ResearchReport(path, self.tools.version, self.tools.lookup)
        requirements = [
            dict(kind="value", question="Чистый поток"),
            dict(kind="explanation", question="Подтверди расчёт формулой", depends_on=["q1"]),
        ]
        report.set_question_plan(self.goal, requirements, require_kinds=True)
        menu, specs = _options(self.model, self.outgoing, ({"inspected_cells": []}, {}), [], self.goal)
        pending = {"q1": "value", "q2": "explanation"}
        payload = {"items": report.question_review()["items"]}
        args = (self.model, report, pending, payload, menu, specs)
        choice = {"calculation": "main:Settlement!B4", "q1": "total", "q2": "formula"}
        self.ask.side_effect = [
            (choice, "yes"),
            ({**choice, "q1": "first"}, "wrong"),
            ({**choice, "q2": "skip"}, "skip"),
        ]
        proposal = _line_answers(*args)
        result = report.preview_final_answers(list(proposal.values()))
        self.assertTrue(result["complete"], result)
        proof = result["items"][1]
        self.assertIn("=B2-B3", proof["answer"])
        self.assertTrue({"B2", "B3", "B4"} <= {r["cell"] for r in proof["evidence"]})
        self.assertNotIn("q2", _line_answers(*args))
        self.assertNotIn("q2", _line_answers(*args))

    def test_selected_subtraction_can_supply_both_operands_but_sum_cannot(self):
        from finmodel_audit.late_review import _bind

        def op(n):
            return {"value_id": self.ids[f"B{n}"], "label_ids": [self.ids[f"A{n}"]]}

        specs = {"f": {"left": op(4), "components": [op(2), op(3)]}}
        choice = {"bindings": [{"id": "q3", "left": "f"}]}
        selected = _bind(choice, {"q3": "difference"}, specs, self.report)
        self.assertEqual(selected["q3"]["right"], op(3))
        draft = [
            dict(id="q1", kind="value", left=op(2)),
            dict(id="q2", kind="value", left=op(3)),
            selected["q3"],
        ]
        self.assertEqual(self.report.preview_final_answers(draft)["items"][2]["value"], -21)
        with patch.object(self.report, "_records", return_value=[{"formula": "=B2+B3"}]):
            self.assertFalse(_bind(choice, {"q3": "difference"}, specs, self.report))

    def test_last_range_and_all_prerequisites_are_reviewed_together_once(self):
        review = self.run_pass()
        self.assertTrue(review["complete"], review)
        self.assertEqual([i["value"] for i in review["items"]], [31, 52, -21])
        self.assertEqual(self.rendered["items"][2]["answer"], review["items"][2]["answer"])
        self.assertIn("B3", [r["cell"] for r in self.rendered["sources"].values()])
        self.run_pass()
        self.assertEqual(self.ask.call_count, 2)

    def test_approval_is_per_item_and_cannot_override_rejected_parent(self):
        self.verdict.update(supported=["q2", "q3"])
        review = self.run_pass()
        self.assertFalse(review["complete"])
        self.assertEqual([r["id"] for r in review["items"] if r["status"] == "answered"], ["q2"])
        self.run_pass()
        self.assertEqual(self.ask.call_count, 2)

    def test_selected_line_cannot_invent_a_third_cell_or_difference(self):
        self.ask.side_effect = [
            ({"q1": "B2", "q2": "Z3", "q3": "B2-Z3"}, "selected"),
            (dict(supported=["q1"], reason="Проверено.", missing=[]), "checked"),
        ]
        result = self.run_pass()
        self.assertEqual([item["id"] for item in result["items"] if item["status"] == "answered"], ["q1"])
        self.assertFalse(result["complete"])

    def test_second_metric_selection_can_veto_group_even_when_numbers_match(self):
        from finmodel_audit.late_review import _judge

        before = self.report.question_review()
        preview = self.run_pass()
        self.tools.navigation_target = {"caption": "Balance"}
        self.tools.navigation_labels = ["Balance", "Other"]
        proposals = {i["id"]: {"left": {"group_ids": ["group"]}} for i in preview["items"]}
        self.ask.side_effect = [({**self.verdict, "metric": "Other"}, "checked")]
        with patch.object(self.report, "commit_final_answers") as commit:
            _judge(self.model, self.report, before, preview, proposals)
            commit.assert_not_called()

    def test_confirmed_sibling_and_declined_verdict_are_preserved(self):
        self.report.record_question_answers(
            [
                {
                    "id": "q1",
                    "kind": "value",
                    "left": {"value_id": self.ids["B2"], "label_ids": [self.ids["A2"]]},
                }
            ]
        )
        before = self.report.question_review()
        self.verdict.pop("missing")
        self.assertEqual(self.run_pass(), before)
        self.assertNotIn("q1", self.rendered["proposed"])
        self.assertEqual(self.rendered["items"][0]["answer"], before["items"][0]["answer"])

    def test_changed_receipt_after_review_rolls_back(self):
        real_lookup = self.report.lookup

        def changed(k):
            item = real_lookup(k)
            return {**item, "value": 85} if k == self.ids["B3"] else item

        def exchange(*args, **kwargs):
            result = self.choose(*args, **kwargs)
            if "options" not in args[2]:
                self.report.lookup = changed
            return result

        self.ask.side_effect = exchange
        self.assertEqual(self.run_pass()["items"][0]["status"], "pending")
        self.assertEqual(self.ask.call_count, 2)

    def test_missing_part_does_not_disappear_when_every_proposal_is_sound(self):
        self.verdict["missing"] = [dict(question="Период для поступлений", kind="value", quote="за 2034 год")]
        review = self.run_pass()
        self.assertFalse(review["complete"])
        self.assertEqual(len(review["items"]), 4)

    def test_returned_id_is_not_registered_as_a_new_question(self):
        self.verdict["missing"] = ["q3"]
        review = self.run_pass()
        self.assertEqual(len(review["items"]), 3)
        self.assertEqual([i["status"] for i in review["items"]], ["answered", "answered", "pending"])

    def test_reviewer_cannot_invent_an_obligation(self):
        self.verdict["missing"] = [
            dict(question="Оценка стоимости", kind="value", quote="несуществующая цель")
        ]
        self.assertEqual(self.run_pass(), self.report.question_review())
        self.assertEqual(len(self.report.question_review()["items"]), 3)
        self.assertFalse(self.report.question_review()["complete"])

    def test_no_pass_in_chat_outside_reserve_or_under_pressure(self):
        for self.meter.mode, calls, elapsed, tokens in (
            ("chat", 29, 100, 10),
            ("audit", 28, 100, 10),
            ("audit", 32, 100, 10),
            ("audit", 29, 1199, 10),
            ("audit", 29, 100, 645000),
        ):
            self.meter.summary.return_value.update(requests=calls, elapsed=elapsed, total_tokens=tokens)
            self.run_pass()
        self.ask.assert_not_called()

    def test_distinct_literal_questions_require_distinct_proofs(self):
        self.report = ResearchReport(self.report.directory / "new", self.tools.version, self.tools.lookup)
        self.goal = "Каковы поступления? Каковы выплаты?"
        self.model.publication.goal = self.goal
        self.model.publication.report = self.report
        self.plan()
        self.verdict.update(coverage=[dict(part="p1", id="q1", quote="несуществующая цитата")])
        review = self.run_pass()
        self.assertFalse(review["complete"])
        self.assertIn("выплаты", review["coverage_gap"])

    def test_unregistered_values_even_when_no_formula_is_available(self):
        self.outgoing[-1]["content"] = json.dumps(
            {
                "cells": [
                    r
                    for r in json.loads(self.outgoing[-1]["content"])["cells"]
                    if r["cell"] in ("B3", "A3", "B5")
                ]
            }
        )
        review = self.run_pass()
        self.assertTrue(review["complete"])
        self.assertEqual(review["items"][2]["value"], -21)

    def test_made_up_choice_never_reaches_verifier(self):
        self.ask.side_effect = None
        self.ask.return_value = (
            {
                "bindings": [
                    {"id": "q2", "left": "does-not-exist"},
                    {"id": "q1", "left": []},
                    {"id": "q3", "left": 1},
                ]
            },
            "draft",
        )
        self.assertFalse(self.run_pass()["complete"])
        self.assertEqual(self.ask.call_count, 1)

    def ranking(self, *, reject=False):
        self.report = ResearchReport(self.report.directory / "rank", self.tools.version, self.tools.lookup)
        self.model.publication.report = self.report
        self.model.publication.goal = self.goal = (
            "Which position is cheaper and by how much? Give both values."
        )
        self.items = [
            dict(question="Amount for Received", kind="value"),
            dict(question="Amount for Paid", kind="value"),
            dict(question="Which costs less? Show the gap", kind="difference", depends_on=["q1", "q2"]),
        ]
        self.plan()
        proof = self.tools.call(
            "inspect_decision_table",
            dict(
                sheet="Settlement",
                axis_header="D1",
                metric_headers=["E1"],
                data_range="D1:E3",
                objective="min",
            ),
        )["comparison"]
        self.assertTrue(proof.get("complete"))
        self.trace.append({"generation": "scenario_finding:" + proof["id"]})
        material = (
            {
                "inspected_cells": [],
                "observed_calculations": [dict(ref="a1", kind="decision", complete=True)],
            },
            {"a1": proof["id"]},
        )
        if reject:
            self.report.exclude_comparison(proof["id"])
        review_last_evidence(self.model, self.outgoing, material)
        return self.report.question_review()

    def test_selects_ready_comparison_including_both_directions(self):
        def choose(model, prompt, payload, limit, *, function):
            if "options" not in payload:
                self.assertEqual(len(payload["proposed"]), 3)
                return self.verdict, "checked"
            self.assertEqual(function["name"], "select_comparison_answers")
            options = payload["options"]
            self.assertEqual([len(options[k]) for k in ("q1", "q2", "q3")], [1, 1, 2])
            self.assertIn("Received", next(iter(options["q1"].values())))
            chosen = {k: next(iter(v)) for k, v in options.items()}
            chosen["q3"] = next(k for k, v in options["q3"].items() if "+21" in v)
            return chosen, "rank"

        self.ask.side_effect = choose
        result = self.ranking()
        self.assertTrue(result["complete"], result)
        self.assertEqual([i["value"] for i in result["items"]], [31, 52, 21])

    def test_rejected_receipt_cannot_reappear_through_final_options(self):
        review = self.ranking(reject=True)
        self.assertFalse(review["complete"])
        self.ask.assert_not_called()

    def test_final_comparison_does_not_accept_another_items_choice(self):
        def choose(model, prompt, payload, limit, *, function):
            self.assertIn("options", payload)
            return {"q1": next(iter(payload["options"]["q2"])), "q2": "skip", "q3": "skip"}, "ignored"

        self.ask.side_effect = choose
        self.assertFalse(self.ranking()["complete"])
        self.assertEqual(self.ask.call_count, 1)

    def test_one_caption_cannot_identify_two_alternatives_and_a_metric(self):
        # Even an approving reviewer must not publish unrelated row values.
        self.outgoing = [
            {
                "role": "function",
                "name": "read_range",
                "content": json.dumps(
                    {
                        "cells": [
                            {"id": self.ids[k], "value": self.tools.lookup(self.ids[k])["value"]}
                            for k in ("A2", "B2", "A3", "B3")
                        ]
                    }
                ),
            }
        ]
        self.goal = "Покажи поступления, выплаты и разницу."
        self.report = ResearchReport(
            self.report.directory / "insufficient", self.tools.version, self.tools.lookup
        )
        self.model.publication.goal = self.goal
        self.model.publication.report = self.report
        self.plan()
        self.assertFalse(self.run_pass()["complete"])
        self.ask.assert_not_called()

    def test_last_read_is_available_once_and_only_with_a_reserved_budget(self):
        self.outgoing = []
        self.model.publication.catalog = [{"source": "main"}]
        self.model._synthesis_action.side_effect = lambda *a: a
        self.ask.side_effect = [({"anchors": ["l1", "bad"]}, "read")]
        with patch(
            "finmodel_audit.question_review._captions",
            return_value={"l1": {"source": "main", "sheet": "Settlement", "cell": "B1"}},
        ):

            def attempt():
                return review_last_evidence(
                    self.model,
                    [],
                    ({"inspected_cells": []}, {}),
                    functions=[{"name": "inspect_answer_context"}],
                )

            self.meter.summary.return_value["requests"] = 31
            self.assertIsNone(attempt())
            self.meter.summary.return_value["requests"] = 29
            result = attempt()
            self.assertEqual(result[0], "inspect_answer_context")
            self.assertEqual(result[1]["anchors"], [dict(sheet="Settlement", cell="B1")])
            self.trace.append({"generation": result[3]})
            self.assertIsNone(attempt())
        self.assertEqual(self.ask.call_count, 1)

    def test_wrong_year_is_not_offered_even_if_same_row_and_metric(self):
        from finmodel_audit.late_review import _period_options

        rows = [("C6", 2032), ("D6", 2033), ("C9", 145), ("D9", 247), ("B9", "Received")]
        cells = {key: dict(sheet="Funds", source="main", cell=key, value=value) for key, value in rows}
        specs = {k: {"left": {"value_id": k, "label_ids": ["B9"]}} for k in ("C9", "D9")}
        menu, items = _period_options(
            "Поступления за 2033 год", {"C9": {}, "D9": {}}, specs, cells, {k: k for k in cells}
        )
        self.assertEqual(list(menu), ["D9"])
        self.assertEqual(items["D9"]["left"]["label_ids"], ["B9", "D6"])

    def test_missing_period_cannot_be_authorized_by_a_provider(self):
        self.outgoing[-1]["content"] = json.dumps(
            {"cells": [r for r in json.loads(self.outgoing[-1]["content"])["cells"] if r["cell"] != "B5"]}
        )
        self.assertFalse(self.run_pass()["complete"])
        self.ask.assert_not_called()

    def test_only_the_actual_input_can_carry_a_year_from_the_verified_total(self):
        def operand(k):
            return dict(value_id=self.ids[f"B{k}"], label_ids=[self.ids[f"A{k}"]])

        total = operand(4)
        total["label_ids"].append(self.ids["B5"])
        context = {"total": total, "components": [operand(2), operand(3)]}
        spec = dict(id="q1", kind="value", left=operand(2), part_of=context)
        actual = self.report.preview_question_answer(spec)
        self.assertIn("2034", actual["answer"])
        self.assertIn("-21", actual["answer"])
        spec["left"] = operand(4)
        self.assertEqual(self.report.preview_question_answer(spec)["status"], "needs_revision")
        spec["left"] = operand(2)
        context["components"].reverse()
        self.assertEqual(self.report.preview_question_answer(spec)["status"], "needs_revision")

    def test_overlooked_difference_cannot_be_closed_by_two_unrelated_values(self):
        self.report = ResearchReport(self.report.directory / "subset", self.tools.version, self.tools.lookup)
        self.model.publication.report = self.report
        self.items = self.items[:2]
        self.plan()
        self.verdict["supported"] = ["q1", "q2"]
        self.outgoing[-1]["content"] = json.dumps(
            {"cells": [r for r in json.loads(self.outgoing[-1]["content"])["cells"] if r["cell"] != "B4"]}
        )
        review = self.run_pass()
        self.assertFalse(review["complete"])
        self.assertIn("разница", review["coverage_gap"])

    def test_formula_year_is_real_evidence_when_its_saved_value_matches(self):
        from finmodel_audit.late_review import _period_options

        rows = {
            "C5": dict(sheet="Fees", source="main", cell="C5", value=2042, formula="=Dates!F5"),
            "C9": dict(sheet="Fees", source="main", cell="C9", value=75),
        }
        specs = {"v1": {"left": {"value_id": "C9", "label_ids": ["A9"]}}}
        _, approved = _period_options("Result for 2042", {"v1": {}}, specs, rows, {k: k for k in rows})
        self.assertEqual(approved["v1"]["left"]["label_ids"], ["A9", "C5"])
        rows["C5"]["value"] = None
        self.assertEqual(
            _period_options("Result for 2042", {"v1": {}}, specs, rows, {k: k for k in rows}), ({}, {})
        )

    def test_identifying_names_cannot_come_from_another_alternative(self):
        from finmodel_audit.late_review import _named_options

        review = {
            "items": [
                dict(id="q1", required_kind="value", question="Amount Received"),
                dict(id="q2", required_kind="value", question="Amount Paid"),
            ]
        }

        def entry(n):
            return {"left": {"value_id": self.ids[f"B{n}"], "label_ids": [self.ids[f"A{n}"], self.ids["B1"]]}}

        possible = {"v1": entry(2), "v2": entry(3), "v3": entry(4)}
        captions = {"l1": {"label": "Received"}, "l2": {"label": "Paid"}}
        with patch("finmodel_audit.question_review._captions", return_value=captions):
            _, filtered, allowed = _named_options(
                self.model, review, ({"inspected_cells": [{}]}, {}), {k: {} for k in possible}, possible
            )
        self.assertEqual(set(filtered), {"v1", "v2"})
        self.assertEqual(allowed, {"q1": {self.ids["B2"]}, "q2": {self.ids["B3"]}})


class SavedPeriodTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wb = Workbook()
        ws = wb.active
        ws.title = "Timeline"
        ws.append(["Metric", 2037, 2038])
        ws.append(["Sales", 1182, 931])
        wb.save(path / "years.xlsx")
        self.tools = ResearchTools(path / "years.xlsx", path)
        self.report = ResearchReport(path, self.tools.version, self.tools.lookup)
        page = self.tools.call("read_range", {"sheet": "Timeline", "range": "A1:C2"})
        self.ids = {r["cell"]: r["id"] for r in page["cells"]}
        self.ledger = self.tools.ledger()
        for cell in ("B2", "C2"):
            result = self.report.record_cell_value("audit", self.ids[cell], [self.ids["A2"]])
            self.assertEqual(result["status"], "recorded")

    def test_adjacent_years_are_visible_in_partial_report_without_rewriting_saved_facts(self):
        from finmodel_audit.autonomous_publication import observed_year_axes

        self.report.year_axes = observed_year_axes("Выручка за 2038", self.ledger, set(self.ids.values()))
        result = self.report.publish_partial("Ограничение теста")
        rows = result["stages"][0]["observations"]
        self.assertEqual([r["period"] for r in rows], ["2037", "2038"])
        for row, col in zip(rows, ["B", "C"], strict=True):
            self.assertIn(row["period"], row["detail"])
            self.assertIn(self.ids[col + "1"], row["evidence_ids"])
            self.assertIn(col + "1", [r["cell"] for r in row["evidence"]])
            self.assertEqual(row["cell_value"]["label_ids"], [self.ids["A2"]])

    def test_no_inference_from_unseen_or_isolated_year_or_unrelated_request(self):
        from finmodel_audit.autonomous_publication import observed_year_axes

        ids = set(self.ids.values())
        self.assertEqual(observed_year_axes("2038", self.ledger, ids - {self.ids["B1"]}), {})
        self.assertEqual(observed_year_axes("2044", self.ledger, ids), {})
        self.assertEqual(observed_year_axes("2037 и 2038", self.ledger, ids), {})
        ledger = {**self.ledger, self.ids["C1"]: {**self.ledger[self.ids["C1"]], "number_format": "$0.00"}}
        self.assertEqual(observed_year_axes("2038", ledger, ids), {})
