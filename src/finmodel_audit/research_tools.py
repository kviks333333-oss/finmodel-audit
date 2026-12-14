"""Version-bound spreadsheet operations and persistent source records for one audit."""

from __future__ import annotations

import base64
from bisect import bisect_left
import hashlib
from itertools import groupby, islice
import json
import math
from pathlib import Path
import re
import socket
import struct
import unicodedata
from zipfile import ZipFile

from .calculation_path import build_path
from .references import DependencyGraph, normalize_cell, parse_range
from .storage import atomic_write, file_sha256
from .sheet_navigation import aligned_cells, axis_headings, profile
from .table_navigation import locate_labels
from .workbook import _address_parts, _column_letters, _part_path, _relationships, _xml, load_workbook

SOCKET_PATH = "/run/finmodel-sandbox/research.sock"
ID_RE = re.compile(r"(cell|script|scenario|check|path|scope_check|decision)_[a-f0-9]{24}\Z")
TEXT = {"type": "string"}
INTEGER = {"type": "integer"}
SHEET_CELL = {"sheet": TEXT, "cell": TEXT}


def obj(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def array(schema):
    return {"type": "array", "items": schema}


def _input_captions(sheet, x, y):
    """Offer the first heading before a numeric operand or its immediate peers on either axis."""
    for dx, dy in ((1, 0), (0, 1)):
        for offset in (0, -1, 1):
            col, row = x + dy * offset, y + dx * offset
            if not (1 <= col <= 16384 and 1 <= row <= 1048576):
                continue
            value = sheet.cells.get(_column_letters(col) + str(row))
            if not value or type(value.value) not in (float, int):
                continue
            for gap in range(1, 17):
                a, b = col - dx * gap, row - dy * gap
                if a < 1 or b < 1:
                    break
                point = sheet.cells.get(_column_letters(a) + str(b))
                if not point or point.value is None and not point.formula:
                    continue
                if not point.formula and point.data_type != "e" and isinstance(point.value, str):
                    yield a - x, b - y
                break


def _nearby_caption_values(sheet, address):
    """Read short bands beside neighbouring labels, including transposed layouts."""
    def is_label(point):
        return (point and not point.formula and point.data_type != "e"
                and isinstance(point.value, str) and point.value.strip())

    if not is_label(sheet.cells.get(address)):
        return
    x, y = _address_parts(address)
    for offset in (1, -1, 2, -2):
        for dx, dy in ((1, 0), (0, 1)):
            col, row = x + dy * offset, y + dx * offset
            if not (1 <= col <= 16384 and 1 <= row <= 1048576):
                continue
            if not is_label(sheet.cells.get(_column_letters(col) + str(row))):
                continue
            for gap in range(1, 5):
                a, b = col + dx * gap, row + dy * gap
                if a > 16384 or b > 1048576:
                    break
                addr = _column_letters(a) + str(b)
                point = sheet.cells.get(addr)
                if is_label(point):
                    break
                if point and (point.formula or type(point.value) in (float, int)):
                    yield addr


def _literal_caption(value):
    if isinstance(value, str):
        return ("text", " ".join(unicodedata.normalize("NFKC", value).casefold().split()))
    if type(value) in (int, float):
        return ("number", value)
    return (type(value).__name__, value)


def encoded(value):
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()


def range_page_defaults(area: int, mode: str = "auto") -> tuple[str, int]:
    if mode == "auto":
        mode = "dense" if area <= 40 else "rows"
    if mode not in {"dense", "populated", "rows"}:
        raise ValueError("Unknown range mode")
    # The analyst chose this whole rectangle. Avoid hiding the last rows behind
    # another page when it already fits the tool's 40-cell response limit.
    if mode == "rows":
        return mode, 6
    return mode, max(12, area) if area <= 40 else 12


def get_artifact(state_dir, artifact_id):
    if not isinstance(artifact_id, str) or not ID_RE.fullmatch(artifact_id):
        return None
    path = Path(state_dir) / "source_records" / (artifact_id + ".json")
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def json_kind(value):
    if type(value) in (float, int):
        return "number"
    return {str: "string", dict: "object", list: "array", bool: "boolean", type(None): "null"}[type(value)]


def same_result(actual, expected):
    if type(actual) in (int, float) and type(expected) in (int, float):
        return math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-12)
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(same_result(actual[k], expected[k]) for k in actual)
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(same_result(a, b) for a, b in zip(actual, expected))
    return actual == expected


