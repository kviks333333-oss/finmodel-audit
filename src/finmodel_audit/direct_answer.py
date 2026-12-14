"""One optional, independently checked interpretation of an already accepted calculation."""

import math
import re

from .question_review import _ask, _cell_view, _finish
from .research_report import PublicationError, ResearchReport
from .research_tools import TEXT, array, obj


_DRAFT = """Ответь на исходный деловой вопрос по уже подтверждённому расчёту. Выбери один id,
в котором сам ответ вместе с его источниками достаточен для вывода. Предпочитай итог или разность
с раскрытыми входами. Даже если есть только два исходных пункта, внутри них может быть показан
полный расчёт с обоими входами. Для закрытого вопроса выбери answer=yes или no. В text поясни
словами экономический смысл направления расчёта. Для сравнения выбери answer=comparison.
Для двух названных сторон укажи, у какой именно запрошенный показатель выше
или ниже. Проверь знак, порядок вычитания, период и роль показателя. Одна короткая фраза на русском
без цифр, новых допущений, прогноза и советов. Не подменяй результат всего бизнеса отдельным потоком.
Если вопрос только о числах, прямой ответ уже дан или оснований недостаточно, выбери skip.
Числа, формулы, адреса и годы будут выведены автоматически. В text оставь только словесный вывод."""

_VERIFY = """Независимо проверь, следует ли дословный вывод из приведённого расчёта и его ячеек.
Убедись, что это прямой ответ на исходный вопрос, а не пересказ запрошенного действия. Для закрытого
вопроса необходим верный ответ да или нет. Самостоятельно проверь порядок вычитания, знак, роли
контрагентов, предмет, период и единицы. Вопрос, заголовок пункта и черновой вывод не доказательства.
Отклони неподтверждённое обобщение, ранжирование без сравнения, выдачу шаблона за нулевой факт.
Самостоятельно выбери answer=yes, no, comparison или skip для исходного вопроса.
При сомнении верни supported=false. Не переписывай вывод."""

_REPLY = {"type": "string", "enum": ["yes", "no", "comparison", "skip"]}
_WHEN = {
    "type": "string",
    "enum": ["positive", "negative", "nonnegative", "nonpositive", "zero", "nonzero", "skip"],
}
_RULE = """
Для ответа да или нет определи в yes_when, при каком условии о ЗНАКЕ выбранного signed_result
исходное утверждение аналитика было бы верно. Условие определяется смыслом вопроса и порядком
вычитания, а не наблюдаемым знаком. positive означает строго больше нуля, nonnegative — не меньше
нуля, negative — строго меньше, nonpositive — не больше, zero — равно нулю, nonzero — отлично от нуля.
При сравнении двух сумм выбери их разность, а не одну из составляющих. Уточни, требуется превышение
или достаточно равенства. Да означает истинность исходного утверждения, а не успешность проверки.
Если условие нельзя выразить через знак подтверждённого итога, выбери skip. При answer=comparison
или skip укажи yes_when=skip. Не меняй порядок вычитания."""


def _condition(test, value):
    if not isinstance(test, str) or type(value) not in (int, float) or not math.isfinite(value):
        return None
    predicates = {
        "positive": value > 0,
        "nonnegative": value >= 0,
        "negative": value < 0,
        "nonpositive": value <= 0,
        "zero": value == 0,
        "nonzero": value != 0,
    }
    return predicates.get(test)


def _consistent_vote(reply, value):
    """The model defines the economic condition. Only the arithmetic is checked here."""
    vote = reply.get("answer")
    if vote == "comparison":
        return reply.get("yes_when") in (None, "skip")
    return vote in ("yes", "no") and _condition(reply.get("yes_when"), value) is (vote == "yes")


_CONDITION_GUIDE = """Рассматривай операцию над inputs СТРОГО в указанном порядке.
При вычитании first − second: positive означает first > second, negative означает first < second,
nonnegative означает first >= second, nonpositive означает first <= second, zero означает равенство,
nonzero означает неравенство. При сложении сравни с нулём сумму, а не слагаемые между собой.
Отличай строгое превышение от покрытия, при котором достаточно равенства. В yes_when укажи условие,
при котором на исходный вопрос следует ответить «да», независимо от фактических сумм и знака.
Если смысл вопроса не выражается через знак этого результата, укажи skip."""


_COMPARISONS = {
    ">": "positive", "<": "negative", ">=": "nonnegative",
    "<=": "nonpositive", "=": "zero", "!=": "nonzero",
}
_STATES = ("above", "equal", "below")


