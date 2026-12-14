"""Per-question initial audit answers, recomputed from immutable service-issued evidence."""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import math
import re

from .presentation import format_saved_value
from .research_report import _check_numeric_conclusion
from .research_report import PublicationError, _check_calculation_scope, _check_numbers, _evidence, _ids, _require_text
from .research_units import _format, _labels, _record_contexts, expressed_values, unit as monetary_unit
from .scenario_claims import (
    DECISION_HINT, bound_comparison, confirmed, depends_on_ranking,
    has_unproven_choice, needs_decision, ranking_item, verify_operands,
)

MAX_QUESTIONS = 40
MAX_UNPLANNED = 10
ANSWER_KINDS = ("value", "difference", "explanation")


def _layout(plan):
    ids = [f"q{i}" for i in range(1, len(plan["items"]) + 1)]
    rules = plan.get("requirements", {})
    errors = {}
    for qid in ids:
        rule = rules.get(qid, {})
        if plan.get("require_kinds") and rule.get("kind") not in ANSWER_KINDS:
            errors[qid] = "Пока не удалось определить, какое значение или расчёт подтвердит этот пункт."
        if rule.get("invalid_dependencies") or any(i not in ids for i in rule.get("depends_on", [])):
            errors[qid] = "Зависимость должна указывать на существующий пункт плана."
    ordered = []
    remaining = list(ids)
    while remaining:
        ready = [qid for qid in remaining if not any(dep in remaining for dep in rules.get(qid, {}).get("depends_on", []))]
        if not ready:
            for qid in remaining:
                errors[qid] = "Обнаружена циклическая зависимость в плане. Уточните связи между вопросами."
            ordered.extend(remaining)
            break
        ordered.extend(ready)
        remaining = [qid for qid in remaining if qid not in ready]
    return ordered, errors


def set_plan(state, question, items, *, require_kinds=False):
    question = _require_text(question, "question", 6000)
    if not isinstance(items, list):
        raise PublicationError("Передайте список пунктов вопроса.")
    plan = state.get("question_plan")
    if plan and plan["question"] != question:
        raise PublicationError("План относится к другому вопросу аналитика.")
    # Old interrupted sessions may contain only the original question with no
    # recognized answer type. Replace that unusable plan before publication; a
    # previously supported item or a valid obligation always keeps its identity.
    if (plan and plan.get("require_kinds") and plan["items"] and not state["revisions"]
            and not any(r.get("kind") in ANSWER_KINDS for r in plan.get("requirements", {}).values())
            and not any(a["spec"]["kind"] != "unresolved" for a in plan["answers"].values())
            and any(isinstance(i, dict) and i.get("kind") in ANSWER_KINDS for i in items)):
        plan = None
        require_kinds = True
    if plan and (plan["items"] or not items):
        if require_kinds and not state["revisions"]:
            plan["require_kinds"] = True
        if plan["items"] and not state["revisions"]:
            existing = {text.casefold() for text in plan["items"]}
            updates = [item for item in items if isinstance(item, dict) and isinstance(item.get("question"), str)
                       and item["question"].strip().casefold() in existing]
            if updates:
                extend_plan(plan, updates)
        return "existing"
    if state["revisions"]:
        raise PublicationError("Первоначальный отчёт уже опубликован.")
    plan = {"question": question, "items": [], "answers": {}, "require_kinds": require_kinds or bool(plan and plan.get("require_kinds"))}
    extend_plan(plan, items)
    state["question_plan"] = plan
    return "recorded"


def extend_plan(plan, missing):
    if not isinstance(missing, list):
        raise PublicationError("missing_items должен содержать список уточняющих вопросов.")
    identifiers = {text.casefold(): f"q{i}" for i, text in enumerate(plan["items"], 1)}
    overflow = set(text.casefold() for text in plan.get("unplanned_questions", []))
    _, previous_errors = _layout(plan)
    added = []
    for raw in missing[:120]:
        text = _require_text(raw.get("question") if isinstance(raw, dict) else raw, "question", 1200)
        _check_calculation_scope({"question": text}, [])
        key = text.casefold()
        if key in overflow:
            continue
        if key not in identifiers and len(plan["items"]) < MAX_QUESTIONS:
            plan["items"].append(text)
            identifiers[key] = f"q{len(plan['items'])}"
            added.append(identifiers[key])
        if key not in identifiers:
            plan["coverage_gap"] = f"В плане достигнут предел {MAX_QUESTIONS} пунктов. Остались дополнительные вопросы."
            overflow.add(key)
            unplanned = plan.setdefault("unplanned_questions", [])
            if len(unplanned) < MAX_UNPLANNED:
                unplanned.append(text)
            continue
        if isinstance(raw, dict):
            plan["require_kinds"] = True
            qid = identifiers[key]
            rules = plan.setdefault("requirements", {})
            old = rules.get(qid, {})
            kind = raw.get("kind")
            deps = raw.get("depends_on", [])
            invalid = not isinstance(deps, list) or len(deps) > MAX_QUESTIONS or any(
                not isinstance(dep, str) or not re.fullmatch(r"q[1-9][0-9]?", dep) for dep in deps)
            depends_on = [] if invalid else list(dict.fromkeys(deps))
            if old.get("kind") in ANSWER_KINDS and qid not in previous_errors:
                if kind != old["kind"]:
                    raise PublicationError("Вид действующего пункта плана нельзя заменить другой обязанностью.")
                # A reviewer can add a previously missed prerequisite, but cannot silently remove one.
                depends_on = list(dict.fromkeys([*old.get("depends_on", []), *depends_on]))
            rules[qid] = {"kind": kind if kind in ANSWER_KINDS else None, "depends_on": depends_on,
                          **({"requires_decision": True} if old.get("requires_decision") or raw.get("requires_decision") is True else {}),
                          **({"invalid_dependencies": True} if invalid else {})}
    if len(missing) > 120:
        plan["coverage_gap"] = "Список дополнительных вопросов превысил лимит обработки. Полный охват требует проверки."
    return added


