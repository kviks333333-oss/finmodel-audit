"""Exercise economic interpretation and review using real evidence receipts."""
from pathlib import Path
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from langchain_core.messages import ToolMessage
from openpyxl import Workbook

from finmodel_audit.audit_synthesis import review_sections
from finmodel_audit.direct_answer import _checked_cases, _conditional_draft, _verify_draft
from finmodel_audit.research_report import ResearchReport, SECTIONS
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.search_recovery import review_range_tail
from finmodel_audit.workbook import Cell


class DirectionTests(unittest.TestCase):
    def test_strict_cover_equal_and_reverse_are_distinct(self):
        for symbol, votes, criterion in [
            (">", "ynn", "positive"), (">=", "yyn", "nonnegative"), ("<", "nny", "negative"),
            ("<=", "nyy", "nonpositive"), ("=", "nyn", "zero"), ("!=", "yny", "nonzero"),
        ]:
            for index, value in enumerate((84, 0, -19)):
                with self.subTest(votes=votes, value=value):
                    answer = ["yes" if c == "y" else "no" for c in votes]
                    verdict = {"operator": symbol}
                    result = _checked_cases(verdict, value)
                    self.assertEqual((result["yes_when"], result["answer"]), (criterion, answer[index]))

    def test_incomplete_or_unconditional_rules_are_rejected(self):
        for symbol in ("skip", True, "always", "yes", [], None):
            self.assertFalse(_checked_cases({"operator": symbol}, 23))
        self.assertFalse(_checked_cases({"answer": "yes", "yes_when": "positive"}, 23))
        self.assertFalse(_checked_cases({"operator": ">="}, float("nan")))

    def test_only_the_actual_case_is_used_including_at_zero(self):
        op = dict(inputs=[{"label":"A"},{"label":"B"}], operation="-")
        for rule, value, vote, phrase in [
            ("positive", 0, "no", "Суммы равны."),
            ("nonnegative", -0.0, "yes", "Суммы равны."),
            ("negative", -108, "yes", "Вторая сумма больше."),
            ("nonnegative", 108, "yes", "Первая сумма больше."),
        ]:
            with patch("finmodel_audit.direct_answer._ask", return_value=(dict(
                    id="op", yes_when=rule, above="Первая сумма больше.", below="Вторая сумма больше.",
                    equal="Суммы равны."), "proposed")) as ask:
                result, _ = _conditional_draft(None, "Вопрос?", {"op": {"signed_result": value}}, {"op": op})
                self.assertEqual((result["answer"], result["text"]), (vote, phrase))
                self.assertNotIn("108", json.dumps(ask.call_args.args[2]))

    def test_checker_cannot_see_rule_or_admit_different_equality_even_when_vote_matches(self):
        model = Mock()
        model.publication.report._records.return_value = [dict(kind="cell", complete=True, value=-5)]
        op = dict(inputs=[{"label":"A"},{"label":"B"}], operation="-")
        checked = dict(operator=">=", supported=True, reason="Сверено.")
        with patch("finmodel_audit.direct_answer._ask", return_value=(checked, "checked")) as ask:
            result = _verify_draft(model, dict(evidence_ids=["x"], value=-5), {"signed_result":-5},
                                   op, "Нет. Вторая сумма больше.", dict(yes_when="positive", answer="no"))
        self.assertFalse(result)
        self.assertNotIn("yes_when", ask.call_args.args[2])
        self.assertEqual(set(ask.call_args.args[2]), {"question", "expression"})
        self.assertEqual(ask.call_args.args[2]["expression"], "«A» ? «B»")
        self.assertEqual(ask.call_count, 1)
        schema = ask.call_args.kwargs["function"]["parameters"]
        self.assertEqual(set(schema["required"]),set(schema["properties"]))
        self.assertNotIn("answer",schema["required"])
        self.assertEqual({"operator"}, set(schema["required"]))


