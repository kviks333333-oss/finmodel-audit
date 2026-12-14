"""Last look at the analyst's original question, before the report consumes the remaining calls."""

import re

from .answer_selection import _candidates, _operand_for, review_whole_answer
from .grouped_heading import grouped_heading
from .question_answers import explicit_questions, formula_terms
from .question_review import (
    _PROOFS,
    _ask,
    _cell_view,
    _evidence,
    _expand,
    _finish,
    _list,
    recovery_caution,
    tried_recovery,
)
from .research_report import PublicationError, ResearchReport
from .research_tools import TEXT, array, obj
from .scenario_claims import needs_decision
from .sheet_navigation import matches_focus
from .workbook import _address_parts

_CHOOSE = """Вернись к ИСХОДНОМУ вопросу. Черновой план мог отвлечься от него. Найди ответы на открытые
пункты по всем доступным данным, включая последние чтения. Принятые ответы сохрани. Выбери ключи вариантов.
Если листы похожи, сравни их numeric_profile. Для фактических сумм проверь наличие исходных данных,
не принимай нулевую формулу пустого бланка за факт. Не смешивай сценарии и периоды.
Для value выбери left. Для difference обязательно укажи ОБА ключа left и right в порядке вычитания,
даже если в сравнении уже показан отрыв. Знак разности и величина отрыва могут отличаться. Используй те же исходные
величины, что в связанных пунктах. У сравнения проверь критерий, экономический смысл, вариант и период.
У formula готова проверка итога по обоим входам, у decision проверено ранжирование. Если в плане отдельно
запрошены составляющие, укажи для них ключи value. Поле part_of связывает их с итогом и периодом.
Если вопрос требует решения, дай прямой ответ в conclusion к итоговой величине. Варианты из разных
сравнений не смешивай. Для explanation можно выбрать готовый текст explanation. Если запрошена интерпретация
числа, добавь к value или difference короткий прямой вывод conclusion на русском без новых чисел.
Без доказательств пропусти пункт. Выбирай только из options, не придумывай адресов или сумм."""

_JUDGE = """Независимо проверь ответ на исходный вопрос аналитика. Перед тобой точный текст ответа и
его источники. Подтверди в supported по отдельности только те новые id из proposed, где совпадают
показатель, вариант, объект, период, единицы, знак и направление. Сверь исходные подписи и формулы.
Не путай похожие таблицы и не выдавай отсутствие данных за нулевую стоимость. Если спросили, какой вариант
предпочтителен, нужны оба значения, разность и верный выбор. Сохрани подтверждённые частные суммы,
даже когда общий вывод не доказан. Подписанная разница может быть отрицательной при положительной
величине отрыва. Не подтверждай следствие без его предпосылок. Проверь полноту ВСЕХ ответов вместе,
включая ранее принятые. В missing укажи только явно запрошенные части, для которых в плане ВООБЩЕ
нет пункта. Дай точную цитату quote из исходного запроса, question и kind. Уже существующие id туда
не включай, неподтверждённый id просто исключи из supported. Если ничего не упущено, верни [].
Не добавляй требований от себя. Укажи reason."""


def _period_options(goal, menu, specs, cells, refs):
    """For an explicit single year, require its own axis or a checked parent formula."""
    years = set(re.findall(r"\b(?:19|20|21)\d{2}\b", goal))
    if len(years) != 1:
        return menu, specs
    year = next(iter(years))
    by_id = {refs[k]: v for k, v in cells.items()}

    def caption(point):
        x, y = _address_parts(point["cell"])
        axes = {}
        for ident, other in by_id.items():
            value = str(other.get("value", "")).strip()
            if not re.fullmatch(r"(?:19|20|21)\d{2}", value) or any(
                point[f] != other[f] for f in ("sheet", "source")
            ):
                continue
            a, b = _address_parts(other["cell"])
            if (a == x) != (b == y):
                rank = (a > x or b > y, abs(a - x) + abs(b - y), ident, value)
                axes[a == x] = min(axes.get(a == x, rank), rank)
        if not axes or any(match[3] != year for match in axes.values()):
            return None
        return min(axes.values())[2]

    keep = {}
    for k, s in specs.items():
        if s.get("decision_id") or s.get("text"):
            keep[k] = s
            continue
        op = s.get("part_of", {}).get("total") or s.get("left", {})
        point = by_id.get(op.get("value_id"))
        if not point:
            continue
        header = caption(point)
        if not header:
            continue
        if header not in op["label_ids"]:
            if len(op["label_ids"]) >= 4 or op.get("group_ids"):
                continue
            op["label_ids"] = [*op["label_ids"], header]
        menu[k]["period"] = {"year": year, "cell": by_id[header]["cell"]}
        keep[k] = s
    return {k: menu[k] for k in keep}, keep


