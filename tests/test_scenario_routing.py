"""Normal decision-review routing with a scripted provider; the tools and publication ledger are real."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from langchain_core.messages import ToolMessage
from openpyxl import Workbook

from finmodel_audit.autonomous import _ReadHistory
from finmodel_audit.autonomous_publication import PublicationContext
from finmodel_audit.decision_review import review_decision_path
from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools


class ScenarioRoutingTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        book = Workbook()
        sheet = book.active
        sheet.title = "Layer-7"
        for addr, value in {"D4":"Вес", "G4":"Маржа 2035", "D5":.1, "G5":13, "D6":.4,
                            "G6":18, "D7":.7, "G7":11}.items():
            sheet[addr] = value
        for address in ("D5","D6","D7"):
            sheet[address].number_format = "0%"
        self.path = directory / "fixture.xlsx"
        book.save(self.path)
        self.tools = ResearchTools(self.path, directory)
        self.report = ResearchReport(directory, self.tools.version, self.tools.lookup)
        self.goal = "Какова максимальная маржа в 2035 году?"
        self.report.set_question_plan(self.goal, [self.goal])
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        self.history = _ReadHistory(connection, "audit")
        self.publication = PublicationContext(self.tools, self.report, "audit", self.goal, self.history,
                                               [{"source":"main","sheets":[sheet.title]}])
        self.model = Mock()
        self.model.meter.mode = "audit"
        self.model.meter.max_calls = 36
        self.model.meter.available_output.return_value = 2000
        self.model.meter.summary.return_value = {"requests":8}
        self.model.meter.reason.return_value = None
        self.model.meter.trace.return_value = []
        self.model.publication = self.publication
        self.actions = []
        self.messages = []
        self.outgoing = []
        self.perform("read_range", {"sheet":sheet.title,"range":"D4:G4"})
        self.model._synthesis_action.side_effect = self.dispatch

    def perform(self, name, args):
        if name == "record_finding":
            result = self.report.record_finding(**args)
        else:
            result = self.history.call(self.tools, name, args)
        self.history.citations.remember(name, result)
        encoded = json.dumps(result,ensure_ascii=False)
        self.outgoing.append({"role":"assistant", "function_call":{"name":name,"arguments":args}})
        self.outgoing.append({"role":"function", "name":name, "content": encoded})
        self.messages.append(ToolMessage(content=encoded, name=name, tool_call_id=str(len(self.outgoing))))
        self.publication.update_working_memory({"messages":self.messages})
        return result

    def dispatch(self, name, args, revision, generation):
        self.actions.append((name,args,revision,generation))
        self.model.meter.trace.return_value.append({"tool":name,"arguments":args,"generation":generation})
        return self.perform(name,args)

    def invoke(self, fields, function="choose_scenario_evidence"):
        self.model._request.return_value = ({"function_call":{"name":function, "arguments":fields}}, "r")
        result = review_decision_path(self.model, self.tools.schemas(), self.outgoing)
        self.assertEqual(self.model._request.call_args.kwargs["function_call"]["name"],function)
        return result

    def test_from_inspected_heading_through_provider_choice_to_financial_publication(self):
        page = self.invoke({"action":"read", "sheet":"Layer-7", "range":"D4:G7"})
        self.assertIn("cells",page)
        result = self.invoke({"action":"compare","objective":"max", "sheet":"Layer-7",
                              "axis_header":"D4", "metric_headers":["G4"], "data_range":"D4:G7"})
        self.assertEqual([a[0] for a in self.actions], ["read_range", "inspect_decision_table"])
        proof = result["comparison"]
        self.assertEqual([c["scenario"] for c in proof["candidates"]],[.1,.4,.7])
        self.assertEqual((proof["winner"]["value_cell"],proof["winner"]["value"]),("G6",18))
        context, aliases = self.publication.material()
        artifact = next(a for a in context["observed_calculations"] if a["kind"]=="decision")
        self.assertEqual(aliases[artifact["ref"]], proof["id"])
        self.assertEqual(artifact["statement"], proof["statement"])
        finding = self.invoke({"supported":True,"title":"Сопоставление сценариев",
                               "relevance":"Показывает различие результатов рассматриваемых вариантов."},
                              function="review_scenario_scope")
        self.assertEqual(self.actions[-1][0], "record_finding")
        self.assertEqual(self.actions[-1][1]["evidence_ids"], [proof["id"]])
        self.assertEqual(finding["status"],"recorded",finding)
        accepted = self.report.record_question_verdict([{"id":"q1","kind":"value","decision_id":proof["id"],
            "left":{"value_id":proof["winner"]["value_id"],"label_ids":[proof["winner"]["metric_header_id"]]}}],[])
        self.assertEqual(accepted["accepted"],["q1"])
        self.assertEqual(self.report.publish_partial("Открыты другие направления проверки.")["research"]["completion"],"partial")
        published = self.report.load_report()
        answer = published["question_review"]["items"][0]
        self.assertEqual(answer["value"],18)
        self.assertIn(proof["statement"],answer["answer"])
        section = next(stage for stage in published["stages"] if stage["id"] == "business")
        self.assertTrue(any(proof["statement"] in row["detail"] for row in section["observations"]))

    def test_crop_then_refine_preserves_incomplete_receipt(self):
        compare = {"action":"compare","objective":"max", "sheet":"Layer-7","axis_header":"D4","metric_headers":["G4"]}
        cropped = self.invoke({**compare,"data_range":"D4:G6"})["comparison"]
        self.assertFalse(cropped["complete"])
        fixed = self.invoke({**compare,"data_range":"D4:G7"})["comparison"]
        self.assertNotEqual(cropped["id"],fixed["id"])
        self.assertEqual(fixed["status"],"unique")
        self.assertFalse(self.tools.lookup(cropped["id"])["complete"])

    def test_model_chooses_an_advertised_range_without_guessing_coordinates(self):
        def choose(messages, **kwargs):
            options = json.loads(messages[-1]["content"])["options"]
            key = next(k for k, v in options.items() if v["axis_header"] == "D4" and v["metric_headers"] == ["G4"])
            return {"function_call": {"name": "choose_scenario_evidence", "arguments": {"action": "min_"+key}}}, "v"

        self.model._request.side_effect = choose
        proof = review_decision_path(self.model, self.tools.schemas(), self.outgoing)["comparison"]
        self.assertEqual(proof["data_range"], "D4:G7")
        self.assertEqual(proof["winner"]["value_cell"], "G7")
        self.assertEqual(proof["gap"], 2)
