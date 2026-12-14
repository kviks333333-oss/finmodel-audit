"""Model-selected workbook reads and citation edits for a rejected audit draft."""

import json
from copy import deepcopy

READ_TOOLS = {"read_range", "search", "trace", "locate_table_labels", "read_intersections", "inspect_calculation_path", "inspect_decision_table", "inspect_claim_scope"}
_ID_LISTS = {"evidence_ids", "finding_ids", "affected_finding_ids", "label_ids"}
_ID_FIELDS = {"supersedes", "scenario_id", "check_id", "value_id", "decision_id"}


def publication_history(outgoing, name):
    """Recover the actual draft and subsequent tool receipts from the checkpoint."""
    reads = []
    for index in range(len(outgoing) - 1, 0, -2):
        reply = outgoing[index]
        call = outgoing[index - 1].get("function_call", {})
        if reply.get("role") != "function" or reply.get("name") != call.get("name"):
            break
        result = json.loads(reply["content"])
        if not isinstance(result, dict):
            break
        if call["name"] == name and result.get("issues"):
            return call.get("arguments", {}), result, list(reversed(reads))
        if call["name"] not in READ_TOOLS:
            break
        if len(reads) < 2:
            reads.append((call, result))
    return None, {}, list(reversed(reads))


def repair_answer_citations(model, outgoing):
    """Offer one source-only edit for this turn. Resubmit to the ordinary publication checks."""
    if not outgoing or outgoing[-1].get("name") != "answer_followup":
        return None
    trace = model.meter.trace()
    if not trace or trace[-1].get("tool") != "answer_followup" or any(
        row.get("generation") == "chat_citations" for row in trace
    ):
        return None
    draft, verdict, _ = publication_history(outgoing, "answer_followup")
    if (not draft or verdict.get("unresolved_citations") or draft.get("revised_sections") is not None
            or draft.get("affected_finding_ids") or verdict.get("status") != "needs_revision"):
        return None
    ids = draft.get("evidence_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(s, str) for s in ids):
        return None
    available, options = {}, {}
    lookup = model.publication.tools.lookup
    for cell in verdict.get("observed_cells", [])[:14]:
        address = cell["address"]
        receipt = model.history.citations.resolve(address, lookup)
        if receipt and receipt not in ids and address not in ids:
            handle = f"c{len(available)+1}"
            available[handle] = receipt
            options[handle] = cell
    if not options:
        return None
    from .question_review import _ask, _finish
    from .research_tools import array, obj

    payload = {"question": model.publication.goal, "answer": draft.get("answer"),
               "limitation": draft.get("limitation"), "issues": verdict["issues"], "options": options}
    schema = {"name": "choose_citations", "description": "Choose supporting cells for the existing answer.",
              "parameters": obj({"add": array({"type": "string", "enum": list(options)})}, ("add",))}
    prompt = """Проверь, можно ли обосновать свой ответ добавлением недостающих ссылок.
Выбери в add только коды подходящих ячеек из options. Сверь исходные значения, подписи, период,
единицу, масштаб и принадлежность к одной таблице. Для значений с разными единицами укажи
заголовки каждого показателя. Если сам ответ неверен или подтверждения нет, верни пустой список."""
    reply, revision = _ask(model, prompt, payload, 400, function=schema)
    if reply is None:
        return None
    selected = reply.get("add")
    action = None
    if isinstance(selected, list) and 0 < len(selected) <= len(options) and all(
        isinstance(k, str) and k in available for k in selected
    ):
        refs = list(dict.fromkeys([*ids, *(available[k] for k in selected)]))
        action = ("answer_followup", {**draft, "evidence_ids": refs})
    return _finish(model, revision, "chat_citations", action)


def short_proposal(previous, aliases, lookup):
    """Keep ID translation separate from authored text, including after a new read."""
    known = {real: handle for handle, real in aliases.items()}

    def short(ref):
        if not isinstance(ref, str):
            return ref
        if ref not in known and lookup(ref):
            handle = f"p{len(known) + 1}"
            known[ref] = handle
            aliases[handle] = ref
        return known.get(ref, ref)

    return map_reference_fields(previous, short)


def map_reference_fields(value, resolve):
    if isinstance(value, list):
        return [map_reference_fields(item, resolve) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in _ID_LISTS and isinstance(item, list):
            result[key] = [resolve(ref) for ref in item]
        elif key in _ID_FIELDS and item:
            result[key] = resolve(item)
        else:
            result[key] = map_reference_fields(item, resolve)
    return result


def inspection_receipts(reads, aliases, lookup):
    """Expose actual read cells, including blanks omitted by the ordinary digest."""
    known = {real: handle for handle, real in aliases.items()}
    pages = []
    for call, result in reads:
        items = [*result.get("cells", []), *result.get("read_cells", [])]
        for row in result.get("rows", []):
            items.extend(row.get("cells", []))
        for hit in result.get("intersections", []):
            items.extend(hit[key] for key in ("value", "row_heading", "column_heading") if key in hit)
            for alternative in hit.get("alternatives", []):
                items.extend(alternative[k] for k in ("value", "row_heading", "column_heading") if k in alternative)
        page = {"request": call, "status": result.get("status"), "cells": []}
        if result.get("limitations"):
            page["limitations"] = result["limitations"]
        used_chars = 0
        for index, item in enumerate(items[:40]):
            record = lookup(item.get("id"))
            if not record or record.get("kind") != "cell":
                continue
            real = record["id"]
            if real not in known:
                handle = f"r{len(known) + 1}"
                aliases[handle] = real
                known[real] = handle
            cell = {
                k: record.get(k)
                for k in ("source", "sheet", "cell", "value", "present")
            }
            # Read results may contain long workbook text. Keep full ordinary formulas
            # and show when a source exceeds the bounded publication context.
            for key, limit in (("value", 400), ("formula", 1400)):
                value = record.get(key)
                if isinstance(value, str) and len(value) > limit:
                    cell[key] = {"excerpt": value[:limit], "truncated": True}
                elif value is not None:
                    cell[key] = value
            used_chars += len(json.dumps(cell, ensure_ascii=False))
            if used_chars > 10000:
                page["omitted_cells"] = len(items) - index
                break
            page["cells"].append({"ref": known[real], **cell})
        pages.append(page)
    return pages


def apply_finding_edits(previous, edits, aliases):
    if not isinstance(previous, dict) or not isinstance(previous.get("sections"), list):
        raise TypeError("Для изменения ссылок требуется ранее отклонённый отчёт.")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
        raise ValueError("Укажи от 1 до 32 изменений.")
    proposal = deepcopy(previous)
    sections = {}
    for item in proposal["sections"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("section"), str)
            or item["section"] in sections
        ):
            raise ValueError("Сначала исправь структуру разделов полного отчёта.")
        sections[item["section"]] = item
    for edit in edits:
        if not isinstance(edit, dict) or not {"section", "index"} <= edit.keys():
            raise ValueError("Укажи section и index для каждого изменения.")
        fields = edit.keys() - {"section", "index"}
        if not fields or fields - {"add", "basis"}:
            raise ValueError(
                "Можно добавить ref и уточнить basis существующего пункта."
            )
        section, index = edit["section"], edit["index"]
        added = edit.get("add", [])
        findings = (
            sections.get(section, {}).get("findings", [])
            if isinstance(section, str)
            else []
        )
        if (
            not isinstance(findings, list)
            or type(index) is not int
            or not 0 <= index < len(findings)
        ):
            raise ValueError("Указан отсутствующий пункт отчёта. Первый index равен 0.")
        if (
            not isinstance(added, list)
            or len(added) > 40
            or (not added and "basis" not in edit)
        ):
            raise ValueError(
                "add должен содержать выбранные ref ячеек или результатов проверки."
            )
        for ref in added:
            if (
                not isinstance(ref, str)
                or ref not in aliases
                or aliases[ref].startswith("finding-")
            ):
                raise ValueError(
                    f"Для add требуется ref доказательства из материалов: {str(ref)[:80]}"
                )
        finding = findings[index]
        if not isinstance(finding, dict) or not isinstance(
            finding.get("evidence_ids"), list
        ):
            raise TypeError(
                "Пункт не содержит списка evidence_ids. Пришли исправленный отчёт."
            )
        if "basis" in edit:
            if not isinstance(edit["basis"], str):
                raise TypeError("basis должен быть одной категорией.")
            # The report contract validates this model-selected category.
            finding["basis"] = edit["basis"]
        finding["evidence_ids"] = list(
            dict.fromkeys([*finding["evidence_ids"], *added])
        )
    return proposal


def replace_rejected_findings(previous, edits, finding_issues):
    """Apply model-authored replacements only to indices actually rejected by the validator."""
    if not isinstance(previous, dict) or not isinstance(previous.get("sections"), list):
        raise ValueError("Для исправления пункта нужен ранее проверенный черновик.")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
        raise ValueError("Укажите от одного до 32 исправленных пунктов.")
    allowed = {(r.get("section"), r.get("index")) for r in finding_issues
               if isinstance(r, dict) and isinstance(r.get("section"), str) and type(r.get("index")) is int}
    proposal = deepcopy(previous)
    sections = {s["section"]: s.get("findings") for s in proposal["sections"]
                if isinstance(s, dict) and isinstance(s.get("section"), str)}
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"section", "index", "finding"}:
            raise ValueError("Нужны section, index и исправленный finding.")
        section, index, finding = edit["section"], edit["index"], edit["finding"]
        if not isinstance(section, str) or type(index) is not int or (section, index) not in allowed:
            raise ValueError("Исправлять можно только пункт из finding_issues.")
        items = sections.get(section)
        if not isinstance(items, list) or not 0 <= index < len(items) or not isinstance(finding, dict):
            raise ValueError("Исправленный пункт должен соответствовать позиции исходного черновика.")
        if finding.get("supersedes"):
            raise ValueError("Исправление отклонённого пункта не может заменить другую принятую находку.")
        allowed.remove((section, index))
        items[index] = finding
    return proposal