def _options(model, outgoing, material, trace, goal):
    """Offer source-bound operands, never model-proposed numbers. A proposal is not a verdict."""
    report = model.publication.report
    refs, pairs, cells, calculations = _evidence(model, outgoing, material, final=True)
    target = getattr(model.publication.tools, "navigation_target", None)
    menu, specs = {}, {}

    def add(display, spec):
        if spec in specs.values():
            return
        key = f"v{len(menu) + 1}"
        menu[key], specs[key] = display, spec

    for option, spec in _candidates(report, goal, trace, refs, cells, calculations):
        if option["kind"] == "comparison":
            (receipt,) = report._records([spec["decision_id"]])
            for role in ("winner", "runner_up"):
                item = receipt[role]
                add(
                    {
                        "kind": "decision",
                        "role": role,
                        "scenario": item["scenario"],
                        "cell": item["value_cell"],
                        "value": item["value"],
                        "comparison": receipt["statement"],
                    },
                    {"left": _operand_for(item), "decision_id": receipt["id"]},
                )
            add(
                {"kind": "explanation", "text": receipt["statement"]},
                {"text": receipt["statement"], "evidence_ids": [receipt["id"]], "decision_id": receipt["id"]},
            )
        elif option["kind"] == "effect":
            add(
                {"kind": "explanation", "text": option["text"]},
                {k: v for k, v in spec.items() if k not in ("id", "kind")},
            )
        elif option["kind"] == "formula":
            # Prefer captions that distinguish an operand from its siblings.
            # A common heading alone would label both inputs with the same name.
            operands = []
            for i, (key, headings) in enumerate(zip(option["values"], option["headers"], strict=True)):
                others = {h for j, group in enumerate(option["headers"]) if j != i for h in group}
                x, y = _address_parts(cells[key]["cell"])

                def order(h):
                    a, b = _address_parts(cells[h]["cell"])
                    return (a > x or b > y, h in others, abs(x - a) + abs(y - b))

                label = min(headings, key=order)
                labels = [refs[label], *([refs[h] for h in option["period"]] if not i else [])]
                if i:
                    # Preserve both axes of each input. A generic cash-in/out column
                    # alone can conceal which category was received or paid.
                    a, b = _address_parts(cells[label]["cell"])
                    for h in sorted(headings, key=order):
                        u, v = _address_parts(cells[h]["cell"])
                        if u <= x and v <= y and (a == x) != (u == x):
                            labels.append(refs[h])
                            break
                operands.append({"value_id": refs[key], "label_ids": labels})
            context = {"total": operands[0], "components": operands[1:]}
            parent = {
                **cells[option["values"][0]],
                "labels": [model.publication.tools.lookup(k)["value"] for k in operands[0]["label_ids"]],
            }
            for index in (1, 2, 0):
                operand = operands[index]
                data = [model.publication.tools.lookup(k) for k in operand["label_ids"]]
                display = {**cells[option["values"][index]], "labels": [r["value"] for r in data]}
                if index:
                    add(
                        {"kind": "value", **display, "part_of": parent}, {"left": operand, "part_of": context}
                    )
                else:
                    add(
                        {"kind": "formula", **display, "inputs": [cells[k] for k in option["values"][1:]]},
                        {"left": operand, "components": operands[1:]},
                    )
        if len(menu) >= 24:
            break

    contextual = {s["left"]["value_id"] for s in specs.values() if s.get("part_of") or s.get("components")}
    for key, pair in pairs.items():
        if not pair.get("decision_id"):
            spec = _expand({"kind": "value", "left": key}, refs, pairs)
            if spec["left"].get("value_id") not in contextual or spec["left"].get("selection"):
                add({"kind": "value", **pair}, {"left": spec["left"]})
    if not needs_decision(goal):
        # Also expose late, unregistered scalars. Displaced headings need
        # corroboration from a parallel block and a matching copied formula.
        known = {
            s["left"].get("value_id")
            for s in specs.values()
            if "left" in s and ("part_of" in s or "components" in s or "selection" in s["left"])
        }
        for key, row in cells.items():
            if len(menu) >= 48:
                break
            if type(row.get("value")) not in (int, float) or refs[key] in known:
                continue
            x, y = _address_parts(row["cell"])
            axes = {}
            for k, other in cells.items():
                if (other["source"], other["sheet"]) != (row["source"], row["sheet"]):
                    continue
                text = other.get("value")
                if not (isinstance(text, str) and 0 < len(text.strip()) <= 160):
                    continue
                a, b = _address_parts(other["cell"])
                if (a == x and b < y) or (b == y and a < x):
                    axis, distance = (a == x), x - a + y - b
                    axes[axis] = min(axes.get(axis, (distance, k)), (distance, k))
            if axes:
                labels = [axes[a][1] for a in sorted(axes)]
                display = {"kind": "value", **row, "labels": [cells[k]["value"] for k in labels]}
                operand = {"value_id": refs[key], "label_ids": [refs[k] for k in labels]}
                group = grouped_heading(cells, key, labels)
                if group:
                    if not matches_focus(target, row, [cells[k] for k in labels]):
                        continue
                    display["group"] = cells[group[0]]["value"]
                    operand["group_ids"] = [refs[k] for k in group]
                add(display, {"left": operand})
    return _period_options(goal, menu, specs, cells, refs)


def _bind(choices, pending, specs, report):
    """Translate only known keys. Never let a binding change the type of the original obligation."""
    answers = {}
    for row in _list(choices.get("bindings")):
        if (
            not isinstance(row, dict)
            or not isinstance(qid := row.get("id"), str)
            or qid not in pending
            or qid in answers
        ):
            continue
        kind = pending[qid]
        left = specs.get(row["left"]) if isinstance(row.get("left"), str) else None
        if not left or (kind == "explanation") != ("text" in left):
            continue
        spec = {"id": qid, "kind": kind, **left}
        if kind == "difference":
            # A selected subtraction is itself an unambiguous ordered pair.
            # The normal renderer replays its exact operands, units and cached result.
            if "right" not in row and len(left.get("components", [])) == 2:
                (total,) = report._records([left["left"]["value_id"]])
                terms = formula_terms(total.get("formula"))
                if terms and terms[1] == "-":
                    a, b = left["components"]
                    answers[qid] = {
                        "id": qid,
                        "kind": kind,
                        "left": a,
                        "right": b,
                        "part_of": {"total": left["left"], "components": [a, b]},
                    }
                continue
            right = specs.get(row["right"]) if isinstance(row.get("right"), str) else None
            if not right or "left" not in right or left.get("decision_id") != right.get("decision_id"):
                continue
            spec.pop("components", None)
            if spec.get("part_of") != right.get("part_of"):
                if spec.get("part_of") or right.get("part_of"):
                    continue
            spec["right"] = right["left"]
            if spec.get("decision_id"):
                (receipt,) = report._records([spec["decision_id"]])
                if receipt.get("table_heading_id"):
                    spec["table_heading_id"] = receipt["table_heading_id"]
        if (
            kind in ("value", "difference")
            and isinstance(row.get("conclusion"), str)
            and row["conclusion"].strip()
        ):
            spec["conclusion"] = row["conclusion"].strip()
        answers[qid] = spec
    return answers


