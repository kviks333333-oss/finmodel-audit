import unittest
from unittest.mock import Mock

from finmodel_audit.research_plan import checkpoint, decode_plan, strategy, formula_contrasts
from finmodel_audit.question_review import _rank_specs
from finmodel_audit.impact_review import matches
from finmodel_audit.autonomous_catalog import resolve_read_source
from finmodel_audit.research_units import _labels


class PlanningTests(unittest.TestCase):
    def test_only_observed_parallel_formulas_propose_a_contrast_and_keep_absolute_references(self):
        points = [{"cell":"B5","formula":"B3*$A$1"}, {"cell":"C5","formula":"C3*$A$1"},
                  {"cell":"D5","formula":"C3*$A$1"}, {"cell":"D6","formula":"C4*$A$1"}]
        pair, = formula_contrasts([{"source":"file","sheet":"Cash","cells":points}])
        self.assertEqual(pair["original"][0],"C5")
        self.assertEqual(pair["neighbour"][0],"D5")
        self.assertEqual(pair["hypothetical_copy_only"],"D3*$A$1")
        self.assertEqual(points[2]["formula"], "C3*$A$1")

    def test_calendar_in_heading_does_not_hide_units_or_justify_a_price_threshold(self):
        point = {"kind":"cell","source":"main","sheet":"Inputs","cell":"B3","complete":True}
        labels = _labels([{**point, "value":"Цена 2031, тыс. руб./ед."}])
        self.assertEqual(labels[0][1], {"scale":1000, "currency":"RUB"})
        for price in ("Стоимость 2031 руб.", "Расход 2031, до 500 руб.", "Лимит 50 USD"):
            self.assertEqual(_labels([{**point, "value":price}]), [])

    def test_attachment_source_only_for_unique_sheet_in_complete_catalog(self):
        books = [{"source":"main","sheets":[{"sheet":"A"}]}, {"source":"ex.xlsx","sheets":[{"sheet":"Z"}]}]
        args = {"sheet":"Z","range":"B2"}
        self.assertEqual(resolve_read_source("read_range", args, books)["source"], "ex.xlsx")
        explicit = {**args, "source":"main"}
        self.assertEqual(resolve_read_source("read_range", explicit, books), explicit)
        self.assertEqual(resolve_read_source("scenario", args, books), args)
        books[0]["omitted_sheets"] = 1
        self.assertEqual(resolve_read_source("read_range", args, books), args)
        books[0]["omitted_sheets"] = 0
        books[0]["sheets"].append({"sheet":"Z"})
        self.assertEqual(resolve_read_source("read_range", args, books), args)

    def test_scenario_reconciliation_rejects_circular_or_unverified_scripts(self):
        target = {"sheet":"Totals", "cell":"G5", "baseline_matches":True, "after":28, "delta":-7}
        sc = {"kind":"scenario", "complete":True, "result":{"changes":[{"cell":"F1"}],"targets":[target]}}
        source = {"source":"main","sheet":"Totals","cell":"F1"}
        check = {"kind":"script","complete":True,"declared_inputs_reproduced":True,
                 "result":{"net":{"change":-7}},"evidence":[source]}
        observed = {"a1":sc,"a2":check}
        pair, = matches(observed)
        self.assertEqual((pair["compare"], pair["check_field"]), ("delta","net.change"))
        source["cell"] = "G5"
        self.assertFalse(list(matches(observed)))
        source["cell"] = "F1"
        check["declared_inputs_reproduced"] = False
        self.assertFalse(list(matches(observed)))
        check["declared_inputs_reproduced"] = True
        target["baseline_matches"] = False
        self.assertFalse(list(matches(observed)))

    def setUp(self):
        self.model = Mock(budget_route="research")
        meter = self.model.meter
        meter.mode, meter.max_calls = "audit", 36
        meter.summary.return_value = {"requests": 5}
        meter.final_due.return_value = False
        self.trace = [{"call": 1, "tool": "read_range"}, {"call": 2, "tool": "write_todos",
                      "generation": "research_plan:scenario"}]
        meter.trace.return_value = self.trace
        p = self.model.publication
        p.material.return_value = ({"inspected_cells": [{"sheet":"S","cells":[{"cell":"F9","value":25}]}]}, {})
        p.report.question_review.return_value = None
        p.working, p.goal = {}, ""
        self.functions = [{"name": t} for t in ("write_todos", "inspect_calculation_path", "python_check")]

    def test_revisit_after_scenario_but_not_unchanged_todos_or_small_budget(self):
        self.assertEqual(strategy(self.trace), "scenario")
        self.assertIsNone(checkpoint(self.model, [], self.functions))
        self.trace.append({"call":3,"tool":"scenario"})
        self.assertIn("F9", checkpoint(self.model, [], self.functions))
        self.model.meter.summary.return_value = {"requests":27}
        self.assertIsNone(checkpoint(self.model, [], self.functions))

    def test_declined_ranking_reopens_only_the_current_comparison_plan(self):
        self.trace[-1]["generation"] = "research_plan:compare"
        self.trace.append({"call":3, "tool":None, "generation":"scenario_selection_skip"})
        self.assertIn("plan_feedback", checkpoint(self.model, [], self.functions))
        self.trace.append({"call":4, "tool":"write_todos", "generation":"research_plan:compare"})
        self.assertIsNone(checkpoint(self.model, [], self.functions))
        self.trace.append({"call":5, "tool":None, "generation":"scenario_selection_skip"})
        self.trace.append({"call":6, "tool":"publish_report"})
        self.assertIsNone(checkpoint(self.model, [], self.functions))

    def test_planner_metadata_survives_without_expanding_the_graph_tool_contract(self):
        tasks, method = decode_plan({"hypothesis": "Цена фиксирована.", "observation": "В F9 другая цена.",
            "method": "python_check", "todos": [{"content": "Пересчитать выручку", "status":"pending"}]})
        self.assertEqual(method, "python_check")
        self.assertEqual(set(tasks), {"todos"})
        self.assertIn("F9", tasks["todos"][0]["content"])
        self.assertEqual(tasks["todos"][0]["status"], "in_progress")

    def test_model_role_bindings_are_bounded_and_compute_positive_gap_for_minimum(self):
        items = [{"id":"q1","required_kind":"difference","status":"pending"}]
        proofs = {"a1":{"kind":"decision","complete":True,"objective":"min","winner_pair":"v4","runner_up_pair":"v5"}}
        choices = [{"id":"q1", "role":"gap", "decision_id":ref} for ref in ("a1","absent")]
        self.assertEqual(list(_rank_specs(choices, items, proofs)),
                         [{"id":"q1","kind":"difference","decision_id":"a1","left":"v5","right":"v4"}])
        proofs["a1"]["complete"] = False
        self.assertFalse(list(_rank_specs(choices, items, proofs)))
