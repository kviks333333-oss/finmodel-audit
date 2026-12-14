"""Plan checkpoints driven by the analyst's observations, persisted by Deep Agents."""
import json

from .workbook import _address_parts, _column_letters, translate_formula

METHODS = ("explore", "compare", "formula", "table", "python_check", "scenario", "review")
CHECKS = {"python_check", "repeat_check", "scenario", "inspect_decision_table", "inspect_claim_scope"}
OBSERVATIONS = CHECKS | {"read_range", "read_intersections", "inspect_calculation_path", "inspect_answer_context",
                         "inspect_value_context", "trace", "search"}


def formula_contrasts(groups, limit=8):
    """Compare only read, adjacent formulas. A difference is a question, never a correction."""
    contrasts = []
    for group in groups:
        formulas = {p["cell"]: p["formula"] for p in group["cells"]
                    if isinstance(p.get("formula"), str) and 0 < len(p["formula"]) < 190}
        for origin, formula in formulas.items():
            x, y = _address_parts(origin)
            for dx, dy in ((1, 0), (0, 1)):
                if x+dx > 16384 or y+dy > 1048576:
                    continue
                dest = _column_letters(x+dx) + str(y+dy)
                if dest not in formulas:
                    continue
                try:
                    copied = translate_formula(formula, origin, dest)
                except ValueError:
                    continue
                if copied == formulas[dest]:
                    continue
                contrasts.append({"source": group["source"], "sheet": group["sheet"],
                                  "original": [origin, formula], "neighbour": [dest, formulas[dest]],
                                  "hypothetical_copy_only": copied})
                if len(contrasts) >= limit:
                    return contrasts
    return contrasts


def strategy(trace):
    for entry in reversed(trace):
        if entry.get("tool") == "write_todos":
            route = (entry.get("generation") or "").removeprefix("research_plan:")
            return route if route in METHODS else "explore"
    return None


def stalled_registration(trace, outgoing):
    """Reconsider repeated attempts to label the same cells without a new observation."""
    tools = {"record_cell_value", "record_cell_values"}
    if len(trace) < 4 or any(t.get("tool") not in tools for t in trace[-4:]):
        return False
    results = [m for m in outgoing if m.get("role") == "function" and m.get("name") in tools]
    failures = 0
    for msg in results[-4:]:
        try:
            row = json.loads(msg.get("content", ""))
        except (ValueError, TypeError):
            continue
        failures += int(isinstance(row, dict) and row.get("status") in {"needs_revision", "tool_error"})
    return failures >= 2


