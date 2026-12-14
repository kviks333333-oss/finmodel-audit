"""A bounded digest of observed evidence for the analyst's final model-authored answer."""

from __future__ import annotations

import json
import re
from collections import defaultdict

from deepagents.backends.utils import file_data_to_string
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from openpyxl.styles.numbers import is_date_format

from .publication_repair import map_reference_fields
from .references import normalize_cell
from .workbook import _address_parts


def _compact(value, limit):
    if isinstance(value, str):
        return (
            value
            if len(value) <= limit
            else {"excerpt": value[:limit], "truncated": True}
        )
    text = json.dumps(value, ensure_ascii=False)
    return value if len(text) <= limit else {"excerpt": text[:limit], "truncated": True}


def _decision_receipt(record):
    if record["kind"] == "decision":
        return {key: record[key] for key in ("objective", "sheet", "data_range", "scope", "status",
                                             "statement", "winner", "runner_up", "selector_id", "context_ids",
                                             "gap", "gap_unit", "runner_up_tied", "limitations") if key in record}
    if record["kind"] == "path":
        path = record["path"]
        nodes = []
        for point in path["nodes"]:
            node = {k: _compact(point[k], 190) for k in ("sheet", "cell", "value", "formula", "number_format") if k in point}
            node["labels"] = [[l["cell"], _compact(l["value"], 70)] for l in point.get("nearby_labels", ())]
            nodes.append(node)
        return {"nodes": nodes, "input_to_formula_edges": path["edges"], "anchor_index": 0,
                "coverage": path["coverage"], "reconciliation": path["reconciliation"]}
    if record["kind"] == "scope_check":
        result = record["result"]
        samples = {}
        for q, matches in result["matches"].items():
            samples[q] = [{"sheet": m["label"]["sheet"], "cell": m["label"]["cell"],
                           "text": _compact(m["label"]["value"], 120),
                           "connected_inputs": [[v["cell"], v["value"]] for v in m["adjacent_values"]
                                                if v.get("observed_as_precedent")]} for m in matches]
        return {k: result[k] for k in ("outcome", "statement", "counts", "scope", "target")} | {"samples": samples}
    return {}


def _position(record):
    column, row = _address_parts(record["cell"])
    return row, column


def _date_cell(record):
    return (
        record.get("data_type") == "d"
        or (
            isinstance(record.get("value"), (int, float))
            and is_date_format(record.get("number_format") or "")
        )
        or (
            isinstance(record.get("value"), str)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T.*)?", record["value"])
        )
    )


def _sheet_rows(cells):
    rows = defaultdict(list)
    for record in sorted(cells, key=_position):
        rows[_position(record)[0]].append(record)

    def quality(row):
        return (
            any(r.get("formula") for r in row),
            any(isinstance(r.get("value"), str) for r in row)
            and any(isinstance(r.get("value"), (float, int)) for r in row),
        )

    first, *rest = rows.values()
    for row in [first, *sorted(rest, key=quality, reverse=True)]:
        # Keep row context: a label, a formula, the first and last numeric values, plus a few neighbours.
        ordered = [
            row[0],
            next((r for r in row if isinstance(r.get("value"), str)), row[0]),
            next((r for r in row if r.get("formula")), row[-1]),
            next((r for r in row if isinstance(r.get("value"), (int, float))), row[0]),
            row[-1],
            *row,
        ]
        yield sorted(list({r["id"]: r for r in ordered}.values())[:6], key=_position)


