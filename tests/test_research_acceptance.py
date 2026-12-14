"""Keep held-out books, independent financial controls and scoring aligned."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from finmodel_audit.research_report import ResearchReport
from finmodel_audit.research_tools import ResearchTools
from finmodel_audit.workbook import load_workbook
from scripts.evaluate_research_report import (
    HERE,
    load_gold,
    matches,
    score,
    score_followup,
    verified_books,
)


class SyntheticAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gold = load_gold()

    def book(self, name):
        return load_workbook(HERE / "books" / name)

    def test_all_expected_inputs_are_frozen(self):
        verified_books(self.gold)
        for case in self.gold["cases"].values():
            books = {"main": self.book(case["workbook"])}
            if "attachment" in case:
                books["annex"] = self.book(case["attachment"])
            for check in case["checks"]:
                for group in check.get("anchors", []):
                    for ref in group:
                        alias, worksheet, address = ref.split("|")
                        self.assertIn(address, books[alias].sheets[worksheet].cells)
                if "target" in check:
                    sheet, cell, before, after, delta = check["target"]
                    actual = books["main"].sheets[sheet].cells[cell]
                    self.assertTrue(actual.formula)
                    self.assertAlmostEqual(actual.value, before)
                    self.assertAlmostEqual(after - before, delta)

    def test_independent_cash_bridge_and_controls(self):
        annex = self.book("Реестр расходных заявок.xlsx").sheets["Выгрузка"].cells
        flows = tuple(annex[f"D{row}"].value for row in (6, 7, 8))
        self.assertEqual(sum(flows), annex["D9"].value)
        for case, sheet, input_addr, debt_addr, close, start, received in (
            ("mixed", "Платёжный план", "C7", "C8", "C9", "C5", "C6"),
            ("clean", "Платёжный план", "C7", "C8", "C9", "C5", "C6"),
            ("relayout", "Резерв узла", "E11", "E12", "E13", "E9", "E10"),
        ):
            with self.subTest(case=case):
                cells = self.book(self.gold["cases"][case]["workbook"]).sheets[sheet].cells
                self.assertEqual(cells[input_addr].value, sum(flows[:2] if case == "clean" else flows))
                self.assertEqual(cells[debt_addr].value, flows[-1])
                independent = cells[start].value + cells[received].value - sum(flows)
                self.assertEqual(independent, 19)
                self.assertEqual(independent - cells[close].value, 0 if case == "clean" else 8)

    def test_independent_covenant_and_operating_reconciliations(self):
        credit = self.book("Соглашение К.xlsx").sheets
        contract = credit["Договор К"].cells
        test = credit["Проверка договора"].cells
        service = sum(contract[f"B{row}"].value for row in (5, 6, 7))
        self.assertEqual(test["B5"].value / service, 1.25)
        self.assertLess(1.25, test["B8"].value)
        self.assertGreater(test["B7"].value, test["B8"].value)
        month = self.book("Бюджет участка.xlsx").sheets["Календарь цеха"].cells
        end = month["B5"].value
        endings = []
        for col in "BCD":
            cash_in, contingent, paid, levy = (month[f"{col}{i}"].value for i in (6, 7, 8, 9))
            end += cash_in + contingent - paid - levy
            endings.append(end)
        self.assertEqual(endings, [19, 15, 6])
        self.assertEqual(end - month["D11"].value, 1)
        self.assertEqual(end - month["D7"].value, 0)

    def test_positive_grade_requires_matching_receipts_anchors_and_signed_effect(self):
        case = self.gold["cases"]["mixed"]
        versions = {
            role: self.gold["files"][case[key]] for role, key in (("main", "workbook"), ("annex", "attachment"))
        }

        def ref(role, sheet, cell):
            return {"source_version": versions[role], "source": role, "sheet": sheet, "cell": cell}

        effect = {
            "sheet": "Платёжный план",
            "cell": "C9",
            "before": 11,
            "after": 19,
            "delta": 8,
            "compare": "after",
            "checked_value": 19,
            "check_id": "vfy",
            "scenario_id": "whatif",
            "method": "Сверка с реестром.",
        }
        item = {
            "finding_id": "material",
            "section": "audit",
            "kind": "issue",
            "title": "Погашение учтено дважды.",
            "detail": "Реестр включает погашение долга.",
            "impact": "Остаток превышает минимум.",
            "measurement": effect,
            "evidence_ids": ["vfy", "whatif"],
            "artifact_ids": ["vfy", "whatif"],
            "evidence": [ref("main", "Платёжный план", a) for a in ("C7", "C9", "C10")]
            + [ref("annex", "Выгрузка", a) for a in ("A8", "D8")],
        }
        stages = [
            {"id": k, "summary": k, "observations": [item, {**item, "finding_id": k, "section": k}]}
            for k in ("audit", "assumptions", "quality", "business")
        ]
        report = {"stages": stages, "research": {"completion": "complete"}, "source_sha256": versions["main"]}
        self.assertTrue(score(self.gold, "mixed", report)["all_passed"])
        effect["delta"] = -8
        self.assertFalse(score(self.gold, "mixed", report)["checks"][2]["passed"])
        item["evidence"][-1]["source_version"] = versions["main"]
        self.assertFalse(score(self.gold, "mixed", report)["checks"][1]["passed"])
        with self.assertRaises(ValueError):
            score(self.gold, "relayout", report)
        report["source_sha256"] = self.gold["files"][self.gold["cases"]["relayout"]["workbook"]]
        self.assertFalse(score(self.gold, "relayout", report)["all_passed"])

    def test_empty_or_hedged_reports_never_pass_clean_or_missing_attachment(self):
        report = {"research": {"completion": "partial"}, "stages": []}
        for name in ("clean", "without_attachment"):
            report["source_sha256"] = self.gold["files"][self.gold["cases"][name]["workbook"]]
            result = score(self.gold, name, report)
            self.assertFalse(result["all_passed"])
            self.assertEqual(result["passed"], 1)

    def test_wrong_role_cannot_receive_credit_for_the_unverified_receipt(self):
        criterion = self.gold["cases"]["operating"]["checks"][2]
        self.assertFalse(matches({"kind": "issue", "title": "Поступление", "evidence": []}, criterion, {}))

    def test_followup_checks_workbook_version_cell_and_meaning(self):
        version = self.gold["files"][self.gold["cases"]["mixed"]["workbook"]]
        reply = {
            "answer": "На пятый рабочий день следующего месяца.",
            "previous_revision": 1,
            "report_revision": 1,
            "evidence": [{"source_version": version, "sheet": "Контакты", "cell": "B4"}],
        }
        journal = {"answers": {"q": reply}, "revisions": [{"source_sha256": version, "stages": []}]}
        result = score_followup(self.gold, "mixed", journal, "q")
        self.assertTrue(result["passed"])
        self.assertFalse(result["cited_in_previous_report"])
        reply["answer"] = "На 15-й рабочий день следующего месяца."
        self.assertFalse(score_followup(self.gold, "mixed", journal, "q")["passed"])
        reply["answer"] = "На 5-й рабочий день следующего месяца."
        self.assertTrue(score_followup(self.gold, "mixed", journal, "q")["passed"])
        reply["evidence"][0]["cell"] = "B5"
        self.assertFalse(score_followup(self.gold, "mixed", journal, "q")["passed"])

    @unittest.skipUnless(
        os.environ.get("RUN_REAL_RESEARCH_SANDBOX") == "1", "requires the Compose sandbox socket"
    )
    def test_real_mixed_workbook_scenario_independent_bridge_and_publication(self):
        case = self.gold["cases"]["mixed"]
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            tools = ResearchTools(
                HERE / "books" / case["workbook"],
                state,
                attachments={"реестр": HERE / "books" / case["attachment"]},
            )
            primary = "Платёжный план"

            def cell(source, sheet, address):
                result = tools.call("read_range", {"sheet": sheet, "source": source, "range": address})
                return result["cells"][0]["id"]

            period = cell("main", primary, "C3")
            unit = cell("main", primary, "C4")
            debt = cell("реестр", "Выгрузка", "A8")
            payments = cell("main", primary, "C7")
            threshold = cell("main", primary, "C10")
            inputs = [
                {"source": source, "sheet": sheet, "cell": addr, "name": key}
                for source, sheet, addr, key in [
                    ("main", primary, "C5", "opening"),
                    ("main", primary, "C6", "incoming"),
                    ("реестр", "Выгрузка", "D6", "suppliers"),
                    ("реестр", "Выгрузка", "D7", "payroll"),
                    ("реестр", "Выгрузка", "D8", "principal"),
                ]
            ]
            script = tools.call(
                "python_check",
                {
                    "name": "Кассовая сверка",
                    "description": "Остаток по отдельным выплатам.",
                    "code": "def check(values, params):\n    return values['opening'] + values['incoming'] - values['suppliers'] - values['payroll'] - values['principal']",
                    "inputs": inputs,
                    "control_json": json.dumps(
                        {
                            "values": {
                                "opening": 0,
                                "incoming": 10,
                                "suppliers": 1,
                                "payroll": 2,
                                "principal": 3,
                            },
                            "expected": 4,
                        }
                    ),
                },
            )
            self.assertEqual((script.get("complete"), script.get("result")), (True, 19), script)
            trial = tools.call(
                "scenario",
                {
                    "changes": [{"sheet": primary, "cell": "C7", "value": "31"}],
                    "targets": [{"sheet": primary, "cell": "C9"}],
                },
            )
            self.assertTrue(trial.get("complete"), trial)
            contract = ResearchReport(state, tools.version, tools.lookup)
            refs = [trial["id"], script["id"], period, unit, debt, payments, threshold]
            result = contract.record_finding(
                "audit",
                "issue",
                "Погашение учтено дважды.",
                "Реестр включает погашение по договору, которое вычитается отдельно.",
                "Исправление меняет решение о соблюдении минимума.",
                refs,
                period="III квартал 2028",
                unit="млн руб.",
                basis="forecast",
                measurement={
                    "scenario_id": trial["id"],
                    "check_id": script["id"],
                    "compare": "after",
                    "method": "Сверка остатка с суммой платежей реестра.",
                    "sheet": primary,
                    "cell": "C9",
                },
            )
            self.assertEqual(result["status"], "recorded", result)
            issue = result["finding_id"]
            sections = [
                {"section": "audit", "summary": "Платёж по договору учтён дважды.", "finding_ids": [issue]}
            ]
            for section, head in (
                ("assumptions", "Состав платежей подтверждён реестром."),
                ("quality", "Кассовый итог требует поправки на состав платежей."),
                ("business", "После устранения повторного вычета минимум соблюдается."),
            ):
                result = contract.record_finding(
                    section, "fact", head, head, "Уточняет запас ликвидности.", refs
                )
                self.assertEqual(result["status"], "recorded", result)
                sections.append(
                    {"section": section, "summary": head, "finding_ids": [result["finding_id"], issue]}
                )
            receipt = contract.publish_report(
                "Проверка квартального остатка относительно минимального запаса.", sections
            )
            self.assertEqual(receipt["status"], "published", receipt)
            result = score(self.gold, "mixed", contract.load_report())
            self.assertTrue(result["all_passed"], result)


if __name__ == "__main__":
    unittest.main()
