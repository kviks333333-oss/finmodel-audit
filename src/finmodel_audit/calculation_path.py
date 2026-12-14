"""Bounded static lineage for an analyst-selected cell. All edges point from input to formula."""
from __future__ import annotations

from collections import defaultdict, deque
import math

from .financial import Unsupported, _Checks, _Parser, _finite
from .valuation_sensitivity import _Evaluator
from .workbook import _address_parts


def _key(node):
    col, row = _address_parts(node[1])
    return node[0], row, col


def _ends(items, count):
    """Spread direct examples across a range instead of always showing its first periods."""
    if len(items) <= count:
        return items
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def _sample(root, trace, *, upstream, budget):
    adjacent = defaultdict(set)
    for edge in trace["edges"]:
        formula, input_cell = ((edge[k]["sheet"], edge[k]["cell"]) for k in ("from", "to"))
        a, b = (formula, input_cell) if upstream else (input_cell, formula)
        adjacent[a].add(b)
    paths = {root: (root,)}
    queue = deque([root])
    while queue:
        node = queue.popleft()
        for child in sorted(adjacent[node], key=_key):
            if child not in paths:
                paths[child] = (*paths[node], child)
                queue.append(child)

    direct = sorted(adjacent[root] - {root}, key=_key)
    examples = _ends(direct, 3)
    selected = {root, *examples}
    # Display a connected multi-hop chain as well as representative immediate branches.
    # Changes of sheet and row make structural transitions visible in wide time series.
    def priority(path):
        return (-len({n[0] for n in path}), -len({(n[0], _key(n)[1]) for n in path}),
                -len(path), _key(path[-1]))

    candidates = sorted(paths.values(), key=priority)
    # In wide inputs, explore one ancestor behind each sampled direct operand before
    # allocating the rest of the preview to the most distant available chain.
    if upstream:
        for example in examples:
            path = next((p for p in candidates if len(p) > 2 and p[1] == example), ())
            if len(selected.union(path)) <= budget:
                selected.update(path)
    for path in candidates:
        if len(selected.union(path)) <= budget:
            selected.update(path)
    edges = {(b, a) if upstream else (a, b) for a in selected for b in adjacent[a] if b in selected}
    reasons = set(trace["completeness"]["reasons"])
    if len(selected) < len(paths):
        reasons.add("display_sample")
    issues = [{"sheet": i["sheet"], "cell": i["cell"], "code": i["code"]} for i in trace["issues"][:8]]
    coverage = {"depth": trace["depth"], "complete": not reasons, "limits": sorted(reasons),
                "visible_direct": len(adjacent[root] & selected), "visited_direct": len(adjacent[root]),
                "visited_nodes": len(paths)}
    if issues:
        coverage["issues"] = issues
    if trace["cycles"]:
        coverage["cycle_in_visited_graph"] = True
    return selected, edges, coverage


class _CachedInputs(_Checks):
    """Reuse the existing arithmetic evaluator with just its read-only cell/range methods."""

    def __init__(self, workbook):
        self.wb = workbook


def _validate_scalar(expr, workbook, *, sum_argument=False):
    # The shared evaluator sums ranges. Outside a SUM argument Excel ranges can spill
    # or implicitly intersect, so they cannot safely stand for a scalar sum here.
    kind = expr[0]
    if kind in {"range", "ref"} and expr[1] not in workbook.sheets:
        raise Unsupported("unknown_or_case_mismatched_sheet")
    if kind == "range" and not sum_argument:
        raise Unsupported("range_outside_sum")
    if kind == "sum":
        for child in expr[1]:
            _validate_scalar(child, workbook, sum_argument=True)
    elif kind in {"+", "-", "*", "/", "^"}:
        for child in expr[1:]:
            _validate_scalar(child, workbook)