def _items(review):
    return [
        {
            k: item[k]
            for k in (
                "id",
                "question",
                "required_kind",
                "depends_on",
                "status",
                "requires_decision",
                "answer",
            )
            if k in item and (k != "answer" or item["status"] == "answered")
        }
        for item in review["items"]
    ]


def _reverse_difference(report, spec):
    """A subtraction in the other direction cannot silently stand for the workbook result."""
    context = spec.get("part_of")
    if spec.get("kind") != "difference" or not context:
        return False
    (total,) = report._records([context["total"]["value_id"]])
    terms = formula_terms(total.get("formula"))
    return bool(terms and terms[1] == "-" and [spec["right"], spec["left"]] == context["components"])


def _judge(model, report, original, preview, proposals, *, revisit=False):
    approved_before = {i["id"] for i in original["items"] if i["status"] == "answered"}
    rendered = {i["id"]: i for i in preview["items"] if i["status"] == "answered"}
    proposed = [k for k in proposals if k in rendered and k not in approved_before]
    if not proposed and not (original.get("coverage_gap") and len(approved_before) == len(original["items"])):
        return
    sources = {}
    payload = {"question": original["question"], "items": _items(preview), "proposed": proposed}
    for item in payload["items"]:
        if item["id"] not in rendered:
            continue
        item["sources"] = []
        for record in report._records(rendered[item["id"]]["evidence_ids"]):
            if record["id"] not in sources:
                record_view = (
                    _cell_view(record)
                    if record["kind"] == "cell"
                    else {k: record[k] for k in ("kind", "statement", "result", "objective") if k in record}
                )
                sources[record["id"]] = (f"s{len(sources) + 1}", record_view)
            item["sources"].append(sources[record["id"]][0])
    payload["sources"] = dict(sources.values())
    new_item = obj(
        {
            "question": TEXT,
            "quote": TEXT,
            "kind": {"type": "string", "enum": ["value", "difference", "explanation"]},
        },
        ("question", "kind", "quote"),
    )
    fields = {"reason": TEXT, "supported": array(TEXT), "missing": array(new_item)}
    grouped = {
        k for k in proposed if any(proposals[k].get(side, {}).get("group_ids") for side in ("left", "right"))
    }
    target = getattr(model.publication.tools, "navigation_target", None)
    labels = getattr(model.publication.tools, "navigation_labels", None)
    check_label = bool(grouped and isinstance(target, dict) and isinstance(labels, list) and labels)
    trace = model.meter.trace()
    prompt = _JUDGE + recovery_caution(trace)
    identifying = not revisit and any(t.get("generation") == "final_question_measure" for t in trace)
    measure_fields = {}
    if identifying:
        measure_fields = {key: ("same_measure" if len(proposed) == 1 else "same_measure_" + key)
                          for key in proposed}
        fields.update({key: {"type": "boolean"} for key in measure_fields.values()})
        prompt += """
В same_measure или отдельном same_measure_q для каждого ответа независимо оцени, относится ли
само значение к запрошенному показателю. Если подпись относится к иному предмету или другой
стороне сделки, верни false для этого пункта и исключи его из supported.
Название в тексте вопроса или модельном плане не подтверждает наличие показателя в файле."""
    if check_label:
        fields["metric"] = {"type": "string", "enum": [*labels, "skip"]}
        payload["available_metrics"] = labels
        prompt += (
            " По исходному вопросу самостоятельно выбери дословную подпись запрошенного показателя "
            "из available_metrics в поле metric. Не принимай само название группы за показатель. "
            "Если среди них нет запрошенного показателя, верни skip."
        )
    parts = explicit_questions(original["question"])
    if parts:
        payload["explicit_questions"] = parts
        fields["coverage"] = array(obj({"part": TEXT, "id": TEXT, "quote": TEXT}, ("part", "id", "quote")))
    if revisit:
        # A bad ID in a list must not discard a sibling with a valid source.
        fields.pop("supported")
        for key in proposed:
            fields[key] = {"type": "string", "enum": ["verified", "reject"]}
        prompt = """Независимо сверь каждый числовой ответ из proposed с исходным вопросом и источниками.
Для каждого указанного id верни verified или reject. Подтверди только при совпадении предмета,
экономической роли, периода, масштаба, направления и арифметики. Проверяй единицы и реальные подписи
обоих входов. План, названия пунктов и предположения доказательствами не являются. Проверь, что расчёт
относится к нужной таблице и стороне сделки. Отклоняй подмену показателя близким по теме или числом
из пустого шаблона. Если часть вопроса ещё открыта, сохрани остальные подтверждённые пункты. Прямой
ответ по знаку вычисленного итога будет проверен отдельно. В missing укажи только явно запрошенные
части, для которых в плане нет пункта, с дословной цитатой quote. Иначе missing=[]. Заполни reason."""
    reversed_ids = [k for k in proposed if _reverse_difference(report, proposals[k])]
    if reversed_ids:
        for key in reversed_ids:
            fields["reverse_" + key] = TEXT
        prompt += """
Для каждого поля reverse_q ответ меняет порядок вычитания относительно формулы книги. Подтверди
только если сам пользователь явно потребовал обратный порядок. Внеси дословную цитату с обеими
сторонами и направлением из исходного запроса. Для обычной разницы или при сомнении оставь строку
пустой и отклони этот пункт. Сохрани подтверждённые исходные суммы."""
    form = {
        "name": "verify_observed_answers" if revisit else "verify_final_answers",
        "description": "Verify the actual final answer per question.",
        "parameters": obj(fields, fields),
    }
    verdict, revision = _ask(model, prompt + (_PROOFS if parts else ""), payload, 1500, function=form)
    if verdict is None:
        return
    different = {qid for qid, field in measure_fields.items() if verdict.get(field) is not True}
    if different and len(different) == len(proposed):
        for qid in proposed:
            _unconfirmed_measure(report, qid)
        return _finish(model, revision, "final_question_verify:measure_unconfirmed")
    if revisit:
        approved = [key for key in proposed if verdict.get(key) == "verified"]
        _finish(model, revision, f"revisit_verify:{len(approved)}/{len(proposed)}")
    else:
        _finish(model, revision, f"final_question_verify:{len(proposed)}")
        approved = verdict.get("supported")
    missing = verdict.get("missing")
    if (
        not isinstance(verdict.get("reason"), str)
        or not verdict["reason"].strip()
        or not isinstance(approved, list)
        or not all(isinstance(k, str) and k in proposed for k in approved)
        or not isinstance(missing, list)
        or (parts and not isinstance(verdict.get("coverage"), list))
    ):
        return
    # A returned ID is an objection to an existing answer, never a new question.
    keep = set(approved) - different
    for key in reversed_ids:
        quote = verdict.get("reverse_" + key)
        if not isinstance(quote, str) or len(quote.split()) < 3 or quote.strip() not in original["question"]:
            keep.discard(key)
    if check_label and verdict.get("metric") != target["caption"]:
        keep.difference_update(grouped)
    extra = []
    for row in missing:
        if isinstance(row, str) and row.strip() in proposals:
            keep.discard(row.strip())
            continue
        if (
            not isinstance(row, dict)
            or row.get("kind") not in ("value", "difference", "explanation")
            or not isinstance(row.get("quote"), str)
            or not row["quote"].strip()
            or " ".join(row["quote"].casefold().split())
            not in " ".join(original["question"].casefold().split())
            or not isinstance(row.get("question"), str)
            or len(row["question"].strip()) < 4
        ):
            return
        extra.append({k: row[k] for k in ("kind", "question")})
    # Dropping a parent also drops its dependents, without losing the other branches.
    while True:
        valid = {k for k in keep if set(rendered[k]["depends_on"]) <= keep | approved_before}
        if valid == keep:
            break
        keep = valid
    if not keep and proposed:
        return
    report.commit_final_answers(
        [proposals[k] for k in proposed if k in keep],
        original,
        preview,
        missing=extra,
        coverage=verdict.get("coverage") if parts else None,
    )