def _research_choices(messages, ledger):
    """Match the investigator's explicit choices to cell IDs actually returned by inspection tools."""
    inspected = set()
    calls = []
    intersection_receipts = {}
    for message in messages:
        if isinstance(message, HumanMessage) and (message.id or "").startswith("research:"):
            calls.clear()
        elif isinstance(message, AIMessage):
            calls.extend(message.tool_calls)
        elif isinstance(message, ToolMessage) and message.name in {
            "read_range", "search", "trace", "inspect_value_context", "locate_table_labels", "read_intersections", "inspect_answer_context", "inspect_calculation_path", "inspect_decision_table", "inspect_claim_scope"
        }:
            try:
                page = json.loads(message.content)
            except (TypeError, ValueError):
                continue
            if not isinstance(page, dict):
                continue
            rows = [*page.get("rows", []), *page.get("sparse_page_context", {}).get("preview_rows", [])]
            cells = [*page.get("cells", []), *page.get("read_cells", []), *page.get("nodes", [])]
            if message.name == "inspect_decision_table":
                cells.extend(item for item in [page.get("selector"), page.get("axis_header"),
                             *page.get("metric_headers", [])] if isinstance(item, dict))
            for row in rows:
                cells.extend(row.get("cells", []))
                if isinstance(row.get("axis_value"), dict):
                    cells.append(row["axis_value"])
            for group in page.get("values", []):
                if isinstance(group, dict) and isinstance(group.get("value_id"), str):
                    inspected.add(group["value_id"])
                    cells.extend(group.get("labels", []))
            for group in page.get("intersections", []):
                found = [group[k] for k in ("value", "row_heading", "column_heading") if k in group]
                cells.extend(found)
                intersection_receipts.setdefault(message.tool_call_id, []).extend(c["id"] for c in found)
                for alternative in group.get("alternatives", []):
                    cells.extend(alternative[k] for k in ("value", "row_heading", "column_heading") if k in alternative)
            inspected.update(cell["id"] for cell in cells if "id" in cell)

    by_address = {
        (r.get("source", "main"), r["sheet"], r["cell"]): r["id"]
        for r in ledger.values() if r["kind"] == "cell" and r.get("present")
    }
    choices, not_inspected = {}, set()
    for call in reversed(calls):
        name, args = call["name"], call["args"]
        if name in {"record_cell_value", "record_cell_values"}:
            selections = [args] if name == "record_cell_value" else args.get("values")
            ids = []
            for selection in selections if isinstance(selections, list) else []:
                if isinstance(selection, dict) and isinstance(selection.get("label_ids"), list):
                    ids.extend([selection.get("value_id"), *selection["label_ids"]])
        elif name == "record_finding":
            ids = args.get("evidence_ids")
            if not isinstance(ids, list):
                continue
        elif name == "read_intersections":
            ids = intersection_receipts.get(call.get("id"), [])
        elif name in {"python_check", "repeat_check", "trace", "inspect_calculation_path"}:
            inputs = [args] if name in {"trace", "inspect_calculation_path"} else args.get("inputs")
            if not isinstance(inputs, list):
                continue
            ids = []
            for item in inputs:
                if not isinstance(item, dict):
                    continue
                source, sheet = item.get("source", args.get("source", "main")), item.get("sheet")
                if not isinstance(source, str) or not isinstance(sheet, str):
                    continue
                try:
                    address = normalize_cell(item.get("cell"))
                except ValueError:
                    continue
                ids.append(by_address.get((source, sheet, address)))
        else:
            continue
        for identifier in ids:
            record = ledger.get(identifier) if isinstance(identifier, str) else None
            if not record or record["kind"] != "cell" or not record.get("present"):
                continue
            if identifier not in inspected:
                # Resolving arguments to a failed check can create private cell records.
                not_inspected.add(identifier)
            elif len(choices) < 12:
                choices.setdefault(identifier, name)
    return choices, inspected, not_inspected