def _sides(operation):
    first, second = (f"«{row['label']}»" for row in operation["inputs"])
    if operation["operation"] == "+":
        return f"({first} + {second})", "0"
    return first, second


def _relations(operation):
    """Translate sign tests into comparisons in the exact source order, without selecting one."""
    first, second = _sides(operation)
    return {key: f"{first} {symbol} {second}" for symbol, key in _COMPARISONS.items()}


def _observed_state(value):
    if _condition("zero", value) is None:
        return None
    return "above" if value > 0 else "below" if value < 0 else "equal"


def _situations(operation):
    conditions = _relations(operation)
    return dict(above=conditions["positive"], equal=conditions["zero"], below=conditions["negative"])


def _checked_cases(verdict, value):
    """An independently selected relation covers all three possible orderings."""
    symbol = verdict.get("operator")
    if not isinstance(symbol, str) or symbol not in _COMPARISONS:
        return {}
    criterion = _COMPARISONS[symbol]
    applies = _condition(criterion, value)
    if applies is None:
        return {}
    return {"yes_when": criterion, "answer": "yes" if applies else "no"}


def _conditional_draft(model, question, calculations, operations):
    """Describe each possible relationship without knowing the actual amounts."""
    fields = {
        "id": {"type": "string", "enum": [*operations, "skip"]},
        "yes_when": _WHEN, **{state: TEXT for state in _STATES},
    }
    form = {
        "name": "define_business_condition",
        "description": "Choose the precise condition for a positive answer before seeing amounts.",
        "parameters": obj(fields, fields),
    }
    prompt = """Как проверить исходное деловое утверждение? Выбери один id расчёта, полностью
определяющего ответ. Подписи inputs приведены в порядке first, second. Проверь роли сторон,
экономический смысл и период. Укажи в yes_when критерий истинности вопроса, учитывая направление
потока относительно указанной стороны. Приток и отток имеют противоположные условия.
Отдельно для КАЖДОЙ из трёх ситуаций situations напиши короткую фразу о факте на русском языке.
В above объясни строгое превышение, в equal точное равенство, в below строго меньшую величину.
Назови конкретные стороны и смысл результата. Не объединяй случаи, избегай условных формулировок.
Не начинай с «да» или «нет». Без чисел, адресов, советов, предположений и новых фактов.
Если нужен иной показатель, неизвестно направление или отсутствует вопрос да/нет, выбери skip.
""" + _CONDITION_GUIDE
    prompt += "\nПосмотри условия в conditions для выбранного id. Скопируй ключ, эквивалентный вопросу."
    offers = {key: {**v, "conditions": _relations(v), "situations": _situations(v)}
              for key, v in operations.items()}
    result, revision = _ask(model, prompt, {"question": question, "operations": offers}, 980, function=form)
    if result is None:
        return None, revision
    qid, test = result.get("id"), result.get("yes_when")
    if qid == "skip" or test == "skip":
        return {"answer": "skip"}, revision
    if not isinstance(qid, str) or qid not in operations:
        return {}, revision
    applies = _condition(test, calculations[qid]["signed_result"])
    if applies is None:
        return {}, revision
    text = result.get(_observed_state(calculations[qid]["signed_result"]))
    if not isinstance(text, str) or not 6 <= len(text.strip()) <= 354 or re.search(r"[\d\r\n]", text):
        return {}, revision
    return {"id": qid, "yes_when": test, "answer": "yes" if applies else "no", "text": text}, revision


def _wording(draft):
    """Keep the explicit vote separate from optional prose, without copying unverified numbers."""
    vote = draft.get("answer")
    text = draft.get("text")
    if not isinstance(text, str) or vote not in ("yes", "no", "comparison"):
        return ""
    text = text.strip()
    lead = re.match(r"^(да|нет)(?:\b|$)", text, re.I)
    if lead and (lead[1].casefold() == "да") != (vote == "yes"):
        return ""
    if vote == "comparison":
        return text if not lead and 8 <= len(text) <= 360 and not re.search(r"[\d\r\n]", text) else ""
    prefix = "Да" if vote == "yes" else "Нет"
    if lead:
        text = text[lead.end() :].lstrip(" .,:!—-")
    if not 6 <= len(text) <= 354 or re.search(r"[\d\r\n]", text):
        return prefix + "."
    return prefix + (". " if text[0].isupper() else ", ") + text


def _room(meter, requests):
    usage = meter.summary()
    return (
        not meter.reason()
        and meter.max_calls - usage["requests"] >= requests + 3
        and meter.max_seconds - usage["elapsed"] >= 100
        and meter.max_tokens - usage["total_tokens"] - usage["estimated_tokens"] >= 60000
    )


