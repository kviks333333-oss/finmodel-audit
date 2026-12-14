"""Search workbook captions by model-chosen words and retain their physical positions."""

from __future__ import annotations

import re
import unicodedata
from heapq import heappush, heapreplace

from .workbook import _address_parts, _column_letters


def _words(text):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", str(text)).casefold())


def locate_labels(book, read_cell, queries, sheet=None):
    """Return scoped, bounded search results, retaining independent matches on parallel tables."""
    if not isinstance(queries, list) or not 1 <= len(queries) <= 8:
        raise ValueError("Choose one to eight short caption queries")
    if any(not isinstance(q, str) or not 1 <= len(q) <= 80 or not _words(q) for q in queries):
        raise ValueError("Each caption query must contain searchable words")
    queries = list(dict.fromkeys(queries))
    needles = [tuple(_words(q)) for q in queries]
    search_numbers = any(len(n) == 1 and n[0].isdecimal() for n in needles)
    sheets = [book.sheets[sheet]] if sheet is not None else list(book.sheets.values())
    totals = [0] * len(queries)
    matches = [[] for _ in queries]
    serial = 0
    for ws in sheets:
        for cell in ws.cells.values():
            value = cell.value
            if cell.data_type == "e" or not (isinstance(value, str) or search_numbers and type(value) is int):
                continue
            words = tuple(_words(str(value)[:600]))
            if not words:
                continue
            tokens = set(words)
            serial += 1
            for i, needle in enumerate(needles):
                if not all(t in tokens for t in needle):
                    continue
                totals[i] += 1
                # Whole-caption matches precede captions containing extra words. Stable
                # worksheet order breaks ties. Bound memory even for ubiquitous terms.
                key = (int(words == needle), -len(words), -serial, ws.name, cell.address)
                if len(matches[i]) < 8:
                    heappush(matches[i], key)
                elif key > matches[i][0]:
                    heapreplace(matches[i], key)

    cells = {}

    def observe(ws, address):
        key = (ws.name, address)
        if key not in cells:
            receipt = read_cell(ws.name, address)
            cells[key] = {k: receipt[k] for k in ("id", "sheet", "cell", "value")}
            if isinstance(cells[key]["value"], str):
                cells[key]["value"] = cells[key]["value"][:180]
        return address

    hits = []
    for i, query in enumerate(queries):
        found = []
        for _, _, _, name, address in sorted(matches[i], reverse=True):
            ws = book.sheets[name]
            observe(ws, address)
            found.append({"sheet": name, "cell": address})
            if len(cells) >= 96:
                continue
            col, row = _address_parts(address)
            # A caption in the row above can name a whole group of columns. Return
            # nearby text verbatim rather than inferring which group owns the hit.
            for y in range(max(1, row - 1), row + 1):
                for x in range(max(1, col - 2), min(col + 1, 16384) + 1):
                    addr = f"{_column_letters(x)}{y}"
                    other = ws.cells.get(addr)
                    if other and isinstance(other.value, str) and other.data_type != "e" and other.value.strip():
                        observe(ws, addr)
        hits.append({"query": query, "total": totals[i], "matches": found})
    return {"queries": hits, "cells": list(cells.values()), "scope": "caption words in saved cell values",
            "sheets_searched": len(sheets), "max_matches_per_query": 8}