def _ranked_options(report, pending, specs):
    """Offer both signed orientations from the same verified ranking, keyed by plan ID."""
    ranked = {key: spec for key, spec in specs.items() if spec.get("decision_id")}
    if not ranked:
        return {}, {}
    rendered, answers = {}, {}
    for qid, kind in pending.items():
        local = {}
        for left, spec in ranked.items():
            if ("text" in spec) != (kind == "explanation"):
                continue
            alternatives = [None]
            if kind == "difference":
                alternatives = [
                    key
                    for key, other in ranked.items()
                    if "left" in other and other["decision_id"] == spec["decision_id"] and key != left
                ]
            for right in alternatives:
                row = {"id": qid, "left": left, "right": right}
                proposal = _bind({"bindings": [row]}, pending, specs, report).get(qid)
                if not proposal:
                    continue
                view = report.preview_question_answer(proposal)
                if view.get("status") != "answered":
                    continue
                key = f"a{len(answers) + 1}"
                local[key] = view["answer"]
                answers[key] = proposal
        # A mixed plan may require other types of evidence. Preserve the general route.
        if not local or len(answers) > 16:
            return {}, {}
        rendered[qid] = local
    return rendered, answers


def _linked_calculation(model, report, pending, payload, menu, specs, totals, *, revisit=False):
    """Keep connected answers on one source calculation when several totals share a heading."""
    links = {
        item["id"]: set(item.get("depends_on", [])) & pending.keys()
        for item in payload["items"]
        if item["id"] in pending
    }
    if not links:
        return None
    linked = {next(iter(links))}
    for _ in links:
        for qid, deps in links.items():
            if qid in linked or deps & linked:
                linked.update(deps | {qid})
    if linked != set(pending) and not revisit:
        return None
    families, offers = {}, {}
    for total in totals:
        entries = [
            next(
                (
                    k
                    for k, s in specs.items()
                    if s.get("part_of", {}).get("total") == specs[total]["left"]
                    and s.get("left") == component
                ),
                None,
            )
            for component in specs[total]["components"]
        ]
        if len(entries) != 2 or not all(entries):
            continue
        name = f"{menu[total]['source']}:{menu[total]['sheet']}!{menu[total]['cell']}"
        if name in families:
            return None
        family = {"total": total, "first": entries[0], "second": entries[1]}
        families[name] = family
        offers[name] = {
            role: {
                k: v
                for k, v in menu[key].items()
                if k in ("labels", "cell", "value", "formula", "period", "number_format")
            }
            for role, key in family.items()
        }
    if not 1 <= len(families) <= 8:
        return None
    diffs = {"first-second": ("first", "second"), "second-first": ("second", "first")}
    fields = {"calculation": {"type": "string", "enum": [*families, "skip"]}}
    for qid, kind in pending.items():
        roles = {"difference": diffs, "value": ("total", "first", "second"), "explanation": ("formula",)}
        fields[qid] = {"type": "string", "enum": [*roles[kind], "skip"]}
    form = {
        "name": "select_linked_calculation",
        "description": "Choose one coherent calculation and the role of each answer.",
        "parameters": obj(fields, fields),
    }
    prompt = """Выбери один расчёт, который отвечает на связанные пункты исходного вопроса. У нескольких
итогов может быть общий заголовок. Сопоставь подписи ОБОИХ входов с экономическим предметом вопроса,
затем проверь период и единицы. В calculation скопируй точный ключ этого расчёта. Для каждого q
выбери его роль. total означает результат, first и second — входы в порядке записи формулы.
Для разности следуй порядку формулы книги (first-second). second-first допустимо только если в самом
вопросе явно требуется обратный порядок. Не превращай отрицательную разницу в модуль.
Для объяснения выбери formula только если просят подтвердить
итог ссылками на формулу и её входы. Для причин, рекомендаций и других объяснений выбери skip.
Если единого подходящего расчёта нет, выбери skip."""
    if revisit:
        prompt += """
Первая привязка не прошла проверку. Сопоставь исходный вопрос с уже прочитанными данными заново.
Для каждого открытого пункта сопоставь именно его показатель. Не добивайся заполнения всех пунктов,
если часть из них относится к другому расчёту. Сохрани принятые значения и не смешивай периоды.
Пропускай неоднозначные пункты. Если расчёт не отражает нужную операцию, верни skip."""
    choice, rev = _ask(model, prompt, {**payload, "calculations": offers}, 800, function=form)
    if choice is None:
        return {}
    _finish(model, rev, "revisit_calculation" if revisit else "final_question_calculation")
    selected = choice.get("calculation")
    if not isinstance(selected, str) or selected not in families:
        return {}
    family = families[selected]
    bindings = []
    for qid, kind in pending.items():
        role = choice.get(qid)
        if not isinstance(role, str):
            continue
        if kind == "value" and role in family:
            bindings.append({"id": qid, "left": family[role]})
        elif kind == "difference" and role in diffs:
            a, b = diffs[role]
            bindings.append({"id": qid, "left": family[a], "right": family[b]})
    answers = _bind({"bindings": bindings}, pending, specs, report)
    for qid, kind in pending.items():
        if kind != "explanation" or choice.get(qid) != "formula":
            continue
        # A separate proof must refer to the actual total of a directly linked numeric answer.
        total = next(
            (
                answers[d]
                for d in links[qid]
                if d in answers and answers[d].get("components") and choice.get(d) == "total"
            ),
            None,
        )
        if total is None or report.preview_question_answer(total).get("status") != "answered":
            continue
        ids = list(
            dict.fromkeys(
                i for op in [total["left"], *total["components"]] for i in [op["value_id"], *op["label_ids"]]
            )
        )
        if len(ids) > 12:
            continue
        result, *_ = report._records(ids)
        if not formula_terms(result.get("formula")):
            continue
        text = f"Лист «{result['sheet']}». Формула в {result['cell']} {result['formula']}."
        for component in total["components"]:
            value, *labels = report._records([component["value_id"], *component["label_ids"]])
            title = " · ".join(str(item["value"]).strip() for item in labels)
            text += f" {value['cell']} — «{title}»."
        proof = {"kind": "explanation", "id": qid, "text": text, "evidence_ids": ids}
        if report.preview_question_answer(proof).get("status") == "answered":
            answers[qid] = proof
    return answers