def _percent_factor(fmt, value):
    # Only an active % scales Excel's stored fraction by 100. A quoted % displays the original number.
    sections = (fmt or "").split(";")
    if len(sections) > 4 or re.search(r"\[\s*[<>=]", fmt or ""):
        return None
    index = 1 if value < 0 and len(sections) > 1 else 2 if value == 0 and len(sections) > 2 else 0
    mask = sections[index]
    bare = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|[_*].', "", mask)
    if "%" in bare:
        return 100 if bare.count("%") == 1 else None
    if re.search(r'"\s*%\s*"|\\%', mask):
        return 1
    return None


def _operand(report, spec):
    if isinstance(spec, dict) and "calculation_id" in spec:
        if set(spec) - {"calculation_id", "result_path"} or not isinstance(spec["calculation_id"], str):
            raise PublicationError("Для результата расчёта укажите calculation_id и путь к числу в result_path.")
        path = spec.get("result_path", "")
        if not isinstance(path, str) or len(path) > 200 or path.count(".") > 12:
            raise PublicationError("result_path должен быть коротким путём в результате расчёта.")
        record, = report._records([spec["calculation_id"]])
        refs = _evidence([record])
        if (record.get("kind") != "script" or not record.get("complete")
                or not record.get("declared_inputs_reproduced") or not refs):
            raise PublicationError("Нужен воспроизведённый результат проверочного расчёта со ссылками на исходные ячейки.")
        result = record.get("result")
        parent = None
        for key in path.split(".") if path else []:
            parent = result
            if isinstance(result, dict) and key in result:
                result = result[key]
            elif isinstance(result, list) and key.isdecimal() and len(key) <= 6 and int(key) < len(result):
                result = result[int(key)]
            else:
                raise PublicationError("Выбранный result_path отсутствует в результате проверочного расчёта.")
        if type(result) not in (float, int) or not math.isfinite(result):
            raise PublicationError("Выберите одно конечное число из сохранённого результата расчёта.")
        title = str(record.get("name") or "Проверочный расчёт")
        if path:
            title += " · " + path
        # A script's percentage with explicit '%' is already expressed in percentage units.
        percent = 1 if isinstance(parent, dict) and parent.get("unit") == "%" else None
        point = {**record, "sheet": refs[0]["sheet"], "source": refs[0]["source"], "source_version": refs[0]["source_version"]}
        return {"title": title, "point": point, "refs": [record], "number": Decimal(str(result)), "percent": percent}
    if not isinstance(spec, dict) or set(spec) - {"value_id", "label_ids", "selection", "group_ids"} or not {"value_id", "label_ids"} <= set(spec):
        raise PublicationError("Для величины нужны только value_id и label_ids с подтверждёнными подписями.")
    finding = report._cell_value_entry("business", spec["value_id"], spec["label_ids"])
    records = report._records(finding["evidence_ids"])
    point = records[0]
    title = finding["title"]
    if "group_ids" in spec:
        from .grouped_heading import grouped_heading

        group = _ids(spec["group_ids"], "group_ids")
        if len(group) != 4 or "selection" in spec:
            raise PublicationError("Для группы нужны две подписи и подтверждение параллельной таблицы.")
        support = report._records(group)
        if any(r["kind"] != "cell" or not r.get("complete") or not r.get("present")
               or r.get("data_type") in {"e", "b", "d"} for r in support):
            raise PublicationError("Не все ячейки группы подтверждены.")
        cells = {r["id"]: r for r in [*records, *support]}
        if grouped_heading(cells, point["id"], [r["id"] for r in records[1:]]) != group:
            raise PublicationError("Заголовок группы не подтверждён разметкой и формулой соседнего блока.")
        title = support[0]["value"].strip() + " · " + title
        records = [*records, *support]
    if "selection" in spec:
        from .research_tools import _literal_caption
        from .workbook import _address_parts
        sel = spec["selection"]
        if not isinstance(sel, dict) or set(sel) != {"selector_id", "axis_value_id", "axis_header_id"}:
            raise PublicationError("Для выбранного периода приложите ячейку настройки, ось и её заголовок.")
        selector, key, axis = report._records([sel[k] for k in ("selector_id", "axis_value_id", "axis_header_id")])
        scope = point["source"], point["source_version"]
        if any(r["kind"] != "cell" or not r.get("complete") or not r.get("present") or
               r.get("data_type") in {"e", "b"} or (r["source"], r["source_version"]) != scope
               for r in (selector, key, axis)):
            raise PublicationError("Нужны исходные ячейки выбранного периода той же версии книги.")
        if (key["value"] is None or _literal_caption(selector["value"]) != _literal_caption(key["value"])
                or axis["sheet"] != point["sheet"] or key["sheet"] != point["sheet"] or
                not isinstance(axis["value"], str) or not axis["value"].strip()):
            raise PublicationError("Период должен совпадать с наблюдаемой строкой или столбцом таблицы.")
        x, y = _address_parts(point["cell"])
        a, b = _address_parts(axis["cell"])
        kx, ky = _address_parts(key["cell"])
        captions = {_address_parts(h["cell"]) for h in records[1:]}
        if not ((kx == a and ky == y and y > b and x != a and (x, b) in captions) or
                (ky == b and kx == x and x > a and y != b and (a, y) in captions)):
            raise PublicationError("Операнд должен быть пересечением выбранной оси и заголовка показателя.")
        title += " · " + str(axis["value"]).strip() + " " + str(key["value"])
        records = [*records, selector, axis, key]
    return {"title": title, "point": point, "refs": records,
            "number": Decimal(str(point["value"])), "percent": _percent_factor(point.get("number_format"), point["value"])}