class RangeTests(unittest.TestCase):
    def setUp(self):
        self.args = dict(sheet="Register", range="B4:E30", mode="populated")
        self.cursor = {**self.args, "offset": 6}
        self.page = dict(status="limited", complete=False, source="main", source_version="a",
                         workbook_version="v", sheet="Register", total=9, offset=0, next_offset=6,
                         cells=[dict(cell="B4", value="Input")],
                         next_call={"name":"read_range", "arguments":dict(self.cursor)})
        self.model = model = Mock()
        model.meter.mode = "audit"
        model.meter.max_calls,model.meter.max_seconds,model.meter.max_tokens = 36,1200,650000
        model.meter.final_due.return_value = model.meter.reason.return_value = False
        model.meter.summary.return_value = dict(requests=6,elapsed=10,total_tokens=2000,estimated_tokens=0)
        model.publication.goal="Покажи чистое движение."
        model.publication.uninspected=set()
        model.publication.report.question_review.return_value = {}
        model.publication.tools.versions={"main":"a"}
        model.publication.tools.version="v"
        model.history.seen.side_effect=lambda name,args: args==self.args
        model._synthesis_action.side_effect=lambda *v:v

    def run_page(self, action="read", trace=()):
        history=[dict(role="assistant",function_call=dict(name="read_range",arguments=self.args)),
                 dict(role="function",name="read_range",content=json.dumps(self.page))]
        with patch("finmodel_audit.search_recovery._ask",
                   return_value=({"action": action,"sheet":"Other","offset":97},"m")) as ask:
            result=review_range_tail(self.model,trace,history,[{"name":"read_range"}])
            self.called=ask.called
            return result

    def test_only_the_service_cursor_can_be_used(self):
        self.assertEqual(self.run_page(), ("read_range",self.cursor,"m","range_tail:read"))

    def test_changed_cursor_book_long_range_or_seen_page_not_offered(self):
        for update in ({"source_version":"other"}, {"workbook_version":"other"}, {"total":19},
                       {"next_call":{"name":"read_range","arguments":{**self.cursor,"sheet":"Other"}}}):
            with patch.dict(self.page,update):
                self.assertIsNone(self.run_page())
                self.assertFalse(self.called)
        self.model.history.seen.side_effect=lambda name,args:True
        self.assertIsNone(self.run_page())
        self.assertFalse(self.called)

    def test_refusal_resume_and_reserve(self):
        self.assertIsNone(self.run_page("skip"))
        self.assertTrue(self.called)
        self.assertIsNone(self.run_page(trace=[{"generation":"range_tail:skip"}]))
        self.assertFalse(self.called)
        self.model.meter.summary.return_value["requests"]=26
        self.assertIsNone(self.run_page())
        self.assertFalse(self.called)


class SectionsTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wb = Workbook()
        ws = wb.active
        for row in [["Activity", "Units"], ["In", 101], ["Out", 71], ["Net", 30], ["Hidden", 88448]]:
            ws.append(row)
        wb.save(path / "book.xlsx")
        self.tools = ResearchTools(path / "book.xlsx", path)
        self.tools._book("main").sheets[ws.title].cells["B4"] = Cell("B4", 30, "=B2-B3", "normal")
        self.report = ResearchReport(path, self.tools.version, self.tools.lookup)
        page = self.tools.call("read_range", {"sheet": ws.title, "range": "A1:B4"})
        private = self.tools.call("read_range", {"sheet": ws.title, "range": "B5:B5"})
        messages = [ToolMessage(content=json.dumps(page), name="read_range", tool_call_id="seen")]
        self.ids = {r["cell"]: r["id"] for r in page["cells"]+private["cells"]}
        self.material = ({}, self.ids.copy())
        self.trace = []
        meter = self.meter = Mock(mode="audit", max_calls=36, max_seconds=1200, max_tokens=650000)
        meter.trace.return_value = self.trace
        meter.summary.return_value = dict(requests=32, elapsed=86, total_tokens=200000, estimated_tokens=0)
        meter.reason.return_value = None
        meter.record_action.side_effect = lambda *a: self.trace.append({"generation": a[-1]})
        ctx = SimpleNamespace(report=self.report, tools=self.tools, goal="", messages=messages,
                              uninspected=set(), cached=self.material)
        self.model = SimpleNamespace(model_name="test", publication=ctx, meter=meter,
                                     _synthesis_action=lambda tool,args,*_: (tool,args))
        self.verdict = {**dict.fromkeys(SECTIONS, True), "purpose":True,"publish":True,"reason":"Проверено."}
        self.alter = None
        self.change = {}
        self.repaired = {}
        self.during = None

    def request(self, model, prompt, payload, limit, *, function):
        if function["name"] == "draft_audit_sections":
            cells = {c["cell"]:k for k,c in payload["cells"].items()}
            self.assertNotIn("B5",cells)
            refs = [cells[c] for c in ("A2","B2","A3","B3","A4","B4")]
            data = dict(purpose="Книга позволяет сопоставить поступившие и отгруженные единицы.",refs=refs)
            for name, title in zip(SECTIONS, ["Сверка разности", "Входящий объём",
                                               "Границы расчёта", "Излишек поступлений"]):
                data[name] = dict(anchor=cells["B4" if name != "assumptions" else "B2"],
                                  summary=title+" за период.",title=title,detail=title+" по ведомости.",
                                  relevance="Важно для контроля объёма.", unit="",period="", refs=refs)
                data[name].update(self.change.get(name,{}))
            return data,"proposal"
        if function["name"] == "repair_audit_sources":
            self.failed = payload["failed"]
            self.assertFalse(self.report.list_findings()["findings"])
            return self.repaired, "repaired"
        self.assertEqual(function["name"], "verify_audit_sections")
        self.seen = set(payload["sections"])
        if self.during:
            self.during()
        return self.verdict,"checked"

    def run_review(self):
        with patch("finmodel_audit.audit_synthesis._ask",side_effect=self.request) as ask:
            result = review_sections(self.model,self.material)
        self.count = ask.call_count
        return result

    def test_normal_publication_keeps_previous_findings(self):
        old = self.report.record_cell_value("business", self.ids["B2"], [self.ids["A2"]])
        tool,args = self.run_review()
        self.assertEqual(tool,"publish_report")
        self.assertIsNone(self.report.load_report())
        self.assertEqual(self.report.publish_report(**args)["status"],"published")
        saved=self.report.load_report()
        self.assertEqual(saved["research"]["completion"],"complete")
        self.assertIn(old["finding_id"],saved["research"]["finding_ids"])
        self.assertTrue(all(section["observations"] for section in saved["stages"]))
        self.assertEqual(self.count,2)

    def test_rejection_does_not_remove_other_sections_or_repeat_on_resume(self):
        self.verdict["quality"]=False
        self.assertIsNone(self.run_review())
        self.assertEqual({i["section"] for i in self.report.list_findings()["findings"]},
                         {"audit","assumptions","business"})
        self.assertIsNone(self.run_review())
        self.assertEqual(self.count,0)
        self.assertIsNone(self.report.load_report())

    def test_invalid_ref_and_wrong_number_cannot_be_approved_by_model(self):
        self.change={"quality":{"refs":["e999"]},"business":{"detail":"Итог 900123 шт.","unit":"шт.","period":"год"}}
        self.assertIsNone(self.run_review())
        self.assertNotIn("quality",self.seen)
        self.assertEqual({x["section"] for x in self.report.list_findings()["findings"]},{"audit","assumptions"})

    def test_formula_must_be_in_the_cited_evidence(self):
        self.change={"audit":{"anchor":"B3","refs":["A2","B2","A3","B3"]}}
        self.assertIsNone(self.run_review())
        self.assertNotIn("audit",self.seen)

    def test_only_rejected_sections_can_be_repaired_before_the_independent_check(self):
        self.change = {"business":{"detail":"Ошибочный итог 909093 шт.", "unit":"шт.", "period":"год"}}
        self.repaired = {
            "business":dict(summary="Баланс.", title="Перевес", detail="Получено больше, чем отправлено.",
                            relevance="Ограничивает объём отгрузки.", anchor="B4",
                            refs=["A2","B2","A3","B3","A4"],unit="",period=""),
            "audit":{"anchor":"skip"},
        }
        self.assertIsNotNone(self.run_review())
        self.assertEqual(self.count, 3)
        self.assertEqual(set(self.failed), {"business"})
        self.assertIn("909093", self.failed["business"]["error"])
        self.assertEqual(self.seen, set(SECTIONS))
        titles = {f["title"] for f in self.report.list_findings()["findings"]}
        self.assertTrue({"Перевес", "Сверка разности"} <= titles)

    def test_repair_cannot_replace_validation_or_the_last_review(self):
        broken = dict(summary="Сальдо.", title="Разность", detail="Ошибочный итог 77771 шт.",
                      relevance="Уточняет поставки.", anchor="B4", refs=["A2","B2"],unit="шт.",period="год")
        self.change = self.repaired = {"business": broken}
        self.assertIsNone(self.run_review())
        self.assertEqual(self.count, 3)
        self.assertNotIn("business", self.seen)
        self.assertEqual(len(self.report.list_findings()["findings"]),3)

    def test_explicit_anchor_joins_checked_sources_but_missing_or_unseen_ones_are_rejected(self):
        self.change = {"audit":{"refs":["A2","B2","A3","B3"]},
                       "assumptions":{"anchor":"skip"}, "quality":{"anchor":"B5"},
                       "business":{"anchor":"A3"}}
        self.assertIsNone(self.run_review())
        self.assertEqual(self.seen, {"audit"})
        self.report.publish_partial("Одно подтверждение.")
        stage = next(s for s in self.report.load_report()["stages"] if s["id"] == "audit")
        (finding,) = stage["observations"]
        self.assertIn("B4", {e["cell"] for e in finding["evidence"]})

    def test_address_keys_are_unique_across_sheets_and_books(self):
        from finmodel_audit.audit_synthesis import _sources

        ctx = self.model.publication
        self.assertIn("B4", _sources(ctx, self.material, None))
        ledger = self.tools.ledger()
        source = ledger[self.ids["B4"]]
        ledger["other"] = dict(source, sheet="Other")
        material = ({}, {k:k for k in ledger})
        with patch.object(self.tools, "ledger", return_value=ledger), patch(
                "finmodel_audit.audit_synthesis._research_choices",return_value=({},set(ledger),set())):
            keys = _sources(ctx, material, None)
            self.assertNotIn("B4", keys)
            self.assertEqual(keys["Other!B4"][1], "other")
            ledger["other"] = dict(source, source="extra")
            keys = _sources(ctx, material, None)
            self.assertIn("extra:Sheet!B4", keys)
            self.assertNotIn("Sheet!B4", keys)

    def test_reviewer_cannot_publish_for_open_analyst_question(self):
        self.model.publication.goal="Покажи непроверенную сумму."
        self.report.set_question_plan(self.model.publication.goal,[],require_kinds=True)
        self.assertIsNone(self.run_review())
        self.assertIsNone(self.report.load_report())

    def test_stale_review_and_unsigned_plans_cannot_commit(self):
        self.during=lambda: self.report.set_question_plan("Другой вопрос",[],require_kinds=True)
        self.assertIsNone(self.run_review())
        self.assertFalse(self.report.list_findings()["findings"])

    def test_reserve_and_attachment_gate(self):
        for requests in (24,34):
            self.meter.summary.return_value["requests"]=requests
            self.assertIsNone(self.run_review())
            self.assertEqual(self.count,0)
        self.meter.summary.return_value["requests"]=30
        self.model.publication.uninspected={"missing"}
        self.assertIsNone(self.run_review())
        self.assertEqual(self.count,0)

    def test_review_without_approval_never_issues_tool_call(self):
        self.verdict["publish"]=False
        self.assertIsNone(self.run_review())
        self.assertIsNone(self.report.load_report())
        self.assertEqual(len(self.report.list_findings()["findings"]),4)
