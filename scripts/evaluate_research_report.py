"""Score a saved autonomous report against independent synthetic cases (never feed gold to the model)."""

import argparse
import hashlib
import json
import math
import re
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "tests/research_cases"
SECTIONS = ["audit", "assumptions", "quality", "business"]


def load_gold():
    return json.loads((HERE / "gold.json").read_text(encoding="utf-8"))


def verified_books(gold):
    for filename, expected in gold["files"].items():
        if hashlib.sha256((HERE / "books" / filename).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Версия учебной книги отличается от зафиксированной: {filename}")


def close(left, right):
    return type(left) in (float, int) and math.isclose(left, right, rel_tol=1e-7, abs_tol=1e-8)


def measure_matches(item, expected, sources):
    m = item.get("measurement") or {}
    sheet, cell, before, after, delta = expected
    receipt_ids = set(item.get("artifact_ids", []))
    scenario, check = m.get("scenario_id"), m.get("check_id")
    return bool(
        (m.get("sheet"), m.get("cell")) == (sheet, cell)
        and (sources["main"], sheet, cell) in refs(item)
        and scenario
        and check
        and scenario != check
        and scenario in receipt_ids
        and check in item.get("evidence_ids", [])
        and m.get("method")
        and m.get("compare") in ("delta", "after")
        and close(m.get("checked_value"), delta if m.get("compare") == "delta" else after)
        and all(close(m.get(k), v) for k, v in (("before", before), ("after", after), ("delta", delta)))
    )


def refs(item):
    return {(p.get("source_version"), p.get("sheet"), p.get("cell")) for p in item.get("evidence", [])}


def matches(item, criterion, versions):
    if criterion.get("kinds") and item.get("kind") not in criterion["kinds"]:
        return False
    content = " ".join(str(item.get(k) or "") for k in ("title", "detail", "impact", "limitation")).casefold()
    if not all(any(word.casefold() in content for word in group) for group in criterion.get("words", [])):
        return False
    if criterion.get("numbers"):
        raw = re.findall(r"(?<![\w$])[-−+]?\d+(?:[.,]\d+)?(?!\d)", content)
        numbers = [float(s.replace(",", ".").replace("−", "-")) for s in raw]
        if not all(any(close(n, expected) for n in numbers) for expected in criterion["numbers"]):
            return False
    cited = refs(item)
    for group in criterion.get("anchors", []):
        options = [ref.split("|") for ref in group]
        if not any((versions.get(source), sheet, cell) in cited for source, sheet, cell in options):
            return False
    return "target" not in criterion or measure_matches(item, criterion["target"], versions)


def score(gold, case_name, report):
    case = gold["cases"][case_name]
    versions = {"main": gold["files"][case["workbook"]]}
    if case.get("attachment"):
        versions["annex"] = gold["files"][case["attachment"]]
    if report.get("source_sha256") != versions["main"]:
        raise ValueError("Отчёт относится к другой книге или версии.")
    stages = report.get("stages", [])
    findings = {
        o["finding_id"]: o for stage in stages for o in stage.get("observations", []) if o.get("finding_id")
    }
    checks = []
    headings = [s.get("id") for s in stages]
    sections_distinct = len({(s.get("summary") or "").casefold().strip() for s in stages}) == 4
    is_complete = report.get("research", {}).get("completion") == "complete"
    checks.append(
        {
            "name": "Завершённая публикация с четырьмя отдельными ответами",
            "passed": is_complete
            and headings == SECTIONS
            and sections_distinct
            and all(
                s.get("summary") and any(i.get("section") == s["id"] for i in s.get("observations", []))
                for s in stages
            ),
        }
    )
    for criterion in case["checks"]:
        forbidden = criterion.get("forbid_kinds")
        if forbidden:
            ids = [identifier for identifier, o in findings.items() if o.get("kind") in forbidden]
            checks.append({"name": criterion["name"], "passed": not ids, "unexpected_ids": ids})
        else:
            ids = [identifier for identifier, o in findings.items() if matches(o, criterion, versions)]
            checks.append({"name": criterion["name"], "passed": bool(ids), "matched_ids": ids})
    return {
        "case": case_name,
        "workbook": case["workbook"],
        "attachment": case.get("attachment"),
        "checks": checks,
        "passed": sum(c["passed"] for c in checks),
        "total": len(checks),
        "all_passed": all(c["passed"] for c in checks),
        "manual_review": "Проверьте по эталону смысл объяснения причин, условия сценариев, направление решения "
        "и фактическую независимость способа сверки.",
    }


def score_followup(gold, case_name, journal, request_id):
    case = gold["cases"][case_name]
    if not case.get("followup") or "revisions" not in journal:
        raise ValueError("Для этого случая нужен эталон чата и журнал редакций research-publication.json.")
    expected = case["followup"]
    previous = journal.get("answers", {}).get(request_id) or {}
    rev = previous.get("previous_revision")
    if type(rev) is not int or not 1 <= rev <= len(journal["revisions"]):
        return {"question": expected["question"], "passed": False, "error": "Сохранённый ответ отсутствует."}
    before = journal["revisions"][rev - 1]
    version = gold["files"][case["workbook"]]
    point = (version, expected["sheet"], expected["cell"])
    in_report = any(point in refs(o) for s in before["stages"] for o in s["observations"])
    answer = previous.get("answer", "").casefold()
    return {
        "question": expected["question"],
        "passed": before.get("source_sha256") == version
        and point in refs(previous)
        and all(
            any(
                re.search(r"(?<![\d.,])" + word + r"(?!\d|[.,]\d)", answer)
                if word.isdecimal() else word in answer
                for word in group
            ) for group in expected["words"]
        ),
        "cited_in_previous_report": in_report,
        "previous_revision": rev,
        "report_revision": previous.get("report_revision"),
        "anchor": f"{expected['sheet']}!{expected['cell']}",
    }


def main():
    gold = load_gold()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, choices=list(gold["cases"]))
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--chat-request", help="ID дополнительного вопроса в журнале редакций задачи")
    args = parser.parse_args()
    verified_books(gold)
    journal = json.loads(args.report.read_text(encoding="utf-8"))
    report = journal["revisions"][-1] if "revisions" in journal else journal
    result = score(gold, args.case, report)
    if args.chat_request:
        chat = score_followup(gold, args.case, journal, args.chat_request)
        result["followup"] = chat
        result["all_passed"] = result["all_passed"] and chat["passed"]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