def _normal(text):
    return " ".join(re.findall(r"\w+|[%$€£₽¥]", text.casefold()))


def _resolve_units(operands, supplied, unit_refs, scale):
    if _normal(supplied) in {"в единицах книги", "единицы книги", "workbook units"}:
        supplied = ""
    percentages = [op["percent"] for op in operands]
    if any(factor is not None for factor in percentages) or scale in {"percent", "percentage_points"}:
        expected = "percent" if len(operands) == 1 else "percentage_points"
        if not all(factor is not None for factor in percentages) or scale not in {None, expected}:
            raise PublicationError("Для процента нужен формат процента у каждой ячейки. Для разности ставок "
                                   "укажите percentage_points, для одной ставки percent.")
        permitted = ({"%", "процент", "проценты", "percent"} if expected == "percent" else
                     {"п п", "процентных пункта", "процентных пунктов", "percentage points", "pp", "%", "пп"})
        if supplied and _normal(supplied) not in permitted:
            raise PublicationError("Единица ответа должна соответствовать проценту или процентным пунктам.")
        return [op["number"] * op["percent"] for op in operands], ("%" if len(operands) == 1 else "п.п."), expected
    if scale not in {None, "raw"}:
        raise PublicationError("Допустимые scale: raw, percent, percentage_points.")
    if supplied and ("%" in supplied or _normal(supplied) in {"п п", "пп", "percent", "процент", "pp"}):
        raise PublicationError("Шкала процентов не подтверждена форматами выбранных ячеек.")
    dims, divisors = [], []
    for op in operands:
        context = _record_contexts(op["point"], _labels([*op["refs"], *unit_refs]))
        if not context and _format(op["point"].get("number_format"))[0]:
            raise PublicationError("Подпись единицы противоречит формату ячейки. Уточните источник.")
        dims.append(context[0][0] if context else {})
        divisors.append(context[0][1] if context else 1)
    claimed = monetary_unit(supplied)
    for key in ("currency", "scale"):
        known = {d[key] for d in dims if key in d}
        if key == "currency" and known == {"$", "USD"}:
            known = {"USD"}
        if len(known) > 1 or (len(operands) == 2 and known and any(key not in d for d in dims)):
            raise PublicationError("У операндов расходятся подтверждённые единицы или масштаб. Уточните их источники.")
    if supplied:
        for op in operands:
            records = [*op["refs"], *unit_refs]
            if claimed and not any(math.isclose(v, 1.0, rel_tol=1e-14, abs_tol=0)
                                   for v in expressed_values(claimed, [(op["point"], [1.0])], records)):
                raise PublicationError("Единица или масштаб не совпадают с сохранённым числом. Приложите местную "
                                       "подпись единицы без пересчёта величины.")
            # A denominator or other physical unit needs literal context in the cited sheet.
            extra = [word for word in _normal(supplied).split() if not monetary_unit(word)
                     and word not in {"в", "на", "per", "за", "of", "in", "сша", "us"}]
            local_text = " ".join(_normal(str(r.get("value", ""))) for r in records
                                  if r.get("sheet") == op["point"]["sheet"]
                                  and r.get("source") == op["point"].get("source"))
            if (not claimed and not extra) or any(word not in local_text.split() for word in extra):
                raise PublicationError("Приложите прочитанную подпись запрошенной единицы на том же листе "
                                       "или передайте её исходную формулировку.")
    elif len(operands) == 2 and not all(dims):
        if len({(op["point"].get("source"), op["point"]["sheet"]) for op in operands}) > 1:
            raise PublicationError("Для сравнения данных из разных листов подтвердите общую единицу.")
    if not supplied:
        dim = dims[0]
        currency = dim.get("currency", "")
        magnitude = {1000: "тыс.", 10**6: "млн", 10**9: "млрд", 10**12: "трлн"}.get(dim.get("scale"), "")
        # For a scaling Excel display mask only raw workbook units are guaranteed.
        supplied = " ".join(filter(None, (magnitude, currency))) or "в единицах книги"
        if any(divisor != 1 for divisor in divisors):
            supplied = "в единицах книги"
    return [op["number"] for op in operands], supplied, "raw"


def _sources_signature(records):
    fields = ("id", "value", "formula", "number_format", "result", "complete", "evidence")
    data = [{key: r.get(key) for key in fields} for r in records]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


_TWO_TERMS = re.compile(r"=\s*\$?([A-Z]{1,3})\$?([1-9]\d*)\s*([+-])\s*\$?([A-Z]{1,3})\$?([1-9]\d*)\s*", re.I)


def formula_terms(formula):
    """Only direct local references. Do not treat ranges, external links or dynamic formulas as sums."""
    m = _TWO_TERMS.fullmatch(formula or "")
    if m:
        return (m[1]+m[2]).upper(), m[3], (m[4]+m[5]).upper()
    return None


