"""Bind a published scenario result to the table comparison that actually produced it."""
import re
from .workbook import _address_parts

_MAXIMUM = re.compile(r"\b(?:максим(?:ум|альн)\w*|наибольш\w*|сам\w+\s+(?:высок|больш|дорог)\w*|maximum|highest|largest|highest[- ]ranked)\b", re.I)
_MINIMUM = re.compile(r"\b(?:миним(?:ум|альн)\w*|наименьш\w*|сам\w+\s+(?:деш[её]в|низк|мал)\w*|"
                      r"(?:по\s+)?дешевизне|minimum|lowest|smallest|cheapest)\b", re.I)
_SECOND = re.compile(r"\b(?:втор\w*\s+(?:по\s+(?:величин\w*|стоимост\w*|цен\w*|минимальн\w*|максимальн\w*|дешевизне|доходност\w*)|мест\w*)|"
                     r"(?:на\s+)?втором\s+месте|следующ\w*\s+по|ближайш\w+\s+(?:альтернатив|конкурент)\w*|"
                     r"runner[- ]up|second[- ](?:best|lowest|highest|cheapest))\b", re.I)
_PAIR = re.compile(r"\b(?:разниц\w*|разрыв\w*|преимуществ\w*|отрыв\w*|два\s+первых|gap|difference|advantage)\b", re.I)
_ORDINAL = re.compile(r"\b(?:перв(?:ый|ой|ая|ого|ое|ую|ом|ых)|втор(?:ой|ая|ого|ое|ую|ом)|"
                      r"first|second)\b(?!\s+(?:год\w*|период\w*|квартал\w*|месяц\w*|year|period|month)\b)", re.I)


def depends_on_ranking(question, goal):
    """The request may define ranking only once, then refer to places in individual subquestions."""
    return bool(needs_decision(goal) and (_ORDINAL.search(question) or _PAIR.search(question)))


# A contractual bound can be met or breached without ranking any alternatives.
_BOUND = r"(?:минимум\w*|максимум\w*|минимальн\w*|максимальн\w*|minimum|maximum)"
_BOUND_CONTEXT = re.compile(
    rf"\b(?:(?:соблюд\w*|наруш\w*|превыш\w*)\s+(?:(?:услови\w*|требовани\w*)\s+)?{_BOUND}(?!\s+среди\b)"
    rf"|относительно\s+(?:минимальн|максимальн)\w*\s+(?:запаса|лимита|норматива|порога|требования)"
    rf"|(?:нормативн\w*|договорн\w*|допустим\w*|установленн\w*|required|permitted)\s+{_BOUND}"
    rf"|{_BOUND}\s+(?:соблюда\w*|соблюд[её]н\w*|наруш[еа]\w*|превышен\w*|requirement|covenant))\b", re.I)
_CHOICE = re.compile(
    r"\b(?:оптим(?:ум|альн)\w*|выгодне\w*|наивыгодн\w*|сам\w+\s+выгодн\w*|предпочтительн\w*|"
    r"лучш(?:е|ий|ая|ее|ие|им|ую|его|ем)|побежда\w*|победил\w*|победител\w*|дешевле|дороже|более\s+выгодн\w*|"
    r"optimal|optimum|best|cheapest|cheaper|more\s+profitable|preferable|winner|wins|outperforms?)\b", re.I)
_METHOD = re.compile(
    r"\b(?:позволяет|помогает|предназначен\w*|назначение модели|цель(?:ю)?\s+(?:модели|расч[её]та|является)|"
    r"критери\w*\s+(?:выбора|решения)|с\s+целью|чтобы|для\s+(?:выбора|определения|оценки|поиска|расч[её]та)|"
    r"used\s+to|helps?\s+(?:to\s+)?|(?:objective|purpose)\s+(?:is|of)|designed\s+to)\b", re.I)
_TASK = re.compile(
    r"^(?:нужно|требуется|предстоит|следует|необходимо|уточнить|определить|сравнить|проверить|"
    r"не\s+(?:удалось|доказан\w*|определ[её]н\w*|подтвержд[её]н\w*)|пока\s+не\s+установлен\w*)\b", re.I)
