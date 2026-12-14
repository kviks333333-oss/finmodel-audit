"""Bounded worksheet navigation. Labels, formulas and cell values stay in the tools."""

from xml.parsers import expat
from zipfile import BadZipFile, ZipFile

from .workbook import (
    WorkbookReadError,
    _address_parts,
    _column_letters,
    _part_path,
    _relationships,
    _xml,
)


def _extent(archive, part):
    # Dimension is normally in the header. For writers omitting it, inspect cell coordinates only.
    parser = expat.ParserCreate(namespace_separator="}")
    bounds = None
    dimension = None

    def element(name, attrs):
        nonlocal bounds, dimension
        tag = name.rsplit("}", 1)[-1]
        if tag == "dimension" and attrs.get("ref"):
            ref = attrs["ref"].upper()
            parts = ref.split(":")
            if len(parts) <= 2 and all(_address_parts(address) for address in parts):
                dimension = ref
        elif tag == "c" and attrs.get("r") and not dimension:
            x, y = _address_parts(attrs["r"])
            bounds = (
                (
                    min(bounds[0], x),
                    min(bounds[1], y),
                    max(bounds[2], x),
                    max(bounds[3], y),
                )
                if bounds
                else (x, y, x, y)
            )

    def reject_doctype(*args):
        raise WorkbookReadError("DTD in worksheet metadata")

    parser.StartDoctypeDeclHandler = reject_doctype
    parser.StartElementHandler = element
    with archive.open(part) as stream:
        for _ in range(32):
            block = stream.read(16384)
            parser.Parse(block, not block)
            if dimension:
                return dimension
            if not block:
                if bounds:
                    x1, y1, x2, y2 = bounds
                    return f"{_column_letters(x1)}{y1}:{_column_letters(x2)}{y2}"
                break
    return None


def resolve_read_source(tool, args, catalog):
    """Resolve an omitted source only for a unique exact sheet in a complete catalogue."""
    if "source" in args or len(catalog) < 2:
        return args
    if any(entry.get("omitted_sheets") or entry.get("metadata_incomplete") for entry in catalog):
        return args
    if tool in ("python_check", "repeat_check") and isinstance(args.get("inputs"), list):
        return {**args, "inputs": [resolve_read_source("read_range", row, catalog) if isinstance(row, dict) else row
                                   for row in args["inputs"]]}
    if tool not in ("read_range", "search", "trace", "inspect_calculation_path", "inspect_decision_table",
                    "inspect_claim_scope", "inspect_answer_context", "locate_table_labels", "read_intersections"):
        return args
    name = args.get("sheet")
    if not isinstance(name, str) or not name:
        return args
    matches = [entry["source"] for entry in catalog
               if any((row.get("sheet") if isinstance(row, dict) else row) == name for row in entry.get("sheets", []))]
    if len(matches) == 1 and matches[0] != "main":
        return {**args, "source": matches[0]}
    return args


def source_catalog(paths):
    catalogue = []
    limit = max(1, min(16, 48 // len(paths)))
    for alias, path in paths.items():
        item = {"source": alias, "sheets": []}
        catalogue.append(item)
        try:
            with ZipFile(path) as archive:
                office = next(
                    (
                        r["Target"]
                        for r in _relationships(archive, "").values()
                        if r.get("Type", "").endswith("/officeDocument")
                        and r.get("TargetMode") != "External"
                    ),
                    "xl/workbook.xml",
                )
                root = _part_path("", office)
                relations = _relationships(archive, root)
                sheets = []
                for sheet in _xml(archive, root).findall("{*}sheets/{*}sheet"):
                    rid = next(
                        (v for k, v in sheet.attrib.items() if k.endswith("}id")), None
                    )
                    rel = relations.get(rid, {})
                    if (
                        rel.get("Type", "").endswith("/worksheet")
                        and rel.get("TargetMode") != "External"
                    ):
                        sheets.append((sheet.get("name"), rel["Target"]))
                item["sheet_count"] = len(sheets)
                for name, target in sheets[:limit]:
                    extent = _extent(archive, _part_path(root, target))
                    item["sheets"].append({"sheet": name, "used_range": extent})
                if len(sheets) > limit:
                    item["omitted_sheets"] = len(sheets) - limit
        except (OSError, KeyError, BadZipFile, ValueError, expat.ExpatError):
            item["metadata_incomplete"] = True
    return catalogue
