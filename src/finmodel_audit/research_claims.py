"""Relate formula quotations and negative assertions to evidence attached to the claim."""

import re

_CELL = r"\$?[A-Z]{1,3}\$?[1-9]\d*"
_FUNCTION = re.compile(r"(?<![\w$])(?:_xlfn\.)?[A-Z][A-Z0-9_.]*\(", re.I)
# These are predicates about presence and membership, independent of a book's vocabulary.
_NEGATIVE = re.compile(
    r"\b(?:отсутств\w*|нет|без\s+уч[её]та|без\s+включения|"
    r"не\s+(?:содерж\w*|вход\w*|вош\w*|включ\w*|предусмотр\w*|представлен\w*|задан\w*|"
    r"раскры\w*|отраж\w*|учит\w*|учтен\w*|учт[её]н\w*|участву\w*|задейств\w*|"
    r"показан\w*|выделен\w*|залож\w*|рассчитан\w*|найден\w*|обнаружен\w*)|"
    r"не\s+использу\w*|не\s+влияет|no\s+(?:separate\s+)?[a-z]+|absent|missing|"
    r"(?:does\s+not|doesn't)\s+(?:include|contain|use)|not\s+(?:included|present|provided|found))\b",
    re.I,
)
_WITHOUT = re.compile(r"\b(?:расч[её]т\w*|модел\w*|формул\w*|выведен\w*|определ[её]н\w*|"
                      r"сумм\w*|посчитан\w*|рассчитан\w*)\b[^.;!?]{0,100}\bбез\b", re.I)
_UNCERTAINTY = re.compile(r"\b(?:не\s+удалось|не\s+смог\w*|не\s+могу|не\s+удал[оа]сь|"
                          r"требуется|необходимо|предстоит)\s+(?:пока\s+)?"
                          r"(?:подтвердить|установить|проверить|определить|найти|выяснить)\b", re.I)
_BLANK = re.compile(rf"(?:в модели )?(?:не рассчитан результат в ячейке ({_CELL})|"
                    rf"в ячейке ({_CELL}) (?:пусто|нет (?:значения|результата)))", re.I)
_SEARCH_OBSERVATION = re.compile(r"\b(?:буквальн\w* поиск|не дал[аои]? совпадений|"
                                 r"(?:совпадени\w*|совпавши\w* яче\w*) (?:нет|не найден\w*))\b", re.I)
_ATTRIBUTION = re.compile(r"^по (?:пояснению|комментарию|примечанию) автора(?: книги)?[,]?\s*", re.I)


def _balanced_end(text, open_at):
    """Scan an Excel call, respecting quoted strings, quoted sheets and doubled quotes."""
    depth, quote, pos = 1, "", open_at + 1
    while pos < len(text):
        char = text[pos]
        if quote:
            if char == quote:
                if pos + 1 < len(text) and text[pos + 1] == quote:
                    pos += 1
                else:
                    quote = ""
        elif char in {'"', "'"}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return pos + 1
        pos += 1
    return None


def formula_prose(text, records):
    """Mask only verbatim whole formulas. Return a suspect Excel call separately for repair."""
    formulas = {}
    for record in records:
        if record.get("kind") == "cell" and record.get("complete") and record.get("data_type") != "e":
            formula = record.get("formula")
            if isinstance(formula, str) and formula.lstrip("="):
                body = formula.removeprefix("=")
                formulas.setdefault(body, []).append(record)

    def matches_position(start, end, sources):
        # A quoted subexpression is not proof of a different surrounding formula.
        if re.match(r"[\w$*/^+&:<>=-]", text[end:]) or (
            start and re.match(r"[\w$*/^+&:<-]", text[start - 1])
        ):
            return False
        target = re.search(rf"(?:(?:'([^']+)'|([\w.]+))!)?({_CELL})\s*=\s*$", text[:start], re.I)
        if not target:
            return True
        sheet = target[1] or target[2]
        return any(src.get("cell", "").upper() == target[3].replace("$", "").upper()
                   and (not sheet or src.get("sheet", "").casefold() == sheet.casefold()) for src in sources)

    spans = []
    for formula, sources in formulas.items():
        if not re.search(rf"(?<!\w){_CELL}\b|[A-Z_][A-Z0-9_.]*\(", formula, re.I):
            continue
        for found in re.finditer(re.escape(formula), text):
            if matches_position(found.start(), found.end(), sources):
                spans.append(found.span())
    prose = list(text)
    for start, end in spans:
        prose[start:end] = " " * (end - start)
    masked = "".join(prose)
    for call in _FUNCTION.finditer(masked):
        end = _balanced_end(text, call.end() - 1)
        expression = text[call.start():end]
        if re.search(rf"(?<![\w$]){_CELL}\b|(?<![\w$])[-+]?\d", expression, re.I):
            return masked, expression
    # An explicit Excel arithmetic expression with a literal is also a formula quotation.
    arithmetic = re.search(rf"(?:=|(?:формула|formula)\s*[:=])\s*({_CELL}\s*[-+*/^]\s*[-+]?\d+)", masked, re.I)
    if arithmetic:
        return masked, arithmetic[1]
    return masked, None