_ASSERTED = re.compile(
    r"\b(?:состав\w*|достига\w*|достиг\w*|получен\w*|соответств\w*|оказал\w*|рав(?:ен|на|но|ны)|"
    r"выбран\w*|побед\w*|amounts?|reached|achieved|equals?|winner)\b|\d", re.I)
_YEAR = re.compile(r"\b(?:19|20|21)\d{2}\b")
_HORIZON = re.compile(r"\b(\d{1,3})\s*[-– ]?\s*(лет\w*|год\w*|years?|месяц\w*|months?)\b", re.I)
_NAMED_METRIC = re.compile(r"(?:показател\w*|метрик\w*|metric|indicator)\s+[«\"]([^»\"]{1,120})[»\"]", re.I)
_DECISION_PLAN = re.compile(
    r"\b(?:какой\s+(?:из\s+)?(?:вариант|сценарий)|котор\w+\s+(?:из\s+)?(?:вариант|сценари)\w*|"
    r"which\s+(?:scenario|alternative|option))\b.*\b(?:выбрать|выигрыва\w*|побежда\w*|wins?|to choose)\b", re.I)
DECISION_HINT = (
    "Для выбора варианта вызовите inspect_decision_table с objective max или min на сопоставимых "
    "сценариях нужного периода. Приложите ID подтверждённого сравнения и приведите его точный "
    "statement. Для числового ответа укажите decision_id и ячейку соответствующего победителя."
)

def needs_decision(text):
    """Recognize explicit ranking requests as a backstop for the model's typed plan."""
    text = _BOUND_CONTEXT.sub(" ", text)
    return bool(_MAXIMUM.search(text) or _MINIMUM.search(text) or _CHOICE.search(text)
                or _DECISION_PLAN.search(text) or _SECOND.search(text))


_LIMIT = re.compile(
    r"\b(?:порог\w*|лимит\w*|норматив\w*|ковенант\w*|thresholds?|covenants?|limits?|floors?|ceilings?)\b", re.I
)


def bound_comparison(text):
    """A check against a limit needs a benchmark, independently of any ranking in the workbook."""
    return bool(_LIMIT.search(text) and not needs_decision(text))


def ranking_item(question, goal, requires=False):
    if bound_comparison(question):
        return False
    return requires or needs_decision(question) or needs_decision(goal)


def confirmed(record):
    winner = record.get("winner")
    return (record.get("kind") == "decision" and record.get("complete") and record.get("status") == "unique"
            and record.get("objective") in ("min", "max") and isinstance(winner, dict)
            and winner in (record.get("candidates") or []) and len(record["candidates"]) >= 2
            and isinstance(record.get("statement"), str) and bool(record["statement"].strip()))


def mask_statements(text, records):
    for record in records:
        if confirmed(record):
            text = text.replace(record["statement"], " ")
    return text


def has_unproven_choice(text, records):
    text = mask_statements(text, records)
    for clause in re.split(r"(?<=[.!?;])(?:\s+|$)|[;\n]|,\s*(?:но|однако|поэтому|but)\s+", text):
        clause = clause.strip()
        if not clause or clause.endswith("?") or not needs_decision(clause):
            continue
        if _TASK.match(clause) and not _ASSERTED.search(clause):
            continue
        if _METHOD.search(clause) and not _ASSERTED.search(clause):
            continue
        return True
    return False