def observed_year_axes(goal, ledger, inspected):
    """Only contiguous year headers containing the requested period qualify as a time axis."""
    wanted = set(re.findall(r"\b(?:19|20|21)\d{2}\b", goal or ""))
    if len(wanted) != 1:
        return {}
    requested = int(next(iter(wanted)))
    groups = defaultdict(dict)
    for identifier in inspected:
        row = ledger.get(identifier)
        if (
            not row
            or row.get("kind") != "cell"
            or not row.get("complete")
            or not row.get("present")
            or row.get("data_type") in {"e", "d", "b"}
            or row.get("number_format") not in (None, "", "General", "0", "@")
        ):
            continue
        value = str(row.get("value", "")).strip()
        if re.fullmatch(r"(?:19|20|21)\d{2}", value):
            sheet = (row["source"], row["source_version"], row["sheet"])
            groups[sheet][_address_parts(row["cell"])] = (identifier, int(value))
    by_axis = defaultdict(list)
    for sheet, headers in groups.items():
        for (x, y), (_, year) in headers.items():
            if year != requested:
                continue
            for dx, dy in ((1, 0), (0, 1)):
                for sign in (-1, 1):
                    neighbor = headers.get((x + dx * sign, y + dy * sign))
                    if not neighbor or abs(neighbor[1] - year) != 1:
                        continue
                    step = neighbor[1] - year
                    n = 0
                    while (ref := headers.get((x + dx * sign * n, y + dy * sign * n))) and ref[
                        1
                    ] == year + step * n:
                        axis = x + sign * n if dx else y + sign * n
                        item = (y if dx else x, ref)
                        key = (*sheet, dx, axis)
                        if item not in by_axis[key]:
                            by_axis[key].append(item)
                        n += 1
    return dict(by_axis)