def _normalize(text):
    return " ".join(text.casefold().replace("ё", "е").split()).strip(" .;\n")


def _sentences(text):
    # Do not split sheet!A1, decimal numbers or filenames in workbook evidence.
    return [part.strip() for part in re.split(r"(?<=[.!?])(?:\s+|$)|[;\n]", text) if part.strip()]


def unsupported_absence(text, records):
    scope_statements = set()
    for record in records:
        if record.get("kind") != "scope_check" or not isinstance(record.get("result"), dict):
            continue
        result = record["result"]
        statement = result.get("statement")
        if not isinstance(statement, str):
            continue
        if result.get("outcome") == "inconclusive" or (record.get("complete") and
                                                       result.get("outcome") in {"found", "not_found"}):
            # A positive or inconclusive result cannot attest to an unsuccessful search.
            if _normalize(statement).endswith("не дал совпадений") and result["outcome"] != "not_found":
                continue
            scope_statements.add(_normalize(statement))
    if _normalize(text) in scope_statements:
        return False
    cell_quotes = {_normalize(line) for r in records if r.get("kind") == "cell" and r.get("complete")
                   and r.get("data_type") != "e" and isinstance(r.get("value"), str)
                   for line in _sentences(r["value"]) if not line.endswith("?")}
    for sentence in _sentences(text):
        if sentence.endswith("?") or _normalize(sentence) in scope_statements:
            continue
        if _SEARCH_OBSERVATION.search(sentence):
            return True
        if not (_NEGATIVE.search(sentence) or _WITHOUT.search(sentence)):
            continue
        if _ATTRIBUTION.match(sentence):
            quote = _ATTRIBUTION.sub("", sentence, count=1).strip(' «»".')
            if _normalize(quote) in cell_quotes:
                continue
        blank = _BLANK.fullmatch(sentence.strip(" ."))
        if blank:
            addr = next(group for group in blank.groups() if group).replace("$", "").upper()
            if any(r.get("kind") == "cell" and r.get("complete") and r.get("cell") == addr
                   and r.get("present") is False and r.get("value") is None and not r.get("formula")
                   for r in records):
                continue
        # A qualified inability to confirm a proposition is honest. A new assertion after a
        # conjunction or independent clause still needs evidence of its own.
        for part in re.split(r"[,—]\s*(?!(?:что|есть\s+ли|отсутствует\s+ли)\b)|"
                             r"\s+(?:и|но|однако|при этом|поэтому|а также)\s+", sentence, flags=re.I):
            predicate = _NEGATIVE.search(part) or _WITHOUT.search(part)
            if predicate:
                qualification = _UNCERTAINTY.search(part)
                if not qualification or predicate.start() < qualification.end():
                    return True
    return False

# The publication title is a declarative answer. These are instructions, questions and
# serialization markers that can be copied from a schema even when both LLM passes agree.
_PURPOSE_PROMPT = re.compile(
    r"^(?:(?:пожалуйста[, ]+)?(?:напиши|назови|поясни|опиши|опишите|укажи|укажите|"
    r"сформулируй|сформулируйте|объясни|ответь|обоснуй|заполни|верни)\b|"
    r"(?:определить|объяснить|установить|выяснить|описать)\s*[,]?\s+"
    r"(?:кто\s+и\s+какое\s+решение|какое\s+(?:деловое\s+)?решение\s+(?:помогает|принимает|поддерживает))\b|"
    r"(?:кто|кому|какое\s+(?:деловое\s+)?решение)\b|"
    r"(?:одно|короткое|краткое|полное)\s+предложение\b|"
    r"(?:кратк(?:ое|ий)\s+)?(?:описание|формулировка|формулировку)\s+назначения\b|"
    r"(?:describe|state|specify|explain|who\s+(?:uses|decides)|what\s+decision)\b)",
    re.I,
)


def incomplete_purpose(value):
    if not isinstance(value, str) or not value.strip():
        return True
    text = " ".join(value.split()).strip('"“”«» ')
    if text.endswith(("?", "？")) or text.casefold() in {"...", "…", "назначение", "purpose", "одно предложение",
                                                         "назначение проверенной книги", "назначение книги"}:
        return True
    if re.search(r"<[^<>]{1,160}>|\{\{[^{}]+\}\}|\[\s*(?:встав|укаж|заполн|описание|текст|placeholder)", text, re.I):
        return True
    return bool(_PURPOSE_PROMPT.match(text))