def _scope_supported(receipt, question, read_records):
    years = _YEAR.findall(question)
    horizons = _HORIZON.findall(question)
    named_metrics = _NAMED_METRIC.findall(question)
    if not years and not horizons and not named_metrics:
        return True
    headers = read_records(receipt["metric_header_ids"])
    selector = receipt.get("selector_id")
    selected = str(read_records([selector])[0]["value"]) if selector else ""
    axis_record, = read_records([receipt["axis_header_id"]])
    axis = str(axis_record["value"]).casefold()
    vertical = _address_parts(axis_record["cell"])[1] == _address_parts(headers[0]["cell"])[1]
    contexts = {r["cell"]: str(r["value"]) for r in read_records(receipt.get("context_ids") or [])
                if r.get("sheet") == receipt["sheet"]}
    adjacent = {_address_parts(k): value for k, value in contexts.items()}
    # A model may supply an unrelated year elsewhere on the sheet. Use an extra
    # header only when immediately stacked on the chosen metric, on its own axis.
    captions = []
    for header in headers:
        x, y = _address_parts(header["cell"])
        physical = adjacent.get((x, y-1) if vertical else (x-1, y), "")
        captions.append(" ".join((str(header["value"]), physical, selected)))
    if any(not set(years) <= set(_YEAR.findall(text)) for text in captions):
        return False
    if any(name.casefold() not in " ".join(captions).casefold() for name in named_metrics):
        return False
    for number, unit in horizons:
        dimension = r"лет\w*|год\w*|years?" if unit.casefold().startswith(("лет", "год", "year")) else r"месяц\w*|months?"
        if selector and re.fullmatch(rf"{int(number)}(?:[.,]0+)?", selected) and re.search(dimension, axis, re.I):
            continue
        if not all(re.search(rf"\b(?:{number}\s*[-– ]?\s*(?:{dimension})|(?:{dimension})\s*{number})\b", c, re.I)
                   for c in captions):
            return False
    return True


def _named_alternative(receipt, question):
    """A subquestion may name one specific option independently of its rank."""
    if needs_decision(question) or _ORDINAL.search(question) or _PAIR.search(question):
        return None
    phrase = " ".join(question.casefold().split())
    matched = []
    for candidate in receipt["candidates"]:
        name = candidate.get("scenario")
        if not isinstance(name, str) or not any(c.isalpha() for c in name):
            continue
        term = " ".join(name.casefold().split())
        if len(term) >= 2 and re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", phrase):
            matched.append(candidate)
    return matched[0] if len(matched) == 1 else None


def verify_operands(receipt, operands, question, read_records, *, scope=""):
    """Bind the scalar or difference to labeled candidate cells in this exact comparison."""
    if not confirmed(receipt):
        return DECISION_HINT
    requested = _BOUND_CONTEXT.sub(" ", scope or question)
    minimum, maximum = bool(_MINIMUM.search(requested)), bool(_MAXIMUM.search(requested))
    if minimum != maximum and receipt["objective"] != ("min" if minimum else "max"):
        return "Направление сравнения в книге не отвечает запрошенному минимуму или максимуму."
    if not _scope_supported(receipt, scope or question, read_records):
        return "Запрошенный показатель или период не совпал с заголовками или с выбранным периодом таблицы."
    if not operands:
        return None
    winner = receipt["winner"]
    second = receipt["runner_up"]
    single_second = len(operands) == 1 and not _PAIR.search(question) and (
        _SECOND.search(question) or (needs_decision(scope) and any(
            m[0].lower().startswith(("втор", "second")) for m in _ORDINAL.finditer(question))))
    target = second if single_second else winner
    named = _named_alternative(receipt, question) if len(operands) == 1 else None
    if named is not None:
        target = named
        if named.get("scenario_id") not in (operands[0].get("label_ids") or []):
            return "Для названного варианта нужна его подпись из этого же сравнения."
    if single_second and receipt.get("runner_up_tied"):
        return "Второе место делят несколько вариантов. Нельзя назвать единственного участника."
    ids = set()
    for op in operands:
        ident = op.get("value_id")
        labels = op.get("label_ids") or []
        if ident == target.get("scenario_id") and len(operands) == 1 and receipt.get("axis_header_id") in labels:
            return None
        row = next((c for c in receipt["candidates"] if c.get("value_id") == ident), None)
        if not row or row.get("metric_header_id") not in labels:
            return "Для сравнения нужны исходные значения и их реальные заголовки из выбранной таблицы."
        ids.add(ident)
    if len(operands) == 2 and (_SECOND.search(requested) or _PAIR.search(question)):
        if ids != {winner["value_id"], second["value_id"]}:
            return "Для отрыва нужны первое и второе места одного и того же сравнения."
    if target.get("value_id") not in ids:
        if named is not None:
            return "Выбрана сумма другого варианта. Сверьте подпись объекта в вопросе с таблицей."
        if single_second:
            return "Для второго места выберите значение runner_up из подтверждённого сравнения."
        return "Выбрана ячейка другого сценария. Возьмите value_id победителя из подтверждённого сравнения."
    return None