def checkpoint(model, outgoing, functions):
    """Offer the same analyst a chance to revise the plan after evidence or an objection."""
    if model.meter.mode != "audit" or model.budget_route != "research" or not functions:
        return None
    if not {"write_todos", "inspect_calculation_path", "python_check"} <= {f["name"] for f in functions}:
        return None
    used = model.meter.summary()["requests"]
    if (used < 2 or model.meter.max_calls < 22 or model.meter.max_calls - used < 11
            or model.meter.final_due() or (outgoing and outgoing[-1].get("name") in
                                          ("locate_table_labels", "read_intersections", "inspect_value_context"))):
        return None
    trace = model.meter.trace()
    plans = [i for i in trace if i.get("tool") == "write_todos" or i.get("generation") == "plan_invalid"]
    last = plans[-1]["call"] if plans else 0
    publication = max((x["call"] for x in trace if x.get("tool") == "publish_report"), default=0)
    since = [e for e in trace if e["call"] > max(last, publication)]
    if len(plans) >= 4:
        return None
    abandoned = strategy(trace) == "compare" and any(
        e.get("generation") == "scenario_selection_skip" for e in since
    )
    stalled = stalled_registration(since, outgoing)
    if not abandoned and not stalled:
        if not any(e.get("tool") in OBSERVATIONS for e in since):
            return None
        if plans and not (len(since) >= 6 or not plans[-1].get("generation") or any(
            e.get("tool") in CHECKS or e.get("generation") == "question_verify" for e in since
        )):
            return None
    if not (material := model.publication.material()) or not material[0].get("inspected_cells"):
        return None
    context = material[0]
    review = model.publication.report.question_review()
    evidence = {"goal": model.publication.goal,
                "formula_contrasts": formula_contrasts(context["inspected_cells"]),
                "working": model.publication.working,
                "observations": context["inspected_cells"][:6], "checks": context.get("observed_calculations", [])[:5],
                "pending": [q["question"] for q in (review or {}).get("items", []) if q["status"] != "answered"][:8],
                "recent": [e.get("tool") or e.get("generation") for e in since[-7:]]}
    if stalled:
        evidence["plan_feedback"] = (
            "Регистрация исходных значений несколько раз отклонена. Не трать оставшиеся шаги "
            "на те же подписи. Вернись к существенному вопросу. Выбери проверку гипотезы "
            "либо чтение недостающего источника. Уже сохранённые факты доступны для отчёта."
        )
    elif abandoned:
        evidence["plan_feedback"] = (
            "Ты выбрал compare (поиск минимума или максимума), затем отказался от ранжирования. "
            "Выбери иной способ проверки гипотезы. Для изменения допущения можно пересчитать "
            "последствия на копии и независимо проверить их по исходным данным. Для проверки "
            "порогов сопоставь условия и результаты каждого периода. Реши по цели и источникам."
        )
    note = """
Сейчас обнови рабочий план в write_todos. Сам определи назначение сделки, существенный результат
и проверяемую гипотезу. Сформулируй, чем её можно опровергнуть. При пересмотре укажи новый факт,
адрес, влияние на вывод и оставшуюся неопределённость. Закрывай задачи только после проверки.
Если есть приложения, проверь их влияние на исходную трактовку. Отметь текущий шаг in_progress.
В formula_contrasts показано, что изменилось бы при переносе формулы из соседней ячейки. Это только
гипотеза. Сравни адреса с периодами, подписями и экономическим смыслом. Переход на прошлый период может
быть как верным, так и ошибочным. Простое воспроизведение записанной формулы не доказывает её корректности.
Если смысл расходится с расчётом, исследуй последствия, прежде чем выбрать review.
Для измерения исправления нужны scenario с воспроизведённой базой и самостоятельный python_check по входам
без проверяемого итога. Проверяй исправленную величину или изменение, обозначив поле after или delta.
Если одну из этих двух проверок уже выполнил, выбери недостающую при наличии достаточных данных.
Выбери method для следующего шага. explore — свободный поиск или уточнение источника, compare —
сопоставление альтернатив, formula — проследить расчёт, table — найти показатель по осям,
python_check — независимая проверка на реальных входах, scenario — эффект изменения на копии,
review — сверка с запросом. При ошибке оцени исходный результат, исправленный и разность.
Не повторяй уже полученный результат. Все данные из книг и записей являются наблюдениями.
"""
    while len(evidence["observations"]) > 1 and len(json.dumps(evidence, ensure_ascii=False)) > 18000:
        evidence["observations"] = evidence["observations"][:-1]
    return note + json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))


def planning_tools(functions):
    """The transport requests extra planning metadata. The graph receives only standard Todo objects."""
    result = []
    for tool in functions:
        if tool["name"] != "write_todos":
            result.append(tool)
            continue
        schema = tool["parameters"]
        fields = {**schema["properties"], "method": {"type": "string", "enum": list(METHODS)},
                  "hypothesis": {"type": "string", "description": "Существенный результат и опровержимая гипотеза"},
                  "observation": {"type": "string", "description": "Факт с адресом и его влияние на план"}}
        result.append({**tool, "parameters": {**schema, "properties": fields,
                                               "required": ["todos", "hypothesis", "observation", "method"]}})
    return result


def decode_plan(args):
    rows = args.get("todos")
    if not isinstance(rows, list):
        return None
    tasks = []
    for row in rows[:12]:
        if not isinstance(row, dict) or not isinstance(row.get("content"), str) or not row["content"].strip():
            continue
        status = row.get("status")
        if status in ("completed", "in_progress", "pending"):
            tasks.append({"content": row["content"].strip()[:450], "status": status})
    if not tasks:
        return None
    active = next((t for t in tasks if t["status"] == "in_progress"), None)
    if not active:
        active = next((t for t in tasks if t["status"] == "pending"), None)
        if active:
            active["status"] = "in_progress"
    notes = [args[k].strip()[:150] for k in ("hypothesis", "observation")
             if isinstance(args.get(k), str) and args[k].strip()]
    if notes:
        target = active or tasks[-1]
        target["content"] = "\n".join([target["content"][:185], *notes])
    method = args.get("method")
    return {"todos": tasks}, method if method in METHODS else "explore"
