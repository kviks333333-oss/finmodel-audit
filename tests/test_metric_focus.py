"""Routing, measurement preservation and disclosure of verified business consequences."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import Workbook

from finmodel_audit.autonomous_model import AuditChatModel
from finmodel_audit.business_review import _ground, _series, review_business
from finmodel_audit.decision_review import _scenario_action
from finmodel_audit.metric_focus import _index, aligned_metrics, navigate_result
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.workbook import Cell, Sheet


class SourceReselectionTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock()
        self.model.meter.mode = "audit"
        self.model.meter.max_calls = 36
        self.model.meter.summary.return_value = {"requests": 15}
        self.model.meter.reason.return_value = None
        self.model.meter.trace.return_value = []
        self.model.meter.available_output.return_value = 110000
        self.model.publication.goal = "Покажи остаток по второму отделению."
        self.model.publication.material.return_value = (
            {
                "registered_findings": [],
                "inspected_cells": [
                    {"source": "main", "sheet": "East", "cells": [{"ref": "e1", "cell": "C9", "value": -22}]},
                    {
                        "source": "main",
                        "sheet": "West",
                        "cells": [
                            {"ref": "e2", "cell": "C9", "value": 15, "formula": "=C5-C6"},
                            {"ref": "e3", "cell": "B9", "value": "Остаток"},
                        ],
                    },
                ],
            },
            {"e1": "east_id", "e2": "west_id", "e3": "west_label"},
        )
        self.model._synthesis_action.side_effect = lambda *args: args
        self.model._request.return_value = (
            {"content": json.dumps({"select": ["cell_C9", "e3", "e2", "e2"]})},
            "rev",
        )
        self.funcs = [{"name": "inspect_value_context"}, {"name": "record_cell_values"}]

    def choose(self, code="source_evidence", status="needs_revision", tool="record_cell_value"):
        last = {
            "role": "function",
            "name": tool,
            "content": json.dumps({"status": status, "finding_issues": [{"code": code}]}),
        }
        return AuditChatModel._confirm_observed_values(self.model, [last], self.funcs)

    def test_selects_only_observed_numeric_ref_verifies_labels_and_cannot_loop(self):
        name, options, _, kind = self.choose()
        self.assertEqual(
            (name, options, kind), ("inspect_value_context", {"value_ids": ["west_id"]}, "value_selection")
        )
        self.model.meter.trace.return_value = [{"generation": kind}]
        self.assertIsNone(self.choose(tool="record_cell_values"))
        data = {
            "values": [
                {
                    "value_id": "west_id",
                    "cell": "C9",
                    "sheet": "West",
                    "source": "main",
                    "value": 15,
                    "format": "General",
                    "labels": [{"id": "west_label", "cell": "B9", "value": "Остаток"}],
                }
            ]
        }
        last = {"role": "function", "name": "inspect_value_context", "content": json.dumps(data)}
        self.model._request.return_value = ({"content": '{"values":[{"index":1,"labels":[1]}]}'}, "revision")
        name, args, _, kind = AuditChatModel._confirm_observed_values(self.model, [last], self.funcs)
        self.assertEqual((name, kind), ("record_cell_values", "value_labels"))
        self.assertEqual(args["values"], [{"value_id": "west_id", "label_ids": ["west_label"]}])

    def test_quantity_conflict_or_insufficient_budget_does_not_trigger_source_reselection(self):
        self.assertIsNone(self.choose(code="unit"))
        self.assertIsNone(self.choose(status="recorded"))
        self.assertIsNone(self.choose(tool="record_finding"))
        self.model.meter.summary.return_value = {"requests": 30}
        self.assertIsNone(self.choose())
        self.model._request.assert_not_called()

    def test_skipped_or_invented_selection_creates_no_fact(self):
        self.model._request.return_value = ({"content": '{"select":["e3","C9","invented"]}'}, "revision")
        self.assertIsNone(self.choose())
        self.model._synthesis_action.assert_not_called()
        self.assertEqual(self.model.meter.record_action.call_args.args[-1], "value_selection_skipped")


class FocusTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        book = Workbook()
        ws = book.active
        ws.title = "Métier"
        for addr, value in {
            "D4": "Item",
            "E4": "Monthly",
            "F4": "Lifetime",
            "D5": "Left",
            "E5": 15,
            "F5": 180,
            "D6": "Right",
            "E6": 19,
            "F6": 140,
            "D9": "Illustrative input",
            "E9": 13,
        }.items():
            ws[addr] = value
        book.save(folder / "input.xlsx")
        self.tools = ResearchTools(folder / "input.xlsx", folder)
        self.report = ResearchReport(folder, self.tools.version, self.tools.lookup)
        self.ws = self.tools._book("main").sheets[ws.title]
        self.model = Mock()
        self.model.publication.tools = self.tools
        self.model.publication.report = self.report
        self.model.publication.goal = "Проверь сумму за весь срок."
        self.model.meter.summary.return_value = {"requests": 6}
        self.model.meter.max_calls = 36
        self.model.meter.final_due.return_value = False
        self.model.meter.reason.return_value = None
        self.model._synthesis_action.side_effect = lambda *args: args

    def compare(self):
        return self.tools.call(
            "inspect_decision_table",
            dict(
                sheet="Métier", axis_header="D4", metric_headers=["E4"], data_range="D4:E6", objective="min"
            ),
        )["comparison"]

    def review(self, receipt):
        return _scenario_action(
            self.model,
            {},
            "Минимум за весь срок",
            {
                "inspected_cells": [{"cells": [{"value": 15}]}],
                "observed_calculations": [
                    {"kind": "decision", "ref": "a1", "complete": True, "statement": receipt["statement"]}
                ],
            },
            [],
            [],
            {"a1": receipt["id"]},
        )

    @patch("finmodel_audit.decision_review._ask")
    def test_blind_criterion_change_runs_real_comparison_and_blocks_previous_one(self, ask):
        receipt = self.compare()
        ask.return_value = ({"supported": True, "metric": "F4", "relevance": "Учитывается весь срок."}, "rev")
        name, args, _, stage = self.review(receipt)
        self.assertNotIn("comparison", ask.call_args.args[2])
        self.assertNotIn("winner", json.dumps(ask.call_args.args[2]))
        self.assertEqual(name, "inspect_decision_table")
        self.assertEqual(args["data_range"], "D4:F6")
        self.assertEqual(args["metric_headers"], ["F4"])
        self.assertIn(receipt["id"], stage)
        rejected = self.report.record_finding(
            "business", "fact", "Стоимость", receipt["statement"], "Сравнение.", [receipt["id"]]
        )
        self.assertEqual(rejected["status"], "needs_revision")
        right = self.tools.call(name, args)["comparison"]
        self.assertEqual(right["winner"]["scenario"], "Right")
        self.assertEqual(right["gap"], 40)
        name, args, _, _ = self.review(right)
        self.assertEqual(name, "record_finding")
        stored = self.report.record_finding(**args)
        self.assertEqual(stored["status"], "recorded")
        args["decision_relevance"] = "Проверены суммы за весь срок."
        self.assertEqual(self.report.record_finding(**args)["finding_id"], stored["finding_id"])
        self.assertEqual(len(self.report.list_findings()["findings"]), 1)

    @patch("finmodel_audit.decision_review._ask")
    def test_unsupported_selection_cannot_choose_an_arbitrary_cell(self, ask):
        receipt = self.compare()
        ask.return_value = ({"supported": True, "metric": "E9"}, "r")
        self.assertIsNone(self.review(receipt))
        self.assertIn(receipt["id"], self.report.excluded_comparisons())
        self.model._synthesis_action.assert_not_called()

    def test_transposed_axis_requires_all_candidates_to_be_numeric(self):
        a = self.ws.cells
        for address, value in {
            "A20": "Code",
            "B20": "A",
            "C20": "B",
            "A21": "level",
            "A22": "discounted",
            "B21": 11,
            "C21": 9,
            "B22": 35,
            "C22": 36,
            "A23": "footnote",
            "B23": 1,
        }.items():
            a[address] = Cell(address, value)
        item = self.tools.call(
            "inspect_decision_table",
            dict(
                sheet="Métier",
                axis_header="A20",
                metric_headers=["A21"],
                data_range="A20:C21",
                objective="min",
            ),
        )["comparison"]
        self.assertEqual(set(aligned_metrics(self.tools, item)), {"A21", "A22"})

    @patch("finmodel_audit.metric_focus._ask")
    def test_open_audit_can_choose_and_actually_read_formula_beyond_its_caption(self, ask):
        from finmodel_audit.audit_synthesis import _inspected_formula
        from langchain_core.messages import ToolMessage
        self.model.publication.goal = ""
        self.model.publication.uninspected = set()
        self.model.meter.mode = "audit"
        trace = [{"tool":"read_range"}]
        cells = self.ws.cells
        for i in range(12,104):
            cells[f"C{i}"] = Cell(f"C{i}",i)
        cells["D95"] = Cell("D95","Balance")
        cells["H95"] = Cell("H95",-1,"=C12-C13","normal")

        def pick(model, prompt, request, *args, **kwargs):
            self.assertNotIn("question",request)
            self.assertGreater(request["index"][0]["activity"]["nonzero_results"],0)
            key, = [v[0] for _, cell, _, entries in request["index"][0]["labels"] if cell == "D95"
                    for v in entries if v[1]=="H95"]
            return {"target": key, "inspect":[]}, "selected"

        ask.side_effect=pick
        name, args, _, stage = navigate_result(self.model, trace, self.tools.schemas())
        self.assertEqual(args["anchors"][0],{"sheet":self.ws.name,"cell":"H95"})
        page = self.tools.call(name,args)
        self.assertFalse(page["partial_inputs"])
        self.model.publication.messages=[ToolMessage(content=json.dumps(page),name=name,tool_call_id="test")]
        refs=_inspected_formula(self.model.publication)
        self.assertEqual(self.tools.lookup(refs[0])["cell"],"H95")
        self.assertEqual({self.tools.lookup(k)["cell"] for k in refs[1:3]}, {"C12","C13"})
        self.assertIsNone(navigate_result(self.model, trace+[{"generation":stage}], self.tools.schemas()))
        self.model.publication.goal="Покажи показатель"
        self.assertFalse(_inspected_formula(self.model.publication))
        self.model.publication.goal=""
        page["workbook_version"]="stale"
        self.model.publication.messages=[ToolMessage(content=json.dumps(page),name=name,tool_call_id="stale")]
        self.assertFalse(_inspected_formula(self.model.publication))

    @patch("finmodel_audit.metric_focus._ask")
    def test_open_focus_respects_attachments_chat_and_request_reserve(self, ask):
        self.model.publication.goal=""
        for i in range(12,104):
            self.ws.cells[f"C{i}"] = Cell(f"C{i}",i)
        self.ws.cells["D95"] = Cell("D95","Delta")
        self.ws.cells["E95"] = Cell("E95",-1,"=C12-C13","normal")
        for mode, remaining, files in [("audit", 29, {"other"}), ("audit", 14, set()), ("chat", 29, set())]:
            self.model.publication.uninspected=files
            self.model.meter.mode=mode
            self.model.meter.summary.return_value={"requests":36-remaining}
            self.assertIsNone(navigate_result(self.model,[{"tool":"read_range"}],self.tools.schemas()))
        ask.assert_not_called()

    @patch("finmodel_audit.metric_focus._ask")
    def test_result_selection_requires_real_number_and_formula_and_cited_read(self, ask):
        cells = self.ws.cells
        for i in range(12, 104):
            cells[f"C{i}"] = Cell(f"C{i}", i)
        cells["D95"] = Cell("D95", "Annual")
        cells["E95"] = Cell("E95", 8, "=C12-C13", "normal")
        rows = _index(self.ws, 48)
        key = "r" + str(next(i + 1 for i, v in enumerate(rows) if v[0] == "D95"))
        trace = [{"tool": "read_range"}]
        for addr in ("D95", "E9", "Z123"):
            ask.return_value = ({"target": key, "value_cell": addr}, "r")
            self.assertIsNone(navigate_result(self.model, trace, self.tools.schemas()))
        ask.return_value = ({"target": key, "value_cell": "E95", "inspect": [key, "fake"]}, "r")
        name, args, _, stage = navigate_result(self.model, trace, self.tools.schemas())
        self.assertEqual(name, "inspect_answer_context")
        self.assertEqual([a["cell"] for a in args["anchors"]], ["E95", "D95"])
        page = self.tools.call(name, args)
        self.assertEqual(page["cells"][0]["formula"], "=C12-C13")
        self.assertEqual(page["formula_anchor"], args["anchors"][0])
        self.assertEqual({p["cell"] for p in page["static_inputs"]}, {"C12", "C13"})
        self.assertFalse(page["partial_inputs"])
        self.assertIsNone(navigate_result(self.model, trace + [{"generation": stage}], self.tools.schemas()))

    @patch("finmodel_audit.metric_focus._ask")
    def test_one_retry_for_mismatched_target_but_never_override_a_skip(self, ask):
        for i in range(12, 104):
            self.ws.cells[f"C{i}"] = Cell(f"C{i}", i)
        self.ws.cells["H95"] = Cell("H95", "Stream")
        self.ws.cells["I95"] = Cell("I95", 18, "=C32-C14", "normal")
        key = "r" + str(next(i + 1 for i, v in enumerate(_index(self.ws, 132)) if v[0] == "H95"))
        trace = [{"tool": "read_range"}]
        ask.side_effect = [
            ({"target": key, "value_cell": "H95"}, "rev1"),
            ({"target": key, "value_cell": "I95"}, "rev2"),
        ]
        name, args, _, stage = navigate_result(self.model, trace, self.tools.schemas())
        self.assertEqual(
            (name, args["anchors"][0]["cell"], stage), ("inspect_answer_context", "I95", "metric_focus")
        )
        self.assertEqual(ask.call_args.args[2]["invalid_selection"], [key, "H95"])
        ask.reset_mock()
        ask.side_effect = [({"target": "skip"}, "rev")]
        self.assertIsNone(navigate_result(self.model, trace, self.tools.schemas()))
        ask.assert_called_once()

    def test_read_wide_labels_on_both_axes_without_crossing_a_populated_boundary(self):
        cells = self.ws.cells
        for addr, v in {
            "A20": "Decoy",
            "D20": "Floor",
            "A21": "Limit",
            "M20": 4,
            "M21": 8,
            "Q1": "Requested",
            "R1": "Approved",
            "Q12": 20,
            "R12": 12,
        }.items():
            cells[addr] = Cell(addr, v)
        cells["X90"] = Cell("X90", 20, "=M21+R12", "normal")
        page = self.tools.call("inspect_answer_context", {"anchors": [{"sheet": "Métier", "cell": "X90"}]})
        actual = {v["cell"] for v in page["cells"]}
        self.assertLessEqual({"D20", "A21", "Q1", "R1", "M20", "M21", "Q12", "R12"}, actual)
        self.assertNotIn("A20", actual)

    def test_numeric_anchor_reads_distant_cross_sheet_input_and_its_context(self):
        data = {
            "E30": Cell("E30", 18),
            "E31": Cell("E31", 20),
            "D31": Cell("D31", "Ceiling"),
            "D30": Cell("D30", "Drawn"),
        }
        self.tools._book("main").sheets["Loan plan"] = Sheet("Loan plan", cells=data)
        self.ws.cells["J90"] = Cell("J90", 35, "=E5+'Loan plan'!$E$31", "normal")
        anchor = {"sheet": "Métier", "cell": "J90"}
        page = self.tools.call("inspect_answer_context", {"anchors": [anchor]})
        refs = {(p["sheet"], p["cell"]) for p in page["static_inputs"]}
        self.assertEqual(refs, {("Métier", "E5"), ("Loan plan", "E31")})
        actual = {p["cell"]: p for p in page["cells"] if p["sheet"] == "Loan plan"}
        self.assertEqual(actual["D31"]["value"], "Ceiling")
        self.assertEqual(actual["D30"]["value"], "Drawn")
        self.assertEqual(self.tools.lookup(actual["E30"]["id"])["value"], 18)
        self.assertNotIn(("Loan plan", "E30"), refs)

    def test_anchor_previews_are_bounded_and_do_not_claim_complete_coverage(self):
        for i in range(1, 12):
            self.ws.cells[f"J{i}"] = Cell(f"J{i}", 2)
        self.ws.cells["J55"] = Cell("J55", 22, "=SUM(J1:J11)", "normal")
        page = self.tools.call("inspect_answer_context", {"anchors": [{"sheet": "Métier", "cell": "J55"}]})
        self.assertTrue(page["partial_inputs"])
        self.assertEqual(len(page["static_inputs"]), 6)
        self.assertLessEqual(len(page["cells"]), 120)
        other = self.tools.call("inspect_answer_context", {"anchors": [{"sheet": "Métier", "cell": "D4"}]})
        self.assertNotIn("static_inputs", other)

    def test_wide_gap_without_crossing_another_heading_or_disjoint_series(self):
        cells = {
            "A2": Cell("A2", "Amount"),
            "M2": Cell("M2", 6, "=A9", "normal"),
            "O2": Cell("O2", 3),
            "A3": Cell("A3", "First"),
            "C3": Cell("C3", "Second"),
            "M3": Cell("M3", 2),
        }
        rows = {r[0]: r[2] for r in _index(Sheet("Ledger", cells=cells), 20)}
        self.assertEqual(rows["A2"], [["M2", "=A9"]])
        self.assertEqual(rows["A3"], [])
        self.assertEqual(rows["C3"], [["M3", "input"]])

    def test_map_does_not_convert_formula_labels_into_numeric_results(self):
        s = Sheet(
            "Accounts", cells={"C2": Cell("C2", "Bookings"), "D2": Cell("D2", "Product", "=A1", "normal")}
        )
        self.assertEqual(_index(s, 40), [["C2", "Bookings", []]])


class ConsequenceTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock()
        self.model._synthesis_action.side_effect = lambda *a: a
        self.model.meter.reason.return_value = None
        self.model.meter.max_calls = 36
        self.model.meter.summary.return_value = {"requests": 15}
        self.pub = self.model.publication
        self.pub.goal = "Проверь нарушения срока."
        self.pub.tools.lookup.return_value = {"source": "main"}
        self.pub.tools.unchanged_input.return_value = True
        m = dict(
            sheet="Office",
            cell="F7",
            changes=[{"sheet": "Office", "cell": "D7"}],
            scenario_id="sim",
            check_id="check",
            before=-2,
            after=5,
            delta=7,
            method="Проверка.",
            check_field="after",
            compare="after",
            scope="conditional",
            joint_reason="",
        )
        self.entry = dict(
            section="audit",
            kind="scenario",
            period="месяц",
            unit="дни",
            basis="scenario",
            limitation="",
            measurement=m,
            evidence_ids=["sim", "check", "F7"],
        )
        self.pub.report.measured_finding.return_value = self.entry
        self.rows = [
            {"ref": addr, "cell": addr, "value": value}
            for addr, value in {
                "A7": "East",
                "A8": "West",
                "F7": -2,
                "F8": -4,
                "B2": "При просрочке пересмотреть условия.",
                "C5": "Other",
                "G8": 5,
            }.items()
        ]
        self.aliases = {r["ref"]: "cell-" + r["ref"] for r in self.rows}
        self.context = {"inspected_cells": [{"source": "main", "sheet": "Office", "cells": self.rows}]}
        self.pub.material.return_value = (self.context, self.aliases)
        self.groups, self.rules = _series(self.pub.tools, self.entry, self.context, self.aliases)
        self.action = {
            "subject": "A7",
            "rule": "B2",
            "action": "пересмотреть условия",
            "cause": "Срок оказался превышен.",
            "peers": [{"label": "A8", "action": "условия соблюдены"}],
        }

    def perform(self):
        return review_business(
            self.model,
            [{"generation": "impact_review"}],
            [{"name": "record_finding", "content": json.dumps({"status": "recorded", "finding_id": "fx"})}],
            [{"name": "record_finding"}],
        )

    @patch("finmodel_audit.business_review._ask")
    def test_revision_preserves_measurement_and_links_rule_and_peer(self, ask):
        ask.side_effect = [
            ({**self.action, "other_A8": "условия соблюдены"}, "r"),
            ({"supported": True, "reason": "Проверены сроки."}, "r2"),
        ]
        name, args, _, stage = self.perform()
        self.assertEqual((name, stage), ("record_finding", "business_verified"))
        self.assertEqual(args["supersedes"], "fx")
        for expected in ("East", "West", "пересмотреть"):
            self.assertIn(expected, args["decision_relevance"])
        self.assertTrue(
            {"sim", "check", "cell-B2", "cell-F8", "cell-A7", "cell-A8"} <= set(args["evidence_ids"])
        )
        self.assertEqual(args["measurement"]["scenario_id"], "sim")
        self.assertNotIn("after", args["measurement"])

    def test_wrong_axis_nonexistent_rule_changed_peer_or_invented_sum_cannot_be_bound(self):
        def proof(**values):
            return _ground(
                self.model, self.entry, self.aliases, self.groups, self.rules, {**self.action, **values}
            )

        self.assertIsNone(proof(subject="C5"))
        self.assertIsNone(proof(rule="missing"))
        self.assertIsNone(proof(action="Итого 999 рублей"))
        self.assertIsNone(proof(peers=self.action["peers"] * 2))
        self.pub.tools.unchanged_input.return_value = False
        self.assertIsNone(proof())

    def test_metric_with_a_unit_cannot_be_offered_as_the_entity(self):
        self.rows.append({"ref": "F6", "cell": "F6", "value": "Остаток, млн руб."})
        self.aliases["F6"] = "cell-F6"
        groups, _ = _series(self.pub.tools, self.entry, self.context, self.aliases)
        self.assertEqual(list(groups), ["A7"])

    @patch("finmodel_audit.business_review._ask")
    def test_disagreement_or_budget_exhaustion_preserves_original(self, ask):
        ask.side_effect = [(self.action, "r"), ({"supported": False, "reason": "Период другой."}, "r2")]
        self.assertIsNone(self.perform())
        self.model.meter.summary.return_value = {"requests": 33}
        self.assertIsNone(self.perform())
        self.assertEqual(ask.call_count, 2)
        self.model._synthesis_action.assert_not_called()
        self.assertNotIn("supersedes", self.entry)