def _line_answers(model, report, pending, payload, menu, specs, *, observed_pair=False):
    """Offer exact cells and signed differences within one formula or one confirmed header band."""
    if not 1 <= len(pending) <= 6 or not set(pending.values()) <= {"value", "difference", "explanation"}:
        return None
    target = payload.get("selected_metric")
    group = [k for k, s in specs.items() if s.get("left", {}).get("group_ids")]
    totals = [k for k, s in specs.items() if s.get("components")]
    if "explanation" in pending.values():
        if (
            not totals
            or "value" not in pending.values()
            or group
            or any(s.get("text") for s in specs.values())
        ):
            return None
        return _linked_calculation(model, report, pending, payload, menu, specs, totals)
    if observed_pair:
        keys = list(specs)
    elif group and isinstance(target, dict) and target:
        keys = group
        payload = {**payload, "metric": target["caption"]}
    elif len(pending) > 1 and len(totals) > 1:
        return _linked_calculation(model, report, pending, payload, menu, specs, totals)
    elif len(totals) == 1:
        total = specs[totals[0]]
        inputs = [k for k, s in specs.items() if s.get("part_of", {}).get("total") == total["left"]]
        if len(inputs) != 2:
            return None
        keys = [*inputs, totals[0]]
    else:
        return None
    if not 2 <= len(keys) <= 4 or len({menu[k].get("sheet") for k in keys}) != 1:
        return None
    points = {menu[k]["cell"]: k for k in keys}
    if len(points) != len(keys):
        return None
    offers = {}
    for cell, key in points.items():
        entry = menu[key]
        offers[cell] = {
            name: entry[name]
            for name in ("value", "sheet", "formula", "labels", "group", "period", "number_format")
            if name in entry
        }
    diffs = {}
    for a, k in points.items():
        for b, j in points.items():
            if a != b and not specs[k].get("components") and not specs[j].get("components"):
                diffs[f"{a}-{b}"] = (k, j)
    if not diffs:
        return None
    fields = {
        qid: {"type": "string", "enum": [*(diffs if kind == "difference" else points), "skip"]}
        for qid, kind in pending.items()
    }
    form = {
        "name": "select_line_answers",
        "description": "Choose the exact cell or ordered subtraction for each item.",
        "parameters": obj(fields, fields),
    }
    prompt = """Выбери для каждого q по экономическому смыслу конкретную ячейку или пару для вычитания.
Для value укажи адрес из options. Для difference укажи выражение из subtractions в нужном порядке.
Вычитай в порядке вопроса. Если порядок не задан, сохрани порядок вычитания из формулы книги.
Для отрыва лидера из большего вычти меньшее. Формула результата и адреса
её входов могут отвечать на разные пункты. Проверь заголовок, группу, назначение, год и единицу.
Не путай промежуточную статью и итог. Если нет нужного ответа или доказательств, укажи skip."""
    choice, revision = _ask(
        model, prompt, {**payload, "options": offers, "subtractions": list(diffs)}, 800, function=form
    )
    if choice is None:
        return {}
    _finish(model, revision, "revisit_pair" if observed_pair else "final_question_line")
    bindings = []
    for qid, kind in pending.items():
        key = choice.get(qid)
        if not isinstance(key, str):
            continue
        if kind == "value" and key in points:
            bindings.append({"id": qid, "left": points[key]})
        elif kind == "difference" and key in diffs:
            left, right = diffs[key]
            bindings.append({"id": qid, "left": left, "right": right})
    return _bind({"bindings": bindings}, pending, specs, report)


def _unconfirmed_measure(report, qid):
    """Keep the original obligation open without publishing a tool's internal repair instructions."""
    report.record_question_answers(
        [
            {
                "id": qid,
                "kind": "unresolved",
                "text": (
                    "По проверенным ячейкам не удалось подтвердить запрошенный показатель. "
                    "Нужна строка или расшифровка расчёта, которая связывает сумму с этим показателем. "
                    "Нулевое значение тоже требует подтверждения."
                ),
            }
        ]
    )