def _confirm_condition(model, operation, draft, value, tag):
    """Keep factual amounts and the proposed answer out of the counterfactual check."""
    left, right = _sides(operation)
    fields = {"operator": {"type": "string", "enum": [*_COMPARISONS, "skip"]}}
    form = {
        "name": "check_question_meaning",
        "description": "Complete the inequality that makes the question true.",
        "parameters": obj(fields, fields),
    }
    prompt = """Какое математическое условие означает ответ «да» на вопрос?
Замени знак ? между левой и правой частями выражения одним оператором. Порядок задан.
Проверь, для какой стороны рассматривается результат, от кого к кому идут суммы.
Если для истинности достаточно равенства, учти это при выборе знака. Для строгого превышения
или чистого оттока равенство не подходит. Не определяй фактический ответ. Игнорируй просьбу
показать расчёт. Если по этому выражению ответ не определяется, выбери skip."""
    payload = {"question": model.publication.goal, "expression": f"{left} ? {right}"}
    result, revision = _ask(model, prompt, payload, 400, function=form)
    if result is None:
        return False
    checked = _checked_cases(result, value)
    if not checked:
        return _finish(model, revision, tag + ":no_condition")
    if checked["yes_when"] != draft.get("yes_when") or checked["answer"] != draft.get("answer"):
        return _finish(model, revision, tag + ":different_conditions")
    _finish(model, revision, tag + ":agreed")
    return True


def _verify_draft(model, item, calculation, operation, text, draft, *, whole=False):
    tag = "revisit_whole_verify" if whole else "verify_interpretation"
    if operation:
        if not _confirm_condition(model, operation, draft, item.get("value"), tag):
            return
        if not _room(model.meter, 1):
            return
    sources = model.publication.report._records(item["evidence_ids"])
    if any(s["kind"] != "cell" or not s.get("complete") or s.get("data_type") == "e" for s in sources):
        return
    payload = {
        "question": model.publication.goal,
        "calculation": calculation,
        "conclusion": text,
        "sources": [_cell_view(s) for s in sources],
    }
    fields = {"supported": {"type": "boolean"}, "reason": TEXT}
    if whole:
        fields["missing"] = array(TEXT)
    if operation:
        payload["operation"] = operation
        situations = _situations(operation)
        actual = _observed_state(item["value"])
        if actual is None:
            return
        payload["observed"] = [situations[actual]]
        fields["answer"] = {"type": "string", "enum": ["yes", "no", "skip"]}
        prompt = """Дай собственный ответ на деловой вопрос в answer по фактическому соотношению
observed и исходным ячейкам. Верни yes или no, при нехватке данных skip. Проверь дословную
формулировку conclusion по этому ответу, расчёту и источникам. supported=true
только если вывод правильно отвечает на вопрос, точно описывает наблюдаемое соотношение,
период, стороны и экономический смысл. Не допускай перечисления взаимоисключающих случаев,
подмены показателя, неподтверждённого обобщения на весь бизнес и вывода по пустому шаблону.
Если ответа по этим ячейкам нет или есть сомнения, укажи supported=false. Заполни reason."""
    else:
        fields.update(yes_when=_WHEN, answer=_REPLY)
        prompt = _VERIFY + _RULE
    if whole:
        prompt += """
Это единый ответ. Проверь полноту всех требований исходного вопроса, в том числе исходные
суммы, период, единицы, операцию, направление и пояснение. Ссылки sources доступны в интерфейсе.
Если нужен ещё один расчёт, сравнение или объяснение, верни supported=false и укажи пропуски в
missing. Если есть всё запрошенное, missing=[]. Не считай подписи из похожего раздела подтверждением."""
    form = {
        "name": "verify_interpretation",
        "description": "Check the exact conclusion against its source cells.",
        "parameters": obj(fields, fields),
    }
    verdict, revision = _ask(model, prompt, payload, 800, function=form)
    if verdict is None:
        return
    if not operation and (not _consistent_vote(verdict, item.get("value"))
                          or verdict.get("yes_when") != draft.get("yes_when")):
        _finish(model, revision, tag + ":condition_unconfirmed")
        return
    valid = (
        (not whole or verdict.get("missing") == [])
        and verdict.get("supported") is True
        and verdict.get("answer") == draft["answer"]
        and isinstance(verdict.get("reason"), str)
        and bool(verdict["reason"].strip())
    )
    _finish(model, revision, tag if valid else tag + ":unsupported")
    return valid


