"""Translate a recorded effect into a decision, retaining the original if grounding fails."""

import json
import math
import re

from .question_review import _ask, _finish
from .research_units import unit
from .workbook import _address_parts


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and not re.search(r"\d", value)


def _series(tools, entry, context, aliases):
    """Offer aligned physical labels and values only. Economic meaning is for the analyst to choose."""
    m = entry["measurement"]
    scenario = tools.lookup(m["scenario_id"])
    if not scenario:
        return {}, {}
    src, sheet = scenario["source"], m["sheet"]
    exclude = {(src, c["sheet"], c["cell"]) for c in m["changes"]} | {(src, sheet, m["cell"])}
    x, y = _address_parts(m["cell"])
    cells = {}
    rules = {}
    for group in context["inspected_cells"]:
        for r in group["cells"]:
            key = r.get("ref")
            if key not in aliases:
                continue
            if (group["source"], group["sheet"]) == (src, sheet):
                cells[_address_parts(r["cell"])] = r
            if (
                isinstance(r.get("value"), str)
                and 12 <= len(r["value"].strip()) <= 180
                and not r.get("formula")
            ):
                rules[key] = {
                    "text": r["value"],
                    "sheet": group["sheet"],
                    "source": group["source"],
                    "cell": r["cell"],
                }
    groups = {}
    for (a, b), label in cells.items():
        if (
            (a, b) == (x, y)
            or not (a == x or b == y)
            or label.get("formula")
            or not _text(label.get("value"), 72)
            or unit(label["value"])
        ):
            continue
        by_row = b == y
        series = [
            {
                "subject": label["value"],
                "label": label["ref"],
                "source_cell": m["cell"],
                "value": m["after"],
                "changed": True,
            }
        ]
        for (i, j), name in cells.items():
            if not (i == a and j != y if by_row else j == b and i != x):
                continue
            point = cells.get((x, j) if by_row else (i, y))
            if (
                not point
                or not _text(name.get("value"), 72)
                or name.get("formula")
                or unit(name["value"])
                or type(point.get("value")) not in (int, float)
                or not math.isfinite(point["value"])
                or (src, sheet, point["cell"]) in exclude
            ):
                continue
            if len(series) >= 9:
                break
            series.append(
                {
                    "subject": name["value"],
                    "label": name["ref"],
                    "source_cell": point["cell"],
                    "value": point["value"],
                    "ref": point["ref"],
                    "changed": False,
                }
            )
        groups[label["ref"]] = series
    return groups, rules


def _ground(model, entry, aliases, series, rules, proposal):
    """Bind the proposed action to one scenario, its source rule and unaffected peers."""
    selected = proposal.get("subject")
    rule = proposal.get("rule")
    if (
        not isinstance(selected, str)
        or selected not in series
        or not isinstance(rule, str)
        or rule not in rules
        or selected == rule
        or not _text(proposal.get("action"), 230)
        or not _text(proposal.get("cause"), 290)
    ):
        return None
    target, *others = series[selected]
    effect = entry["measurement"]
    src = model.publication.tools.lookup(effect["scenario_id"])["source"]
    changed = {(src, c["sheet"], c["cell"]) for c in effect["changes"]} | {
        (src, effect["sheet"], effect["cell"])
    }
    evidence = list(entry["evidence_ids"]) + [aliases[selected], aliases[rule]]
    subject = target["subject"].strip()
    actions = [f"«{subject}» — {proposal['action'].strip().rstrip('.')}."]
    picked = proposal.get("peers", [])
    if not isinstance(picked, list) or len(picked) > 8:
        return None
    available = {r["label"]: r for r in others}
    peers = []
    for item in picked:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("label"), str)
            or item["label"] not in available
            or not _text(item.get("action"), 150)
        ):
            return None
        row = available.pop(item["label"])
        if (
            model.publication.tools.unchanged_input(src, effect["sheet"], row["source_cell"], changed)
            is not True
        ):
            return None
        actions.append(f"«{row['subject'].strip()}» — {item['action'].strip().rstrip('.')}.")
        evidence.extend((aliases[row["label"]], aliases[row["ref"]]))
        peers.append(row)
    if sum(map(len, actions)) > 770:
        return None
    return {
        "rule": rules[rule],
        "target": target,
        "other_results": peers,
        "cause": proposal["cause"].strip(),
        "actions": actions,
        "evidence_ids": list(dict.fromkeys(evidence)),
    }