def _match_measure(model, report, question, items, specs):
    """Choose by caption, without exposing candidate amounts or prior answers."""

    def headings(operand):
        return [
            record["value"].strip()[:140]
            for record in report._records(operand.get("label_ids", []))
            if record.get("kind") == "cell"
            and isinstance(record.get("value"), str)
            and any(c.isalpha() for c in record["value"])
        ]

    offers = {}
    for key, spec in specs.items():
        left = spec.get("left", {})
        if not left.get("value_id") or not left.get("label_ids"):
            continue
        (point,) = report._records([left["value_id"]])
        labels = headings(left)
        if not labels:
            continue
        offer = {"source": point["source"], "sheet": point["sheet"], "labels": labels}
        if spec.get("components"):
            terms = formula_terms(point.get("formula"))
            if not terms:
                continue
            offer["operation"] = terms[1]
            offer["inputs"] = [headings(part) for part in spec["components"]]
        # A component has its own meaning. Do not silently give it the labels of its siblings.
        offer["years"] = [
            str(r["value"]).strip()
            for r in report._records(left["label_ids"])
            if re.fullmatch(r"(?:19|20|21)\d{2}", str(r.get("value", "")).strip())
        ]
        offers[key] = offer
    if not offers:
        return {}
    fields = {
        "key": {"type": "string", "enum": ["skip", *offers]},
        "requested": TEXT,
        "caption": TEXT,
    }
    entry = obj(fields, fields)
    multiple = len(items) > 1
    form = {
        "name": "match_requested_measures" if multiple else "match_requested_measure",
        "description": "Match each requested metric to a source caption, or return skip.",
        "parameters": obj({qid: entry for qid in items}, items) if multiple else entry,
    }
    prompt = """Найди точное соответствие экономического показателя по смыслу, не видя сумм.
В requested процитируй из вопроса предмет операции, включая сторону сделки, если она названа.
Выбери key только при совпадении предмета и направления. Для производного результата проверь обе
составляющие и знак операции. В caption дословно скопируй строку из labels выбранного варианта
или из его inputs, которая подтверждает смысл. Перевод допустим для понимания, цитаты дословные.
Если для ответа пришлось бы предположить назначение суммы или состав общего итога, выбери skip.
Если показателя в перечне нет, укажи key=skip и пустой caption. Пропуск лучше ложного совпадения."""
    payload = {"question": question, "choices": offers}
    if multiple:
        payload["items"] = items
        prompt += """
Для каждого id из items заполни отдельный ответ. Это черновой план, он может дублировать или
искажать исходный вопрос. Цитируй только question. Нельзя считать перефразирование вопроса
новым показателем или заменять запрошенную сумму частью либо результатом другой операции.
Если подходящих подписей нет, верни skip для каждого пункта."""
    choice, revision = _ask(model, prompt, payload, 1500 if multiple else 650, function=form)
    if choice is None:
        return {}
    matched, by_quote = {}, {}
    skipped = True
    for qid in items:
        row = choice.get(qid) if multiple else choice
        if not isinstance(row, dict):
            skipped = False
            continue
        key = row.get("key")
        skipped = skipped and key == "skip"
        offer = offers.get(key) if isinstance(key, str) else None
        quote, label = row.get("requested"), row.get("caption")
        if (
            not offer
            or not isinstance(quote, str)
            or not any(c.isalpha() for c in quote)
            or " ".join(quote.casefold().split()) not in " ".join(question.casefold().split())
            or not isinstance(label, str)
            or label.strip() not in (offer["labels"] + [v for group in offer.get("inputs", []) for v in group])
        ):
            continue
        subject = " ".join(quote.casefold().split())
        by_quote.setdefault(subject, set()).add(specs[key]["left"]["value_id"])
        matched[qid] = (key, subject)
    # One quoted request cannot establish two different results. A separate period
    # or counterparty must be identified by a distinct part of the original request.
    bindings = [{"id": qid, "left": key} for qid, (key, subject) in matched.items()
                if len(by_quote[subject]) == 1]
    if not bindings:
        stage = "skip" if skipped else "unconfirmed"
        _finish(model, revision, "final_question_measure:" + stage)
        for qid in items:
            _unconfirmed_measure(report, qid)
        return {}
    _finish(model, revision, "final_question_measure")
    return _bind({"bindings": bindings}, dict.fromkeys(items, "value"), specs, report)


def _select(model, report, original, pending, menu, specs):
    payload = {"question": original["question"], "items": _items(original)}
    profiles = getattr(model.publication.tools, "navigation_profiles", None)
    if isinstance(profiles, list) and profiles:
        payload["numeric_profile"] = profiles
        payload["selected_metric"] = getattr(model.publication.tools, "navigation_target", None)
    rendered, options = _ranked_options(report, pending, specs)
    if rendered:
        fields = {qid: {"type": "string", "enum": [*variants, "skip"]} for qid, variants in rendered.items()}
        form = {
            "name": "select_comparison_answers",
            "description": "Choose the supported statement for each original question.",
            "parameters": obj(fields, fields),
        }
        prompt = """Сопоставь исходный запрос с готовыми вариантами ответа для каждого пункта.
Укажи для каждого q ключ своего варианта из options или skip, если нет подходящего. Сверь исходные
названия и смысл показателя, знак разности, горизонт и состав альтернатив. Выбирай по первой указанной
сумме отдельного варианта. Дополнительное сравнение описывает всю таблицу. Для разницы без заданного
порядка вычитания выбери положительную величину отрыва. Если порядок задан, соблюдай его."""
        choice, revision = _ask(model, prompt, {**payload, "options": rendered}, 800, function=form)
        if choice is None:
            return {}
        _finish(model, revision, "final_question_comparison")
        return {
            qid: options[k]
            for qid in rendered
            if isinstance(k := choice.get(qid), str) and k in rendered[qid]
        }
    if (
        pending and all(i.get("required_kind") == "value" for i in original["items"])
        and tried_recovery(model.meter.trace())
        and not any(s.get("left", {}).get("group_ids") for s in specs.values())
    ):
        items = {i["id"]: i["question"] for i in original["items"] if i["id"] in pending}
        return _match_measure(model, report, original["question"], items, specs)
    selected = _line_answers(model, report, pending, payload, menu, specs)
    if selected is not None:
        return selected
    key = {"type": "string", "enum": ["skip", *menu]}
    binding = obj(
        {"id": {"type": "string", "enum": list(pending)}, "left": key, "right": key, "conclusion": TEXT},
        ("id", "left"),
    )
    form = {
        "name": "choose_final_answers",
        "description": "Choose evidence for unanswered items.",
        "parameters": obj({"bindings": array(binding)}, ("bindings",)),
    }
    prompt = _CHOOSE + "\nЕсли нет соответствия, укажи left=skip. Ближайший по теме показатель не подходит."
    choice, revision = _ask(model, prompt, {**payload, "options": menu}, 1300, function=form)
    if choice is None:
        return {}
    _finish(model, revision, "final_question_select")
    return _bind(choice, pending, specs, report)