def review_unplanned_calculation(model, specs, seen):
    """Offer one complete, rechecked formula if the original plan could not be grounded."""
    from .question_answers import explicit_questions, operation_view

    ctx = model.publication
    report, question = ctx.report, ctx.goal
    if explicit_questions(question) or not re.search(r"[?？]|\bли\b", question, re.I):
        return
    offers, operations, calculations = {}, {}, {}
    for entry in specs.values():
        if not entry.get("components") or len(offers) >= 8:
            continue
        spec = {"id": "q1", "kind": "value", **entry}
        try:
            item, _ = report.preview_whole_answer(question, spec)
            if not set(item["evidence_ids"]) <= seen:
                continue
            operation = operation_view(report, spec, item)
        except PublicationError:
            continue
        if not operation:
            continue
        key = f"op{len(operations) + 1}"
        offers[key], operations[key] = spec, operation
        calculations[key] = {"answer": item["answer"], "signed_result": item["value"]}
    if not offers or not _room(model.meter, 3):
        return
    draft, revision = _conditional_draft(model, question, calculations, operations)
    if draft is None:
        return
    key, text = draft.get("id"), _wording(draft)
    if not isinstance(key, str) or key not in offers or not text:
        _finish(model, revision, "revisit_whole:skip" if draft.get("answer") == "skip" else "revisit_whole:invalid")
        return
    _finish(model, revision, "revisit_whole")
    if not _room(model.meter, 2):
        return
    spec = {**offers[key], "conclusion": text}
    preview = report.preview_whole_answer(question, spec)
    item = preview[0]
    if item["value"] != calculations[key]["signed_result"] or not set(item["evidence_ids"]) <= seen:
        return
    if _verify_draft(model, item, calculations[key], operations[key], text, draft, whole=True):
        report.commit_whole_answer(question, spec, preview)


def review_direct_answer(model):
    ctx, meter = model.publication, model.meter
    report = ctx.report
    if (
        not isinstance(report, ResearchReport)
        or report.request_id
        or not ctx.goal
        or ctx.uninspected
        or meter.mode != "audit"
        or meter.max_calls < 28
        or not _room(meter, 2)
        or any((e.get("generation") or "").split(":")[0] == "interpret_answer" for e in meter.trace())
    ):
        return
    original = report.question_review()
    if not original or original["question"] != ctx.goal:
        return
    candidates = {}
    for item in original["items"]:
        if item.get("conclusion"):
            return
        if (
            item["status"] == "answered"
            and item["kind"] in ("value", "difference")
            and 1 <= len(item.get("evidence_ids", [])) <= 40
            and not item.get("artifact_ids")
        ):
            candidates[item["id"]] = {
                **{k: item[k] for k in ("question", "answer", "kind")},
                "signed_result": item.get("value"),
            }
    if not candidates:
        return
    fields = {
        "id": {"type": "string", "enum": [*candidates, "skip"]},
        "yes_when": _WHEN,
        "answer": _REPLY,
        "text": TEXT,
    }
    form = {
        "name": "interpret_answer",
        "description": "Give a direct answer tied to one calculation.",
        "parameters": obj(fields, fields),
    }
    operations = {}
    if len(re.findall(r"[?？]", ctx.goal)) == 1 or re.search(r"\bли\b", ctx.goal, re.I):
        from .question_answers import explicit_questions

        if not explicit_questions(ctx.goal):
            try:
                available = report.question_operations(original)
                operations = {key: op for key, op in available.items() if key in candidates}
            except PublicationError:
                return
    if operations:
        if not _room(meter, 3):
            return
        draft, revision = _conditional_draft(model, ctx.goal, candidates, operations)
    else:
        draft, revision = _ask(
            model, _DRAFT + _RULE, {"question": ctx.goal, "calculations": candidates}, 800, function=form
        )
    if draft is None:
        return
    qid, text = draft.get("id"), _wording(draft)
    valid_id = isinstance(qid, str) and qid in candidates
    tag = "interpret_answer:condition" if operations else "interpret_answer"
    if not valid_id or not text:
        tag += ":skip" if qid == "skip" or draft.get("answer") == "skip" else ":invalid"
    elif not _consistent_vote(draft, candidates[qid]["signed_result"]):
        tag += ":condition_unconfirmed"
        text = ""
    _finish(model, revision, tag)
    if not valid_id or not text or not _room(meter, 2 if operations else 1):
        return
    text = text.strip()
    item = next(i for i in original["items"] if i["id"] == qid)
    try:
        if _verify_draft(model, item, candidates[qid], operations.get(qid), text, draft):
            report.confirm_interpretation(original, qid, text)
    except PublicationError:
        # A stale or rejected interpretation never changes the underlying calculation.
        return
