"""Public source coverage and explicit answer values are independent checks."""

import json
import unittest

from scripts.evaluate_public_research import MANIFEST, grade_question


class PublicGradingTests(unittest.TestCase):
    cases = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def grade(self, book, index, text):
        case = self.cases[book]
        question = case["questions"][index]
        item = {
            "finding_id": "f",
            "title": text,
            "evidence": [
                {"source": "main", "source_version": case["sha256"], "sheet": c["sheet"], "cell": c["cell"]}
                for c in question["checks"]
            ],
        }
        result = grade_question(question, [item], case["sha256"])
        return result["referenced_findings"], result["findings_stating_source_values"]

    def test_dcf_output_citations_do_not_convert_a_share_price_into_operating_asset_value(self):
        self.assertEqual(self.grade("fcffsimpleginzu.xlsx", 0, "Стоимость акции 7,19"), (["f"], []))
        self.assertEqual(self.grade("fcffsimpleginzu.xlsx", 0, "Стоимость активов 37 517,53"), (["f"], ["f"]))
        self.assertEqual(self.grade("fcffsimpleginzu.xlsx", 2, "Упоминается Amazon"), (["f"], []))
        self.assertEqual(
            self.grade("fcffsimpleginzu.xlsx", 2, "Компания Almarai, в описании Amazon"), (["f"], ["f"])
        )

    def test_rate_and_percentage_points_have_different_scales(self):
        self.assertEqual(self.grade("ratings.xlsx", 2, "Ставка 0,0378%"), (["f"], []))
        self.assertEqual(self.grade("ratings.xlsx", 2, "Ставка 3,78 %"), (["f"], ["f"]))
        self.assertEqual(self.grade("ratings.xlsx", 2, "Ставка 0,0378"), (["f"], ["f"]))

    def test_filled_and_blank_do_not_both_receive_value_credit(self):
        self.assertEqual(self.grade("cash-flow-statement.xlsx", 0, "Строка заполнена"), (["f"], []))
        self.assertEqual(self.grade("cash-flow-statement.xlsx", 0, "Строка не заполнена"), (["f"], ["f"]))
