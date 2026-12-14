"""Read and compare alternatives in a table whose headings and bounds the analyst selects."""

import math
from decimal import Decimal

from .presentation import format_saved_value
from .references import normalize_cell, parse_range
from .research_units import _format, unit
from .workbook import _address_parts, _column_letters

MAX_SCENARIOS = 64


def _address(col, row):
    return _column_letters(col) + str(row)


def _has_value(cell):
    return cell.get("present") and cell.get("value") is not None


def _readable(cell):
    return bool(_has_value(cell) and cell["data_type"] not in {"e", "b"}
                and not cell.get("clipped") and str(cell["value"]).strip())


def _display(value, number_format):
    from .question_answers import _percent_factor

    if type(value) not in (int, float):
        return str(value)
    scale = _percent_factor(number_format, value)
    if scale:
        return format_saved_value(value * scale) + "%"
    return format_saved_value(value)


def _rank_rows(tools, source, sheet, headers, coords, vertical, bounds, limitations):
    """Enumerate both axes at every position, including holes; do not silently drop bad inputs."""
    axis, metric = coords
    offset = 1 if vertical else 0
    start = max(bounds[offset], axis[offset] + 1)
    end = bounds[offset + 2]
    if not 2 <= end - start + 1 <= MAX_SCENARIOS:
        raise ValueError(f"Choose a table with 2 to {MAX_SCENARIOS} scenario positions")

    def get_cells(pos):
        return [tools._cell(source, sheet, _address(col, pos) if vertical else _address(pos, row))
                for col, row in (axis, metric)]

    # A range that omits an adjacent continuation cannot prove a table-wide optimum.
    for neighbour in (start - 1, end + 1):
        if axis[offset] < neighbour <= (1048576 if vertical else 16384):
            key, value = get_cells(neighbour)
            # A neighbouring label with an empty result may be a scenario lacking its calculation.
            if ((_has_value(key) and (not _has_value(value) or value["data_type"] == "e"))
                    or type(value["value"]) in (int, float) or value["formula_type"]):
                limitations.append("selected_range_cuts_contiguous_scenarios")
                break

    rows = []
    gap = False
    for pos in range(start, end + 1):
        key, value = get_cells(pos)
        if not (_has_value(key) or _has_value(value) or key["formula_type"] or value["formula_type"]):
            gap = bool(rows)
            continue
        if gap:
            limitations.append("separate_blocks_in_selected_range")
            gap = False
        rows.append((key, value, headers[1]))
    return rows


def _lookup_rows(tools, source, sheet, coords, vertical, bounds, key):
    from .research_tools import _literal_caption

    x0, y0 = coords[0]
    matches = []
    for cell in tools._book(source).sheets[sheet].cells.values():
        if cell.data_type in {"e", "b"} or _literal_caption(cell.value) != _literal_caption(key["value"]):
            continue
        x, y = _address_parts(cell.address)
        in_axis = x == x0 and y > y0 if vertical else y == y0 and x > x0
        if in_axis and bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]:
            matches.append((x, y))
    rows = []
    for x, y in sorted(matches)[:6]:
        cells = [tools._cell(source, sheet, _address(hx, y) if vertical else _address(x, hy))
                 for hx, hy in coords[1:]]
        rows.append({"axis_value": tools._cell(source, sheet, _address(x, y)), "cells": cells})
    return {"match": "unique" if len(matches) == 1 else "ambiguous" if matches else "no_match",
            "match_count": len(matches), "rows": rows, "selector": key}


