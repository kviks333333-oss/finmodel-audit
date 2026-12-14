"""Bounded navigation hints, never evidence. Only inspect_decision_table can certify a choice."""
from .decision_table import MAX_SCENARIOS, _address
from .workbook import _address_parts


def table_options(tools, source, sheet, labels, limit=24):
    """Offer parallel, populated worksheet vectors without assuming a financial vocabulary.

    Keep both orientations. Prefer axes of names over numeric axes, retaining the latter for
    years or numeric scenarios. Never trim a vector to make an incomplete comparison pass.
    """
    cells = tools._book(source).sheets[sheet].cells
    headings = {_address_parts(row[0]): row[1] for row in labels}
    options = []
    for vertical in (True, False):
        dx, dy = (0, 1) if vertical else (1, 0)
        groups = {}
        for (x, y), label in headings.items():
            series = []
            for n in range(1, MAX_SCENARIOS + 2):
                col, row = x + n*dx, y + n*dy
                if col > 16384 or row > 1048576:
                    break
                point = cells.get(_address(col, row))
                if not point or point.value is None:
                    break
                series.append(point.value)
            if 2 <= len(series) <= MAX_SCENARIOS:
                group = groups.setdefault((y if vertical else x, len(series)), [])
                group.append((x, y, label, series))
        for (_, length), columns in groups.items():
            for mx, my, metric, values in columns:
                if not all(type(v) in (float, int) for v in values):
                    continue
                for ax, ay, name, keys in columns:
                    if (ax, ay) == (mx, my) or len({str(k) for k in keys}) != length:
                        continue
                    start = _address(min(ax, mx), min(ay, my))
                    end = _address(max(ax, mx)+length*dx, max(ay, my)+length*dy)
                    args = {"source": source, "sheet": sheet, "axis_header": _address(ax, ay),
                            "metric_headers": [_address(mx, my)], "data_range": f"{start}:{end}"}
                    above = my > 1 if vertical else mx > 1
                    context = cells.get(_address(mx, my-1) if vertical else _address(mx-1, my)) if above else None
                    if context and context.value is not None and not context.formula:
                        args["context_cells"] = [context.address]
                    hint = {"axis": name, "metric": metric, "count": length,
                            "sample": [[str(keys[i])[:65], values[i]] for i in (0, length-1)]}
                    if "context_cells" in args:
                        hint["adjacent"] = str(context.value)[:70]
                    priority = (not all(isinstance(k, str) for k in keys), ax > mx or ay > my, -length)
                    options.append((priority, args, hint))
    options.sort(key=lambda t: t[0])
    return [(args, hint) for _, args, hint in options[:limit]]