def _comparison_inputs(report, menu, specs):
    """For a comparison, a number and a single caption cannot identify both axes."""
    safe, axes = set(), {}
    for key, spec in specs.items():
        op = spec.get("left", {})
        if (
            spec.get("decision_id")
            or spec.get("components")
            or spec.get("part_of")
            or op.get("selection")
            or op.get("group_ids")
            or spec.get("text")
        ):
            safe.add(key)
            continue
        if not op.get("value_id") or len(op.get("label_ids", [])) < 2:
            continue
        point, *labels = report._records([op["value_id"], *op["label_ids"]])
        x, y = _address_parts(point["cell"])
        row, col = set(), set()
        for label in labels:
            a, b = _address_parts(label["cell"])
            if b == y and a != x:
                row.add(label["id"])
            if a == x and b != y:
                col.add(label["id"])
        if row and col:
            axes[key] = (row, col, {str(r["value"]).strip().casefold() for r in labels})
    for key, (row, col, names) in axes.items():
        if any(
            (row & other_row or col & other_col) and names != other_names
            for other_row, other_col, other_names in axes.values()
        ):
            safe.add(key)
    return ({k: v for k, v in menu.items() if k in safe}, {k: v for k, v in specs.items() if k in safe})


def _named_options(model, original, material, menu, specs):
    """Keep distinct literal captions named in a plan tied to their own operands."""
    from .question_review import _captions

    values = {row["id"]: row["question"] for row in original["items"] if row.get("required_kind") == "value"}
    if (
        len(values) < 2
        or not material[0]["inspected_cells"]
        or any(s.get("decision_id") or s.get("part_of") for s in specs.values())
    ):
        return menu, specs, {}

    def normalized(text):
        return " " + " ".join(re.findall(r"\w+", str(text).casefold())) + " "

    names = {}
    for row in _captions(model.publication, material[0]).values():
        term = normalized(row.get("label", ""))
        if len(term.strip()) < 4:
            continue
        matching = [k for k, q in values.items() if term in normalized(q)]
        if len(matching) == 1:
            names.setdefault(matching[0], set()).add(term)
    if len(names) < 2:
        return menu, specs, {}
    allowed = {qid: set() for qid in names}
    for k, spec in specs.items():
        op = spec.get("left", {})
        ids = [*op.get("label_ids", []), *op.get("group_ids", [])[:1]]
        labels = {normalized(r["value"]) for r in model.publication.report._records(ids)}
        for qid, requested in names.items():
            if labels & requested:
                allowed[qid].add(op.get("value_id"))
    relevant = set().union(*allowed.values())
    keep = {k: s for k, s in specs.items() if s.get("left", {}).get("value_id") in relevant or "text" in s}
    return {k: menu[k] for k in keep}, keep, allowed


def _probe(model, original, material, functions, trace):
    """Let the researcher request one last focused read. The usual tool runner records the result."""
    if (
        not functions
        or not any(f["name"] == "inspect_answer_context" for f in functions)
        or any(t.get("generation") == "final_context_read" for t in trace)
    ):
        return None
    from .question_review import _captions, _read

    captions = _captions(model.publication, material[0])
    if not captions:
        return None
    form = {
        "name": "pick_context",
        "description": "Choose the relevant existing headings to read.",
        "parameters": obj({"anchors": array(TEXT)}, ("anchors",)),
    }
    choice, revision = _ask(
        model,
        """Перед финальным ответом не хватает подтверждённой пары величин.
Сверь исходный запрос с названиями строк и столбцов. Выбери до восьми ключей l... из captions для
последнего чтения. Найди итоговый показатель и обе альтернативы на одном подходящем листе.
Черновой план мог сослаться на пустой шаблон. Сверь назначения листов. Если подходящих нет, верни [].
Не подменяй итог промежуточной величиной.""",
        {"question": original["question"], "items": _items(original), "captions": captions},
        780,
        function=form,
    )
    if choice is None:
        return None
    selected = [captions[k] for k in _list(choice.get("anchors"))[:8] if isinstance(k, str) and k in captions]
    read = None
    if selected:
        source = selected[0]["source"]
        anchors = [{k: r[k] for k in ("sheet", "cell")} for r in selected if r["source"] == source]
        read = _read(
            {"name": "inspect_answer_context", "arguments": {"source": source, "anchors": anchors}},
            model.publication.catalog,
        )
    return _finish(model, revision, "final_context_read", read)


