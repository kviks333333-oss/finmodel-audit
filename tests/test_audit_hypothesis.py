import json
import unittest
from unittest.mock import Mock, patch

from finmodel_audit.impact_review import _experiment_args, propose_experiment
from finmodel_audit.research_plan import checkpoint, stalled_registration


class ChallengeTests(unittest.TestCase):
    def setUp(self):
        self.groups = [{"source": "main", "sheet": "Volume", "cells": [
            {"ref":"e1", "cell":"G3", "value":"Based on actual deliveries"},
            {"ref":"e2", "cell":"G8", "value":4},
            {"ref":"e3", "cell":"G9", "value":8, "formula":"=G8*2"},
            {"ref":"e4", "cell":"H9", "value":8, "formula":"=G8*2"}]},
            {"source":"proof.xlsx", "sheet":"Terms", "cells":[
                {"ref":"e5", "cell":"I5", "value":5}]}]
        self.choice = {"action":"assumption","edit":"e2","target":"e3","replacement":"e5",
                       "basis":"e1","reason":"Using actual deliveries"}
        self.model = Mock(budget_route="research")
        self.model.meter.max_calls = 36
        self.model.meter.summary.return_value = {"requests": 19}
        self.model.meter.mode = "audit"
        self.model.meter.final_due.return_value = False
        pub = self.model.publication
        pub.material.return_value = ({"inspected_cells":self.groups}, {})
        pub.uninspected = set()
        pub.working = {}
        pub.goal = ""
        pub.report.question_review.return_value = None
        self.functions = [{"name": t} for t in ("scenario","python_check","record_finding","write_todos",
                                                 "inspect_calculation_path")]
        self.plan = {"tool":"write_todos","call":14,"generation":"research_plan:review"}

    def test_change_must_bind_to_observed_cell_in_original_book(self):
        proposal = _experiment_args(self.choice, self.groups)
        self.assertEqual(proposal["changes"], [{"sheet": "Volume", "cell": "G8", "value": "5"}])
        self.assertEqual(proposal["targets"], [{"sheet": "Volume", "cell": "G9"}])
        for move in ({"target":"e1"}, {"basis":"e2"}, {"replacement":"5"}, {"edit":"e5"},
                     {"basis":"unknown"}, {"target":[]}, {"replacement":"e2"}, {"action":"keep"}):
            self.assertIsNone(_experiment_args({**self.choice, **move}, self.groups))

    def test_formula_requires_existing_formula_and_an_expression_not_an_answer(self):
        proposal = dict(self.choice, action="formula", edit="e4", target="e4", formula="=H8*2")
        self.assertEqual(_experiment_args(proposal, self.groups)["changes"][0]["value"], "=H8*2")
        for value in ("=0", "=G8*2", "=2+3", "20", None, "'=A1"):
            self.assertIsNone(_experiment_args(dict(proposal, formula=value), self.groups))

    def test_neighbour_formula_must_be_selected_with_a_source_and_target(self):
        alternatives = {"variant_1":{"edit":"e4", "formula":"=H8*2"}}
        choice = dict(self.choice, action="variant_1", target="H9")
        args = _experiment_args(choice, self.groups, alternatives)
        self.assertEqual(args["changes"], [{"sheet":"Volume","cell":"H9","value":"=H8*2"}])
        self.assertIsNone(_experiment_args(dict(choice, basis="bad"), self.groups, alternatives))
        self.assertIsNone(_experiment_args(dict(choice, action="keep"), self.groups, alternatives))
        self.groups[1]["cells"].append({"ref":"e6","cell":"H9","value":12})
        self.assertIsNone(_experiment_args(choice, self.groups, alternatives))

    @patch("finmodel_audit.impact_review._ask")
    def test_contrast_does_not_authorise_a_change_and_skip_is_respected(self, ask):
        ask.return_value = ({"action":"keep", "reason":"The contract defines an offset."}, "revision")
        self.assertIsNone(propose_experiment(self.model, [self.plan], [], self.functions))
        self.model._synthesis_action.assert_not_called()
        self.assertTrue(ask.call_args.args[2]["alternatives"])
        for previous in ({"tool":"scenario"},{"generation":"experiment_keep"}):
            self.assertIsNone(propose_experiment(self.model, [previous,self.plan], [], self.functions))
        self.model.publication.uninspected.add("proof.xlsx")
        self.assertIsNone(propose_experiment(self.model, [self.plan], [], self.functions))
        ask.assert_called_once()

    @patch("finmodel_audit.impact_review._ask")
    def test_experiment_enters_normal_scenario_tool_with_finite_budget(self, ask):
        ask.return_value = (self.choice, "rev")
        self.model.meter.summary.return_value = {"requests": 30}
        self.assertIsNone(propose_experiment(self.model,[self.plan],[],self.functions))
        ask.assert_not_called()
        self.model.meter.summary.return_value = {"requests": 19}
        propose_experiment(self.model,[self.plan],[],self.functions)
        self.model._synthesis_action.assert_called_once_with(
            "scenario", _experiment_args(self.choice, self.groups), "rev", "experiment_proposed")

    @patch("finmodel_audit.impact_review._ask")
    def test_invalid_proposal_must_be_revised_by_the_model_once(self, ask):
        rejected = dict(self.choice, action="formula", formula="=I5")
        ask.side_effect = [(rejected,"bad"),(self.choice,"corrected")]
        propose_experiment(self.model,[self.plan],[],self.functions)
        self.assertIn("feedback", ask.call_args.args[2])
        self.assertEqual(ask.call_count, 2)
        self.model._synthesis_action.assert_called_once_with(
            "scenario", _experiment_args(self.choice, self.groups), "corrected", "experiment_proposed")
        self.model._synthesis_action.reset_mock()
        ask.side_effect = [(rejected,"bad"),(rejected,"still_bad")]
        propose_experiment(self.model,[self.plan],[],self.functions)
        self.model._synthesis_action.assert_not_called()

    def test_only_repeated_rejections_trigger_replanning_when_no_new_read(self):
        trace = [self.plan] + [{"call":i,"tool":"record_cell_value"} for i in range(15,19)]
        messages = [{"role":"function", "name":"record_cell_value", "content":json.dumps({"status":s})}
                    for s in ("needs_revision","recorded","recorded","needs_revision")]
        self.model.meter.trace.return_value = trace
        self.assertTrue(stalled_registration(trace,messages))
        self.assertIn("plan_feedback", checkpoint(self.model,messages,self.functions))
        self.assertFalse(stalled_registration(trace, messages[1:]))
        self.assertFalse(stalled_registration([*trace,{"tool":"read_range"}], messages))
        self.assertIsNone(checkpoint(self.model,messages[1:],self.functions))
