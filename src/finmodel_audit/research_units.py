"""Interpret common currency and scale labels from explicitly cited workbook evidence."""

import re

_SCALES = {
    1_000: r"тыс(?:яч[а-яё]*|\.)?|thousands?|['’]000s?",
    1_000_000: r"млн\.?|миллион[а-яё]*|millions?",
    1_000_000_000: r"млрд\.?|миллиард[а-яё]*|billions?",
    1_000_000_000_000: r"трлн\.?|триллион[а-яё]*|trillions?",
}
_CURRENCIES = {
    "USD": r"USD|US\$|долл(?:ар[а-яё]*)?\.?\s+США|U\.?S\.?\s+dollars?",
    "$": r"\$|долл(?:ар[а-яё]*)?\.?|dollars?",
    "RUB": r"₽|RUB|RUR|руб(?:л[а-яё]*|\.)?",
    "EUR": r"€|EUR|евро|euros?",
    "GBP": r"£|GBP|фунт[а-яё]*|pounds?",
    "CNY": r"CNY|RMB|юан[а-яё]*",
}
_PATTERNS = [("scale", k, p) for k, p in _SCALES.items()] + [("currency", k, p) for k, p in _CURRENCIES.items()]
_TOKEN = re.compile(
    r"(?<![^\W\d_])(?:"
    + "|".join(f"(?P<u{i}>{p})(?![^\\W\\d_])" for i, (_, _, p) in enumerate(_PATTERNS))
    + ")",
    re.IGNORECASE,
)


def unit(text):
    result = {}
    for match in _TOKEN.finditer(text or ""):
        key, value, _ = _PATTERNS[int(match.lastgroup[1:])]
        if key in result and result[key] != value:
            return {}  # ratios of two currencies or a comparison of two scales are not a unit
        result[key] = value
    return result


def adjacent_unit(before, after):
    """Take only the short unit expression attached to this number, e.g. '24 (тыс. долл.)' or '$24'."""
    tail = re.sub(r"^[\s(\[:=–—]+", "", after)
    first = _TOKEN.match(tail)
    suffix = ""
    if first:
        suffix = first.group()
        rest = tail[first.end() :].lstrip()
        second = _TOKEN.match(rest)
        if second:
            suffix += " " + second.group()
    # A table or answer can place units before the figure: "Сумма (тыс. долл.) — 24".
    prefix = ""
    tokens = list(_TOKEN.finditer(before[-96:]))
    if tokens:
        window = before[-96:]
        end = window[tokens[-1].end() :]
        if re.fullmatch(
            r"[\s).,:=–—-]*(?:(?:составля[а-я]*|рав[а-я]*|указан[а-я]*)\s*)?[:=–—-]?\s*", end, re.IGNORECASE
        ):
            first = tokens[-1]
            if len(tokens) > 1 and not window[tokens[-2].end() : first.start()].strip():
                first = tokens[-2]
            prefix = window[first.start() : tokens[-1].end()]
    return unit(prefix + " " + suffix)


def _format(number_format):
    if not isinstance(number_format, str):
        return {}, 1
    # In [$-409] the dollar introduces an Excel locale code, not a currency symbol.
    pattern = re.sub(r"\[\$-[^\]]*\]", "", number_format.split(";", 1)[0])
    pattern = re.sub(r"\[\$([^\]-]+)(?:-[^\]]+)?\]", r"\1", pattern)
    clean = re.sub(r'"[^"]*"|\\.', "", pattern)
    last = re.search(r"[#0?](,+)(?!.*[#0?])", clean)
    divides = 1000 ** len(last[1]) if last else 1
    return unit(pattern), divides


def _point(p):
    return p.get("source", "main"), p.get("sheet", ""), p.get("cell", "")


def _labels(records):
    result = []
    for record in records:
        value = record.get("value")
        if record.get("kind") != "cell" or not isinstance(value, str) or not record.get("complete"):
            continue
        description = unit(value)
        # A period can appear before the unit in a column heading. A price, threshold,
        # or a year-sized amount followed by a currency is not a unit declaration.
        heading = re.sub(r"\b(?:19|20|21)\d{2}\b(?=\s*[,;(\[])", "", value)
        if not description or re.search(r"\d", heading):
            continue
        pure = not re.search(r"[\w]", _TOKEN.sub("", value))
        result.append((_point(record), description, pure))
    return result


def _close_label(point, other):
    if point[:2] != other[:2]:
        return False
    a = re.fullmatch(r"([A-Z]+)(\d+)", point[2])
    b = re.fullmatch(r"([A-Z]+)(\d+)", other[2])
    return bool(a and b and (a[2] == b[2] or a[1] == b[1] and abs(int(a[2]) - int(b[2])) <= 15))


def _record_contexts(record, labels):
    if record.get("inline_unit"):
        return [(record["inline_unit"], 1)]
    fmt, divisor = _format(record.get("number_format"))
    points = [_point(p) for p in record.get("evidence", [])] or [_point(record)]
    local = [description for point, description, _ in labels if any(_close_label(p, point) for p in points)]
    if not local:
        scopes = {point[:2] for point in points}
        local = [desc for point, desc, pure in labels if pure and point[:2] in scopes]
    # Different source labels can supply the scale and currency separately. Conflicting labels
    # require the caller to narrow the evidence to the target or include a checked conversion.
    context = dict(fmt)
    for key in ("scale", "currency"):
        options = {d[key] for d in local if key in d}
        if (
            key == "currency"
            and "USD" in options
            and options <= {"USD", "$"}
            and fmt.get(key) in {None, "$", "USD"}
        ):
            context[key] = "USD"
            continue
        if len(options) > 1 or key in fmt and options and fmt[key] not in options:
            return []
        if options:
            context[key] = options.pop()
    result_units = record.get("result")
    if (
        record.get("kind") == "script"
        and record.get("declared_inputs_reproduced")
        and isinstance(result_units, dict)
    ):
        expression = result_units.get("unit")
        if isinstance(expression, str) and (declared := unit(expression)):
            # A verified script can change scale, but cannot create a new currency without source data.
            code = declared.get("currency")
            if context and (not code or code == context.get("currency")):
                return [(declared, 1)]
    return [(context, divisor)] if context or divisor != 1 else []


def expressed_values(wanted, row_values, records):
    """Return cited values expressed in the requested scale; each currency stays with its own source."""
    labels = _labels(records)
    for record, numbers in row_values:
        for context, divisor in _record_contexts(record, labels):
            source_currency = context.get("currency")
            if wanted.get("currency") not in {None, source_currency} and not (
                wanted["currency"] == "$" and source_currency == "USD"
            ):
                continue
            # An Excel scaling comma already divides the saved value in the displayed unit.
            # A header in millions over General-formatted data means the stored value is in millions.
            source_scale = context.get("scale", divisor) / divisor
            output_scale = wanted.get("scale", 1)
            for value in numbers:
                yield value * source_scale / output_scale