class PublicationContext:
    def __init__(self, tools, report, mode, goal, history, catalog=()):
        self.tools, self.report, self.mode, self.goal, self.history = (
            tools,
            report,
            mode,
            goal,
            history,
        )
        self.cached = None
        self.messages = ()
        self.working = {}
        self.catalog = catalog
        self.uninspected = {
            item["source"] for item in catalog if item["source"] != "main"
        }
        self.seen_records = set()
        self.history.db.execute(
            "CREATE TABLE IF NOT EXISTS proposed_sections (turn TEXT PRIMARY KEY, sections TEXT)"
        )
        self.history.db.commit()

    def update_working_memory(self, state):
        self.messages = state.get("messages", ())
        if self.messages and isinstance(self.messages[-1], ToolMessage) and self.messages[-1].name in {
            "read_range", "search", "trace", "inspect_value_context", "locate_table_labels", "read_intersections", "inspect_answer_context", "inspect_calculation_path", "inspect_decision_table", "inspect_claim_scope",
            "python_check", "repeat_check", "scenario",
            "record_finding", "record_cell_value", "record_cell_values", "publish_report"
        }:
            self.cached = None
        todos = state.get("todos", [])
        self.working = {
            "todos": [
                {"content": str(item["content"])[:500], "status": item["status"]}
                for item in todos[:16]
            ],
            "omitted_todos": max(0, len(todos) - 16),
        }
        if self.uninspected:
            # A tool can inspect several sources in a single call. Only actual cell receipts count.
            for path in (self.tools.state / "source_records").glob("cell_*.json"):
                if path.stem in self.seen_records:
                    continue
                self.seen_records.add(path.stem)
                cell = self.tools.lookup(path.stem)
                if cell and (cell.get("value") is not None or cell.get("formula")):
                    self.uninspected.discard(cell["source"])
            self.working["attachments_without_populated_cell_reads"] = sorted(
                self.uninspected
            )
        note = state.get("files", {}).get("/research-notes.md")
        if note is not None:
            text = file_data_to_string(note)
            self.working["research_notes"] = (
                {"text": text}
                if len(text) <= 4000
                else {"start": text[:1600], "end": text[-2400:], "truncated": True}
            )

    def material(self):
        if self.cached:
            return self.cached
        ledger = self.tools.ledger()
        if not ledger:
            return None
        choices, inspected, not_inspected = _research_choices(self.messages, ledger)
        if self.mode == "audit" and hasattr(self.report, "year_axes"):
            self.report.year_axes = observed_year_axes(self.goal, ledger, inspected)
        excluded = self.report.excluded_comparisons() if any(
            r["kind"] == "decision" for r in ledger.values()) else set()
        sheets = defaultdict(list)
        calculations = []
        for r in ledger.values():
            if r["kind"] == "cell":
                if r["id"] not in not_inspected and r.get("present") and (
                    r.get("value") is not None or r.get("formula")
                ):
                    sheets[r.get("source", "main"), r["sheet"]].append(r)
            elif r["id"] not in excluded:
                calculations.append(r)

        observed = {
            (src, sheet, *_position(record)): record
            for (src, sheet), records in sheets.items()
            for record in records
        }
        selected, neighbours = {}, {}

        def select(record, limit=84):
            context = {}
            if record.get("formula") or type(record.get("value")) in (float, int):
                row, column = _position(record)
                sheet = (record.get("source", "main"), record["sheet"])
                left = observed.get((*sheet, row, column - 1))
                if (
                    left
                    and isinstance(left.get("value"), str)
                    and left["value"].strip()
                ):
                    context["left_text"] = left
                above = observed.get((*sheet, row - 1, column))
                if above and _date_cell(above):
                    context["date_above"] = above
            if limit < 84 or record["id"] in choices:
                context = {key: cell for key, cell in context.items() if cell["id"] in inspected}
            group = {r["id"]: r for r in (record, *context.values())}
            if len(selected) + len(group.keys() - selected.keys()) <= limit:
                selected.update(group)
                neighbours[record["id"]] = context

        focused = [ledger[key] for key in choices]
        selected.update((r["id"], r) for r in focused)
        nearby = []
        for record in focused:
            select(record, limit=28)
            row, column = _position(record)
            sheet = (record.get("source", "main"), record["sheet"])
            peers = sorted(
                (r for r in sheets[sheet] if r["id"] in inspected
                 and r["id"] != record["id"] and _position(r)[0] == row),
                key=lambda r: abs(_position(r)[1] - column),
            )
            label = next((r for r in peers if isinstance(r.get("value"), str)), None)
            nearby.append(([label] if label else []) + [r for r in peers if r is not label][:2])
        for index in range(3):
            for peers in nearby:
                if index < len(peers):
                    select(peers[index], limit=28)

        for read in self.history.recent():
            if read["id"] in ledger:
                select(ledger[read["id"]])
        queues = [_sheet_rows(cells) for _, cells in sorted(sheets.items())]
        while len(selected) < 84 and queues:
            pending = []
            for stream in queues:
                group = next(stream, None)
                if not group:
                    continue
                for cell in group:
                    select(cell)
                pending.append(stream)
                if len(selected) >= 84:
                    break
            queues = pending

        ordered = sorted(
            selected.values(),
            key=lambda r: (r.get("source", "main"), r["sheet"], *_position(r)),
        )
        refs = {r["id"]: f"e{i}" for i, r in enumerate(ordered, 1)}
        aliases = {ref: key for key, ref in refs.items()}
        sheet_views = defaultdict(list)
        for r in ordered:
            item = {
                "ref": refs[r["id"]],
                "cell": r["cell"],
                "value": _compact(r.get("value"), 180),
            }
            if r["id"] in choices:
                item["selected_by"] = choices[r["id"]]
            for relation, adjacent in neighbours.get(r["id"], {}).items():
                item[relation] = {
                    "ref": refs[adjacent["id"]],
                    "cell": adjacent["cell"],
                    "value": _compact(adjacent["value"], 180),
                }
            if r.get("formula"):
                item["formula"] = _compact(r["formula"], 190)
            if r.get("number_format") and r["number_format"] != "General":
                item["format"] = _compact(r["number_format"], 100)
            sheet_views[r.get("source", "main"), r["sheet"]].append(item)

        artifacts = []
        # Preserve space for each kind of evidence even during a long investigation.
        ordered_checks = sorted(calculations, key=lambda x: x["id"])
        comparisons = sorted((r for r in ordered_checks if r["kind"] == "decision"),
                             key=lambda r: not r["complete"])
        decision = [r for r in ordered_checks if r["kind"] in ("path", "scope_check")]
        # A long trail of generic calculations must not evict both sides of an impact check.
        others = [r for r in ordered_checks if r["kind"] not in ("path", "scope_check", "decision")]
        def priority(r):
            return (r["kind"] not in ("scenario", "script"), not r.get("complete"))
        others.sort(key=priority)
        if any(r["kind"] == "scenario" and r.get("complete") for r in others):
            first = [next((r for r in others if r["kind"] == k and r.get("complete")), None)
                     for k in ("scenario", "script")]
            others = [r for r in first if r] + [r for r in others if r not in first]
        ordered_checks = comparisons[:3] + decision[:4] + others + comparisons[3:] + decision[4:]
        for i, r in enumerate(ordered_checks[:12], 1):
            ref = f"a{i}"
            aliases[ref] = r["id"]
            artifacts.append(
                {
                    "ref": ref,
                    "kind": r["kind"],
                    "complete": r.get("complete"),
                    **_decision_receipt(r),
                    **{
                        k: _compact(r[k], 680)
                        for k in ("name", "result", "changes", "limitations")
                        if k in r
                    },
                }
            )
        if not sheet_views and not artifacts:
            return None
        findings = []
        for i, row in enumerate(self.report.list_findings()["findings"], 1):
            ref = f"f{i}"
            aliases[ref] = row["finding_id"]
            findings.append(
                {"ref": ref, **{k: row[k] for k in ("section", "kind", "title")}}
            )
        prior = self.report.load_report() if self.mode == "chat" else None
        known = {value: key for key, value in aliases.items()}
        previous = (
            [
                {
                    "section": s["id"],
                    "summary": s["summary"],
                    "finding_ids": [
                        known[o["finding_id"]]
                        for o in s["observations"]
                        if o["finding_id"] in known
                    ],
                }
                for s in prior["stages"]
            ]
            if prior
            else []
        )
        data = {
            "goal": _compact(
                self.goal or "Аудит финансовой модели по её назначению.", 2000
            ),
            "source_coverage": [
                {
                    **entry,
                    "populated_cells_read": sum(
                        len(cells)
                        for (source, _), cells in sheets.items()
                        if source == entry["source"]
                    ),
                }
                for entry in self.catalog
            ],
            "inspected_cells": [
                {"source": src, "sheet": sheet, "cells": cells}
                for (src, sheet), cells in sheet_views.items()
            ],
            "observed_calculations": artifacts,
            "registered_findings": findings,
            "previous_sections": previous,
            "coverage": {
                "available_cell_records": sum(map(len, sheets.values())),
                "shown": len(selected),
                "available_calculations": len(calculations),
            },
        }
        if choices:
            data["selection_note"] = (
                "selected_by отмечает прочитанную ячейку, которую ты выбрал в аргументах инструмента. "
                "Успех проверки или принятие вывода требует отдельного подтверждения."
            )
        self.cached = (data, aliases)
        return self.cached

    def resolve_publication_items(self, draft, aliases):
        """Keep invalid citations addressable by item when a sibling references an unknown handle."""
        if not isinstance(draft.get("sections"), list):
            return self.expand(draft, aliases), []
        result = {k: self.expand(v, aliases) for k, v in draft.items() if k != "sections"}
        result["sections"], failures = [], []
        for section in draft["sections"]:
            if not isinstance(section, dict) or not isinstance(section.get("findings"), list):
                result["sections"].append(self.expand(section, aliases))
                continue
            header = self.expand({k: v for k, v in section.items() if k != "findings"}, aliases)
            items = []
            for index, item in enumerate(section["findings"]):
                try:
                    items.append(self.expand(item, aliases))
                except (ValueError, TypeError) as exc:
                    items.append(item)
                    failures.append({"section": section.get("section"), "index": index, "code": "source_evidence",
                                     "reason": str(exc)[:350]})
            result["sections"].append({**header, "findings": items})
        return result, failures

    def remember_candidate(self, sections, aliases):
        """Keep only model-authored candidates; the partial report still validates each one."""
        if self.mode != "audit" or not isinstance(sections, list):
            return
        candidates = []
        for section in sections:
            if not isinstance(section, dict) or section.get("section") not in (
                "audit",
                "assumptions",
                "quality",
                "business",
            ):
                continue
            findings = section.get("findings")
            if not isinstance(findings, list) or not findings:
                continue
            resolved = []
            for finding in findings:
                try:
                    resolved.append(self.expand(finding, aliases))
                except (TypeError, ValueError):
                    # Keep the invalid record for explicit rejection by salvage_partial.
                    resolved.append(finding)
            candidates.append({"section": section["section"], "findings": resolved})
        if candidates:
            self.history.db.execute(
                "INSERT OR REPLACE INTO proposed_sections(turn,sections) VALUES(?,?)",
                (
                    self.history.turn,
                    json.dumps(candidates, ensure_ascii=False, allow_nan=False),
                ),
            )
            self.history.db.commit()
        return candidates

    def pending_sections(self):
        row = self.history.db.execute(
            "SELECT sections FROM proposed_sections WHERE turn=?", (self.history.turn,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def expected_shape(name):
        if name == "answer_followup":
            return {
                "answer": "<ответ на вопрос>",
                "evidence_ids": ["<ref подтверждающей записи>"],
                "limitation": "<конкретная граница проверки, если она есть>",
            }
        sections = []
        for section, kind in (
            ("audit", "fact"),
            ("assumptions", "assumption"),
            ("quality", "limitation"),
            ("business", "fact"),
        ):
            finding = {
                "kind": kind,
                "title": "<тезис>",
                "detail": "<что установлено>",
                "decision_relevance": "<почему это важно>",
                "evidence_ids": ["<ref из материалов>"],
            }
            if kind == "limitation":
                finding.update(limitation="<как восполнить пробел>", evidence_ids=[])
            else:
                finding.update(
                    period="<период или не установлен>",
                    unit="<единица или не указана>",
                    basis="unknown",
                )
            sections.append(
                {
                    "section": section,
                    "summary": "<собственное краткое резюме этого раздела>",
                    "findings": ([{"value_id": "<ref числовой ячейки>", "label_ids": ["<ref подписи>"]}]
                                 if section == "business" else [finding]),
                }
            )
        return {"purpose": "", "sections": sections}

    @staticmethod
    def normalize_sections(arguments):
        # {"audit":"...", "findings":[...]} expresses both canonical fields verbatim.
        # A missing summary, multiple names, or conflicting canonical field stays invalid.
        names = {"audit", "assumptions", "quality", "business"}
        result = dict(arguments)
        for key in ("sections", "revised_sections"):
            items = arguments.get(key)
            if not isinstance(items, list):
                continue
            result[key] = []
            for item in items:
                sections = names.intersection(item) if isinstance(item, dict) else set()
                if (
                    len(sections) == 1
                    and "section" not in item
                    and "summary" not in item
                ):
                    section = next(iter(sections))
                    if isinstance(item[section], str):
                        item = dict(item)
                        item["section"] = section
                        item["summary"] = item.pop(section)
                result[key].append(item)
        return result

    @staticmethod
    def expand(value, aliases):
        """Resolve handles in ID fields only. Citation-like text remains the model's own text."""
        original = set(aliases.values())

        def resolve(ref):
            if not isinstance(ref, str):
                raise TypeError("Ссылка должна быть строкой.")
            if ref.startswith("@") or ref in original:
                return ref
            if ref not in aliases and re.fullmatch(r"[EFARP]\d+", ref):
                ref = ref.lower()
            if ref not in aliases:
                raise ValueError(
                    f"Неизвестная ссылка {ref[:100]}. Используй ref из материалов."
                )
            return aliases[ref]

        return map_reference_fields(value, resolve)