def _comparison(tools, source, sheet, objective, data_range, headers, entries, context, selector, limitations):
    from .question_answers import _percent_factor
    from .research_tools import _literal_caption, _record

    candidates = []
    labels = set()
    signatures = set()
    for key, value, metric in entries:
        if not _readable(key) or not _readable(value) or type(value["value"]) not in (int, float) or not math.isfinite(value["value"]):
            limitations.append("missing_scenario_or_numeric_value")
            continue
        label = _literal_caption(key["value"])
        if label in labels:
            limitations.append("duplicate_scenario_label")
        labels.add(label)
        fmt = value["number_format"] or ""
        fmt_unit, divisor = _format(fmt)
        # Reject explicit cross-currency, scale or percentage comparisons without a conversion.
        header_unit = unit(str(metric["value"]))
        signature = {**header_unit, **fmt_unit}
        signatures.add((signature.get("currency"), signature.get("scale"), divisor, _percent_factor(fmt, value["value"])))
        candidates.append({"scenario_id": key["id"], "scenario": key["value"], "scenario_cell": key["cell"],
                           "scenario_format": key["number_format"], "value_id": value["id"], "value": value["value"],
                           "value_cell": value["cell"], "number_format": value["number_format"], "metric_header_id": metric["id"]})
    if len(candidates) < 2:
        limitations.append("fewer_than_two_comparable_scenarios")
    if len(signatures) > 1:
        limitations.append("incompatible_units_or_scales")
    limitations = list(dict.fromkeys(limitations))
    ranked = sorted(candidates, key=lambda row: row["value"], reverse=objective == "max")
    winner = runner_up = None
    status = "incomplete"
    if not limitations:
        if math.isclose(ranked[0]["value"], ranked[1]["value"], rel_tol=1e-12, abs_tol=0.0):
            status = "tied"
            limitations.append("no_unique_winner")
        else:
            status = "unique"
            winner, runner_up = ranked[:2]
    statement, gap, gap_unit, second_tied = "", None, "", False
    if winner:
        def describe(row):
            label = _display(row["scenario"], row["scenario_format"])
            value = _display(row["value"], row["number_format"])
            return f"«{label}» ({row['scenario_cell']}) — {value} ({row['value_cell']})"
        direction = "максимум" if objective == "max" else "минимум"
        if selector:
            target = f"при «{headers[0]['value']}» = {_display(selector['value'], selector['number_format'])} среди выбранных альтернатив"
        else:
            target = f"показателя «{headers[1]['value']}» по оси «{headers[0]['value']}»"
        second_tied = len(ranked) > 2 and math.isclose(ranked[2]["value"], runner_up["value"], rel_tol=1e-12)
        factor = _percent_factor(winner["number_format"], winner["value"])
        gap = float(abs(Decimal(str(winner["value"])) - Decimal(str(runner_up["value"]))) * (factor or 1))
        if not math.isfinite(gap):
            raise ValueError("Разность выходит за допустимые числовые границы.")
        gap_unit = "п.п." if factor else "в единицах показателя"
        second = "Один из вариантов на втором месте" if second_tied else "Следующий по значению вариант"
        statement = (f"В диапазоне {sheet}!{data_range} {direction} {target} у {describe(winner)}. "
                     f"{second} — {describe(runner_up)}. Разрыв — {format_saved_value(gap)} {gap_unit}. "
                     f"Сравнено вариантов: {len(ranked)}.")
        if 2 < len(ranked) <= 6:
            more = "Остальные варианты — " + ", ".join(map(describe, ranked[2:])) + "."
            if len(statement) + len(more) < 1100:
                statement += " " + more
    points = [*headers, *context, *([selector] if selector else [])]
    # A title above the table can qualify the whole metric. Keep it separate
    # from the ranking and from the explicit period/selector proof.
    heading = None
    if winner and not selector:
        col, row = _address_parts(headers[0]["cell"])
        if row > 1 and _address_parts(headers[1]["cell"])[1] >= row:
            ws = tools._book(source).sheets[sheet]
            loc = _address(col, row-1)
            title = ws.cells.get(loc)
            adjacent = ws.cells.get(_address(col+1, row-1)) if col < 16384 else None
            if (title and not title.formula and isinstance(title.value, str)
                    and 0 < len(title.value.strip()) <= 160
                    and (not adjacent or (not adjacent.formula and adjacent.value is None))):
                candidate = tools._cell(source, sheet, loc)
                if _readable(candidate):
                    heading = candidate
                    points.append(heading)
    for key, value, _ in entries:
        points.extend((key, value))
    evidence = [{"source": source, "source_version": tools.versions[source], "sheet": point["sheet"], "cell": point["cell"]}
                for point in {c["id"]: c for c in points}.values()]
    return _record(tools.state, "decision", {
        "workbook_version": tools.version, "source": source, "source_version": tools.versions[source], "sheet": sheet,
        "objective": objective, "data_range": data_range, "axis_header_id": headers[0]["id"],
        "metric_header_ids": [h["id"] for h in headers[1:]], "context_ids": [c["id"] for c in context],
        **({"table_heading_id": heading["id"]} if heading else {}),
        "selector_id": selector["id"] if selector else None,
        "scope": "selected_alternatives_at_selector" if selector else "scenarios_in_selected_rectangle",
        "status": status, "complete": status == "unique", "candidates": candidates, "winner": winner, "runner_up": runner_up,
        "gap": gap, "gap_unit": gap_unit, "runner_up_tied": second_tied,
        "evidence": evidence, "statement": statement, "result": {"statement": statement}, "limitations": limitations,
    })