def review_business(model, trace, outgoing, functions):
    if (
        not trace
        or trace[-1].get("generation") != "impact_review"
        or not outgoing
        or outgoing[-1].get("name") != "record_finding"
        or "record_finding" not in {f["name"] for f in functions}
        or model.meter.reason()
        or model.meter.max_calls - model.meter.summary()["requests"] < 5
        or any(t.get("generation") == "business_proposal" for t in trace)
    ):
        return None
    try:
        result = json.loads(outgoing[-1]["content"])
        if not isinstance(result, dict) or result.get("status") != "recorded":
            return None
        identifier = result.get("finding_id")
    except (ValueError, KeyError, TypeError):
        return None
    pub = model.publication
    if not isinstance(identifier, str) or not (entry := pub.report.measured_finding(identifier)):
        return None
    if not (material := pub.material()):
        return None
    from .research_tools import TEXT, obj

    context, aliases = material
    series, rules = _series(pub.tools, entry, context, aliases)
    if not series or not rules:
        return None
    effect = entry["measurement"]
    common = {"question": pub.goal, "measurement": effect, "unit": entry["unit"], "period": entry["period"]}
    prompt = """Найди деловое следствие уже проверенной правки. Выбери в subject ключ изменённого
объекта из series, в rule ключ дословного условия принятия решения из rules. Объясни причину в cause.
В action дай конкретное действие по правилу для выбранного объекта при изменении. Отдельно заполни
поля other_... для каждого другого сопоставимого объекта, если аналитик задал вопрос обо всей группе.
Решение должно следовать из знака и смысла КАЖДОГО результата. Сверяй subject по полю changed,
у изменённого объекта используй только значение после правки. Оцени только выполнение указанного правила.
В cause, action и other_... пиши словами без адресов, цифр, кодов и имён объектов. Для объектов из
другой серии, при недостатке оснований или отсутствии правила верни skip. Не выдумывай условий."""
    other_keys = {"other_" + item["label"]: item["label"] for group in series.values() for item in group[1:]}
    simple = {
        key: [
            {k: v for k, v in item.items() if k not in ("label", "ref")}
            | {"field": "action" if item["changed"] else "other_" + item["label"]}
            for item in group
        ]
        for key, group in series.items()
    }
    schema = {
        "name": "apply_observed_rule",
        "description": "Propose a conditional action under a quoted business rule.",
        "parameters": obj(
            {
                "subject": {"type": "string", "enum": [*series, "skip"]},
                "rule": {"type": "string", "enum": [*rules, "skip"]},
                "cause": TEXT,
                "action": TEXT,
                **{key: TEXT for key in other_keys},
            },
            ("subject", "rule", "cause", "action", *other_keys),
        ),
    }
    reply, rev = _ask(
        model,
        prompt,
        {**common, "series": simple, "rules": rules, "cells": context["inspected_cells"]},
        1200,
        function=schema,
    )
    if reply is None:
        return None
    _finish(model, rev, "business_proposal")
    reply["peers"] = [
        {"label": label, "action": reply[key]}
        for key, label in other_keys.items()
        if isinstance(reply.get(key), str) and reply[key].strip().casefold() not in ("", "skip")
    ]
    proof = _ground(model, entry, aliases, series, rules, reply)
    if not proof or model.meter.reason():
        return None
    check = """Проверь, что правило применимо к объекту, периоду и единице, что доказаны причина и действия.
Сопоставь исходную и изменённую ссылки с подписями строк и столбцов, проверь знак и каждый другой объект.
Не принимай подмену показателя, суждение на основании одного сходства чисел либо придуманные ограничения.
Допустим вывод только при условии изменения. При сомнении верни supported=false."""
    form = {
        "name": "validate_consequence",
        "description": "Validate a consequence using its rule, subjects and sources.",
        "parameters": obj({"reason": TEXT, "supported": {"type": "boolean"}}, ("reason", "supported")),
    }
    data = {k: v for k, v in proof.items() if k != "evidence_ids"}
    verdict, rev = _ask(
        model, check, {**common, **data, "cells": context["inspected_cells"]}, 580, function=form
    )
    if verdict is None:
        return None
    if (
        verdict.get("supported") is not True
        or not isinstance(verdict.get("reason"), str)
        or not verdict["reason"].strip()
    ):
        return _finish(model, rev, "business_declined")
    spec = {
        k: effect[k]
        for k in (
            "scenario_id",
            "check_id",
            "sheet",
            "cell",
            "check_field",
            "compare",
            "method",
            "scope",
            "joint_reason",
        )
    }
    updated = {k: entry[k] for k in ("section", "kind", "period", "unit", "basis", "limitation")}
    updated.update(
        title=f"Последствия для «{proof['target']['subject']}»",
        detail=proof["cause"],
        decision_relevance="При этом изменении " + " ".join(proof["actions"]),
        evidence_ids=proof["evidence_ids"],
        measurement=spec,
        supersedes=identifier,
    )
    return _finish(model, rev, "business_verified", ("record_finding", updated))