def operation_view(report, spec, item):
    """The ordered inputs of a rendered answer. A disclosed component is not itself a net effect."""
    name = None
    if spec["kind"] == "difference":
        terms, sign = [spec["left"], spec["right"]], "-"
    elif spec["kind"] == "value" and spec.get("components"):
        total = _operand(report, spec["left"])
        formula = formula_terms(total["point"].get("formula"))
        if not formula:
            return None
        name, terms, sign = total["title"], spec["components"], formula[1]
    else:
        return None
    inputs = [_operand(report, term) for term in terms]
    if any(row["point"]["kind"] != "cell" for row in inputs):
        return None
    return {
        "inputs": [{"label": row["title"], "sheet": row["point"]["sheet"],
                    "cell": row["point"]["cell"], "source": row["point"]["source"]} for row in inputs],
        "operation": sign, "unit": item.get("unit"),
        **({"total": name} if name else {}),
    }


def _breakdown(report, target, components, unit):
    if not isinstance(components, list) or len(components) != 2:
        raise PublicationError("Приложите обе составляющие формулы.")
    inputs = [_operand(report, op) for op in components]
    points = [op["point"] for op in (target, *inputs)]
    if (any(p["kind"] != "cell" for p in points) or len({p["id"] for p in points}) != 3
            or len({(p["source"], p["source_version"], p["sheet"]) for p in points}) != 1):
        raise PublicationError("Требуются итог и два разных входа на одном листе той же книги.")
    terms = formula_terms(points[0].get("formula"))
    if not terms or (terms[0], terms[2]) != (points[1]["cell"], points[2]["cell"]):
        raise PublicationError("Ссылки или порядок операндов не совпадают с исходной формулой.")
    values, common, scale = _resolve_units(inputs, "", [], None)
    if common != unit or scale != "raw" or any(
        _resolve_units([op], "", [], None)[1] != unit for op in inputs
    ):
        raise PublicationError("Для итога и составляющих нужны совпадающие единицы.")
    expected = values[0] + values[1] if terms[1] == "+" else values[0] - values[1]
    if abs(expected - target["number"]) > Decimal("0.00000001"):
        raise PublicationError("Сохранённый итог не совпадает с пересчётом по указанным ячейкам.")
    parts = [f"«{op['title']}» ({op['point']['cell']}) {format_saved_value(float(value))} {unit}"
             for op, value in zip(inputs, values)]
    return (f"{parts[0]} {terms[1]} {parts[1]} = {format_saved_value(float(expected))} {unit}.",
            [r for op in inputs for r in op["refs"]])