def inspect_table(tools, source, sheet, axis_header, metric_headers, selector_sheet=None, selector_cell=None,
                  data_range=None, objective=None, context_cells=None):
    if objective not in (None, "max", "min"):
        raise ValueError("Choose objective max or min")
    if not isinstance(metric_headers, list) or not 1 <= len(metric_headers) <= 4:
        raise ValueError("Select one metric across scenarios, or two to four alternative headings for a selector")
    ranking = len(metric_headers) == 1
    if ranking and (not objective or selector_sheet is not None or selector_cell is not None):
        raise ValueError("For a single metric, supply an objective and the scenario table range; omit selector fields")
    if objective and not data_range:
        raise ValueError("An explicit bounded data_range is required for a comparison")
    if not ranking and not (selector_sheet and selector_cell):
        raise ValueError("Supply selector_sheet and selector_cell for the common period or scenario")
    addresses = [normalize_cell(name) for name in [axis_header, *metric_headers]]
    if len(set(addresses)) != len(addresses):
        raise ValueError("Axis and metric headings must be distinct")
    headers = [tools._cell(source, sheet, addr) for addr in addresses]
    # Years and scenario levels can be numeric column or row headings; the axis caption identifies the layout.
    allow_number = bool(objective)
    if not isinstance(headers[0]["value"], str) or any(
        not _readable(h) or not isinstance(h["value"], str) and not (allow_number and type(h["value"]) in (int, float))
        for h in headers
    ):
        raise ValueError("Choose the physical text captions of the axis and metrics")
    coords = [_address_parts(a) for a in addresses]
    x0, y0 = coords[0]
    vertical = all(y == y0 for x, y in coords)
    if not vertical and not all(x == x0 for x, y in coords):
        raise ValueError("The headings must describe parallel columns or parallel rows of the table")
    bounds = parse_range(data_range) if data_range is not None else (1, 1, 16384, 1048576)
    if vertical and any(not bounds[0] <= x <= bounds[2] for x, y in coords):
        raise ValueError("The rectangle must include the selected columns")
    if not vertical and any(not bounds[1] <= y <= bounds[3] for x, y in coords):
        raise ValueError("The rectangle must include the selected rows")
    page = {"axis_header": headers[0], "metric_headers": headers[1:], "data_range": data_range}
    selector = None
    limitations = []
    if ranking:
        entries = _rank_rows(tools, source, sheet, headers, coords, vertical, bounds, limitations)
    else:
        selector = tools._cell(source, selector_sheet, selector_cell)
        if not _readable(selector):
            raise ValueError("The selector needs a saved, readable period or scenario")
        page.update(_lookup_rows(tools, source, sheet, coords, vertical, bounds, selector))
        page["scope"] = ("Exact saved selector value in the chosen axis after its heading. Confirm the table, units "
                         "and meaning of the comparison from its captions. Only a unique match identifies a row.")
        if not objective:
            return page
        if page["match"] == "unique":
            matched = page["rows"][0]
            entries = [(header, value, header) for header, value in zip(headers[1:], matched["cells"], strict=True)]
        else:
            entries = []
            limitations.append("selector_not_unique_in_table")
    if context_cells is None:
        context_cells = []
    if not isinstance(context_cells, list) or len(context_cells) > 6:
        raise ValueError("Choose up to six fixed context cell addresses on the table sheet")
    context = [tools._cell(source, sheet, addr) for addr in context_cells]
    if any(not _readable(cell) for cell in context):
        limitations.append("unreadable_context_cell")
    if not ranking and entries:
        context.append(matched["axis_value"])
    result = _comparison(tools, source, sheet, objective, data_range, headers, entries, context, selector, limitations)
    # The receipt retains all coordinates. Tool output avoids repeating the same full record for each cell.
    public = {key: value for key, value in result.items() if key not in {"evidence", "result", "workbook_version"}}
    if ranking:
        page.update(match=result["status"], match_count=len(entries), rows=[], scope=result["scope"])
    return {**page, "comparison": public, "id": result["id"], "evidence_id": result["id"],
            "limitations": result["limitations"]}
