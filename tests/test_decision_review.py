import unittest
from unittest.mock import Mock, patch

from finmodel_audit.decision_review import review_decision_path
from finmodel_audit.question_review import _read


class DecisionReviewTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock()
        self.model.meter.mode = "audit"
        self.model.meter.max_calls = 36
        self.model.meter.summary.return_value = {"requests": 8}
        self.model.meter.reason.return_value = None
        self.model.meter.trace.return_value = []
        self.rows = [{"sheet": "Z", "source": "main", "cells": [{"ref": "e1", "cell": "D4", "value": "heading"},
                     {"ref": "e2", "cell": "E4", "formula": "=D3"}]}]
        self.model.publication.material.return_value = ({"inspected_cells": self.rows}, {"e2": "cell_id"})
        self.functions = [{"name": k} for k in ("inspect_calculation_path", "inspect_claim_scope")]

    @patch("finmodel_audit.decision_review._ask", return_value=({"ref": "e2"}, "r"))
    def test_researcher_selects_real_observed_formula(self, ask):
        review_decision_path(self.model, self.functions)
        self.model._synthesis_action.assert_called_once_with("inspect_calculation_path",
            {"source": "main", "sheet": "Z", "cell": "E4"}, "r", "decision_formula")

    @patch("finmodel_audit.decision_review._ask", return_value=({"ref": "e1"}, "r"))
    def test_ref_to_heading_cannot_become_a_formula_choice(self, ask):
        review_decision_path(self.model, self.functions)
        self.model._synthesis_action.assert_not_called()

    @patch("finmodel_audit.decision_review._ask", return_value=({"ref": "e3"}, "r"))
    def test_formula_selection_receives_latest_hypothesis_and_actual_neighbours(self, ask):
        self.model.meter.trace.return_value = [
            {"tool": "write_todos", "plan": [{"status": "in_progress", "content": "Discarded"}]},
            {"tool": "write_todos", "plan": [{"status": "completed", "content": "Old"},
                                             {"status": "in_progress", "content": "Check expected lag"}]},
            {"tool": "read_range"},
        ]
        self.rows[0]["cells"].append({"ref": "e3", "cell": "F4", "formula": "=D3"})
        review_decision_path(self.model, self.functions, route="formula")
        context = ask.call_args.args[2]
        self.assertEqual(context["active_hypothesis"], "Check expected lag")
        contrast, = context["formula_contrasts"]
        self.assertEqual(contrast["neighbour"], ["F4", "=D3"])
        self.assertEqual(contrast["hypothetical_copy_only"], "=E3")
        self.model._synthesis_action.assert_called_once_with("inspect_calculation_path",
            {"source": "main", "sheet": "Z", "cell": "F4"}, "r", "decision_formula")

    @patch("finmodel_audit.decision_review._ask", return_value=({"ref": "F4"}, "r"))
    def test_closed_hypothesis_and_hypothetical_address_are_not_reused(self, ask):
        self.model.meter.trace.return_value = [
            {"tool": "write_todos", "plan": [{"status": "in_progress", "content": "Previous"}]},
            {"tool": "write_todos", "plan": [{"status": "completed", "content": "Finished"}]},
        ]
        review_decision_path(self.model, self.functions, route="formula")
        self.assertNotIn("active_hypothesis", ask.call_args.args[2])
        self.model._synthesis_action.assert_not_called()

    @patch("finmodel_audit.decision_review._ask", return_value=({"queries": ["input"]}, "r"))
    def test_challenge_uses_versioned_anchor_from_selected_source(self, ask):
        self.model.publication.material.return_value = ({"observed_calculations": [
            {"ref": "a1", "kind": "path", "nodes": [{"sheet": "ZZ", "cell": "C2"}]}]}, {"a1": "path_id"})
        self.model.publication.tools.lookup.return_value = {"source": "attachment"}
        review_decision_path(self.model, self.functions)
        self.model._synthesis_action.assert_called_once_with("inspect_claim_scope", {"source": "attachment",
                   "target_sheet": "ZZ", "target_cell": "C2", "queries": ["input"]}, "r", "decision_challenge")
        self.assertIsNone(_read({"name":"inspect_calculation_path","arguments":{"source":"wrong","sheet":"ZZ","cell":"C2"}},
                                [{"source":"attachment"}]))
