"""Identify displaced group titles only when a parallel block corroborates the layout."""

from .workbook import _address_parts, translate_formula


def _caption(row):
    text = row.get("value")
    if row.get("formula") or not isinstance(text, str) or not 0 < len(text.strip()) <= 160:
        return ""
    return " ".join(text.split()).casefold()


def grouped_heading(cells, key, labels):
    """Match two aligned table blocks on the same sheet, including a copied formula.

    Require a shared row label, identical column subheadings, distinct group titles
    directly above the subheadings at the same offset, and the same translated formula.
    Transposed tables obey exactly the same constraints. Ignore ambiguous offsets.
    """
    target = cells[key]
    if not target.get("formula") or len(labels) != 2:
        return None
    local = {
        k: r
        for k, r in cells.items()
        if all(r.get(f) == target.get(f) for f in ("sheet", "source", "source_version"))
    }
    if not all(k in local and _caption(local[k]) for k in labels):
        return None
    positions = {k: _address_parts(r["cell"]) for k, r in local.items()}
    matches = {}
    for swap in (False, True):
        coords = {v[::-1] if swap else v: k for k, v in positions.items()}
        x, y = positions[key][::-1] if swap else positions[key]
        columns = [(a, b) for (a, b), k in coords.items() if k in labels and a == x and b < y]
        if len(columns) != 1:
            continue
        _, header_y = columns[0]
        header = coords[x, header_y]
        for (u, v), other in coords.items():
            if v != header_y or x == u or _caption(local[other]) != _caption(local[header]):
                continue
            if not any(k in labels and b == y and a < min(u, x) for (a, b), k in coords.items()):
                continue
            peer = coords.get((u, y))
            if (
                not peer
                or type(local[peer].get("value")) not in (int, float)
                or not local[peer].get("formula")
            ):
                continue
            try:
                if (
                    translate_formula(target["formula"], target["cell"], local[peer]["cell"])
                    != local[peer]["formula"]
                ):
                    continue
            except ValueError:
                continue
            for (a, b), title in coords.items():
                offset = x - a
                if b != header_y - 1 or not 0 < offset < abs(x - u) or not _caption(local[title]):
                    continue
                twin = coords.get((u - offset, b))
                if not twin or not _caption(local[twin]) or _caption(local[twin]) == _caption(local[title]):
                    continue
                # Never cross an intervening title, even when the formulas happen to match.
                if any(
                    c == b and (a < d <= x or u - offset < d <= u) and _caption(local[k])
                    for (d, c), k in coords.items()
                ):
                    continue
                proof = [title, twin, other, peer]
                if title not in matches or abs(x - u) < matches[title][0]:
                    matches[title] = abs(x - u), proof
    if len(matches) == 1:
        return next(iter(matches.values()))[1]
    return None