def _render(report, spec, question="", requires_decision=False, *, scope=""):
    kind = spec.get("kind")
    required = {"value": {"left"}, "difference": {"left", "right"},
                "explanation": {"text", "evidence_ids"}, "unresolved": {"text"}}
    if not isinstance(kind, str) or kind not in required:
        raise PublicationError("Укажите kind: value, difference, explanation или unresolved.")
    options = {"unit", "unit_evidence_ids", "scale", "conclusion"} if kind in {"value", "difference"} else set()
    if kind == "value":
        options.add("components")
    if kind in {"value", "difference"}:
        options.add("part_of")
    if kind == "difference" and spec.get("decision_id"):
        options.add("table_heading_id")
    if kind == "explanation":
        options.add("finding_id")
    if kind != "unresolved":
        options.add("decision_id")
    if not required[kind] <= set(spec) or set(spec) - ({"id", "kind"} | required[kind] | options):
        raise PublicationError("Проверьте состав полей для выбранного вида ответа.")
    result = {"kind": kind, "status": "unresolved" if kind == "unresolved" else "answered"}
    decision_id = spec.get("decision_id")
    if decision_id is not None and (not isinstance(decision_id, str) or not decision_id):
        raise PublicationError(DECISION_HINT)
    if kind == "unresolved":
        text = _require_text(spec["text"], "text", 1000)
        if has_unproven_choice(text, []):
            text = "Выбор варианта остаётся открытым. Для проверки нужны сопоставимые значения и их источники."
        _check_calculation_scope({"text": text}, [])
        result["answer"] = text
        records = []
    elif kind == "explanation":
        text = _require_text(spec["text"], "text", 1400)
        ids = _ids(spec["evidence_ids"], "evidence_ids")
        if not 1 <= len(ids) <= (40 if "finding_id" in spec else 12):
            raise PublicationError("Для объяснения приложите от одного до двенадцати источников.")
        records = report._records(list(dict.fromkeys([*ids, *([decision_id] if decision_id else [])])))
        if not all(r.get("complete") and r.get("data_type") != "e" for r in records) or not _evidence(records):
            raise PublicationError("Объяснению нужен полный источник с адресом в книге.")
        if "finding_id" in spec:
            # The measured finding is already verified against the scenario and its independent
            # check on every read. Only its verbatim, conditional statement can use this route.
            entry = report.measured_finding(spec["finding_id"]) if isinstance(spec["finding_id"], str) else None
            if (not entry or decision_id or ids != entry["evidence_ids"]
                    or text != report.measured_answer(entry)):
                raise PublicationError("Изменился подтверждённый расчёт или его вывод. Сверьте ответ заново.")
        else:
            _check_numbers(text, records)
            _check_calculation_scope({"text": text}, records)
        result["answer"] = text
    else:
        for name in ("unit", "conclusion", "scale"):
            if spec.get(name) is not None and not isinstance(spec[name], str):
                raise PublicationError(f"Поле {name} должно быть строкой.")
        operands = [_operand(report, spec["left"])]
        if kind == "difference":
            operands.append(_operand(report, spec["right"]))
            if _operand_key(spec["left"]) == _operand_key(spec["right"]):
                raise PublicationError("Для разности выберите две разные исходные величины.")
            if bound_comparison(question) and all(op["point"]["kind"] == "cell" for op in operands):
                labels = [{str(r["value"]).strip().casefold() for r in op["refs"][1:]
                           if isinstance(r.get("value"), str)} for op in operands]
                if labels[0] == labels[1]:
                    raise PublicationError("Сравниваются значения одного показателя. Приложите величину "
                                           "условия и фактическую величину с их подписями за один период.")
        unit_ids = _ids(spec.get("unit_evidence_ids", []), "unit_evidence_ids")
        if len(unit_ids) > 8:
            raise PublicationError("Приложите до восьми источников единицы.")
        unit_refs = report._records(unit_ids)
        scopes = {(op["point"].get("source"), op["point"].get("source_version"), op["point"]["sheet"])
                  for op in operands}
        if any(r.get("kind") != "cell" or not r.get("complete") or r.get("data_type") == "e" or
               not isinstance(r.get("value"), str) or not r["value"].strip() or
               (r.get("source"), r.get("source_version"), r.get("sheet")) not in scopes for r in unit_refs):
            raise PublicationError("Источником единицы должна быть прочитанная текстовая ячейка на листе величины.")
        supplied = _require_text(spec["unit"], "unit", 100) if spec.get("unit") else ""
        scale = spec.get("scale")
        numbers, unit, scale = _resolve_units(operands, supplied, unit_refs, scale)
        records_by_id = {r["id"]: r for op in operands for r in op["refs"]}
        breakdown = ""
        if "part_of" in spec:
            context = spec["part_of"]
            if (not isinstance(context, dict) or set(context) != {"total","components"}
                    or scale != "raw" or supplied or decision_id or unit_refs or "components" in spec
                    or not isinstance(context["components"], list) or spec["left"] not in context["components"]):
                raise PublicationError("Сумма должна быть входом проверяемой формулы в исходных единицах.")
            total = _operand(report, context["total"])
            if _resolve_units([total], "", [], None)[1:] != (unit, "raw"):
                raise PublicationError("Единицы итога и составляющей не совпадают.")
            if kind == "difference" and spec["right"] not in context["components"]:
                raise PublicationError("Обе суммы должны быть входами подтверждённой формулы.")
            expression, inputs = _breakdown(report, total, context["components"], unit)
            records_by_id.update({r["id"]: r for r in [*total["refs"], *inputs]})
            breakdown = f"Расчёт «{total['title']}» ({total['point']['cell']}). {expression}"
            if (kind == "difference" and [spec["right"], spec["left"]] == context["components"]
                    and formula_terms(total["point"]["formula"])[1] == "-"):
                breakdown = "В исходной формуле порядок вычитания обратный. " + breakdown
        if "components" in spec:
            if scale != "raw" or decision_id or supplied or unit_refs:
                raise PublicationError("Для разбивки нужны исходные единицы без ручного пересчёта.")
            breakdown, inputs = _breakdown(report, operands[0], spec["components"], unit)
            records_by_id.update({r["id"]: r for r in inputs})
        records_by_id.update({r["id"]: r for r in unit_refs})
        if decision_id:
            receipt, = report._records([decision_id])
            records_by_id[receipt["id"]] = receipt
            if "table_heading_id" in spec:
                heading_id = spec["table_heading_id"]
                if not isinstance(heading_id, str) or heading_id != receipt.get("table_heading_id"):
                    raise PublicationError("Заголовок не относится к выбранному сравнению.")
                heading, = report._records([heading_id])
                if (heading["kind"] != "cell" or not heading.get("complete") or heading.get("formula")
                        or not isinstance(heading.get("value"), str) or not heading["value"].strip()
                        or any(heading.get(k) != receipt.get(k) for k in ("source", "sheet", "source_version"))):
                    raise PublicationError("Общий заголовок таблицы изменён или недоступен.")
                records_by_id[heading_id] = heading
        records = list(records_by_id.values())
        value = numbers[0] if kind == "value" else numbers[0] - numbers[1]
        if not math.isfinite(float(value)):
            raise PublicationError("Результат выходит за поддерживаемый числовой диапазон.")
        result.update(value=float(value), unit=unit, scale=scale)
        operand_unit = "%" if scale == "percentage_points" else unit
        parts = [f"«{' '.join(op['title'].split())}» — {format_saved_value(float(number))} {operand_unit}".rstrip(".") + "."
                 for op, number in zip(operands, numbers)]
        if kind == "difference":
            sign = "+" if value > 0 else ""
            parts.append(f"Первое значение минус второе — {sign}{format_saved_value(float(value))} {unit}".rstrip(".") + ".")
        result["answer"] = " ".join(parts)
        if "table_heading_id" in spec:
            result["answer"] = f"«{heading['value'].strip()}» ({heading['cell']}). " + result["answer"]
        if breakdown:
            result["answer"] += " " + breakdown
        if spec.get("conclusion"):
            conclusion = _require_text(spec["conclusion"], "conclusion", 500)
            arithmetic = {"kind": "script", "complete": True, "declared_inputs_reproduced": True,
                          "result": {"value": float(value / 100 if scale == "percent" else value), "unit": unit},
                          "number_format": operands[0]["point"].get("number_format"), "evidence": _evidence(records)}
            _check_numbers(conclusion, [*records, arithmetic])
            _check_numeric_conclusion(conclusion, records)
            result["conclusion"] = conclusion
            result["answer"] += " " + conclusion
    if kind != "unresolved" and (requires_decision or decision_id or
            ((kind in {"value", "difference"} or not _is_purpose_question(question)) and needs_decision(question))):
        decisions = [r for r in records if confirmed(r) and (not decision_id or r["id"] == decision_id)]
        if len(decisions) != 1:
            raise PublicationError(DECISION_HINT, code="decision_evidence", fields=("decision_id",))
        receipt = decisions[0]
        issue = verify_operands(receipt, [spec[key] for key in ("left", "right") if key in spec],
                                question, report._records, scope=scope)
        if issue or (kind == "explanation" and receipt["statement"] != result["answer"]):
            raise PublicationError(issue or DECISION_HINT, code="decision_evidence", fields=("decision_id",))
        if kind == "difference" and decision_id and not receipt.get("runner_up_tied"):
            first, second = receipt["winner"], receipt["runner_up"]
            if ({spec["left"].get("value_id"), spec["right"].get("value_id")} ==
                    {first["value_id"], second["value_id"]} and
                    all(isinstance(item["scenario"], str) for item in (first, second))):
                direction = "ниже" if receipt["objective"] == "min" else "выше"
                gap = f"{format_saved_value(abs(result['value']))} {unit}".rstrip()
                summary = f"У «{first['scenario']}» показатель на {gap} {direction}, чем у «{second['scenario']}»."
                result["answer"] = summary + " " + result["answer"]
        if kind in {"value", "difference"} and receipt["statement"] not in result["answer"]:
            result["answer"] += " " + receipt["statement"]
    result["evidence"] = _evidence(records)
    cells = {(r.get("source", "main"), r.get("source_version", report.version), r["sheet"], r["cell"]): r
             for r in records if r["kind"] == "cell"}
    for ref in result["evidence"]:
        record = cells.get((ref["source"], ref["source_version"], ref["sheet"], ref["cell"]))
        if record:
            for key in ("value", "formula", "number_format"):
                value = record.get(key)
                if key == "value" or value:
                    if isinstance(value, str) and len(value) > 800:
                        ref[key], ref["clipped"] = value[:800], True
                    else:
                        ref[key] = value
    result["evidence_ids"] = [r["id"] for r in records]
    artifacts = [r["id"] for r in records if r["kind"] != "cell"]
    if artifacts:
        result["artifact_ids"] = artifacts
    return result, _sources_signature(records)


