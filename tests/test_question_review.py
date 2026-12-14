"""Exercise the billed semantic-review path with real workbook evidence, without external requests."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from openpyxl import Workbook

from finmodel_audit.question_review import _plan_items, review_analyst_question
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools, _record


class QuestionReviewTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "input.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Offers"
        for r, title, value in [(3, "Regular charge", 12), (6, "Peak charge", 91), (9, "Adjusted charge", 17)]:
            sheet[f"G{r}"] = title
            sheet[f"H{r}"] = value
            sheet[f"H{r}"].number_format = '"$"0.00'
        workbook.save(path)
        self.tools = ResearchTools(path, folder)
        self.report = ResearchReport(folder, self.tools.version, self.tools.lookup)
        self.goal = "Сколько составляет обычная плата, какая плата с поправкой и на сколько она выше?"
        self.report.set_question_plan(self.goal, [])
        self.meter = Mock(max_calls=36, mode="audit")
        self.meter.reason.return_value = None
        self.meter.final_due.return_value = False
        self.used = 10
        self.meter.summary.side_effect = lambda: {"requests": self.used}
        self.meter.trace.return_value = []
        self.meter.available_output.return_value = 30000
        publication = SimpleNamespace(goal=self.goal, tools=self.tools, report=self.report,
                                      catalog=[{"source": "main"}],
                                      material=lambda: ({"inspected_cells": []}, {}))
        self.model = Mock(meter=self.meter, publication=publication, model_name="test")
        self.model._input_estimate.return_value = 1000
        self.model._synthesis_action.side_effect = lambda name, args, *rest: (name, args)
        self.messages = [{"role": "system", "content": "Аудит"}]
        self.functions = [{"name": "inspect_answer_context"}]

    def reply(self, payload):
        self.used += 1
        return {"content": json.dumps(payload, ensure_ascii=False)}, "tests"

    def test_verified_parts_survive_wrong_measure_and_repair_without_template(self):
        self.report.set_question_plan(self.goal, [], require_kinds=True)
        self.model.publication.material = lambda: ({"inspected_cells": [
            {"source": "main", "sheet": "Offers", "cells": []}
        ]}, {})

        def plan(messages, **kwargs):
            captions = json.loads(messages[1]["content"])["captions"]
            self.assertEqual({r["label"] for r in captions.values()}, {"Regular charge", "Peak charge", "Adjusted charge"})
            return self.reply({"items": [{"question": "Обычная плата?", "kind": "value", "depends_on": []},
                                         {"question": "Плата с поправкой?", "kind": "value", "depends_on": []}],
                               "captions": list(captions)})

        self.model._request.side_effect = plan
        name, args = review_analyst_question(self.model, self.messages, self.functions)
        result = self.tools.call(name, args)
        self.assertEqual(result["status"], "ok")
        self.assertEqual({c["value"] for c in result["cells"] if type(c["value"]) is int}, {12, 17, 91})
        self.messages.append({"role": "function", "name": name, "content": json.dumps(result)})

        def draft_or_verify(messages, **kwargs):
            payload = json.loads(messages[1]["content"])
            if "draft" in payload:
                return self.reply({"supported": ["q2"], "gaps": [{"id": "q1", "reason": "Выбран максимум."}],
                                   "missing_items": [{"question": "На сколько плата с поправкой выше обычной?",
                                                    "kind": "difference", "depends_on": ["q2", "q1"]}]})
            refs = {s["cell"]: e for e, s in payload["cells"].items()}
            return self.reply({"answers": [{"id": q, "kind": "value", "left": {
                "value_id": refs[f"H{n}"], "label_ids": [refs[f"G{n}"]]
            }} for q, n in [("q1", 6), ("q2", 9)]]})

        self.model._request.side_effect = draft_or_verify
        self.assertIsNone(review_analyst_question(self.model, self.messages, self.functions))
        self.assertEqual(self.model._request.call_count, 1)
        self.used = 22
        review_analyst_question(self.model, self.messages, self.functions)
        saved = self.report.question_review()
        self.assertEqual([r["status"] for r in saved["items"]], ["unresolved", "answered", "pending"])
        self.assertEqual(saved["items"][1]["value"], 17)
        self.assertFalse(saved["complete"])

        def repair(messages, **kwargs):
            payload = json.loads(messages[1]["content"])
            if "draft" in payload:
                self.assertEqual(payload["draft"][1]["preview"]["value"], 5)
                return self.reply({"supported": ["q1", "q3"], "missing_items": []})
            refs = {s["cell"]: e for e, s in payload["cells"].items()}

            def side(row):
                return {"value_id": refs[f"H{row}"], "label_ids": [refs[f"G{row}"]]}

            return self.reply({"answers": [{"id": "q1", "kind": "value", "left": side(3)},
                                           {"id": "q3", "kind": "difference", "left": side(9), "right": side(3)}]})

        self.model._request.side_effect = repair
        self.used = 30
        review_analyst_question(self.model, self.messages, self.functions)
        saved = self.report.question_review()
        self.assertTrue(saved["complete"])
        self.assertEqual([r["value"] for r in saved["items"]], [12, 17, 5])
        self.assertIn("H3", {c["cell"] for c in saved["items"][2]["evidence"]})
        self.assertEqual(self.model._request.call_count, 5)
        review_analyst_question(self.model, self.messages, self.functions)
        self.assertEqual(self.model._request.call_count, 5)

    def test_invalid_planner_yields_to_research_and_can_recover_after_restart(self):
        trace = []
        self.meter.trace.side_effect = lambda: list(trace)
        self.meter.record_action.side_effect = lambda m,r,t,args,g: trace.append({"call":self.used,"generation":g})
        cells = [{"ref":"e1", "cell":"G3", "value":"Regular charge"}]
        self.model.publication.material = lambda: ({"inspected_cells":[{"source":"main","sheet":"Offers","cells":cells}]}, {})
        self.model._request.side_effect = lambda *a, **kw: self.reply({"items":[]})
        for _ in range(2):
            self.assertIsNone(review_analyst_question(self.model,self.messages,self.functions))
        self.assertEqual(self.model._request.call_count, 2)
        # Persisted state is just the original unresolved goal. Reconstituting the report
        # cannot reset the model-call ledger and cannot seal a plan with an invented type.
        restarted = ResearchReport(self.report.directory, self.tools.version, self.tools.lookup)
        self.model.publication.report = restarted
        self.assertEqual(restarted.question_review()["question"], self.goal)
        self.assertEqual(restarted.question_review()["items"], [])
        self.used += 5
        cells.append({"ref":"e2","cell":"J17","value":None})
        review_analyst_question(self.model,self.messages,self.functions)
        self.assertEqual(self.model._request.call_count, 2)
        cells.append({"ref":"e3","cell":"H3","value":12})
        self.model._request.side_effect = lambda *a, **kw: self.reply({"items":[
             {"question":"Каков размер платы?", "kind":"value"}]})
        review_analyst_question(self.model,self.messages,self.functions)
        self.assertEqual(restarted.question_review()["items"][0]["required_kind"], "value")
        self.assertEqual(self.model._request.call_count, 3)

    def test_many_distinct_research_reads_cannot_loop_the_planner(self):
        from finmodel_audit.question_review import _planning_checkpoint
        trace = []
        for used in range(8, 36):
            ctx = {"inspected_cells":[{"source":"main","sheet":"S","cells":[{"cell":"G3","value":used}]}]}
            fingerprint = _planning_checkpoint(ctx,trace,used)
            if fingerprint:
                trace.append({"call":used, "generation":f"question_plan_retry:{fingerprint}"})
        self.assertEqual([e["call"] for e in trace], [8,9,13,14])

    def test_unrequested_extra_parts_do_not_shift_source_dependencies(self):
        items = [{"question": "Обычная?", "quote": "обычная плата", "kind": "value"},
                 {"question": "Какие ещё статьи расходов?", "quote": "включая все расходы", "kind": "explanation"},
                 {"question": "С поправкой?", "quote": "плата с поправкой", "kind": "value"},
                 {"question": "Сравнение?", "quote": "на сколько она выше", "kind": "difference",
                  "depends_on": ["q3", "q1"]}]
        plan = _plan_items(items, self.goal)
        self.assertEqual(len(plan), 3)
        self.assertEqual(plan[-1]["depends_on"], ["q2", "q1"])

    def test_chat_and_exhausted_budget_do_not_start_a_second_review(self):
        self.meter.mode = "chat"
        review_analyst_question(self.model, self.messages, self.functions)
        self.meter.mode = "audit"
        self.meter.max_calls = self.used + 2
        review_analyst_question(self.model, self.messages, self.functions)
        self.model._request.assert_not_called()
        self.assertFalse(self.report.question_review()["complete"])

    def test_review_can_cite_completed_calculation_and_will_not_infer_missing_coverage(self):
        self.used = 23
        first = self.tools.call("read_range", {"sheet": "Offers", "range": "H3"})["cells"][0]["id"]
        record = self.tools.lookup(first)
        calc = _record(self.tools.state, "script", {
            "source": "main", "source_version": self.tools.version, "workbook_version": self.tools.version,
            "result": 24, "evidence": record["evidence"], "complete": True,
        })
        self.report.set_question_plan(self.goal, ["Что получилось в расчёте?"])
        self.model.publication.material = lambda: (
            {"inspected_cells": [], "observed_calculations": [{"ref": "a1", "result": 24}]},
            {"a1": calc["id"]},
        )

        def answer(messages, **kwargs):
            payload = json.loads(messages[1]["content"])
            self.assertEqual(payload["calculations"]["a1"]["inputs"][0]["cell"], "H3")
            if "draft" not in payload:
                return self.reply({"answers": [{"id": "q1", "kind": "explanation", "text": "Получено 24.",
                                                "evidence_ids": ["a1"]}]})
            self.assertEqual(payload["draft"][0]["preview"]["status"], "answered")
            return self.reply({"supported": ["q1"]})  # No assessment of the original question's coverage.

        self.model._request.side_effect = answer
        review_analyst_question(self.model, self.messages, self.functions)
        self.assertFalse(self.report.question_review()["complete"])
        self.assertEqual(self.report.question_review()["items"][0]["status"], "unresolved")
