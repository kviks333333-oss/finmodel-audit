"""Budget, evidence boundaries and handoff of model-authored checks."""
import json
import unittest
from unittest.mock import Mock, patch

from finmodel_audit.impact_review import review_impact, _independent_call, _target_context


class ImpactDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock()
        self.model.meter.max_calls = 36
        self.model.meter.summary.return_value = {"requests": 29}
        self.model.meter.reason.return_value = None
        self.model._synthesis_action.side_effect = lambda *args: args
        self.pub = self.model.publication
        self.pub.goal, self.pub.working = "Эффект изменения", {}
        self.target = {"sheet": "Plan", "cell": "Z6", "saved": 76234, "before": 76234,
                       "after": 65432, "delta": -10802, "baseline_matches": True}
        self.records = {"copy": {"kind": "scenario", "complete": True, "source": "main",
                                "result": {"targets": [self.target],
                                           "changes": [{"sheet": "Plan", "cell": "F2", "old": 10929, "new": 127}]}}}
        self.cells = [{"source": "main", "sheet": "Plan", "cells": [
            {"ref": "e1", "cell": "Z6", "value": 76234, "formula": "=F1+F2"},
            {"ref": "e2", "cell": "F1", "value": 65305, "neighbour": {"value": 76234}}]},
            {"source": "quote.xlsx", "sheet": "Annex", "cells": [{"ref": "e3", "cell": "B7", "value": 127}]}]
        self.context = {"inspected_cells": self.cells, "observed_calculations": [{"kind": "scenario", "ref": "a1"}]}
        self.aliases = {"a1": "copy", "a2": "check", "e1": "target", "e2": "fixed", "e3": "proposal"}
        self.pub.material.return_value = self.context, self.aliases
        self.pub.tools.lookup.side_effect = self.records.get
        self.functions = [{"name": t} for t in ("python_check", "record_finding")]
        self.trace = [{"tool": "scenario"}]
        self.crosscheck = {"expression": "=F1 + B7"}
        task = patch("finmodel_audit.impact_review._ask", return_value=(self.crosscheck, "revision"))
        self.ask = task.start()
        self.addCleanup(task.stop)

    def invoke(self, name="scenario", **result):
        return review_impact(self.model, self.trace, [{"name": name, "content": json.dumps(result)}], self.functions)

    def test_blind_check_binds_real_cells_without_revealing_target(self):
        name, args, _, stage = self.invoke()
        self.assertEqual((name, stage), ("python_check", "impact_check"))
        payload = json.dumps(self.ask.call_args.args[2])
        for number in ("76234", "65432", "-10802"):
            self.assertNotIn(number, payload)
        self.assertIn({"source": "quote.xlsx", "sheet": "Annex", "cell": "B7", "name": "B7"}, args["inputs"])
        self.assertEqual(json.loads(args["control_json"])["expected"], {"after": 5})
        self.assertIn("F1 + B7", args["code"])
        self.assertNotIn("65432", args["code"])

    def test_rejects_circular_arbitrary_and_non_independent_expressions(self):
        numeric = {"F1": {"value": 65305}, "B7": {"value": 127}}
        for value in ("Z6", "65432", "F1 + B7 + 0", "F1[B7]", "abs(F1 + B7)", "F1 ** B7", "F1+B8", "(", None, []):
            self.assertIsNone(_independent_call({**self.crosscheck, "expression": value}, numeric))
        self.assertIsNone(_independent_call({"expression": "F1/(B7-B7)"}, numeric))
        self.crosscheck.update(expression="Z6")
        self.assertIsNone(self.invoke())
        self.model._synthesis_action.assert_not_called()

    def test_equal_addresses_in_two_books_need_unambiguous_input_names(self):
        self.cells[1]["cells"][0]["cell"] = "F1"
        self.assertIsNone(self.invoke())
        payload = self.ask.call_args.args[2]
        self.assertEqual([x.get("ref") for x in payload["cells"]], [None, "input_e2", "input_e3"])
        self.crosscheck.update(expression="input_e2+input_e3")
        args = self.invoke()[1]
        self.assertEqual([x["source"] for x in args["inputs"]], ["main", "quote.xlsx"])

    def test_changed_formula_is_shown_without_the_old_target_or_formula(self):
        changes = self.records["copy"]["result"]["changes"]
        changes[0].update(cell="Z6", old="=F1+F2", new="=F1+H6")
        self.invoke()
        payload = json.dumps(self.ask.call_args.args[2])
        self.assertIn("=F1+H6", payload)
        self.assertNotIn("=F1+F2", payload)
        self.assertNotIn("76234", payload)

    def test_reserve_baseline_and_retry_limits(self):
        self.model.meter.summary.return_value = {"requests": 33}
        self.assertIsNone(self.invoke())
        self.model.meter.summary.return_value = {"requests": 29}
        self.target["baseline_matches"] = False
        self.assertIsNone(self.invoke())
        self.target["baseline_matches"] = True
        self.trace.extend([{"generation": "impact_check"}] * 2)
        self.assertIsNone(self.invoke("python_check", status="tool_error"))
        self.ask.assert_not_called()

    def test_selects_target_axis_and_scale_without_borrowing_a_neighbours_period(self):
        source = self.cells[0]
        source["cells"].extend([{"ref":"e4","cell":"Z4","value":2031},
                                {"ref":"e5","cell":"Y4","value":2030},
                                {"ref":"e6","cell":"V6","value":"Вклад, тыс. руб."}])
        points, year = _target_context(self.target, self.records["copy"], self.cells)
        self.assertEqual(year,"2031")
        self.assertEqual({row["cell"] for row in points}, {"Z6","V6","Z4"})
        source["cells"].extend([{"ref":"e7","cell":"U6","value":2020},
                                {"ref":"e8","cell":"U7","value":2021}])
        self.assertIsNone(_target_context(self.target, self.records["copy"], self.cells)[1])

    def test_bind_compound_period_to_unique_observed_heading(self):
        self.pair()
        self.aliases["e4"] = "heading"
        self.cells[0]["cells"].append({"ref":"e4", "cell":"T2", "value":"Показатели за Февраль\n2032 года"})
        self.ask.return_value = ({"option":"m1", "kind":"scenario", "refs":["e1", "e3"],
                                  "title":"Стоимость", "detail":"Изменение затрат", "relevance":"Снижение",
                                  "period":"февраль 2032", "unit":"руб."}, "revision")
        _, args, _, _ = self.invoke("python_check")
        self.assertIn("heading", args["evidence_ids"])
        self.assertEqual(args["period"], "февраль 2032")

    def test_compound_period_excludes_ambiguous_mismatched_and_unrelated_sources(self):
        def anchors():
            return _target_context(self.target, self.records["copy"], self.cells, "Q4 2034")[0]
        self.cells[1]["cells"].append({"ref":"other", "cell":"T1", "value":"Results Q4 2034"})
        rows = self.cells[0]["cells"]
        rows.append({"ref":"hdr", "cell":"S2", "value":"Results Q4 2034"})
        self.assertIn(rows[-1], anchors())
        for value in ("Results Q3 2034", "Results Q4 20345", "Results Q4 2034 vs 2033", "Results XQ4 2034"):
            rows[-1]["value"] = value
            self.assertNotIn(rows[-1], anchors())
        rows[-1]["value"] = "Results Q4 2034"
        for address, value in (("T2", "projection"), ("S1","Revenue Q4 2034"), ("T3","New table 2036")):
            rows.append({"ref":"dup","cell":address,"value":value})
            self.assertEqual([r["ref"] for r in anchors()], ["e1"])
            rows.pop()
        rows[-1]["cell"] = "S7"
        self.assertNotIn(rows[-1], anchors())

    def test_fraction_control_is_computed_without_using_workbook_values_or_model_answer(self):
        numeric = {k: {"value":v, "cell":k, "sheet":"Ops", "source":"main"}
                   for k,v in (("T1",36), ("T2",14), ("T3",11))}
        args = _independent_call({"expression":"T1 * (T2 - T3)", "expected":108},numeric)
        control = json.loads(args["control_json"])
        self.assertEqual(control, {"values":{"T1":2,"T2":3,"T3":4}, "expected":{"after":-2}})
        self.assertNotIn("108",args["code"])

    def pair(self):
        self.trace.append({"generation": "impact_check", "tool": "python_check"})
        self.records["check"] = {"kind": "script", "complete": True, "declared_inputs_reproduced": True,
                                 "result": {"after": 65432}, "evidence": [{"source": "main", "sheet": "Plan", "cell": "F1"}]}
        self.context["observed_calculations"].append({"ref": "a2", "kind": "script"})

    def test_model_can_decline_a_numerical_match(self):
        self.pair()
        self.ask.return_value = ({"option": "skip"}, "revision")
        self.assertIsNone(self.invoke("python_check"))
        self.model._synthesis_action.assert_not_called()

    def test_numeric_prose_is_dropped_and_never_promoted_to_a_definitive_error(self):
        self.pair()
        self.ask.return_value = ({"option":"m1", "kind":"issue", "refs":["e3"], "title":"Результат",
                                  "detail":"Рост на 100 руб.", "relevance":"Результат положительный.",
                                  "period":"Plan","unit":"руб."}, "revision")
        _, args, _, _ = self.invoke("python_check")
        self.assertEqual(args["kind"], "scenario")
        self.assertNotIn("100", args["detail"])
        self.assertIn("уменьшается", args["decision_relevance"])
        self.assertEqual(args["period"], "Период не подтверждён")
        self.assertIn("target", args["evidence_ids"])

    def test_review_uses_receipts_and_retries_only_rejected_finding(self):
        self.pair()
        self.ask.return_value = ({"option": "m1", "kind": "scenario", "refs": ["e1", "e3", "fake"],
                                  "title": "Цена", "detail": "Уменьшение", "relevance": "Меняется остаток",
                                  "method": "Сложение", "period": "год", "unit": "руб."}, "revision")
        name, args, _, stage = self.invoke("python_check", status="ok")
        self.assertEqual((name, stage), ("record_finding", "impact_review"))
        self.assertEqual(args["evidence_ids"], ["copy", "check", "target", "proposal"])
        self.assertEqual(args["measurement"]["check_field"], "after")
        self.trace.append({"generation": stage, "tool": name})
        self.assertIsNone(self.invoke(name, status="recorded"))
        self.assertIsNotNone(self.invoke(name, status="needs_revision", issues=["missing unit"]))
        self.assertIn("missing unit", self.ask.call_args.args[2]["feedback"])
        self.trace.append({"generation": stage, "tool": name})
        self.assertIsNone(self.invoke(name, status="needs_revision"))