def _is_purpose_question(question):
    return bool(re.search(r"назначение|для чего|какое решение помогает|what decision|purpose of", question, re.I))


def _render_planned(report, plan, qid, spec):
    if not plan:
        return _render(report, spec)
    if not isinstance(qid, str) or not re.fullmatch(r"q[1-9][0-9]?", qid) or int(qid[1:]) > len(plan["items"]):
        raise PublicationError("Укажите существующий id пункта плана.")
    rule = plan.get("requirements", {}).get(qid, {})
    question = plan["items"][int(qid[1:]) - 1]
    # A two-cell subtraction at an explicitly selected row is already reproducible.
    # It answers the narrower difference item, even if the user's wider goal is a decision.
    direct_difference = (spec.get("kind") == "difference" and isinstance(spec.get("left"), dict)
                         and isinstance(spec.get("right"), dict) and spec["left"].get("selection")
                         and spec["left"]["selection"] == spec["right"].get("selection"))
    overall = plan["question"]
    requires = rule.get("requires_decision", False) or (not direct_difference and depends_on_ranking(question, overall))
    if (len(plan["items"]) == 1 and not _is_purpose_question(question)
            and not direct_difference and overall != question):
        requires = requires or needs_decision(overall)
    if spec.get("decision_id") and not ranking_item(question, overall, requires):
        raise PublicationError("Ранжирование не подтверждает этот пункт. Приложите проверяемые величины "
                               "с их подписями за нужный период без decision_id.", code="decision_evidence")
    scope = f"{overall} {question}" if requires or spec.get("decision_id") or needs_decision(question) else ""
    return _render(report, spec, question, requires, scope=scope)


def _operand_key(spec):
    if "calculation_id" in spec:
        return (spec["calculation_id"], spec.get("result_path", ""))
    return (spec["value_id"], "")


def _check_kind(required, spec):
    kind = spec.get("kind")
    if kind != "unresolved" and required and kind != required:
        raise PublicationError(f"План требует ответ вида {required}. Передан ответ вида {kind}.")


def preview(report, state, spec):
    if not isinstance(spec, dict):
        raise PublicationError("Для проверки передайте объект ответа.")
    plan = state.get("question_plan")
    qid = spec.get("id")
    if plan and isinstance(qid, str):
        if qid not in {f"q{i}" for i in range(1, len(plan["items"]) + 1)}:
            raise PublicationError("Укажите существующий id пункта плана.")
        _, errors = _layout(plan)
        if qid in errors:
            raise PublicationError(errors[qid])
        _check_kind(plan.get("requirements", {}).get(qid, {}).get("kind"), spec)
    checked, _ = _render_planned(report, plan, qid, spec)
    return {k: checked[k] for k in ("kind", "status", "answer", "value", "unit", "scale") if k in checked}