def revisit_observations(model, trace, outgoing):
    """Rebind inspected operands once per representation of the question."""
    ctx, meter = model.publication, model.meter
    history = [t.get("generation") or "" for t in trace]
    plans_failed = any(kind.startswith("question_plan_retry:") for kind in history)
    # A rejected all-in-one answer proves nothing about individual figures. Only
    # a subsequently reviewed itemized draft can open the separate per-item pass.
    whole_end = max((i for i, kind in enumerate(history) if kind.startswith("revisit_whole")), default=-1)
    reviewed = "question_verify" in history[whole_end + 1:]
    if (
        not (reviewed or (plans_failed and whole_end == -1))
        or any(kind.startswith(("revisit_calculation", "revisit_pair", "revisit_verify", "final_question_"))
               for kind in history)
        or meter.mode != "audit" or meter.max_calls < 28 or meter.reason() or meter.final_due()
        or not isinstance(ctx.report, ResearchReport) or ctx.report.request_id
        or not ctx.goal or ctx.uninspected or needs_decision(ctx.goal)
    ):
        return
    usage = meter.summary()
    if (
        meter.max_calls - usage["requests"] < 10
        or meter.max_seconds - usage["elapsed"] < 120
        or meter.max_tokens - usage["total_tokens"] - usage["estimated_tokens"] < 85000
    ):
        return
    report = ctx.report
    original = report.question_review()
    if not original or original["complete"] or original["question"] != ctx.goal:
        return
    pending = {
        i["id"]: i["required_kind"] for i in original["items"]
        if i["status"] != "answered" and not i.get("requires_decision")
        and i.get("required_kind") in ("value", "difference", "explanation")
    }
    unplanned = plans_failed and not original["items"] and not original.get("coverage_gap")
    if unplanned and whole_end != -1:
        return
    if not unplanned and (not reviewed or len(pending) > 6 or not ({"value", "difference"} & set(pending.values()))):
        return
    # Restating a scalar in several plan items is not evidence that the analyst
    # asked for a calculation. Leave these items to the caption-only selector.
    numeric = [i for i in original["items"] if i.get("required_kind") in ("value", "difference")]
    if numeric and all(i["required_kind"] == "value" for i in numeric) and "explanation" not in pending.values():
        return
    material = ctx.material()
    if not material or not ctx.messages:
        return
    from .autonomous_publication import _research_choices

    _, seen, _ = _research_choices(ctx.messages, ctx.tools.ledger())
    if not seen:
        return
    try:
        menu, specs = _options(model, outgoing, material, trace, ctx.goal)
        if not menu or any(s.get("decision_id") or s.get("left", {}).get("group_ids") for s in specs.values()):
            return
        if unplanned:
            from .direct_answer import review_unplanned_calculation

            review_unplanned_calculation(model, specs, seen)
            return
        payload = {"question": ctx.goal, "items": _items(original), "open_ids": list(pending)}
        if profiles := getattr(ctx.tools, "navigation_profiles", None):
            payload["numeric_profile"] = profiles
        totals = [k for k, s in specs.items() if s.get("components")]
        if totals:
            proposals = _linked_calculation(model, report, pending, payload, menu, specs, totals, revisit=True)
        elif "difference" in pending.values() and "explanation" not in pending.values():
            menu, specs = _comparison_inputs(report, menu, specs)
            menu, specs, allowed = _named_options(model, original, material, menu, specs)
            if not specs or any(not ids for ids in allowed.values()) or any(
                not opt.get("period") or not opt.get("labels") for opt in menu.values()
            ):
                return
            if len({(o["source"], o["sheet"], o["period"]["cell"]) for o in menu.values()}) != 1:
                return
            proposals = _line_answers(model, report, pending, payload, menu, specs, observed_pair=True)
            for qid in allowed.keys() & (proposals or {}).keys():
                if proposals[qid].get("left", {}).get("value_id") not in allowed[qid]:
                    proposals.pop(qid)
        else:
            return
        if not proposals:
            return
        preview = report.preview_final_answers(list(proposals.values()))
        if any(not set(item["evidence_ids"]) <= seen for item in preview["items"]
               if item["id"] in proposals and item["status"] == "answered"):
            return
        _judge(model, report, original, preview, proposals, revisit=True)
    except PublicationError:
        # If any receipt has changed, leave the regular research and final review available.
        return


def review_last_evidence(model, outgoing, material, *, functions=None):
    """One bounded pass before publishing. Reserve at least three provider calls for the report."""
    report = model.publication.report
    if not isinstance(report, ResearchReport) or report.request_id or not model.publication.goal:
        return
    meter = model.meter
    if meter.mode != "audit" or meter.max_calls < 28 or meter.reason() or model.publication.uninspected:
        return
    usage = meter.summary()
    if not 5 <= meter.max_calls - usage["requests"] <= 7:
        return
    if (
        meter.max_seconds - usage["elapsed"] < 100
        or meter.max_tokens - usage["total_tokens"] - usage["estimated_tokens"] < 60000
    ):
        return
    original = report.question_review()
    if not original or original["complete"] or original["question"] != model.publication.goal:
        return
    trace = meter.trace()
    if any(
        (e.get("generation") or "").startswith(("final_question_", "final_answer_selection:")) for e in trace
    ):
        return
    if not original["items"]:
        review_whole_answer(model, trace, outgoing, material, original, final=True)
        return
    pending = {
        i["id"]: i["required_kind"]
        for i in original["items"]
        if i["status"] != "answered" and i.get("required_kind") in ("value", "difference", "explanation")
    }
    try:
        if not pending:
            if original.get("coverage_gap"):
                _judge(model, report, original, original, {})
            return
        menu, specs = _options(model, outgoing, material, trace, original["question"])
        allowed = {}
        if "difference" in pending.values() or re.search(
            r"\b(?:разниц\w*|difference)\b", original["question"], re.I
        ):
            menu, specs = _comparison_inputs(report, menu, specs)
            menu, specs, allowed = _named_options(model, original, material, menu, specs)
            if (
                not any("left" in s for s in specs.values()) or any(not ids for ids in allowed.values())
            ) and meter.max_calls - usage["requests"] >= 6:
                if action := _probe(model, original, material, functions, trace):
                    return action
        if not menu:
            return
        proposals = _select(model, report, original, pending, menu, specs)
        for qid in allowed.keys() & proposals.keys():
            if proposals[qid].get("left", {}).get("value_id") not in allowed[qid]:
                proposals.pop(qid)
        if proposals:
            preview = report.preview_final_answers(list(proposals.values()))
            _judge(model, report, original, preview, proposals)
    except PublicationError:
        # A stale receipt must not abort normal publication or replace an earlier answer.
        return
