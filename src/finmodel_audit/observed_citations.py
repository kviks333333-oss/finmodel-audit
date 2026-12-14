"""Select a returned, versioned cell by its physical address when saving a finding."""
import re

from langchain_core.tools import StructuredTool

from .references import normalize_cell

_CELL_ID = re.compile(r"cell_[a-f0-9]{24}\Z")
_SAVED_ID = re.compile(r"(?:cell|script|scenario|path|scope_check|decision)_[a-f0-9]{24}\Z")
_CITATION_TOOLS = {"record_finding", "record_cell_value", "record_cell_values", "publish_report", "answer_followup"}
_READS = {"overview", "search", "read_range", "trace", "inspect_answer_context", "inspect_value_context",
          "locate_table_labels", "read_intersections", "inspect_calculation_path", "inspect_claim_scope",
          "inspect_decision_table"}


def _cells(node, source, sheet=None):
    if isinstance(node, list):
        for child in node:
            yield from _cells(child, source, sheet)
    elif isinstance(node, dict):
        source = node.get("source", source)
        sheet = node.get("sheet", sheet)
        identifier = node.get("id") or node.get("value_id")
        address = node.get("cell")
        if (isinstance(identifier, str) and _CELL_ID.fullmatch(identifier) and isinstance(address, str)
                and isinstance(sheet, str) and isinstance(source, str)):
            yield identifier, source, sheet, address, str(node.get("value", ""))[:110]
        if "scenario_cell" in node and "value_cell" in node and isinstance(sheet, str) and isinstance(source, str):
            for role in ("scenario", "value"):
                receipt = node.get(role + "_id")
                cell = node.get(role + "_cell")
                if isinstance(receipt, str) and _CELL_ID.fullmatch(receipt) and isinstance(cell, str):
                    yield receipt, source, sheet, cell, str(node.get(role, ""))[:110]
        for child in node.values():
            if isinstance(child, (list, dict)):
                yield from _cells(child, source, sheet)


class ObservedCitations:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS returned_cells
                   (receipt TEXT PRIMARY KEY, source TEXT NOT NULL, sheet TEXT NOT NULL,
                    address TEXT NOT NULL, preview TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS returned_address ON returned_cells(source,sheet,address)")
        db.commit()

    def remember(self, name, result):
        if name not in _READS or not isinstance(result, dict) or result.get("error"):
            return
        rows = list(dict.fromkeys(_cells(result, result.get("source", "main"))))
        if rows:
            self.db.executemany("INSERT OR REPLACE INTO returned_cells VALUES(?,?,?,?,?)", rows)
            self.db.commit()

    def resolve(self, text, lookup):
        if "!" not in text or len(text) > 550:
            return None
        sheet, addr = text.strip().rsplit("!", 1)
        if sheet.startswith("'") and sheet.endswith("'"):
            sheet = sheet[1:-1].replace("''", "'")
        source = "main"
        if sheet.startswith("[") and "]" in sheet:
            source, sheet = sheet[1:].split("]", 1)
        try:
            addr = normalize_cell(addr)
        except ValueError:
            return None
        rows = self.db.execute("SELECT receipt FROM returned_cells WHERE source=? AND sheet=? AND address=?",
                               (source, sheet, addr))
        for (identifier,) in rows:
            record = lookup(identifier)
            if record and (record["kind"], record["source"], record["sheet"], record["cell"]) == ("cell", source, sheet, addr):
                return identifier
        return None

    def menu(self, arguments):
        # Rank suggestions only. The analyst must explicitly choose every source before resubmitting.
        words = set(re.findall(r"[^\W_]{3,}", str(arguments).casefold()))
        rows = self.db.execute("SELECT source,sheet,address,preview FROM returned_cells ORDER BY rowid DESC LIMIT 480")
        candidates = sorted(rows, key=lambda r: len(words.intersection(re.findall(r"[^\W_]{3,}", (r[1]+" "+r[3]).casefold()))), reverse=True)
        return [{"address": (f"[{src}]" if src != "main" else "") + sheet + "!" + addr, "value": value}
                for src, sheet, addr, value in candidates[:14]]

    def report_tool(self, method, lookup, operands=None):
        if method.__name__ not in _CITATION_TOOLS:
            return method
        tool = StructuredTool.from_function(method)

        def execute(**args):
            unresolved = []
            chosen_findings = None

            def sources(ref):
                nonlocal chosen_findings
                # A saved numeric finding names an exact, validated selection of a value plus labels.
                # Unwrap only that typed selection, never a free-text interpretation or an old revision.
                if isinstance(ref, str) and ref.startswith("finding-") and operands:
                    if chosen_findings is None:
                        chosen_findings = {row["finding_id"]: [row["value_id"], *row["label_ids"]] for row in operands()}
                    if ref in chosen_findings:
                        return chosen_findings[ref]
                return [resolve(ref)]

            def resolve(ref):
                if not isinstance(ref, str):
                    return ref
                if _SAVED_ID.fullmatch(ref):
                    if lookup(ref) is None:
                        unresolved.append(ref)
                    return ref
                identifier = self.resolve(ref, lookup)
                if identifier:
                    return identifier
                unresolved.append(ref)
                return ref

            def visit(value):
                if isinstance(value, list):
                    return [visit(item) for item in value]
                if not isinstance(value, dict):
                    return value
                result = dict(value)
                for key, item in value.items():
                    if key == "evidence_ids" and isinstance(item, list):
                        expanded = [source for ref in item for source in sources(ref)]
                        result[key] = list(dict.fromkeys(expanded)) if all(isinstance(r, str) for r in expanded) else expanded
                    elif key == "label_ids" and isinstance(item, list):
                        result[key] = [resolve(ref) for ref in item]
                    elif key == "value_id":
                        result[key] = resolve(item)
                    elif isinstance(item, (dict, list)):
                        result[key] = visit(item)
                return result

            reply = method(**visit(args))
            if isinstance(reply, dict) and (reply.get("issues") or reply.get("finding_issues")):
                return {**reply, "unresolved_citations": list(dict.fromkeys(unresolved))[:12],
                        "observed_cells": self.menu(args),
                        "citation_help": "Выбери нужные просмотренные адреса для evidence_ids, value_id или label_ids. "
                            "Для периода и единицы приложи также адрес подписи из той же строки или столбца. "
                            "Не повторяй прежний состав источников. Исправь только отклонённый пункт. "
                            "Если нужной ячейки нет в списке, можно передать её точный уже прочитанный адрес или открыть через read_range."}
            return reply

        return tool.model_copy(update={"func": execute,
            "description": tool.description + " For cell evidence use an observed Sheet!A1, [attachment.xlsx]Sheet!A1 or an issued cell ID. evidence_ids can reuse a saved numeric finding with its actual source cells."})