def _reconcile(graph, node):
    workbook = graph.workbook
    cell = workbook.sheets[node[0]].cells.get(node[1])
    result = {"scope": "selected_formula_using_saved_inputs", "status": "not_recomputed"}
    if not cell or not cell.formula:
        return {**result, "reason": "no_readable_formula"}
    if cell.formula_type in {"array", "dataTable"} or graph.issues.get(node) or node in graph._cycle_index:
        return {**result, "reason": "special_cyclic_or_unresolved_formula"}
    try:
        expression = _Parser(cell.formula, node[0]).parse()
        _validate_scalar(expression, workbook)
        evaluator = _Evaluator(_CachedInputs(workbook), set(), {})
        value = evaluator.expr(expression, {node})
        if not _finite(value):
            raise Unsupported("nonfinite_result")
    except (Unsupported, ArithmeticError, RecursionError, IndexError) as exc:
        return {**result, "reason": str(exc) or type(exc).__name__}
    result.update(input_count=len(evaluator.sources), _inputs=sorted(evaluator.sources))
    if not _finite(cell.value):
        return {**result, "status": "no_numeric_cache", "recomputed": value}
    matches = math.isclose(value, cell.value, rel_tol=1e-9, abs_tol=1e-9)
    difference = value - cell.value
    return {**result, "status": "matches_cache" if matches else "differs_from_cache",
            "cached": cell.value, "recomputed": value,
            **({"difference": difference} if math.isfinite(difference) else {})}


def build_path(graph, root, describe):
    inputs = graph.precedents(*root, depth=2, max_nodes=120)
    outputs = graph.dependents(*root, depth=4, max_nodes=120)
    upstream, incoming, pre = _sample(root, inputs, upstream=True, budget=8)
    downstream, outgoing, post = _sample(root, outputs, upstream=False, budget=8)
    order = [root, *sorted((upstream | downstream) - {root}, key=_key)]
    nodes = [describe(*node) for node in order]
    indices = {node: i for i, node in enumerate(order)}
    edges = [{"from": indices[a], "to": indices[b]} for a, b in sorted(incoming | outgoing)]
    return {"anchor": nodes[0], "nodes": nodes, "edges": edges,
            "edge_direction": "nodes[from] is referenced by the formula in nodes[to]; conditional branches are possible",
            "coverage": {"inputs": pre, "consumers": post, "range_scope": "populated cells and explicit single references"},
            "reconciliation": _reconcile(graph, root)}


def selected_path_views(identifiers, lookup):
    """Publish at most two distinct anchors with actual, version-checked formula edges."""
    views, seen = [], set()
    for identifier in dict.fromkeys(identifiers):
        if not isinstance(identifier, str) or not identifier.startswith("path_"):
            continue
        record = lookup(identifier)
        if not record or record.get("kind") != "path" or not record.get("complete"):
            continue
        path = record["path"]
        anchor = path["anchor"]
        key = record["source"], anchor["sheet"], anchor["cell"]
        if key in seen or not path["edges"]:
            continue
        seen.add(key)
        # Select a real forward path. If there is no consumer, show an actual input chain.
        adjacency = defaultdict(set)
        reverse = defaultdict(set)
        for edge in path["edges"]:
            a, b = edge["from"], edge["to"]
            adjacency[a].add(b)
            reverse[b].add(a)
        backwards = not (adjacency[0] - {0})
        steps = reverse if backwards else adjacency
        pending, best = [(0,)], (0,)
        while pending:
            chain = pending.pop()
            if len(chain) > len(best):
                best = chain
            if len(chain) < 5:
                pending.extend((*chain, index) for index in sorted(steps[chain[-1]], reverse=True) if index not in chain)
        coverage = path["coverage"]
        flags = set(coverage["inputs"]["limits"] + coverage["consumers"]["limits"])
        notes = []
        if flags & {"node_limit", "depth_limit", "display_sample", "cell_text_limit"}:
            notes.append("Показана часть цепочки. За пределами выбранных ячеек могут быть другие связи.")
        if flags & {"unsupported_or_unavailable_references", "unresolved_formulas_elsewhere_may_reference_this_cell", "issue_limit"}:
            notes.append("Часть ссылок книги не удалось разрешить статически.")
        if any(coverage[k].get("cycle_in_visited_graph") for k in ("inputs", "consumers")):
            notes.append("Среди просмотренных зависимостей есть цикл.")
        rec = path["reconciliation"]
        description = {
            "matches_cache": "Расчёт по сохранённым входам совпал со значением в книге.",
            "differs_from_cache": "Расчёт по сохранённым входам отличается от значения в книге.",
            "no_numeric_cache": "Входы пересчитаны. Числовой результат для сверки в книге отсутствует.",
            "not_recomputed": "Независимый пересчёт выбранной ячейки не выполнен.",
        }[rec["status"]]
        views.append({**path, "artifact_id": identifier, "source": record["source"],
                      "source_version": record["source_version"], "chain": list(reversed(best)) if backwards else list(best),
                      "coverage_notes": notes, "reconciliation_summary": description})
        if len(views) == 2:
            break
    return views
