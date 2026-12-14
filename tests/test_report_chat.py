from copy import deepcopy
import json
from pathlib import Path
import unittest

from finmodel_audit.providers import ProviderError
from finmodel_audit.report_chat import MAX_CALLS, NO_EVIDENCE, answer_question
from finmodel_audit.workbook import Cell, Sheet, Workbook


class ScriptedClient:
    model = "test"

    def __init__(self, calls):
        self.calls = calls
        self.requests = []

    def chat(self, messages, functions, function_call, **kwargs):
        self.requests.append(deepcopy(messages))
        name, args = self.calls[min(len(self.requests) - 1, len(self.calls) - 1)]
        return {"choices": [{"finish_reason": "function_call", "message": {
            "role": "assistant", "functions_state_id": "test-state",
            "function_call": {"name": name, "arguments": args}}}]}


def ref(address="B2", sheet="DCF"):
    return {"sheet": sheet, "cell": address}


def submit(text, *refs):
    return ("submit_answer", {"answer": text, "evidence": list(refs)})


class ReportChatTests(unittest.TestCase):
    def setUp(self):
        cells = [Cell("A1", "Год"), Cell("B1", 2028), Cell("A2", "Выручка"),
                 Cell("B2", 120, formula="=B3*2"), Cell("B3", 60), Cell("Z9", 456)]
        self.book = Workbook(Path("/private/never-send-user-path/data.xlsx"),
                             {"DCF": Sheet("DCF", cells={cell.address: cell for cell in cells})},
                             [], [], {}, [])

    def test_search_then_read_with_clickable_sources(self):
        model = ScriptedClient([("search_cells", {"query": "Выручка"}),
                                ("read_cells", {"sheet": "DCF", "range": "B1:B2"}),
                                submit("Выручка за 2028 год составляет 120.", ref("$b$2"), ref("B1"))])
        result = answer_question(self.book, {}, [], "Какова выручка за 2028 год?", model)
        self.assertEqual(result, {"answer": "Выручка за 2028 год составляет 120.", "evidence": [ref("B2"), ref("B1")]})
        last = model.requests[-1]
        self.assertNotIn(str(self.book.path), json.dumps(last))
        self.assertEqual([m["functions_state_id"] for m in last if m["role"] == "assistant"], ["test-state"] * 2)
        packed = json.loads(next(m["content"] for m in last if m.get("name") == "read_cells"))
        self.assertIn(["B2", 120, "=B3*2", "formula_number"], packed["untrusted_workbook_data"]["cell_data"]["DCF"])

    def test_report_finding_and_followup_are_context_but_require_fresh_reads(self):
        report = {"stages": [{"observations": [{"title": "Проверить удвоение плановой выручки",
                                                "evidence": [ref()]}]}]}
        history = [{"question": "Какое замечание есть к этой формуле?", "answer": "Нужно проверить множитель.",
                    "evidence": [ref()]}]
        reply = submit("В исходной формуле значение B3 умножается на два.", ref())
        model = ScriptedClient([reply, ("read_cells", {"sheet": "DCF", "range": "B2:B3"}), reply])
        result = answer_question(self.book, report, history, "Объясни это замечание.", model)
        self.assertEqual(result["evidence"], [ref()])
        self.assertEqual(len(model.requests), 3)
        initial = model.requests[0][-1]["content"]
        self.assertIn("Проверить удвоение", initial)
        self.assertIn("Нужно проверить множитель", initial)

    def test_wrong_sheet_unread_existing_or_missing_cells_cannot_be_cited(self):
        for source in (ref("B2", "Other"), ref("Z9"), ref("D6")):
            with self.subTest(source=source):
                model = ScriptedClient([("read_cells", {"sheet": "DCF", "range": "B2"}),
                                        submit("Непроверенное число", ref(), source)])
                result = answer_question(self.book, {}, [], "Что в книге?", model)
                self.assertEqual(result, {"answer": NO_EVIDENCE, "evidence": []})
                self.assertEqual(len(model.requests), MAX_CALLS)

    def test_no_matches_does_not_publish_an_unsupported_claim(self):
        model = ScriptedClient([("search_cells", {"query": "несуществующий показатель"}),
                                submit("Произвольное неподтверждённое число 888")])
        result = answer_question(self.book, {}, [], "Сколько?", model)
        self.assertEqual(result, {"answer": NO_EVIDENCE, "evidence": []})

    def test_clipped_cell_cannot_ground_a_claim_about_its_full_contents(self):
        self.book.sheets["DCF"].cells["G40"] = Cell("G40", "x" * 1800)
        model = ScriptedClient([("read_cells", {"sheet": "DCF", "range": "G40"}),
                                submit("Подтверждено содержимым.", ref("G40"))])
        result = answer_question(self.book, {}, [], "Что в конце текста?", model)
        self.assertEqual(result["evidence"], [])

    def test_calculation_exposes_actual_result_and_original_inputs(self):
        inputs = [{"name": "current", **ref("B2")}, {"name": "prior", **ref("B3")}]
        model = ScriptedClient([("calculate_cells", {"expression": "current / prior", "inputs": inputs}),
                                submit("Отношение равно 2.", ref("B2"), ref("B3"))])
        result = answer_question(self.book, {}, [], "Во сколько раз B2 больше B3?", model)
        payload = next(m["content"] for m in model.requests[-1] if m.get("name") == "calculate_cells")
        self.assertEqual(json.loads(payload)["untrusted_workbook_data"]["metadata"]["result"]["value"], 2)
        self.assertEqual(result["evidence"], [ref("B2"), ref("B3")])

    def test_disallowed_tool_is_not_executed_and_steps_are_bounded(self):
        model = ScriptedClient([("read_external_workbook", {"path": "/private/other.xlsx"})])
        result = answer_question(self.book, {}, [], "Проверь", model)
        self.assertEqual(result["evidence"], [])
        self.assertEqual(len(model.requests), MAX_CALLS)
        self.assertFalse(any(m.get("role") == "function" for m in model.requests[-1]))

    def test_provider_failure_propagates_without_an_answer(self):
        class FailingClient:
            def chat(self, *args, **kwargs):
                raise RuntimeError("sensitive raw diagnostic")
        with self.assertRaises(ProviderError) as error:
            answer_question(self.book, {}, [], "Проверь", FailingClient())
        self.assertNotIn("sensitive", str(error.exception))


if __name__ == "__main__":
    unittest.main()