def scenario_artifact_path(state_dir, artifact_id):
    record = get_artifact(state_dir, artifact_id)
    if not record or record["kind"] != "scenario":
        return None
    digest = record.get("scenario_file", {}).get("sha256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    path = Path(state_dir) / "scenarios" / (digest + ".xlsx")
    return path if path.is_file() and file_sha256(path) == digest else None


def _record(state, kind, fields, *, require_existing=False):
    key = kind + "_" + hashlib.sha256(encoded(fields)).hexdigest()[:24]
    record = {**fields, "kind": kind, "id": key, "evidence_id": key}
    path = state / "source_records" / (key + ".json")
    if not path.is_file():
        if require_existing:
            raise ValueError(f"Heading {fields['sheet']}!{fields['cell']} was not previously read in this workbook version")
        atomic_write(path, encoded(record))
    return record


def _recv(channel, size):
    data = bytearray()
    while len(data) < size:
        chunk = channel.recv(min(size - len(data), 65536))
        if not chunk:
            raise OSError("Sandbox closed response")
        data.extend(chunk)
    return data


def sandbox_request(operation, data, book=None):
    req = {"op": operation, "data": data}
    if book is not None:
        if Path(book).stat().st_size > 20 * 1024**2:
            raise ValueError("Workbook exceeds the isolated executor limit (20 MiB)")
        req["book"] = base64.b64encode(Path(book).read_bytes()).decode("ascii")
    raw = encoded(req)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(100)
            channel.connect(SOCKET_PATH)
            channel.sendall(struct.pack("!I", len(raw)) + raw)
            (size,) = struct.unpack("!I", _recv(channel, 4))
            size_limit = 29 * 1024**2 if operation == "scenario" else 96_000
            if not 0 < size <= size_limit:
                raise ValueError("Invalid sandbox response size")
            response = json.loads(_recv(channel, size))
    except (OSError, ValueError) as exc:
        raise ValueError("Изолированный исполнитель недоступен. Расчёт не подтверждён.") from exc
    if not response.get("ok"):
        raise ValueError(str(response.get("error", "Sandbox calculation failed"))[:350])
    return response


def _metadata(path):
    """Styles and table names come directly from the versioned OOXML package."""
    from openpyxl.styles.numbers import BUILTIN_FORMATS

    formats, tables, sheet_parts = [], {}, {}
    with ZipFile(path) as archive:
        root = next(
            (
                r["Target"]
                for r in _relationships(archive, "").values()
                if r.get("Type", "").endswith("/officeDocument")
            ),
            "xl/workbook.xml",
        )
        root = _part_path("", root)
        rels = _relationships(archive, root)
        styles = next((r for r in rels.values() if r.get("Type", "").endswith("/styles")), None)
        if styles:
            part = _xml(archive, _part_path(root, styles["Target"]))
            codes = dict(BUILTIN_FORMATS)
            for item in part.findall("{*}numFmts/{*}numFmt"):
                codes[int(item.get("numFmtId"))] = item.get("formatCode")
            formats = [codes.get(int(x.get("numFmtId", 0))) for x in part.findall("{*}cellXfs/{*}xf")]
        for sheet in _xml(archive, root).findall("{*}sheets/{*}sheet"):
            rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
            rel = rels.get(rid, {})
            if not rel.get("Type", "").endswith("/worksheet") or rel.get("TargetMode") == "External":
                continue
            owner = _part_path(root, rel["Target"])
            sheet_parts[sheet.get("name")] = owner
            for t in _relationships(archive, owner).values():
                if t.get("Type", "").endswith("/table") and t.get("TargetMode") != "External":
                    item = _xml(archive, _part_path(owner, t["Target"]))
                    tables.setdefault(sheet.get("name"), []).append(
                        {"name": item.get("displayName"), "range": item.get("ref")}
                    )
    return formats, tables, sheet_parts


class ResearchTools:
    def __init__(self, workbook_path, state_dir, *, attachments=None):
        self.state = Path(state_dir)
        self.paths = {"main": Path(workbook_path)}
        for alias, path in (attachments or {}).items():
            if alias in self.paths:
                raise ValueError("Duplicate source alias")
            self.paths[alias] = Path(path)
        self.versions = {alias: file_sha256(path) for alias, path in self.paths.items()}
        self.version = self.versions["main"]
        self.books, self.graphs, self.metadata = {}, {}, {}
        self.date_styles = {}
        self.populated_indices = {}
        self.merged_ranges = {}

    def lookup(self, evidence_id):
        record = get_artifact(self.state, evidence_id)
        if (
            record
            and record.get("workbook_version") == self.version
            and self.versions.get(record["source"]) == record["source_version"]
            and all(
                self.versions.get(ref.get("source", "main")) == ref.get("source_version")
                for ref in record.get("evidence", [])
            )
        ):
            return record
        return None

    def ledger(self):
        records = (self.state / "source_records").glob("*.json")
        return {p.stem: item for p in records if (item := self.lookup(p.stem)) and item["kind"] != "check"}

    def observed_path_ids(self):
        records = (self.state / "source_records").glob("path_*.json")
        return [p.stem for p in sorted(records, key=lambda p: (p.stat().st_mtime_ns, p.name))]

    @staticmethod
    def schemas():
        input_refs = array(obj({**SHEET_CELL, "source": TEXT, "name": TEXT}, ("sheet", "cell", "name")))
        page = {"offset": INTEGER, "limit": INTEGER}
        descriptions = [
            (
                "inspect_answer_context",
                "Search for literal captions or anchor a numeric formula. A formula as the first anchor also "
                "samples direct static references. Read nearby values, formulas and labels. "
                "For a caption anchor, set axis to row or column to sample the line and heading bands. "
                "Choose terms in the workbook language; check the returned addresses before drawing conclusions.",
                {"queries": array(TEXT), "sheet": TEXT,
                 "axis": {"type": "string", "enum": ["row", "column"]},
                 "anchors": array(obj(SHEET_CELL, ("sheet", "cell")))}, (),
            ),
            (
                "locate_table_labels",
                "Find captions by up to eight terms of your choice, including line-wrapped headings. "
                "Use their sheet, row, column and nearby captions to find the requested table. "
                "Zero matches concern only these search terms.",
                {"queries": array(TEXT), "sheet": TEXT}, ("queries",),
            ),
            (
                "overview",
                "Inspect the file, exact source aliases, sheet extents, sample labels, named ranges, tables and external links. Page sheets; section=names pages defined names, section=tables pages tables.",
                {**page, "section": {"type": "string", "enum": ["sheets", "names", "tables"]}},
                (),
            ),
            (
                "read_range",
                "Inspect a rectangle. Large ranges default to labels, first/last values and a formula for each populated row. Follow next_offset for more. Use mode=populated to get every populated cell or dense to include empty cells. Small ranges default to dense. Each id is citable.",
                {
                    **page,
                    "sheet": TEXT,
                    "range": TEXT,
                    "mode": {"type": "string", "enum": ["auto", "rows", "populated", "dense"]},
                },
                ("sheet", "range"),
            ),
            (
                "search",
                "Literal case-insensitive search in labels, values or formulas. Page matches then read their surrounding rows. Restrict to one sheet if useful.",
                {
                    **page,
                    "query": TEXT,
                    "sheet": TEXT,
                    "field": {"type": "string", "enum": ["any", "value", "formula"]},
                },
                ("query",),
            ),
            (
                "inspect_value_context",
                "Open up to eight already observed numeric cells by ID and inspect nearby row and column labels. "
                "The value's receipt identifies its workbook. Select the labels that actually identify each value.",
                {"value_ids": array(TEXT)}, ("value_ids",),
            ),
            (
                "read_intersections",
                "Read the exact cell where a previously read row heading's row meets a previously read column "
                "heading's column. Both physical heading addresses must come from this sheet and source. "
                "Inspect the local structure for intervening headings, gaps or neighbouring tables; the geometry "
                "alone does not prove a heading applies. For a blank intersection, compare the optional bounded "
                "numeric alternatives from both orientations of already-read identical captions. One to twelve pairs.",
                {"sheet": TEXT, "anchors": {**array(obj({"row_cell": TEXT, "column_cell": TEXT},
                                                        ("row_cell", "column_cell"))), "minItems": 1, "maxItems": 12}},
                ("sheet", "anchors"),
            ),
            (
                "inspect_decision_table",
                "Choose the sheet, aligned headings and the actual table in this book. To find the maximum or "
                "minimum across scenarios, set objective=max/min, axis_header to the scenario heading, "
                "metric_headers to one metric heading and data_range to the full scenario table. To compare "
                "alternative columns or rows for one actual period, give two to four alternative headings and "
                "selector_sheet/selector_cell for that period; objective and data_range establish a bounded "
                "comparison. context_cells can cite fixed headings on this sheet. Returns alternatives, "
                "values and a version-bound decision ID. Omit objective for a plain selector lookup.",
                {"sheet": TEXT, "axis_header": {**TEXT, "description": "A1 address of the heading for the alternatives, never its text."},
                 "metric_headers": array({**TEXT, "description": "A1 address of a metric heading."}), "selector_sheet": TEXT,
                 "selector_cell": TEXT, "data_range": {**TEXT, "description": "Required for ranking. Entire rectangle with both headings and every option."},
                 "objective": {"type":"string","enum":["max","min"]},
                 "context_cells": array(TEXT)},
                ("sheet", "axis_header", "metric_headers"),
            ),
            (
                "inspect_claim_scope",
                "Check literal words in saved text across all sheets, one sheet or one rectangle. Returns "
                "a citeable statement about that search only. Optionally trace an actual target formula and "
                "inspect whether numeric neighbours of sampled matching captions appear among its precedents.",
                {"queries": array(TEXT), "sheet": TEXT, "range": TEXT, "target_sheet": TEXT, "target_cell": TEXT},
                ("queries",),
            ),
            (
                "inspect_calculation_path",
                "Inspect an analyst-selected cell upstream to its inputs and downstream to formulas that use "
                "it, including across sheets. Returns a citeable, version-bound path ID, actual formula edges, "
                "nearby captions, saved values, static coverage limits and a bounded arithmetic check if supported. "
                "Follow a returned endpoint with the same tool to extend a sampled path.",
                SHEET_CELL, ("sheet", "cell"),
            ),
            (
                "trace",
                "Follow formula dependencies in either direction, including across sheets and defined names. Returns actual source records and static coverage limits.",
                {
                    **SHEET_CELL,
                    "direction": {"type": "string", "enum": ["precedents", "dependents"]},
                    "depth": INTEGER,
                },
                ("sheet", "cell", "direction"),
            ),
            (
                "python_check",
                'Write and execute an original independent Python financial check. Define def check(values, params) returning JSON. values maps input aliases to saved values from specified cells; WORKBOOK points to a read-only xlsx in the real run. Control run has no workbook: use values there. To register, provide control_json such as {"values":{"x":3},"params":{},"expected":6}. Store code and reusable check id.',
                {
                    "name": TEXT,
                    "description": TEXT,
                    "code": TEXT,
                    "inputs": input_refs,
                    "control_json": TEXT,
                    "parameters_json": TEXT,
                },
                ("name", "description", "code", "inputs", "control_json"),
            ),
            (
                "repeat_check",
                "Run a registered Python check again on declared original inputs. Supply the check_id returned by python_check.",
                {"check_id": TEXT, "inputs": input_refs, "parameters_json": TEXT},
                ("check_id", "inputs"),
            ),
            (
                "scenario",
                "Recalculate original base and a scenario copy with LibreOffice Calc. Changes may be a numeric text or an Excel formula. Compare against the original cached target and report signed differences only when reconciled.",
                {
                    "changes": array(
                        obj(
                            {
                                **SHEET_CELL,
                                "value": {
                                    **TEXT,
                                    "description": "A finite number written as text or an Excel formula starting with =",
                                },
                            },
                            ("sheet", "cell", "value"),
                        )
                    ),
                    "targets": array(obj(SHEET_CELL, ("sheet", "cell"))),
                },
                ("changes", "targets"),
            ),
        ]
        return [
            {
                "name": name,
                "description": desc,
                "parameters": obj(
                    {
                        "source": {**TEXT, "description": "Source alias from overview; default main"},
                        "version": {
                            **TEXT,
                            "description": "Optional exact source SHA-256 to assert snapshot",
                        },
                        **params,
                    },
                    required,
                ),
            }
            for name, desc, params, required in descriptions
        ]

    def _verified_path(self, source):
        path = self.paths[source]
        if file_sha256(path) != self.versions[source]:
            raise ValueError("Source workbook changed during analysis")
        return path

    def _locate_labels(self, source, queries, sheet=None):
        return locate_labels(self._book(source), lambda ws, addr: self._cell(source, ws, addr), queries, sheet)

    def answer_captions(self, source, sheets):
        """Offer bounded literal labels from explored worksheets; only a subsequent read creates evidence."""
        book = self._book(source)
        selected = [name for name in dict.fromkeys(sheets) if name in book.sheets][:10]
        limit = max(12, 144 // max(1, len(selected)))
        choices = []
        for name in selected:
            labels = {}
            for cell in book.sheets[name].cells.values():
                value = cell.value
                if (isinstance(value, str) and cell.data_type != "e" and not cell.formula
                        and 1 <= len(value.strip()) <= 120 and any(c.isalpha() for c in value)):
                    labels.setdefault(value.strip(), cell.address)
            items = list(labels.items())
            if len(items) > limit:
                # Retain captions from the full sheet, including summary areas beyond the first rows.
                items = [items[i * (len(items) - 1) // (limit - 1)] for i in range(limit)]
            choices.extend({"source": source, "sheet": name, "cell": address, "label": label} for label, address in items)
        return choices

    def _answer_context(self, source, queries=None, sheet=None, anchors=None, axis=None):
        if not queries and not anchors:
            raise ValueError("Choose a caption or an exact worksheet anchor.")
        if axis is not None and (not anchors or axis not in ("row", "column")):
            raise ValueError("Choose an anchor and a row or column axis.")
        page = self._locate_labels(source, queries, sheet) if queries else {"queries": []}
        book = self._book(source)
        if anchors:
            if not isinstance(anchors, list) or len(anchors) > 8:
                raise ValueError("Choose at most eight caption anchors.")
            explicit = []
            for item in anchors:
                if not isinstance(item, dict):
                    raise ValueError("A caption anchor needs a sheet and cell.")
                name, addr = item.get("sheet"), normalize_cell(item.get("cell"))
                point = book.sheets[name].cells.get(addr)
                if point and point.data_type != "e" and (isinstance(point.value, str)
                        or point.formula and type(point.value) in (float, int)):
                    label = point.value[:120] if isinstance(point.value, str) else addr
                    explicit.append({"query": label, "total": 1, "matches": [{"sheet": name, "cell": addr}]})
            page["queries"] = explicit + page["queries"]
        cells = {}
        preview = {}
        def include(name, addr):
            key = (name, addr)
            if key not in cells and len(cells) < 120:
                record = self._cell(source, name, addr)
                cells[key] = {k: record[k] for k in ("id", "sheet", "cell", "value", "formula", "number_format")}

        if anchors and explicit:
            hit = explicit[0]["matches"][0]
            root = hit["sheet"], hit["cell"]
            point = book.sheets[root[0]].cells[root[1]]
            if point.formula and type(point.value) in (float, int):
                if source not in self.graphs:
                    self.graphs[source] = DependencyGraph(book)
                graph = self.graphs[source]
                inputs = sorted(graph.forward.get(root, ()))
                points = [{"sheet": name, "cell": addr} for name, addr in inputs[:6]
                          if name in book.sheets and addr in book.sheets[name].cells and (name, addr) != root]
                preview = {"formula_anchor": hit, "static_inputs": points,
                           "partial_inputs": len(inputs) != len(points) or bool(graph.issues.get(root))}
            if axis:
                ws = book.sheets[root[0]]
                addresses, sampled = aligned_cells(ws, root[1], axis)
                for address in addresses:
                    include(ws.name, address)
                preview["focus"] = {**hit, "axis": axis, "line_sampled": sampled,
                                    "numeric_profile": profile(ws, self.date_styles[source])}
        visits = list(page["queries"])
        if preview.get("static_inputs"):
            visits[1:1] = [{"matches": [p]} for p in preview["static_inputs"]]
        # Visit each query's best match first so a frequent caption does not exhaust the page.
        for rank in range(3):
            for query in visits:
                if len(query["matches"]) <= rank:
                    continue
                hit = query["matches"][rank]
                ws = book.sheets[hit["sheet"]]
                x, y = _address_parts(hit["cell"])
                offsets = [(0, 0), (1, 0), (-1, 0), (0, 1), (0, -1),
                           (2, 0), (3, 0), (-2, 0), (0, 2), (0, -2)]
                if hit in preview.get("static_inputs", ()):
                    offsets.extend(_input_captions(ws, x, y))
                for dx, dy in offsets:
                    if not (1 <= x + dx <= 16384 and 1 <= y + dy <= 1048576):
                        continue
                    addr = f"{_column_letters(x + dx)}{y + dy}"
                    if addr in ws.cells:
                        include(ws.name, addr)
        # A formula can sit far from the headers that identify its inputs and period.
        if preview.get("formula_anchor"):
            for hit in [preview["formula_anchor"], *preview["static_inputs"]]:
                ws = book.sheets[hit["sheet"]]
                for header in axis_headings(ws, hit["cell"]):
                    include(ws.name, header.address)
        # Spend only unused page space, preserving direct hits and explicit axis reads.
        if anchors and explicit and not axis:
            for query in explicit:
                hit = query["matches"][0]
                ws = book.sheets[hit["sheet"]]
                for addr in _nearby_caption_values(ws, hit["cell"]):
                    include(ws.name, addr)
        return {"queries": page["queries"], **preview, "cells": list(cells.values())}

    def _book(self, source):
        if source not in self.paths:
            raise ValueError("Unknown workbook source")
        if source not in self.books:
            from openpyxl.styles.numbers import is_date_format

            self.books[source] = load_workbook(self._verified_path(source))
            self.metadata[source] = _metadata(self.paths[source])
            self.date_styles[source] = {i for i, fmt in enumerate(self.metadata[source][0])
                                        if is_date_format(fmt or "")}
        return self.books[source]

    def _cell(self, source, sheet, address, *, require_observed=False):
        address = normalize_cell(address)
        ws = self._book(source).sheets[sheet]
        cell = ws.cells.get(address)
        style = cell.style_id if cell and cell.style_id is not None else 0
        formats = self.metadata[source][0]
        fmt = formats[style] if 0 <= style < len(formats) else "General" if style == 0 else None
        ref = {"source": source, "source_version": self.versions[source], "sheet": sheet, "cell": address}
        record = _record(
            self.state,
            "cell",
            {
                **ref,
                "workbook_version": self.version,
                "evidence": [ref],
                "present": bool(cell),
                "value": cell.value if cell else None,
                "formula": cell.formula if cell else None,
                "formula_type": cell.formula_type if cell else None,
                "data_type": cell.data_type if cell else None,
                "number_format": fmt,
                "complete": True,
                "limitations": [],
            },
            require_existing=require_observed,
        )
        # Full text remains in the source drawer. Clipped strings are flagged to the analyst.
        row = {
            k: record[k]
            for k in (
                "id",
                "sheet",
                "cell",
                "present",
                "value",
                "formula",
                "formula_type",
                "data_type",
                "number_format",
            )
        }
        row["cached_error"] = record["data_type"] == "e"
        row["missing_formula_cache"] = bool(record["formula_type"]) and record["value"] is None
        for key in ("value", "formula", "number_format"):
            if isinstance(row[key], str) and len(row[key]) > 800:
                row[key] = row[key][:800]
                row["clipped"] = True
        return row

    def call(self, name, arguments):
        source = "main"
        try:
            args = dict(arguments)
            source = args.pop("source", "main")
            version = self.versions[source]
            if args.pop("version", version) != version:
                raise ValueError("Mismatched workbook version")
            handlers = {
                "inspect_answer_context": self._answer_context,
                "locate_table_labels": self._locate_labels,
                "overview": self._overview,
                "read_range": self._read,
                "search": self._search,
                "trace": self._trace,
                "inspect_calculation_path": self._calculation_path,
                "inspect_claim_scope": self._claim_scope,
                "inspect_decision_table": self._decision_table,
                "inspect_value_context": self._value_context,
                "read_intersections": self._read_intersections,
                "python_check": self._python,
                "repeat_check": self._repeat,
                "scenario": self._scenario,
            }
            result = handlers[name](source, **args)
            limits = result.get("limitations", [])
            return {
                "status": "ok" if not limits else "limited",
                "source": source,
                "source_version": version,
                "workbook_version": self.version,
                "complete": not limits,
                "limitations": limits,
                **result,
            }
        except (KeyError, ValueError, TypeError, IndexError, OverflowError, RecursionError) as exc:
            hints = []
            if (name == "inspect_decision_table" and isinstance(arguments, dict)
                    and isinstance(source, str) and source in self.versions and isinstance(arguments.get("sheet"), str)
                    and arguments["sheet"] in self._book(source).sheets):
                from .decision_options import table_options
                sheet = arguments["sheet"]
                rows = [(c["cell"], c["label"]) for c in self.answer_captions(source, [sheet])]
                hints = [{**args, **hint} for args, hint in table_options(self, source, sheet, rows, 10)]
            return {
                "status": "limited",
                "source": source,
                "source_version": self.versions.get(source) if isinstance(source, str) else None,
                "workbook_version": self.version,
                "complete": False,
                "limitations": [str(exc)[:400]],
                "error": "tool_request_incomplete",
                **({"possible_ranges": hints, "retry": "Выберите подходящую ось и показатель, "
                    "проверьте границы и добавьте objective. Подсказка не является доказательством."} if hints else {}),
            }

    @staticmethod
    def _page(total, offset, limit):
        if (
            type(offset) is not int
            or type(limit) is not int
            or not 0 <= offset <= total
            or not 1 <= limit <= 40
        ):
            raise ValueError("Use offset 0..total and limit 1..40")
        end = min(total, offset + limit)
        return {
            "total": total,
            "offset": offset,
            "next_offset": end if end < total else None,
            "limitations": ["next_page_available"] if end < total else [],
        }

    def _overview(self, source, section="sheets", offset=0, limit=8):
        wb = self._book(source)
        tables = self.metadata[source][1]
        if section == "sheets":
            rows = list(wb.sheets)
        elif section == "names":
            rows = wb.defined_names
        elif section == "tables":
            rows = [{"sheet": name, **tbl} for name, tabs in tables.items() for tbl in tabs]
        else:
            raise ValueError("Unknown overview section")
        page = self._page(len(rows), offset, limit)
        selected = rows[offset : offset + limit]
        if section == "sheets":
            selected = []
            for name in rows[offset : offset + limit]:
                ws = wb.sheets[name]
                lo_r, lo_c, hi_r, hi_c = 1048577, 16385, 0, 0
                for addr in ws.cells:
                    c, r = _address_parts(addr)
                    lo_r, lo_c, hi_r, hi_c = min(lo_r, r), min(lo_c, c), max(hi_r, r), max(hi_c, c)
                selected.append(
                    {
                        "sheet": name,
                        "visibility": ws.state,
                        "cells": len(ws.cells),
                        "numeric_profile": profile(ws, self.date_styles[source]),
                        "extent": f"{_column_letters(lo_c)}{lo_r}:{_column_letters(hi_c)}{hi_r}"
                        if hi_r
                        else None,
                        "sample_labels": list(
                            islice((c.value[:100] for c in ws.cells.values() if isinstance(c.value, str)), 5)
                        ),
                    }
                )
        # Detailed sheet previews are paged; the name directory lets the analyst
        # open a relevant sheet immediately, including one beyond this page.
        directory = {}
        if section == "sheets":
            names = [name for name, sheet in wb.sheets.items() if sheet.cells]
            directory = {
                "populated_sheet_names": names[:100],
                "populated_sheet_count": len(names),
                "empty_sheet_count": len(wb.sheets) - len(names),
            }
        return {
            **page,
            **directory,
            section: selected,
            "sources": self.versions,
            "defined_names": len(wb.defined_names),
            "reader_warnings": wb.warnings[:8],
            "external_links": len(wb.external_links),
            "table_count": sum(map(len, tables.values())),
        }

    def _populated(self, source, sheet, bounds):
        c1, r1, c2, r2 = bounds
        ws = self._book(source).sheets[sheet]
        key = (source, sheet)
        if key not in self.populated_indices:
            index = []
            for cell in ws.cells.values():
                if cell.formula_type or cell.value is not None:
                    col, row = _address_parts(cell.address)
                    index.append((row, col, cell.address))
            self.populated_indices[key] = sorted(index)
        index = self.populated_indices[key]
        start, end = bisect_left(index, (r1,)), bisect_left(index, (r2 + 1,))
        for i in range(start, end):
            row, col, address = index[i]
            if c1 <= col <= c2:
                yield row, ws.cells[address]

    def _compact(self, source, sheet, cell):
        full = self._cell(source, sheet, cell.address)
        result = {k: full[k] for k in ("id", "cell", "value")}
        for k in ("formula", "cached_error", "missing_formula_cache", "clipped"):
            if full.get(k):
                result[k] = full[k]
        if full["number_format"] and full["number_format"] != "General":
            result["number_format"] = full["number_format"]
        return result

    def _dense_page_context(self, source, sheet, reference, bounds, cells, after):
        """Suggest a populated-row page without changing dense coordinates or offsets."""
        c1, r1, c2, _ = bounds
        width = c2 - c1 + 1
        first, ahead = {}, {}
        first_row = previous = None
        last_row = min_col = max_col = row_count = 0
        ahead_offset = 0
        for row, cell in self._populated(source, sheet, bounds):
            column, _ = _address_parts(cell.address)
            if row != previous:
                row_count += 1
                previous = row
            if first_row is None:
                first_row, min_col = row, column
            last_row, min_col, max_col = row, min(min_col, column), max(max_col, column)
            if row_count <= 2:
                sample = first.setdefault(row, [])
                if len(sample) < 3:
                    sample.append(cell)
            if (row - r1) * width + column - c1 >= after and (row in ahead or len(ahead) < 2):
                if not ahead:
                    ahead_offset = row_count - 1
                sample = ahead.setdefault(row, [])
                if len(sample) < 3:
                    sample.append(cell)
        context = {
            "dense_page_start": cells[0]["cell"],
            "dense_page_end": cells[-1]["cell"],
            "populated_extent_in_range": None,
            "populated_rows_in_range": row_count,
            "preview_rows": [],
        }
        if first_row is None:
            return context
        context["populated_extent_in_range"] = (
            f"{_column_letters(min_col)}{first_row}:{_column_letters(max_col)}{last_row}"
        )
        for row, sample in (ahead or first).items():
            preview = []
            for cell in sample:
                point = self._compact(source, sheet, cell)
                for key in ("value", "formula", "number_format"):
                    if isinstance(point.get(key), str) and len(point[key]) > 120:
                        point[key] = point[key][:120]
                        point["clipped"] = True
                preview.append(point)
            context["preview_rows"].append({"row": row, "cells": preview})
        context["suggested_call"] = {
            "name": "read_range",
            "arguments": {
                "source": source,
                "sheet": sheet,
                "range": reference,
                "mode": "rows",
                "offset": ahead_offset,
            },
        }
        context["guidance"] = (
            "Для обзора используй suggested_call. Его offset считает заполненные строки. "
            "next_offset плотной страницы считает все ячейки."
        )
        return context

    def _read(self, source, sheet, range, offset=0, limit=None, mode="auto"):
        import builtins

        bounds = parse_range(range)
        c1, r1, c2, r2 = bounds
        width = c2 - c1 + 1
        size = width * (r2 - r1 + 1)
        mode, default_limit = range_page_defaults(size, mode)
        if limit is None:
            limit = default_limit
        self._page(max(offset, 0), offset, limit)
        result = {"sheet": sheet, "range": range, "mode": mode, "grid_cells": size}
        if mode == "dense":
            page = self._page(size, offset, limit)
            cells = []
            for idx in builtins.range(offset, min(size, offset + limit)):
                row, col = divmod(idx, width)
                cells.append(self._cell(source, sheet, f"{_column_letters(c1 + col)}{r1 + row}"))
            dense = {**result, **page, "cells": cells}
            filled = sum(cell["value"] is not None or bool(cell["formula_type"]) for cell in cells)
            if size > 40 and cells and filled * 4 <= len(cells):
                dense["sparse_page_context"] = self._dense_page_context(
                    source, sheet, range, bounds, cells, offset + len(cells)
                )
            return dense
        entries = self._populated(source, sheet, bounds)
        if mode == "populated":
            cells, count = [], 0
            for _, cell in entries:
                if offset <= count < offset + limit:
                    cells.append(self._compact(source, sheet, cell))
                count += 1
            return {**result, **self._page(count, offset, limit), "cells": cells}
        rows, count = [], 0
        for row_number, group in groupby(entries, key=lambda pair: pair[0]):
            if offset <= count < offset + limit:
                row_cells = [cell for _, cell in group]
                selected = row_cells
                if len(row_cells) > 6:
                    samples = {}
                    for cell in row_cells:
                        if isinstance(cell.value, str) and not cell.formula_type:
                            samples.setdefault("label", cell)
                        if type(cell.value) in (int, float):
                            samples.setdefault("first_number", cell)
                            samples["last_number"] = cell
                        if cell.formula_type:
                            samples.setdefault("formula", cell)
                    sample_addresses = {cell.address for cell in samples.values()}
                    sample_addresses.update((row_cells[0].address, row_cells[-1].address))
                    selected = [cell for cell in row_cells if cell.address in sample_addresses]
                rows.append(
                    {
                        "row": row_number,
                        "populated": len(row_cells),
                        "cells": [self._compact(source, sheet, cell) for cell in selected],
                    }
                )
            count += 1
        page = self._page(count, offset, limit)
        if any(row["populated"] > len(row["cells"]) for row in rows):
            page["limitations"].append("row_samples_only; use mode=populated for all nonblank cells")
        return {**result, **page, "rows": rows}

    def _search(self, source, query, sheet=None, field="any", offset=0, limit=8):
        if (
            not isinstance(query, str)
            or not 1 <= len(query.strip()) <= 160
            or field not in {"any", "value", "formula"}
        ):
            raise ValueError("Specify a literal query and supported field")
        self._page(max(offset, 0), offset, limit)
        wb = self._book(source)
        term, matches, count = query.strip().casefold(), [], 0
        for ws in [wb.sheets[sheet]] if sheet is not None else wb.sheets.values():
            for cell in ws.cells.values():
                if (
                    field in {"any", "value"}
                    and cell.value is not None
                    and term in str(cell.value).casefold()
                ) or (field in {"any", "formula"} and cell.formula and term in cell.formula.casefold()):
                    if offset <= count < offset + limit:
                        matches.append(self._cell(source, ws.name, cell.address))
                    count += 1
        return {**self._page(count, offset, limit), "cells": matches}

    def _merges(self, source, sheet):
        key = (source, sheet)
        if key not in self.merged_ranges:
            self._book(source)
            ranges = []
            with ZipFile(self.paths[source]) as archive:
                ws = _xml(archive, self.metadata[source][2][sheet])
                for node in ws.findall("{*}mergeCells/{*}mergeCell"):
                    ref = node.get("ref")
                    if ref:
                        ranges.append((ref, parse_range(ref)))
            self.merged_ranges[key] = ranges
        return self.merged_ranges[key]

    @staticmethod
    def _label_like(cell):
        if cell is None or cell.data_type == "e":
            return False
        value = cell.value
        return (isinstance(value, str) and 0 < len(value.strip()) <= 180
                or type(value) is int and 1900 <= value <= 2200)

    def _local_lines(self, source, sheet, col, row):
        # A section title can be one row above and several columns to the left of a value.
        # Show physical neighbours of both axes, including an adjacent text-only band if present.
        bounds = (max(1, col - 22), max(1, row - 14), min(16384, col + 22), min(1048576, row + 14))
        rows, cols = {}, {}
        for y, cell in self._populated(source, sheet, bounds):
            x, _ = _address_parts(cell.address)
            for lines, key, perpendicular in ((rows, y, abs(x - col)), (cols, x, abs(y - row))):
                labels, numbers = lines.setdefault(key, ([], []))
                if self._label_like(cell):
                    labels.append((perpendicular, cell.address, cell))
                elif type(cell.value) in (int, float):
                    numbers.append((perpendicular, cell.address))

        def nearby(lines, center, axis):
            candidates = sorted((i for i, (labels, _) in lines.items() if i != center and labels),
                                key=lambda i: (abs(i - center), i))
            selected = []
            for matches in ([i for i in candidates if i < center], [i for i in candidates if i > center],
                            [i for i in candidates if not lines[i][1]]):
                if matches and matches[0] not in selected:
                    selected.append(matches[0])
            result = []
            for i in selected:
                labels, numbers = lines[i]
                _, _, cell = min(labels)
                receipt = self._cell(source, sheet, cell.address)
                result.append({axis: i, "labels": [{"cell": cell.address, "value": str(receipt["value"])[:80]}],
                               "numbers": [a for _, a in sorted(numbers)[:2]]})
            return result

        return nearby(rows, row, "row"), nearby(cols, col, "column")

    def _table_context(self, source, sheet, address, anchors=(), *, date_styles=frozenset()):
        col, row = _address_parts(address)
        cells = self._book(source).sheets[sheet].cells
        selected = {_address_parts(receipt["cell"]): role for role, receipt in anchors}
        merges = self._merges(source, sheet)
        labels, paths = [], {}
        for direction, dx, dy, span in (("left", -1, 0, 64), ("right", 1, 0, 64),
                                       ("above", 0, -1, 120), ("below", 0, 1, 120)):
            # The owner of a merged heading may sit outside the value's actual row/column.
            virtual = {}
            for ref, (x1, y1, x2, y2) in merges:
                if dx and y1 <= row <= y2:
                    distance = col - x2 if dx < 0 else x1 - col
                    width = x2 - x1 + 1
                elif dy and x1 <= col <= x2:
                    distance = row - y2 if dy < 0 else y1 - row
                    width = y2 - y1 + 1
                else:
                    continue
                if 0 < distance <= span:
                    owner = f"{_column_letters(x1)}{y1}"
                    for i in range(distance, min(distance + width, span + 1)):
                        virtual[i] = (owner, ref)
            crossed, seen = [], set()
            blank = max_blank = 0
            for distance in range(1, span + 1):
                x, y = col + dx * distance, row + dy * distance
                if not 1 <= x <= 16384 or not 1 <= y <= 1048576:
                    break
                axis_cell = f"{_column_letters(x)}{y}"
                owner, merged = virtual.get(distance, (axis_cell, None))
                cell = cells.get(owner)
                present = cell is not None and (cell.value is not None or cell.formula_type)
                blank = 0 if present else blank + 1
                max_blank = max(max_blank, blank)
                is_label = self._label_like(cell) or bool(cell and type(cell.value) in (float, int)
                                                          and cell.style_id in date_styles)
                if (x, y) not in selected and (owner in seen or not is_label):
                    continue
                preceding = crossed[:-1] if crossed and crossed[-1] == owner else crossed
                geometry = {"direction": direction, "distance": distance, "blank_run": max_blank,
                            "intervening_labels": preceding[:3]}
                if len(preceding) > 3:
                    geometry["intervening_count"] = len(preceding)
                if merged:
                    geometry.update(merged_range=merged, axis_cell=axis_cell)
                if (x, y) in selected:
                    paths[selected[x, y]] = geometry
                if owner in seen or not is_label:
                    continue
                seen.add(owner)
                if len(crossed) < 3:
                    receipt = self._cell(source, sheet, owner)
                    labels.append({**{key: receipt[key] for key in ("id", "cell", "value")}, **geometry})
                crossed.append(owner)

        for (x, y), role in selected.items():
            if role not in paths:
                direction = ("left" if x < col else "right") if y == row else ("above" if y < row else "below")
                paths[role] = {"direction": direction, "distance": abs(x - col) + abs(y - row),
                               "path_examined": False}
        tables = []
        for table in self.metadata[source][1].get(sheet, []):
            x1, y1, x2, y2 = parse_range(table["range"])
            if x1 <= col <= x2 and y1 <= row <= y2:
                tables.append(table)
                for (x, y), role in selected.items():
                    paths[role].setdefault("inside_value_tables", {})[table["name"]] = x1 <= x <= x2 and y1 <= y <= y2
        row_neighbors, column_neighbors = self._local_lines(source, sheet, col, row)
        context = {"scope": "structural_only", "excel_tables": tables, "row_neighbors": row_neighbors,
                   "column_neighbors": column_neighbors}
        if paths:
            context["anchors"] = paths
        return labels, context

    def _observed_caption_copies(self, source, sheet, blanks):
        # Use just the cells already returned by tools in this snapshot, including after process restart.
        # Gathering these before any new context reads keeps one pair from observing headings for another.
        origins = {record["cell"]: record for _, rh, ch, _ in blanks for record in (rh, ch)}
        wanted = {}
        for address, record in origins.items():
            wanted.setdefault(_literal_caption(record["value"]), []).append((address, _address_parts(address)))
        copies = {address: [] for address in origins}
        for path in (self.state / "source_records").glob("cell_*.json"):
            record = self.lookup(path.stem)
            if not record or record["source"] != source or record["sheet"] != sheet or record["data_type"] == "e":
                continue
            matching = wanted.get(_literal_caption(record["value"]), ())
            if not matching:
                continue
            x, y = _address_parts(record["cell"])
            for address, (cx, cy) in matching:
                nearby = copies[address]
                nearby.append((abs(cx - x) + abs(cy - y), y, x, record))
                nearby.sort(key=lambda item: item[:3])
                del nearby[7:]  # The seventh item records truncation at the six-copy bound.
        return copies

    def _alternatives(self, source, sheet, row_heading, column_heading, copies, limit):
        cells = self._book(source).sheets[sheet].cells
        by_value = {}
        rows, columns = copies[row_heading["cell"]], copies[column_heading["cell"]]
        for dr, ry, rx, rh in rows[:6]:
            for dc, cy, cx, ch in columns[:6]:
                if rx == cx or ry == cy:
                    continue
                for r, c, x, y in ((rh, ch, cx, ry), (ch, rh, rx, cy)):
                    address = f"{_column_letters(x)}{y}"
                    value = cells.get(address)
                    if (value is None or value.data_type in {"e", "b", "d"} or type(value.value) not in (int, float)
                            or not math.isfinite(value.value)):
                        continue
                    # Local axes and proximity determine display order only. Equal candidates stay selectable.
                    key = (abs(rx - cx) + abs(ry - cy), dr + dc, y, x, r["cell"], c["cell"])
                    options = by_value.setdefault(address, {})
                    pair = (r["cell"], c["cell"])
                    if pair not in options or key < options[pair][0]:
                        options[pair] = (key, r, c)
        ranked = []
        for address, anchor_pairs in by_value.items():
            paths = sorted(anchor_pairs.values(), key=lambda item: item[0])
            ranked.append((paths[0][0], address, paths))
        ranked.sort(key=lambda item: item[0])
        results = []
        truncated = len(ranked) > limit or len(rows) > 6 or len(columns) > 6
        for _, address, paths in ranked[:limit]:
            _, rh, ch = paths[0]
            point = self._cell(source, sheet, address)
            labels, context = self._table_context(source, sheet, address, (("row_cell", rh), ("column_cell", ch)))
            nearest = {}
            for label in labels:
                nearest.setdefault(label["direction"], label)
            # Retain the closest captions on both axes and titles declared over the block in merged cells.
            unique = {v["id"]: v for v in [*nearest.values(), *(v for v in labels if v.get("merged_range")), *labels]}
            compact_labels = [{k: v[k] for k in ("id", "cell", "value", "direction", "merged_range") if k in v}
                              for v in list(unique.values())[:6]]
            entry = {"value": {**{k: point[k] for k in ("id", "cell", "value", "number_format", "sheet")},
                               "source": source},
                     "labels": compact_labels, "table_context": context}
            for role, record in (("row_heading", rh), ("column_heading", ch)):
                compact = {k: record[k] for k in ("id", "cell", "value")}
                if isinstance(compact["value"], str) and len(compact["value"]) > 180:
                    compact.update(value=compact["value"][:180], clipped=True)
                entry[role] = compact
            if point["formula"]:
                entry["value"]["formula"] = point["formula"][:240]
                if len(point["formula"]) > 240:
                    entry["value"]["formula_clipped"] = True
            extras = [{"row_cell": r["cell"], "column_cell": c["cell"]} for _, r, c in paths[1:4]]
            if extras:
                entry["other_anchors"] = extras
            if len(paths) > 4:
                truncated = True
            results.append(entry)
        return {"alternatives": results, **({"alternatives_truncated": True} if truncated else {})}

    def _read_intersections(self, source, sheet, anchors):
        if not isinstance(anchors, list) or not 1 <= len(anchors) <= 12:
            raise ValueError("Choose one to twelve pairs of previously read heading addresses")
        for alias in dict.fromkeys(("main", source)):
            self._verified_path(alias)
        sheet_cells = self._book(source).sheets[sheet].cells
        valid, errors = [], []
        # Snapshot eligibility before reading any new candidate or neighbouring heading in this batch.
        for index, pair in enumerate(anchors):
            try:
                if not isinstance(pair, dict) or set(pair) != {"row_cell", "column_cell"}:
                    raise ValueError("Provide exactly row_cell and column_cell for this sheet")
                receipts = []
                for role in ("row_cell", "column_cell"):
                    brief = self._cell(source, sheet, pair[role], require_observed=True)
                    receipt = self.lookup(brief["id"])
                    if (not receipt or not receipt["present"] or receipt["data_type"] == "e"
                            or receipt["value"] is None or str(receipt["value"]).strip() == ""):
                        raise ValueError(f"Heading {brief['cell']} must have a nonempty scalar value")
                    receipts.append(receipt)
                row_heading, column_heading = receipts
                x1, y1 = _address_parts(row_heading["cell"])
                x2, y2 = _address_parts(column_heading["cell"])
                if x1 == x2 or y1 == y2:
                    raise ValueError("The two headings must identify a separate cell on different axes")
                valid.append((index, row_heading, column_heading, f"{_column_letters(x2)}{y1}"))
            except (TypeError, ValueError) as exc:
                errors.append({"index": index, "reason": str(exc)[:250]})
        blanks = [v for v in valid if (cell := sheet_cells.get(v[3])) is None
                  or cell.value is None and not cell.formula_type and not cell.formula]
        alternatives = {}
        if blanks:
            copies = self._observed_caption_copies(source, sheet, blanks)
            limit = min(4, 12 // len(blanks))
            for index, row_heading, column_heading, _ in blanks:
                alternatives[index] = self._alternatives(source, sheet, row_heading, column_heading, copies, limit)
        results = []
        for index, row_heading, column_heading, address in valid:
            point = self.lookup(self._cell(source, sheet, address)["id"])
            labels, context = self._table_context(source, sheet, address,
                                                  (("row_cell", row_heading), ("column_cell", column_heading)))
            context["nearby_labels"] = labels
            results.append({"index": index, "row_heading": row_heading, "column_heading": column_heading,
                            "value": point, "table_context": context, **alternatives.get(index, {})})
        return {"intersections": results, "errors": errors,
                "limitations": [f"anchors[{e['index']}]: {e['reason']}" for e in errors]}

    def _value_context(self, source, value_ids):
        if (not isinstance(value_ids, list) or not 1 <= len(value_ids) <= 8
                or not all(isinstance(item, str) for item in value_ids)):
            raise ValueError("Choose one to eight observed value IDs")
        self._verified_path("main")
        items, verified = [], {"main"}
        for identifier in dict.fromkeys(value_ids):
            record = self.lookup(identifier)
            if (not record or record["kind"] != "cell" or type(record.get("value")) not in (int, float)
                    or not math.isfinite(record["value"])):
                raise ValueError("Choose an observed numeric cell ID")
            alias, sheet, cell = record["source"], record["sheet"], record["cell"]
            if alias not in verified:
                self._verified_path(alias)
                verified.add(alias)
            labels, context = self._table_context(alias, sheet, cell)
            items.append({"value_id": identifier, "source": alias, "source_version": record["source_version"],
                          "sheet": sheet, "cell": cell, "value": record["value"], "format": record.get("number_format"),
                          "labels": labels, "table_context": context})
        return {"values": items}

    def _calculation_path(self, source, sheet, cell):

        self._verified_path("main")
        if source != "main":
            self._verified_path(source)
        if source not in self.graphs:
            self.graphs[source] = DependencyGraph(self._book(source))
        root = sheet, normalize_cell(cell)
        refs = {}
        date_styles = self.date_styles[source]

        def describe(ws, addr):
            receipt = self._cell(source, ws, addr)
            node = {k: receipt[k] for k in ("id", "sheet", "cell", "present", "value")}
            for k in ("formula", "cached_error", "missing_formula_cache", "clipped"):
                if receipt.get(k):
                    node[k] = receipt[k]
            if receipt["number_format"] and receipt["number_format"] != "General":
                node["number_format"] = receipt["number_format"]
            refs[(ws, addr)] = None
            labels, _ = self._table_context(source, ws, addr, date_styles=date_styles)
            # Return physical caption candidates, never infer a semantic role from proximity.
            nearby = []
            for directions in (("left", "right"), ("above", "below")):
                axis = [label for label in labels if label["direction"] in directions]
                axis.sort(key=lambda label: (label["distance"], directions.index(label["direction"])))
                # A row may contain a caption, unit, and aggregation heading side by side.
                count = 3 if directions[0] == "left" else 2 if (ws, addr) == root else 1
                for label in axis[:count]:
                    candidate = {k: label[k] for k in ("cell", "value", "direction")}
                    point = self.books[source].sheets[ws].cells[label["cell"]]
                    if point.style_id in date_styles:
                        candidate["number_format"] = self.metadata[source][0][point.style_id]
                    nearby.append(candidate)
                    refs[(ws, label["cell"])] = None
            if nearby:
                node["nearby_labels"] = nearby
            return node

        path = build_path(self.graphs[source], root, describe)
        rec = path["reconciliation"]
        for ref in rec.pop("_inputs", ()):
            refs[ref] = None
        evidence = [{"source": source, "source_version": self.versions[source], "sheet": ws, "cell": addr}
                    for ws, addr in refs]
        result = {"saved_value": path["anchor"]["value"]}
        if rec["status"] == "matches_cache":
            result["recomputed"] = rec["recomputed"]
        limits = sorted(set(path["coverage"]["inputs"]["limits"] + path["coverage"]["consumers"]["limits"]))
        if not path["edges"]:
            limits.append("no_static_edge_observed")
        record = _record(self.state, "path", {
            "workbook_version": self.version, "source": source, "source_version": self.versions[source],
            "name": f"{sheet}!{root[1]}", "scope": "shown_static_formula_edges", "path": path,
            "evidence": evidence, "result": result, "complete": bool(path["edges"]), "limitations": limits,
        })
        return {"id": record["id"], "evidence_id": record["id"], **path, "limitations": limits}

    def _decision_table(self, source, **arguments):
        from .decision_table import inspect_table

        return inspect_table(self, source, **arguments)

    def _claim_scope(self, source, **arguments):
        from .claim_scope import inspect_scope

        return inspect_scope(self, source, **arguments)

    def _trace(self, source, sheet, cell, direction, depth=2):
        if type(depth) is not int or not 1 <= depth <= 8 or direction not in {"precedents", "dependents"}:
            raise ValueError("Specify precedents/dependents and depth 1..8")
        if source not in self.graphs:
            self.graphs[source] = DependencyGraph(self._book(source))
        result = getattr(self.graphs[source], direction)(sheet, cell, depth, 30)
        return {
            "cells": [self._cell(source, x["sheet"], x["cell"]) for x in result["nodes"]],
            "edges": result["edges"],
            "issues": result["issues"],
            "scope": result["completeness"]["scope"],
            "range_policy": result["range_policy"],
            "cycles": result["cycles"],
            "limitations": result["completeness"]["reasons"],
        }

    def unchanged_input(self, source, sheet, cell, excluded):
        """Only reuse formula inputs with a complete, disjoint chain of precedents."""
        if source not in self.graphs:
            self.graphs[source] = DependencyGraph(self._book(source))
        path = self.graphs[source].precedents(sheet, cell, depth=10, max_nodes=100)
        return (path["completeness"]["complete"] and not path["cycles"]
                and all((source, node["sheet"], node["cell"]) not in excluded for node in path["nodes"]))

    def _refs(self, source, items):
        if not isinstance(items, list) or not 1 <= len(items) <= 30:
            raise ValueError("Declare 1..30 input cells")
        refs, values = [], {}
        for item in items:
            alias = item["name"]
            if not isinstance(alias, str) or not 1 <= len(alias) <= 100 or alias in values:
                raise ValueError("Each input must have a unique alias")
            book = item.get("source", source)
            row = self._cell(book, item["sheet"], item["cell"])
            record = self.lookup(row["id"])
            if not record["present"]:
                raise ValueError("Declared input is missing: " + row["sheet"] + "!" + row["cell"])
            refs.extend(record["evidence"])
            values[alias] = record["value"]
        return refs, values

    def _python(self, source, name, description, code, inputs, control_json, parameters_json="{}"):
        if not all(
            isinstance(v, str) and 0 < len(v.strip()) <= cap
            for v, cap in ((name, 100), (description, 400), (code, 12000), (control_json, 10000))
        ):
            raise ValueError("Invalid check name, description, code or control case")
        control = json.loads(control_json)
        if (
            not isinstance(control, dict)
            or not isinstance(control.get("values"), dict)
            or not isinstance(control.get("params", {}), dict)
            or "expected" not in control
        ):
            raise ValueError("control_json requires values, expected and optional params")
        _, real_inputs = self._refs(source, inputs)
        if set(control["values"]) != set(real_inputs):
            raise ValueError("The control and workbook run must declare the same input aliases")
        test = sandbox_request(
            "script", {"code": code, "values": control["values"], "params": control.get("params", {})}
        )
        if not same_result(test["result"], control["expected"]):
            expected = json.dumps(control["expected"], ensure_ascii=False)[:130]
            actual = json.dumps(test["result"], ensure_ascii=False)[:130]
            raise ValueError(f"Control did not match. Expected {expected}. The script returned {actual}. "
                             "Reconcile the code with the independently chosen control.")
        registered = _record(
            self.state,
            "check",
            {
                "workbook_version": self.version,
                "source": source,
                "source_version": self.versions[source],
                "evidence": [],
                "name": name,
                "description": description,
                "code": code,
                "control": control,
                "versions": test["versions"],
                "code_version": hashlib.sha256(code.encode()).hexdigest(),
                "input_names": sorted(real_inputs),
                "result_type": json_kind(control["expected"]),
            },
        )
        script_path = self.state / "checks" / (registered["id"] + ".py")
        if not script_path.is_file():
            atomic_write(script_path, code.encode("utf-8"))
        return self._repeat(source, registered["id"], inputs, parameters_json)

    def _repeat(self, source, check_id, inputs, parameters_json="{}"):
        check = self.lookup(check_id)
        if not check or check["kind"] != "check":
            raise ValueError("Check ID is not registered for this workbook")
        refs, values = self._refs(source, inputs)
        if sorted(values) != check.get("input_names", sorted(check["control"]["values"])):
            raise ValueError("Input aliases must match the registered check")
        params = json.loads(parameters_json)
        if not isinstance(params, dict) or len(encoded(params)) > 10000:
            raise ValueError("parameters_json must be a bounded JSON object")
        payload = {"code": check["code"], "values": values, "params": params}
        run = sandbox_request("script", payload, self._verified_path(source))
        if json_kind(run["result"]) != check.get("result_type", json_kind(check["control"]["expected"])):
            raise ValueError("Result type does not match the registered control")
        # A raw XLSX can expose additional cells. Check if declared inputs alone
        # reproduce the result before allowing a financial finding to cite it.
        try:
            replay = sandbox_request("script", payload)
            reproduced = same_result(replay["result"], run["result"])
        except ValueError:
            reproduced = False
        limits = [] if reproduced else ["result_not_reproduced_from_declared_cell_values"]
        record = _record(
            self.state,
            "script",
            {
                "workbook_version": self.version,
                "source": source,
                "source_version": self.versions[source],
                "check_id": check_id,
                "code": check["code"],
                "name": check["name"],
                "description": check["description"],
                "control": check["control"],
                "inputs": inputs,
                "values": values,
                "parameters": params,
                "result": run["result"],
                "versions": run["versions"],
                "log": run["log"],
                "evidence": refs,
                "code_version": check.get("code_version")
                or hashlib.sha256(check["code"].encode()).hexdigest(),
                "declared_inputs_reproduced": reproduced,
                "complete": reproduced,
                "limitations": limits,
            },
        )
        return {
            key: record[key]
            for key in (
                "id",
                "evidence_id",
                "check_id",
                "code_version",
                "kind",
                "result",
                "versions",
                "evidence",
                "complete",
                "limitations",
            )
        }

    def _scenario(self, source, changes, targets):
        if (
            not isinstance(changes, list)
            or not 1 <= len(changes) <= 20
            or not isinstance(targets, list)
            or not 1 <= len(targets) <= 12
        ):
            raise ValueError("Select 1..20 changes and 1..12 targets")
        refs, edits, outputs = [], [], []
        for items, dest in ((changes, edits), (targets, outputs)):
            seen = set()
            for item in items:
                row = self._cell(source, item["sheet"], item["cell"])
                key = row["sheet"], row["cell"]
                if key in seen:
                    raise ValueError("Duplicate scenario address")
                seen.add(key)
                refs.extend(self.lookup(row["id"])["evidence"])
                rec = {"sheet": key[0], "cell": key[1]}
                if dest is edits:
                    v = item["value"]
                    if isinstance(v, str) and not v.startswith("=") and len(v) <= 80:
                        v = float(v)
                    if not (
                        (type(v) in (int, float) and math.isfinite(v))
                        or (isinstance(v, str) and v.startswith("=") and len(v) <= 2000)
                    ):
                        raise ValueError("Scenario value must be a finite number or formula")
                    rec["value"] = v
                dest.append(rec)
        params = {"changes": edits, "targets": outputs, "abs_tol": 1e-7, "rel_tol": 1e-8}
        try:
            links = self._book(source).external_links
            if links:
                raise ValueError(
                    f"В книге зарегистрировано внешних связей Excel: {len(links)}. "
                    "Полный пересчёт потребовал бы проверки внешних зависимостей. "
                    "База, сценарий и денежный эффект не подтверждены."
                )
            run = sandbox_request("scenario", params, self._verified_path(source))
        except ValueError as exc:
            record = _record(
                self.state,
                "scenario",
                {
                    "workbook_version": self.version,
                    "source": source,
                    "source_version": self.versions[source],
                    "parameters": params,
                    "result": {"changes": [], "targets": []},
                    "versions": {},
                    "evidence": refs,
                    "complete": False,
                    "limitations": [str(exc)[:500]],
                },
            )
            return {k: record[k] for k in ("id", "kind", "complete", "limitations", "evidence")}
        content = base64.b64decode(run.pop("scenario_xlsx"), validate=True)
        digest = hashlib.sha256(content).hexdigest()
        file = self.state / "scenarios" / (digest + ".xlsx")
        if not file.exists():
            atomic_write(file, content)
        limits = (
            []
            if all(x["baseline_matches"] for x in run["result"]["targets"])
            else ["baseline_not_reconciled_or_target_unavailable"]
        )
        record = _record(
            self.state,
            "scenario",
            {
                "workbook_version": self.version,
                "source": source,
                "source_version": self.versions[source],
                "parameters": params,
                "result": run["result"],
                "versions": run["versions"],
                "scenario_file": {"sha256": digest, "size": len(content)},
                "evidence": refs,
                "complete": not limits,
                "limitations": limits,
            },
        )
        return {
            k: record[k]
            for k in (
                "id",
                "evidence_id",
                "kind",
                "result",
                "complete",
                "limitations",
                "versions",
                "evidence",
            )
        }
