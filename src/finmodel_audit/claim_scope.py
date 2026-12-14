"""Literal, workbook-versioned scope checks chosen by the researcher."""
import re
import unicodedata

from .references import DependencyGraph, normalize_cell, parse_range
from .workbook import _address_parts, _column_letters


def _words(text):
    return " " + " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())) + " "


def _numeric_neighbours(ws, col, row, target):
    positions = [(col + dx, row + dy) for dx, dy in ((1, 0), (0, 1), (2, 0), (0, 2), (-1, 0), (0, -1))]
    if target:
        positions.insert(0, (_address_parts(target)[0], row))
    for x, y in dict.fromkeys(positions):
        if 1 <= x <= 16384 and 1 <= y <= 1048576:
            key = _column_letters(x) + str(y)
            point = ws.cells.get(key)
            if point and (type(point.value) in (int, float) or point.formula):
                yield key


def inspect_scope(tools, source, queries, sheet=None, range=None, target_sheet=None, target_cell=None):
    from .research_tools import _record

    if not isinstance(queries, list) or not 1 <= len(queries) <= 6:
        raise ValueError("Choose one to six literal search phrases")
    if any(not isinstance(q, str) or not q.strip() or len(q) > 100 or not _words(q).strip() for q in queries):
        raise ValueError("Each phrase must contain words and fit in 100 characters")
    terms = {q.strip(): _words(q) for q in queries}
    book = tools._book(source)
    if range and sheet is None:
        raise ValueError("Select the sheet containing the requested rectangle")
    sheets = {sheet: book.sheets[sheet]} if sheet is not None else book.sheets
    bounds = parse_range(range) if range is not None else None
    target = None
    dependencies = set()
    trace_scope = None
    if (target_sheet is None) != (target_cell is None):
        raise ValueError("Supply both target_sheet and target_cell")
    if target_sheet is not None:
        target = normalize_cell(target_cell)
        root = book.sheets[target_sheet].cells[target]
        if not root.formula:
            raise ValueError("Select a formula as the trace target")
        if source not in tools.graphs:
            tools.graphs[source] = DependencyGraph(book)
        trace = tools.graphs[source].precedents(target_sheet, target, 4, 220)
        dependencies = {(n["sheet"], n["cell"]) for n in trace["nodes"]} - {(target_sheet, target)}
        trace_scope = {"sheet": target_sheet, "cell": target, "coverage": trace["completeness"]}
    counts = dict.fromkeys(terms, 0)
    matches = {q: [] for q in terms}
    text_count = 0
    first = None
    sources = {}

    def observe(ws, addr):
        record = tools._cell(source, ws, addr)
        sources[(ws, addr)] = {"source": source, "source_version": tools.versions[source], "sheet": ws, "cell": addr}
        return {k: record[k] for k in ("id", "sheet", "cell", "value", "formula") if record.get(k) is not None}

    if target:
        observe(target_sheet, target)
    for name, ws in sheets.items():
        for addr, cell in ws.cells.items():
            if not isinstance(cell.value, str) or cell.data_type == "e":
                continue
            col, row = _address_parts(addr)
            if bounds and not (bounds[0] <= col <= bounds[2] and bounds[1] <= row <= bounds[3]):
                continue
            text_count += 1
            first = first or (name, addr)
            words = _words(cell.value)
            for q, pattern in terms.items():
                if pattern not in words:
                    continue
                counts[q] += 1
                if len(matches[q]) >= 3:
                    continue
                values = []
                for key in _numeric_neighbours(ws, col, row, target):
                    neighbour = observe(name, key)
                    if target:
                        neighbour["observed_as_precedent"] = (name, key) in dependencies
                    values.append(neighbour)
                matches[q].append({"label": observe(name, addr), "adjacent_values": values})
    if first:
        observe(*first)
    description = f"листа «{sheet}»" if sheet is not None else "всех листов книги"
    if bounds:
        description += f" в диапазоне {range}"
    phrases = ", ".join("«" + q + "»" for q in terms)
    outcome = "inconclusive" if not text_count else "found" if any(counts.values()) else "not_found"
    ending = {"found": "дал совпадения", "not_found": "не дал совпадений", "inconclusive": "не выполнен из-за отсутствия сохранённых текстовых значений"}[outcome]
    result = {"outcome": outcome, "statement": f"В сохранённых текстовых ячейках {description} буквальный поиск {phrases} {ending}.",
              "counts": counts, "text_cells_checked": text_count, "sheet_count": len(sheets),
              "matches": matches, "scope": {"sheet": sheet, "range": range}, "target": trace_scope}
    limits = ["Literal word sequences in saved text values only. An unmatched phrase or unobserved path cannot establish semantic absence. Adjacent values require contextual verification."]
    receipt = _record(tools.state, "scope_check", {"source": source, "source_version": tools.versions[source],
                      "workbook_version": tools.version, "complete": bool(text_count),
                      "result": result, "limitations": limits, "evidence": list(sources.values())})
    return {"id": receipt["id"], "evidence_id": receipt["id"], "complete": bool(text_count), **result, "limitations": limits}