def _check_dependencies(plan, qid, spec, stamps):
    deps = plan.get("requirements", {}).get(qid, {}).get("depends_on", [])
    if spec["kind"] == "unresolved":
        return {}
    missing = [dep for dep in deps if dep not in stamps]
    if missing:
        raise PublicationError("Сначала подтвердите исходные ответы: " + ", ".join(missing) + ".")
    if spec["kind"] == "value":
        for dep in deps:
            parent = plan["answers"][dep]["spec"]
            if parent["kind"] != "value":
                continue
            for total, part in ((parent, spec), (spec, parent)):
                context = part.get("part_of")
                if not total.get("components") or not context:
                    continue
                if (_operand_key(total["left"]) != _operand_key(context["total"]) or
                        [_operand_key(op) for op in total["components"]] !=
                        [_operand_key(op) for op in context["components"]]):
                    raise PublicationError("Итог и зависящая от него составляющая относятся к разным формулам.")
    if spec["kind"] == "difference":
        operands = {_operand_key(spec["left"]), _operand_key(spec["right"])}
        bound = set()
        for dep in deps:
            prerequisite = plan["answers"][dep]["spec"]
            if prerequisite["kind"] != "value":
                continue
            if prerequisite.get("decision_id") and prerequisite["decision_id"] != spec.get("decision_id"):
                raise PublicationError("Значения и разность должны ссылаться на одно проверенное сравнение.")
            source = _operand_key(prerequisite["left"])
            if source in bound:
                raise PublicationError("У исходных пунктов указана одна и та же величина. Подтвердите разные операнды.")
            if source not in operands:
                raise PublicationError(f"Выбранные операнды разности не включают подтверждённую величину {dep}.")
            bound.add(source)
    return {dep: stamps[dep] for dep in deps}


