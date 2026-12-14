"""Check frozen external workbook versions and exact source coverage in a completed report.

The manifest is for evaluation only. It is never passed to the agent. Exact-match
coverage is deliberately conservative; financial reasoning requires human review.
"""

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from urllib.request import urlopen

from finmodel_audit.workbook import load_workbook

MANIFEST = Path(__file__).resolve().parents[1] / "tests/research_public/manifest.json"


# Numeric coverage is separate from reference coverage. A correctly cited input can
# support a different result in the same finding. Neither indicator scores causality.
NUMBER = re.compile(
    r"(?<![\w])(?P<number>[+−-]?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)*))"
    r"(?P<percent>\s*%)?(?!\w)"
)
BLANK = re.compile(
    r"пуст|незаполн|не\s+заполн|отсутств|нет\s+(?:данных|значения)|blank|empty|missing|not filled"
)


def stated_value(check, text):
    if "contains" in check:
        return check["contains"].casefold() in text
    expected = check["value"]
    if expected is None:
        return BLANK.search(text) is not None
    if isinstance(expected, str):
        return re.search(r"(?<![\w+-])" + re.escape(expected.casefold()) + r"(?![\w+-])", text) is not None
    for match in NUMBER.finditer(text):
        raw = "".join(match["number"].split()).replace("−", "-")
        if "," in raw and "." in raw:
            decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
            raw = raw.replace("." if decimal == "," else ",", "")
        try:
            value = float(raw.replace(",", "."))
        except ValueError:
            continue
        if match["percent"]:
            if not 0 < abs(expected) < 1:
                continue
            value /= 100
        # Allow rounding to two displayed decimals; percentage points use their
        # own scale. Whole-number controls must match to numeric precision.
        tolerance = 1e-9 if float(expected).is_integer() else 0.00005 if abs(expected) < 1 else 0.005
        if math.isclose(value, expected, rel_tol=1e-9, abs_tol=tolerance):
            return True
    return False


def grade_question(question, items, version):
    anchors = {(c["sheet"], c["cell"]) for c in question["checks"]}
    referenced, stated = set(), set()
    for item in items:
        refs = {
            (r["sheet"], r["cell"])
            for r in item.get("evidence", [])
            if r.get("source") == "main" and r.get("source_version") == version
        }
        text = " ".join(item.get(k) or "" for k in ("title", "detail", "impact")).casefold()
        if anchors <= refs and any(w.casefold() in text for w in question["words"]):
            referenced.add(item["finding_id"])
            if all(stated_value(c, text) for c in question["checks"]):
                stated.add(item["finding_id"])
    return {
        "check": question["label"],
        "referenced_findings": sorted(referenced),
        "findings_stating_source_values": sorted(stated),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Directory for public books")
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--report", type=Path, help="Grade a single saved JSON report")
    args = parser.parse_args()
    args.directory.mkdir(exist_ok=True, parents=True)
    cases = json.loads(MANIFEST.read_text())
    report = json.loads(args.report.read_text()) if args.report else None
    if report and report["source_sha256"] not in {case["sha256"] for case in cases.values()}:
        raise SystemExit("Report belongs to another workbook version")
    for name, case in cases.items():
        if report and report["source_sha256"] != case["sha256"]:
            continue
        path = args.directory / name
        if args.fetch and not path.exists():
            with urlopen(case["url"], timeout=60) as response:
                data = response.read(4_000_001)
            if hashlib.sha256(data).hexdigest() != case["sha256"]:
                raise SystemExit(f"{name}: upstream version changed")
            path.write_bytes(data)
        if hashlib.sha256(path.read_bytes()).hexdigest() != case["sha256"]:
            raise SystemExit(f"{name}: unexpected file version")
        book = load_workbook(path)
        items = [item for stage in report["stages"] for item in stage["observations"]] if report else []
        results = []
        for question in case["questions"]:
            for check in question["checks"]:
                sheet, cell = check["sheet"], check["cell"]
                saved = book.sheets[sheet].cells.get(cell)
                value = saved.value if saved else None
                matches = check["contains"] in str(value) if "contains" in check else value == check["value"]
                if not matches:
                    raise SystemExit(f"Reference mismatch in {name}: {sheet}!{cell}")
            if report:
                results.append(grade_question(question, items, case["sha256"]))
        print(
            json.dumps(
                {
                    "book": name,
                    "sheets": len(book.sheets),
                    "formula_cells": book.summary()["formula_cells"],
                    "reference_checks": len(case["questions"]),
                    "report_coverage": results,
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
