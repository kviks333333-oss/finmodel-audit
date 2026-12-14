"""Only an actual, versioned lookup can turn a new navigation strategy into evidence."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage, ToolMessage
from openpyxl import Workbook

from finmodel_audit.autonomous_model import AuditChatModel
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.late_review import review_last_evidence
from finmodel_audit.search_recovery import _empty_lookup, _paths, redirect_search
from finmodel_audit.workbook import Cell


class SearchRecoveryTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory()))
        wb = Workbook()
        wb.active.title = "Summary"
        wb.active["A1"] = "Read me"
        ws = wb.create_sheet("Operations")
        for addr, value in {
            "A1": "Currency",
            "E2": 2031,
            "E4": "Net change",
            "A16": "Shipped",
            "B16": 64,
            "A17": "Returned",
            "C17": 0,
            "E17": "=B16-C17",
            "F2": 2032,
            "F17": "=B16+C17",
        }.items():
            ws[addr] = value
        wb.save(path / "input.xlsx")
        wb["Operations"]["A16"] = "Supplementary deliveries"
        wb.save(path / "terms.xlsx")
        self.tools = ResearchTools(path / "input.xlsx", path, attachments={"terms": path / "terms.xlsx"})
        self.report = ResearchReport(path, self.tools.version, self.tools.lookup)
        self.cells = self.tools._book("main").sheets["Operations"].cells
        self.cells["E17"].value = self.cells["F17"].value = 64
        self.functions = self.tools.schemas()
        self.model = model = Mock()
        model.budget_route = "research"
        model.publication.goal = "Изменение объёма за 2031 год"
        model.publication.tools = self.tools
        model.publication.report.question_review.return_value = {"items": [], "complete": False}
        model._synthesis_action.side_effect = lambda *a: a
        model.meter.mode = "audit"
        model.meter.max_calls = 36
        model.meter.max_seconds = 1200
        model.meter.max_tokens = 650000
        model.meter.final_due.return_value = False
        model.meter.reason.return_value = None
        model.meter.summary.return_value = dict(
            requests=6, elapsed=72, total_tokens=53000, estimated_tokens=100
        )
        self.trace = [{"tool": "search"}]
        model.meter.trace.return_value = self.trace
        self.out = self.lookup("search", {"query": "Изменение объёма", "sheet": "Summary"})

    def lookup(self, tool, args):
        return [
            {"role": "assistant", "function_call": {"name": tool, "arguments": args}},
            {"role": "function", "name": tool, "content": json.dumps(self.tools.call(tool, args))},
        ]

    def redirect(self):
        return redirect_search(self.model, self.trace, self.out, self.functions)

    def test_graph_uses_bound_components_after_empty_search(self):
        def choose(model, prompt, payload, limit, *, function):
            self.assertEqual(function["name"], "choose_search_path")
            self.assertEqual(payload["failed_terms"], ["Изменение объёма"])
            self.assertFalse(self.tools.ledger())
            view = next(s for s in payload["catalog"] if s["sheet"] == "Operations")
            self.assertEqual(len(view["calculations"]), 1)
            key, calc = next(iter(view["calculations"].items()))
            self.assertIn("Shipped", calc["inputs"][0])
            self.assertIn("Returned", calc["inputs"][1])
            self.assertIn("2031", calc["headers"])
            return {"key": key, "sheet": "Summary", "cell": "A1"}, "rev"

        messages = [
            AIMessage(
                content="",
                tool_calls=[dict(id="read", name="search", args=self.out[0]["function_call"]["arguments"])],
            ),
            ToolMessage(content=self.out[1]["content"], name="search", tool_call_id="read"),
        ]
        with patch("finmodel_audit.search_recovery._ask", side_effect=choose):
            tool, args, revision, generation = AuditChatModel._generate(
                self.model, messages, functions=self.functions
            )
        self.assertEqual((tool, generation), ("inspect_answer_context", "search_recovery:empty:formula"))
        self.assertEqual(args, {"source": "main", "anchors": [{"sheet": "Operations", "cell": "E17"}]})
        self.assertFalse(self.tools.ledger())
        page = self.tools.call(tool, args)
        observed = {p["cell"]: p for p in page["cells"]}
        self.assertTrue({"A16", "B16", "A17", "C17", "E17", "E2", "E4"} <= set(observed))
        self.assertEqual(observed["C17"]["value"], 0)
        self.assertEqual(observed["E2"]["value"], 2031)
        self.assertTrue(all(self.tools.lookup(p["id"]) for p in observed.values()))

    def test_empty_caption_search_can_follow_the_actual_heading_on_the_same_source(self):
        for name in ("locate_table_labels", "inspect_answer_context"):
            self.out = self.lookup(name, {"source": "terms", "queries": ["Unmatched heading"]})

            def choose(model, prompt, payload, limit, *, function):
                self.assertEqual(payload["source"], "terms")
                candidate = next(
                    k
                    for view in payload["catalog"]
                    for k, (_, s) in view["headings"].items()
                    if s == "Supplementary deliveries"
                )
                return {"key": candidate}, "rev"

            with patch("finmodel_audit.search_recovery._ask", side_effect=choose):
                tool, args, revision, generation = self.redirect()
            self.assertEqual(generation, "search_recovery:empty:heading")
            self.assertEqual(args["axis"], "row")
            self.assertEqual(args["source"], "terms")
            rows = self.tools.call(tool, args)["cells"]
            self.assertIn("Supplementary deliveries", [c["value"] for c in rows])
            self.assertNotIn("Shipped", [c["value"] for c in rows])

    def test_requires_an_observed_empty_page_not_bad_args_pagination_or_one_missing_term(self):
        for response in (
            self.lookup("search", {"query": "Shipped"}),
            self.lookup("search", {"query": "missing", "sheet": "Other"}),
            self.lookup("locate_table_labels", {"queries": ["Shipped", "missing"]}),
            self.lookup("search", {"query": "x", "offset": 1}),
            self.lookup("read_range", {"sheet": "Summary", "range": "B4:B9"}),
        ):
            self.assertIsNone(_empty_lookup(self.tools, response))
        for field in ("source_version", "workbook_version", "source", "complete", "total", "status"):
            bad = {**json.loads(self.out[-1]["content"]), field: "stale"}
            self.assertIsNone(
                _empty_lookup(self.tools, [self.out[0], {**self.out[1], "content": json.dumps(bad)}])
            )
        self.assertIsNone(_empty_lookup(self.tools, [self.out[0], {**self.out[1], "role": "user"}]))

    @patch("finmodel_audit.search_recovery._ask")
    def test_skip_and_untrusted_output_do_not_permit_arbitrary_calls(self, ask):
        for key in ["skip", "Operations!E17", "f9999", ["f1"], {"key": "read_range"}]:
            ask.return_value = {"key": key}, "revision"
            self.assertIsNone(self.redirect())
        self.model._synthesis_action.assert_not_called()
        self.assertEqual(self.model.meter.record_action.call_count, 5)
        self.assertFalse(self.tools.ledger())

    @patch("finmodel_audit.search_recovery._ask")
    def test_resumed_budget_and_completed_answer_are_respected(self, ask):
        earlier = {"tool": "inspect_answer_context", "generation": "search_recovery:empty:formula"}
        for trace in [[earlier, {}], [earlier, {}, earlier, {}, {}]]:
            self.trace = trace
            self.assertIsNone(self.redirect())
        self.trace = [{"tool": "search"}]
        for field, value in [("requests", 27), ("elapsed", 1170), ("total_tokens", 605000)]:
            with patch.dict(self.model.meter.summary.return_value, {field: value}):
                self.assertIsNone(self.redirect())
        self.model.publication.report.question_review.return_value["complete"] = True
        self.assertIsNone(self.redirect())
        self.model.meter.mode = "chat"
        self.assertIsNone(self.redirect())
        ask.assert_not_called()

    @patch("finmodel_audit.search_recovery._ask")
    def test_repeated_unresolved_review_can_change_direction_without_repeating_the_same_anchor(self, ask):
        self.trace = [{"generation": "question_verify"}]
        self.out = self.lookup(
            "inspect_answer_context", {"anchors": [{"sheet": "Operations", "cell": "E17"}]}
        )
        self.model.publication.report.question_review.return_value["items"] = [
            {"question": "Объём", "status": "unresolved"}
        ]
        self.assertIsNone(self.redirect())
        self.trace.append({"generation": "question_verify"})
        ask.return_value = {"key": "skip"}, "revision"
        self.assertIsNone(self.redirect())
        payload = ask.call_args.args[2]
        self.assertEqual(payload["trigger"], "unresolved")
        self.assertNotIn("=B16-C17", str(payload["catalog"]))
        self.model.publication.report.question_review.return_value["items"][0]["status"] = "answered"
        self.assertIsNone(self.redirect())
        ask.assert_called_once()

    def review_measure(self, reply, verdict=None):
        question = self.model.publication.goal
        self.report.set_question_plan(question, [{"question": question, "kind": "value"}], require_kinds=True)
        self.model.publication.report = self.report
        self.model.publication.uninspected = set()
        self.model.publication.messages = ()
        self.model.meter.summary.return_value["requests"] = 29
        self.trace.append({"generation": "search_recovery:empty:formula", "tool": "inspect_answer_context"})
        self.model.meter.record_action.side_effect = lambda *a: self.trace.append({"generation": a[-1]})
        page = self.lookup("inspect_answer_context", {"anchors": [{"sheet": "Operations", "cell": "E17"}]})

        def decide(model, prompt, payload, limit, *, function):
            if function["name"] == "verify_final_answers":
                self.assertIn("same_measure", function["parameters"]["required"])
                self.assertIsNotNone(verdict)
                return {"reason": "Checked", "missing": [], "supported": ["q1"], **verdict}, "review"
            self.assertEqual(function["name"], "match_requested_measure")
            self.assertEqual(set(payload), {"question", "choices"})
            self.assertEqual(function["parameters"]["properties"]["key"]["enum"][0], "skip")
            self.assertNotIn("64", json.dumps(payload))
            key = next(k for k, v in payload["choices"].items() if v.get("operation") == "-")
            return {"key": key, "caption": "Returned", "requested": "объёма", **reply}, "match"

        with patch("finmodel_audit.late_review._ask", side_effect=decide):
            review_last_evidence(self.model, page, ({"inspected_cells": []}, {}))
        return self.report.question_review()

    def test_unknown_measure_never_selects_an_amount_by_default(self):
        review = self.review_measure({"key": "skip", "caption": ""})
        self.assertFalse(review["complete"])
        self.assertEqual(review["items"][0]["status"], "unresolved")
        self.assertIn("не удалось подтвердить", review["items"][0]["answer"])
        self.assertNotIn("inspect_", review["items"][0]["answer"])
        self.assertFalse(review["items"][0].get("evidence_ids"))
        self.assertEqual(self.trace[-1]["generation"], "final_question_measure:skip")

    def test_fabricated_caption_is_not_a_source(self):
        self.assertFalse(self.review_measure({"caption": "Invented metric"})["complete"])
        self.assertEqual(self.trace[-1]["generation"], "final_question_measure:unconfirmed")

    def test_invented_subject_is_not_part_of_the_question(self):
        self.assertFalse(self.review_measure({"requested": "Другое требование"})["complete"])
        self.assertEqual(self.trace[-1]["generation"], "final_question_measure:unconfirmed")

    def test_reviewer_cannot_accept_a_different_metric_by_listing_the_id(self):
        self.assertFalse(self.review_measure({}, {"same_measure": False})["complete"])
        self.assertEqual(self.trace[-1]["generation"], "final_question_verify:measure_unconfirmed")

    def test_verified_measure_preserves_exact_formula_and_evidence(self):
        review = self.review_measure({}, {"same_measure": True})
        self.assertTrue(review["complete"])
        self.assertEqual(review["items"][0]["value"], 64)
        self.assertTrue({"E17", "C17", "B16", "E2"} <= {r["cell"] for r in review["items"][0]["evidence"]})

    def test_unconfirmed_message_cannot_overwrite_an_accepted_measure(self):
        from finmodel_audit.late_review import _unconfirmed_measure

        review = self.review_measure({}, {"same_measure": True})
        _unconfirmed_measure(self.report, "q1")
        self.assertTrue(review["complete"])
        self.assertEqual(review, self.report.question_review())

    def test_transposed_axis_year_and_invalid_inputs(self):
        for addr, value in {"B31": 2031, "G31": "Balance", "Y30": 81, "Z30": 12}.items():
            self.cells[addr] = Cell(addr, value)
        self.cells["Z31"] = Cell("Z31", 69, "=Y30-Z30", "normal")
        self.cells["Y31"] = Cell("Y31", 9, "=Y30-Z32", "normal")
        views, paths = _paths(self.tools, "main", None, "2031", set())
        self.assertNotIn("=Y30-Z32", str(views))
        args = next(v for v in paths.values() if v["anchors"][0]["cell"] == "Z31")
        page = self.tools.call("inspect_answer_context", args)
        self.assertTrue({"B31", "G31", "Y30", "Z30"} <= {c["cell"] for c in page["cells"]})
        self.assertLessEqual(len(page["cells"]), 120)