def _review_item(report, plan, qid, errors, prior, stamps):
    rule = plan.get("requirements", {}).get(qid, {})
    item = {"id": qid, "question": plan["items"][int(qid[1:]) - 1], "status": "pending",
            "required_kind": rule.get("kind"), "depends_on": rule.get("depends_on", [])}
    if rule.get("requires_decision"):
        item["requires_decision"] = True
    saved = plan["answers"].get(qid)
    try:
        if qid in errors:
            raise PublicationError(errors[qid])
        if not saved:
            return item
        spec = saved["spec"]
        _check_kind(rule.get("kind"), spec)
        checked, signature = _render_planned(report, plan, qid, spec)
        if signature != saved["signature"]:
            raise PublicationError("Исходные данные изменились. Требуется повторная проверка.")
        deps = _check_dependencies(plan, qid, spec, stamps)
        if deps != saved.get("dependencies", {}):
            raise PublicationError("Изменился исходный ответ. Повторно сверьте зависимый вывод.")
        if checked["status"] == "answered":
            stamps[qid] = hashlib.sha256(json.dumps(saved, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if deps:
                refs = {tuple(r.get(k) for k in ("source", "source_version", "sheet", "cell")): r
                        for answer in [checked, *(prior[dep] for dep in deps)] for r in answer["evidence"]}
                checked["evidence"] = list(refs.values())
                checked["evidence_ids"] = list(dict.fromkeys([*checked["evidence_ids"],
                                              *(ref for dep in deps for ref in prior[dep]["evidence_ids"])]))
                artifacts = list(dict.fromkeys(ref for answer in [checked, *(prior[dep] for dep in deps)]
                                               for ref in answer.get("artifact_ids", [])))
                if artifacts:
                    checked["artifact_ids"] = artifacts
        item.update(checked)
    except PublicationError as exc:
        item.update(status="unresolved", kind="unresolved", answer=str(exc), evidence=[], evidence_ids=[])
    if item.get("status") == "unresolved" and re.search(
        r"\b(?:inspect_\w+|evidence_ids|value_id|label_ids|decision_id|result\.statement)\b", item["answer"]
    ):
        item["answer"] = "По прочитанным ячейкам пока не удалось подтвердить этот вывод и его источники."
    return item


def explicit_questions(goal):
    """Keep distinct written questions visible even when the planner omitted one."""
    parts = [" ".join(s.split()) for s in re.split(r"[?？]+(?=\s|$)", goal)[:-1]]
    parts = list(dict.fromkeys(s + "?" for s in parts if any(c.isalpha() for c in s)))
    return {f"p{i}": s for i, s in enumerate(parts, 1)} if len(parts) > 1 else {}


def _coverage_gap(plan, by_id):
    if "question_proofs" not in plan:
        return ""
    remaining = explicit_questions(plan["question"])
    used = set()
    for row in plan["question_proofs"]:
        part, qid, quote = row["part"], row["id"], " ".join(row["quote"].split())
        answer = by_id.get(qid, {})
        if (part not in remaining or answer.get("status") != "answered" or len(quote) < 4
                or quote not in " ".join(answer["answer"].split()) or (qid, quote) in used):
            continue
        used.add((qid, quote))
        del remaining[part]
    return ("Требуется подтвердить ответ на вопрос «" + "» «".join(remaining.values())[:1100] + "»"
            if remaining else "")


def interpretation_digest(payload, qid, text):
    """Bind the interpretation to the reviewed question, answers, and exact source receipts."""
    data = json.dumps([payload, qid, text], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _review_payload(plan, by_id):
    items = [by_id[f"q{i}"] for i in range(1, len(plan["items"]) + 1)]
    gap = plan.get("coverage_gap") or plan.get("review_gap") or _coverage_gap(plan, by_id)
    result = {"question": plan["question"], "items": items,
            "complete": bool(items) and not gap and all(item["status"] == "answered" for item in items),
            **({"unplanned_questions": plan["unplanned_questions"]} if "unplanned_questions" in plan else {}),
            **({"coverage_gap": gap} if gap else {})}
    # Keep numeric proofs and dependency stamps independent of the final wording.
    if note := plan.get("interpretation"):
        qid, text = note["id"], note["text"]
        row = by_id.get(qid)
        if (row and row["status"] == "answered" and
                note["digest"] == interpretation_digest(result, qid, text)):
            row["conclusion"] = text
            row["answer"] = text + " " + row["answer"]
    return result


def review(report, state):
    plan = state.get("question_plan")
    if not plan:
        return None
    ordered, errors = _layout(plan)
    current, stamps = {}, {}
    for qid in ordered:
        current[qid] = _review_item(report, plan, qid, errors, current, stamps)
    return _review_payload(plan, current)


def invalidate_changed_evidence(state, affected):
    plan = state.get("question_plan")
    if not plan or not affected:
        return
    touched = {ref for fid in affected for ref in state["findings"][fid]["evidence_ids"]}
    for qid, saved in plan["answers"].items():
        spec = saved["spec"]
        linked = set(spec.get("evidence_ids", ())) | set(spec.get("unit_evidence_ids", ()))
        if spec.get("table_heading_id"):
            linked.add(spec["table_heading_id"])
        for component in spec.get("components", ()):
            linked.add(_operand_key(component)[0])
            linked.update(component.get("label_ids", []))
        for operand in ("left", "right"):
            if operand in spec:
                linked.add(_operand_key(spec[operand])[0])
                linked.update(spec[operand].get("label_ids", []))
        if touched & linked:
            saved.update(spec={"id": qid, "kind": "unresolved",
                               "text": "С этим ответом связан пересмотренный вывод. Требуется новая проверка."},
                         signature=_sources_signature([]))


def record(report, state, answers, *, missing_items=None, coverage=None):
    plan = state.get("question_plan")
    if not plan or not plan["items"] or state["revisions"] or report.request_id:
        raise PublicationError("Нужен сохранённый план первоначального аудита до публикации.")
    verdict = missing_items is not None
    if not isinstance(answers, list) or not (0 if verdict else 1) <= len(answers) <= (MAX_QUESTIONS if verdict else 10):
        raise PublicationError("Передайте список ответов в пределах размера проверяемого плана.")
    valid = {f"q{i}" for i in range(1, len(plan["items"]) + 1)}
    # The verifier cannot approve a question that was missing when it reviewed the draft.
    selected, accepted, issues, added = {}, [], [], []
    if verdict:
        if coverage is not None and explicit_questions(plan["question"]):
            # Only exact excerpts of accepted, still-valid answers can close a part.
            plan["question_proofs"] = [
                {key: row[key] for key in ("part","id","quote")}
                for row in (coverage[:MAX_QUESTIONS] if isinstance(coverage, list) else [])
                if isinstance(row, dict) and all(isinstance(row.get(key), str) and len(row[key]) <= cap
                    for key, cap in (("part", 6), ("id", 6), ("quote", 450)))
            ]
        if not isinstance(missing_items, list):
            raise PublicationError("missing_items должен содержать список уточняющих вопросов.")
        if len(missing_items) > 120:
            issues.append("Список дополнительных вопросов превысил лимит проверки.")
        for i, item in enumerate(missing_items[:120]):
            try:
                added.extend(extend_plan(plan, [item]))
            except PublicationError as exc:
                issues.append(f"missing_items[{i}]: {exc}")
        if issues:
            plan["review_gap"] = "Проверка выделила дополнительный вопрос. Его формулировка требует уточнения."
        else:
            plan.pop("review_gap", None)
    ordered, plan_errors = _layout(plan)
    current_items, stamps = {}, {}
    for index, spec in enumerate(answers):
        qid = spec.get("id") if isinstance(spec, dict) else None
        if not isinstance(qid, str) or qid not in valid:
            issues.append(f"answers[{index}]: Укажите существующий id пункта плана.")
            continue
        selected.setdefault(qid, []).append((index, spec))
    # Process the prerequisite graph, regardless of JSON order. Each parent is revalidated against the
    # current source snapshot before it can authorize a dependent answer in this very transaction.
    for qid in ordered:
        accepted_here = False
        for index, spec in selected.get(qid, []):
            try:
                if accepted_here:
                    raise PublicationError("Укажите уникальный id.")
                if qid in plan_errors and spec.get("kind") != "unresolved":
                    raise PublicationError(plan_errors[qid])
                _check_kind(plan.get("requirements", {}).get(qid, {}).get("kind"), spec)
                checked, signature = _render_planned(report, plan, qid, spec)
                deps = _check_dependencies(plan, qid, spec, stamps)
                saved = plan["answers"].get(qid)
                if saved and saved["spec"]["kind"] != "unresolved" and checked["status"] == "unresolved":
                    raise PublicationError("Подтверждённый ответ сохранён. Передайте новую проверяемую величину или вывод.")
                plan["answers"][qid] = {"spec": spec, "signature": signature, **({"dependencies": deps} if deps else {})}
                accepted.append((index, qid))
                accepted_here = True
            except PublicationError as exc:
                issues.append(f"answers[{index}] {qid}: {exc}")
                saved = plan["answers"].get(qid)
                if verdict and (not saved or saved["spec"]["kind"] == "unresolved"):
                    plan["answers"][qid] = {"spec": {"id": qid, "kind": "unresolved", "text": str(exc)[:900]},
                                            "signature": _sources_signature([])}
        current_items[qid] = _review_item(report, plan, qid, plan_errors, current_items, stamps)
    return {"status": "needs_revision" if issues else "recorded", "accepted": [qid for _, qid in sorted(accepted)], "issues": issues,
            **({"added": added} if verdict else {}),
            "question_review": _review_payload(plan, current_items)}
