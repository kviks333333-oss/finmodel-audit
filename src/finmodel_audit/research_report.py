"""Versioned findings and publication checks for a single autonomous workbook audit."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import re
from decimal import Decimal
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import NotRequired

from typing_extensions import TypedDict
from openpyxl.styles.numbers import is_date_format
from pydantic import SkipValidation

from .presentation import format_saved_value
from .research_units import adjacent_unit, expressed_values
from .research_units import unit as monetary_unit
from .research_claims import formula_prose, incomplete_purpose, unsupported_absence
from .scenario_claims import DECISION_HINT, has_unproven_choice, mask_statements
from .storage import atomic_write
from .workbook import _address_parts

SECTIONS = {
    "audit": "Аудит расчётов и формул",
    "assumptions": "Анализ ключевых предпосылок",
    "quality": "Заключение о качестве модели",
    "business": "Обзор бизнеса и финансовых результатов",
}
KINDS = {"fact", "assumption", "issue", "scenario", "hypothesis", "limitation"}
BASIS = {
    "actual": "факт",
    "forecast": "прогноз",
    "scenario": "сценарий",
    "unknown": "статус периода не установлен",
}
FILENAME = "research-publication.json"
REPORT_INSTRUCTIONS = """Сохраняй существенный факт или ограничение через record_finding по мере исследования.
Найдя ответ в готовой числовой ячейке, сразу сохрани его через record_cell_value. Выбери ID числа
и ID прочитанных подписей его строки или столбца, определяющих показатель и вариант. Для нескольких
вариантов сохрани каждый отдельно. При публикации ту же запись можно включить в findings как
{value_id,label_ids}. Текст подписей и значение с форматом подставит сервис. Причины и собственные
расчёты оформи отдельными пунктами. Принятые из смешанной подачи факты останутся в едином отчёте.
section (audit, assumptions, quality, business) — место в будущем отчёте, порядок исследования свободный.
kind: fact, assumption, issue, scenario, hypothesis или limitation. Передавай только evidence_ids, выданные
инструментами для этой версии книги. title — короткий тезис, detail — что именно проверено,
decision_relevance — последствие для решения. В числовом тезисе указывай period, unit, basis (actual,
forecast, scenario, unknown); прочитай также источники периода и единицы. Цифры должны совпадать с
прочитанными ячейками или результатом сохранённого расчёта. Валюта и масштаб требуют заголовка или
формата ячейки. Если видна только сумма, укажи её в единицах книги и отметь, что масштаб неизвестен. Если данных нет, зафиксируй limitation:
что неизвестно, последствия и какой источник позволит продолжить. Для денежного эффекта measurement
содержит scenario_id, sheet, cell (пересчитанный итог), check_id (другой контроль), check_field (путь
к числу в result проверочного скрипта через точку; пустой путь для числа), compare (after/delta)
и method (как независимо сверил). Включи оба ID в evidence_ids. Внешнее допущение — сценарий.
Эффект одного исправления измеряй отдельным пересчётом. Для нескольких исправлений, проверенных
вместе в одной копии, обязательно scope='joint' и joint_reason (почему правки рассматриваются вместе).
Их совместное изменение относится ко всему набору. Изменение допущений регистрируй как scenario.
В issue и scenario опиши причину и последствие словами. Численные эффекты подставляет сервис
из проверенного measurement; отдельные сохранённые числовые входы регистрируй как fact.
В decision_relevance и в резюме раздела с проблемой укажи значение для решения словами.
Если гипотеза опровергнута, зарегистрируй замену с supersedes=старый finding_id.
Публикуй одним вызовом publish_report(purpose, sections): четыре объекта {section,summary,findings}.
В каждом findings — список записей с kind,title,detail,decision_relevance,evidence_ids и теми же
необязательными полями, что у record_finding. Отдельные вызовы record_finding для этих записей не нужны.
Для уже сохранённых пунктов передай finding_ids. Для перекрёстной ссылки на новый пункт дай ему key,
а в finding_ids другого раздела поставь @key. Сначала краткий
вывод по разделу, затем существенные пункты в порядке значимости. Один finding_id можно использовать
в нескольких разделах. Для каждого раздела зарегистрируй собственный основной вывод или конкретное
ограничение и дай отдельное резюме по его вопросу: audit — корректность расчётов; assumptions —
обоснованность предпосылок; quality — границы доверия; business — что следует из модели для решения.
Все существенные записи
должны быть видимы. Если получены issues — исправь указанный пробел, затем повтори публикацию.
Для вопроса после отчёта используй answer_followup(answer,evidence_ids,limitation). Новые данные,
меняющие прежний вывод, требуют supersedes, affected_finding_ids (прежние пункты) и revised_sections
со всеми четырьмя обновлёнными разделами. Для ответа об эффекте исправления изложи словами вывод и
приложи scenario_id и check_id соответствующего подтверждённого пункта: сервис подставит сверенные числа.
Сохрани связанные факты и повторно проверь затронутые выводы."""
_NUMBER = re.compile(r"(?<!\w)[-−+]?\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)*\s*%?(?!\d)")
_COUNT_FIELDS = ("saved", "before", "after", "delta")
_COUNTERFACTUAL = re.compile(
    r"исправл|сценари|эффект|устранени|корректировк|после пересч[её]та|"
    r"при исключении|после исключения|would |after correction|impact of",
    re.IGNORECASE,
)
class Measurement(TypedDict):
    scenario_id: str
    sheet: str
    cell: str
    check_id: str
    compare: str
    method: str
    check_field: NotRequired[str]
    scope: NotRequired[str]
    joint_reason: NotRequired[str]


class FindingInput(TypedDict):
    kind: str
    title: str
    detail: str
    decision_relevance: str
    evidence_ids: list[str]
    period: NotRequired[str]
    unit: NotRequired[str]
    basis: NotRequired[str]
    limitation: NotRequired[str]
    measurement: NotRequired[Measurement]
    supersedes: NotRequired[str]
    key: NotRequired[str]


class CellValueInput(TypedDict):
    value_id: str
    label_ids: list[str]


class KeyedCellValueInput(CellValueInput):
    key: NotRequired[str]


class ReportSection(TypedDict):
    section: str
    summary: str
    finding_ids: NotRequired[list[str]]
    findings: NotRequired[list[FindingInput | KeyedCellValueInput]]


class PublicationError(ValueError):
    def __init__(self, message, *, code="invalid_finding", fields=(), finding_issues=()):
        super().__init__(message)
        self.code = code
        self.fields = fields
        self.finding_issues = finding_issues
        self.additional_evidence_error = None

    def for_finding(self, section, title, index=None):
        errors = (self, self.additional_evidence_error) if self.additional_evidence_error else (self,)
        return [
            {"section": section, "index": index, "title": title[:240] if isinstance(title, str) else "",
             "fields": list(error.fields), "code": error.code, "reason": str(error)[:600]}
            for error in errors
        ]

    def response(self):
        result = {"status": "needs_revision", "issues": str(self).splitlines()}
        if self.finding_issues:
            result["finding_issues"] = list(self.finding_issues)
        return result


def _read(directory: Path) -> dict:
    path = directory / FILENAME
    if not path.exists():
        return {"findings": {}, "drafts": {}, "revisions": [], "answers": {}}
    return json.loads(path.read_text(encoding="utf-8"))


_OPEN_PURPOSE = "Назначение книги требует подтверждения."
_PURPOSE_QUESTION = "Какое деловое решение подтверждают исходные данные и результаты этой книги?"


def published_purpose_view(report):
    """Project historical revisions for readers without rewriting the original evidence or snapshot."""
    if not isinstance(report, dict) or not isinstance(report.get("research"), dict):
        return report
    research = report["research"]
    if not incomplete_purpose(research.get("purpose")):
        return report
    view = {k: v for k, v in research.items() if k not in ("purpose_evidence", "purpose_evidence_ids")}
    view.update(purpose=_OPEN_PURPOSE, completion="partial",
                open_questions=list(dict.fromkeys([*research.get("open_questions", ()), _PURPOSE_QUESTION])))
    return {**report, "research": view}


def read_publication(output_dir: str | Path, *, revision: int | None = None) -> dict | None:
    revisions = _read(Path(output_dir))["revisions"]
    if revision is None:
        return published_purpose_view(revisions[-1]) if revisions else None
    return published_purpose_view(revisions[revision - 1]) if isinstance(revision, int) and 1 <= revision <= len(revisions) else None


def read_replies(output_dir: str | Path) -> dict:
    return _read(Path(output_dir))["answers"]


def _require_text(value, label, maximum=1800):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise PublicationError(f"Заполните поле {label} (до {maximum} символов).", fields=(label.split(":")[0],))
    return value.strip()


def _ids(value, label):
    if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
        raise PublicationError(f"{label} должен содержать список идентификаторов.", fields=(label,))
    return list(dict.fromkeys(value))


def _number_spans(text):
    """Numbers stated in prose. A1 row indices and digits within metric names are not quantities."""
    text = re.sub(r"\b[^\W\d_]+[-‐]\d+\b", "", text)  # contract IDs such as R-17
    text = re.sub(r"(?<!\w)\$?[A-Za-z]{1,3}\$+[1-9]\d*\b", lambda m: " " * len(m.group()), text)
    for m in _NUMBER.finditer(text):
        original = m.group().strip().replace("−", "-")
        bare = "".join(original.rstrip("%").split())
        if "." in bare and "," in bare:
            separator = "." if bare.rfind(".") > bare.rfind(",") else ","
            bare = bare.replace("," if separator == "." else ".", "")
        elif re.fullmatch(r"[-+]?\d{1,3}(?:,\d{3})+", bare) and (
            bare.count(",") > 1 or text[: m.start()].rstrip().endswith("$")
        ):
            bare = bare.replace(",", "")
        bare = bare.replace(",", ".")
        token = bare + ("%" if original.endswith("%") else "")
        try:
            value = float(bare)
        except ValueError:
            continue
        if math.isfinite(value):
            yield value, token.endswith("%"), token, text[: m.start()], text[m.end() :]


def _numbers(text):
    return (item[:3] for item in _number_spans(text))


def _leaves(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key not in {"formula", "code", "id", "source_version", "workbook_version", "cell", "sheet"}:
                yield from _leaves(child)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    elif isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
        yield float(value)
    elif isinstance(value, str):
        yield from (number / 100 if percent else number for number, percent, _ in _numbers(value))


def _checked_prose(text, records):
    text = mask_statements(text, records)
    text, unsupported = formula_prose(text, records)
    if unsupported:
        raise PublicationError(
            "Приведённая формула отличается от формул приложенных ячеек. Прочитайте формулу, "
            "приложите ID её ячейки и процитируйте её дословно либо опишите действие словами.",
            code="formula_evidence", fields=("evidence_ids",),
        )
    return text


def _number_issues(text, records, unit=""):
    text = _checked_prose(text, records)
    source_values = []
    for record in records:
        if not record.get("complete") or record.get("data_type") == "e":
            continue
        if record["kind"] in {"scope_check", "decision"}:
            # Search terms, coordinates, cell counts and examples are not financial measurements.
            statement = record.get("result", {}).get("statement")
            if isinstance(statement, str) and statement:
                text = text.replace(statement, " " * len(statement))
            continue
        raw = record.get("value") if record["kind"] == "cell" else record.get("result")
        source_values.append((record, list(_leaves(raw))))
        if record["kind"] == "cell" and isinstance(raw, str):
            for number, percent, _, before, after in _number_spans(raw):
                label = adjacent_unit(before, after)
                if label and not percent:
                    source_values.append(({**record, "inline_unit": label}, [number]))
    default_unit = monetary_unit(unit)
    for number, percent, token, before, after in _number_spans(text):
        year = number.is_integer() and 1900 <= number <= 2200 and not percent
        stated = adjacent_unit(before, after)
        if (
            stated
            and default_unit
            and any(key in default_unit and default_unit[key] != val for key, val in stated.items())
        ):
            yield PublicationError(
                "Единица в тексте отличается от поля unit. Сверьте валюту и масштаб по заголовку книги.",
                code="unit_evidence", fields=("unit", "evidence_ids"),
            )
            continue
        dimension = {**default_unit, **stated} if not percent and (stated or not year) else {}
        if dimension:
            candidates = expressed_values(dimension, source_values, records)
        else:
            candidates = (value for _, values in source_values for value in values)
        target = number / 100 if percent else number
        decimals = token.split(".", 1)[1].rstrip("% ").strip() if "." in token else ""
        tolerance = (0.5 * 10 ** -len(decimals)) / (100 if percent else 1) if decimals and target else 0
        if not any(
            value == target or (target and math.isclose(target, value, rel_tol=1e-12, abs_tol=tolerance + 1e-14))
            for value in candidates
        ):
            if dimension:
                yield PublicationError(
                    f"Для суммы {token} не подтверждены заявленная единица и масштаб. Приложите "
                    "ID заголовка/ячейки с подписью единиц и формат суммы; при неизвестном масштабе "
                    "укажите сохранённое значение в единицах книги без тыс./млн или сохраните проверяемый пересчёт.",
                    code="unit_evidence", fields=("unit", "evidence_ids"),
                )
            elif year:
                yield PublicationError(
                    f"Период {token} не найден в приложенных источниках. Вызовите "
                    f"search(query='{int(number)}', field='value'), прочитайте заголовок периода через read_range "
                    "и передайте ID этой ячейки в evidence_ids. При неподтверждённом периоде удалите "
                    "год из title/detail/period и укажите в period 'период не подтверждён'.",
                    code="period_evidence", fields=("period", "evidence_ids"),
                )
            else:
                yield PublicationError(
                    f"Число {token} не соответствует значениям представленных источников. "
                    "Уточните адрес и единицу через read_range, добавьте ID ячейки или "
                    "контрольного расчёта в evidence_ids и скорректируйте запись.",
                    code="value_evidence", fields=("evidence_ids",),
                )


def _check_numbers(text, records, unit=""):
    error = next(_number_issues(text, records, unit), None)
    if error:
        raise error


def _check_calculation_scope(fields, records):
    for field, text in fields.items():
        if isinstance(text, str) and field != "question" and has_unproven_choice(text, records):
            raise PublicationError(DECISION_HINT, code="decision_evidence", fields=(field, "evidence_ids"))
        if isinstance(text, str) and unsupported_absence(text, records):
            raise PublicationError(
                "Такое утверждение требует проверки области. Проверьте лист "
                "и диапазон через inspect_claim_scope, приложите ID проверки и приведите дословное наблюдение "
                "из result.statement. Для участия в формуле проверьте её ссылки. Если проверка остаётся "
                "открытой, укажите, что по прочитанным данным не удалось подтвердить и что нужно проверить.",
                code="workbook_absence_scope", fields=(field, "evidence_ids"),
            )


def _check_numeric_conclusion(text, records):
    # A standalone negative reply is not a claim that the workbook lacks a field.
    # Keep the entire substantive clause under the normal absence and ranking checks.
    clause = re.sub(r"^нет\s*[,!.:—–]\s+(?=\w)", "", text, count=1, flags=re.I)
    _check_calculation_scope({"conclusion": clause}, records)


def _check_finding_numbers(claim, context, records, unit):
    # Keep the historic first rejection. A separate period/scale gap on the same point
    # can be repaired in the same turn without conflating the two sources of evidence.
    from itertools import chain

    issues = chain(_number_issues(claim, records, unit), _number_issues(context, records))
    first = next(issues, None)
    if first:
        complement = {"unit_evidence": "period_evidence", "period_evidence": "unit_evidence"}.get(first.code)
        if complement:
            first.additional_evidence_error = next((error for error in issues if error.code == complement), None)
        raise first


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _display_cell_value(point, canonical):
    """Display a saved number without changing its canonical finding or inferring a currency."""
    if canonical.endswith("%"):
        return canonical
    raw = point["value"]
    shown = format_saved_value(raw)
    fallback = f"{shown} (в единицах книги)"
    fmt = point.get("number_format") or ""
    # Only an explicit currency symbol in a plain, unscaled number mask carries through.
    # Excel's locale marker [$-409] contains no currency; [$$-409] does.
    fmt = re.sub(r"\[\$([$€£¥₽])(?:-[A-Fa-f0-9]+)?\]", r"\1", fmt)
    if "[" in fmt or "]" in fmt:
        return fallback
    sections = fmt.split(";")
    if len(sections) > 4:
        return fallback
    index = 1 if raw < 0 and len(sections) >= 2 else 2 if raw == 0 and len(sections) >= 3 else 0
    mask = re.sub(r"[_*].", "", sections[index])  # Accounting alignment and fill characters.
    mask = re.sub(r'"([$€£¥₽])"|\\([$€£¥₽()])', lambda m: m[1] or m[2], mask)
    symbols = re.findall(r"[$€£¥₽]", mask)
    if len(symbols) != 1:
        return fallback
    digits = re.sub(r"[$€£¥₽\s()+-]", "", mask)
    if not re.fullmatch(r"(?:#,##0|0)(?:\.0{1,8})?", digits):
        return fallback
    return f"{shown} {symbols[0]}"


def _descriptive(text, period="", *, fields=()):
    """Use separately checked structured fields for numeric effects, never amounts in free impact prose."""
    periods = {n for n, _, _ in _numbers(period)}
    for number, percent, token in _numbers(text):
        if percent or not (number in periods and number.is_integer() and 1900 <= number <= 2200):
            raise PublicationError(
                f"Число {token} нельзя включать в качественное описание эффекта. "
                "Денежные величины и разницы выводятся из measurement, "
                "исходные значения — в пунктах fact.",
                code="qualitative_effect", fields=fields,
            )


def _effect_prose(text, period="", *, fields=()):
    for phrase in re.split(r"(?<=[.!?])\s+|[;\n]", text):
        if _COUNTERFACTUAL.search(phrase):
            _descriptive(phrase, period, fields=fields)


def _evidence(records):
    refs = {}
    for record in records:
        points = record.get("evidence") or ([record] if record["kind"] == "cell" else [])
        for point in points:
            if not isinstance(point, dict) or not point.get("sheet") or not point.get("cell"):
                continue
            ref = {k: point[k] for k in ("sheet", "cell", "source", "source_version") if point.get(k)}
            ref.setdefault("source", record.get("source", "main"))
            ref.setdefault("source_version", record.get("source_version", record["workbook_version"]))
            refs.setdefault((ref["source"], ref["source_version"], ref["sheet"], ref["cell"]), ref)
    return list(refs.values())


def _measurement(spec, records, kind):
    if not isinstance(spec, dict):
        raise PublicationError("measurement должен описывать сценарий и независимую сверку.")
    by_id = {r["id"]: r for r in records}
    scenario = by_id.get(spec.get("scenario_id"))
    if not scenario or scenario["kind"] != "scenario" or not scenario.get("complete"):
        raise PublicationError("Для величины эффекта нужен завершённый сценарий с воспроизведённой базой.")
    changes = scenario["result"].get("changes") or []
    if not changes:
        raise PublicationError("Нет журнала фактически изменённых ячеек сценария.")
    scope = spec.get("scope") or ("conditional" if kind == "scenario" else "single")
    joint_reason = ""
    if kind == "scenario" and scope != "conditional":
        raise PublicationError("Эффект условного изменения предпосылок требует scope='conditional'.")
    if kind == "issue" and len(changes) == 1 and scope != "single":
        raise PublicationError("Для одной исправленной ячейки укажите scope='single'.")
    if kind == "issue" and len(changes) > 1:
        if scope != "joint":
            raise PublicationError(
                "В этой копии несколько правок. Пересчитайте одно исправление отдельно "
                "или опубликуйте совместный эффект как scope='joint' и укажите joint_reason."
            )
        joint_reason = _require_text(spec.get("joint_reason"), "joint_reason", 400)
        _descriptive(joint_reason)
    target = next(
        (
            t
            for t in scenario["result"]["targets"]
            if (t["sheet"], t["cell"]) == (spec.get("sheet"), spec.get("cell"))
        ),
        None,
    )
    if (
        not target
        or not target.get("baseline_matches")
        or not all(_finite(target.get(k)) for k in _COUNT_FIELDS)
    ):
        raise PublicationError("Для выбранного итога сохранённое значение и пересчитанная база не сверены.")
    if not math.isclose(target["saved"], target["before"], rel_tol=1e-8, abs_tol=1e-7):
        raise PublicationError("Сохранённое значение не воспроизводится при пересчёте базы.")
    if not math.isclose(target["after"] - target["before"], target["delta"], rel_tol=1e-9, abs_tol=1e-8):
        raise PublicationError("Разница сценария расходится с базой и результатом.")
    check = by_id.get(spec.get("check_id"))
    compare = spec.get("compare", "delta")
    if compare not in {"after", "delta"} or not check or not check.get("complete"):
        raise PublicationError("Укажите независимый проверочный результат и поле after или delta.")
    original = (scenario.get("source", "main"), target["sheet"], target["cell"])
    if check["kind"] == "cell":
        if (check.get("source", "main"), check["sheet"], check["cell"]) == original or check.get("formula"):
            raise PublicationError("Для независимой сверки укажите другой источник.")
        value = check.get("value")
    elif check["kind"] in {"calculation", "script"}:
        support = {(r["source"], r["sheet"], r["cell"]) for r in _evidence([check])}
        if not support or original in support:
            raise PublicationError(
                "Для независимого расчёта используйте исходные ячейки без проверяемого итога."
            )
        value = check.get("result")
        for key in str(spec.get("check_field") or "").split("."):
            if key:
                value = value.get(key) if isinstance(value, dict) else None
    else:
        raise PublicationError("Нужна независимая сверка с ячейкой или отдельным расчётом.")
    if not _finite(value) or not math.isclose(value, target[compare], rel_tol=1e-8, abs_tol=1e-8):
        raise PublicationError("Независимая сверка не воспроизводит выбранный результат.")
    method = _require_text(spec.get("method"), "method", 400)
    _descriptive(method)
    return {
        **{k: target[k] for k in (*_COUNT_FIELDS, "cell", "sheet")},
        "scenario_id": scenario["id"],
        "check_id": check["id"],
        "check_field": spec.get("check_field", ""),
        "compare": compare,
        "checked_value": value,
        "method": method,
        "scope": scope,
        "joint_reason": joint_reason,
        "changes": changes,
    }


def _check_measurement_unit(effect, unit, records):
    # 'before'/'after'/'delta' are printed in the raw scenario result's units without a conversion.
    dimension = monetary_unit(unit)
    if not dimension:
        return
    scenario = next(r for r in records if r["id"] == effect["scenario_id"])
    matching_target = [
        r
        for r in records
        if r["kind"] == "cell"
        and r.get("source", "main") == scenario.get("source", "main")
        and r.get("sheet") == effect["sheet"]
        and r.get("cell") == effect["cell"]
    ]
    # Use one unit as a conversion probe, including for a zero-valued result. A factor other than one
    # would require converting each output number, not simply attaching a label to raw scenario results.
    sources = matching_target or [scenario]
    if not any(v == 1 for v in expressed_values(dimension, [(r, [1]) for r in sources], records)):
        raise PublicationError(
            "Единица эффекта не подтверждена для исходного итога. Прочитайте его ячейку и заголовок масштаба.",
            code="unit_evidence", fields=("unit", "evidence_ids"),
        )


class ResearchReport:
    def __init__(
        self,
        output_dir: Path | str,
        workbook_version: str,
        evidence_lookup: Callable[[str], dict | None],
        *,
        request_id: str | None = None,
        attachment_names: tuple[str, ...] = (),
        observed_path_ids: Callable[[], list[str]] | None = None,
    ):
        self.attachment_names = attachment_names
        self.directory = Path(output_dir)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.version = workbook_version
        self.lookup = evidence_lookup
        self.observed_path_ids = observed_path_ids
        self.year_axes = {}
        self.request_id = request_id
        self.owner = request_id or "audit"

    @contextmanager
    def _transaction(self):
        with (self.directory / ".publication.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = _read(self.directory)
            if state.setdefault("workbook_version", self.version) != self.version:
                raise PublicationError("История относится к другой версии книги.")
            yield state
            atomic_write(
                self.directory / FILENAME,
                json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(),
            )

    def exclude_comparison(self, identifier):
        """A declined metric must not reappear via another draft or a restored checkpoint."""
        receipt = self.lookup(identifier)
        if (self.request_id or not receipt or receipt.get("kind") != "decision"
                or receipt.get("workbook_version") != self.version):
            return
        with self._transaction() as state:
            excluded = state.setdefault("excluded_comparisons", [])
            if identifier not in excluded:
                excluded.append(identifier)

    def excluded_comparisons(self):
        return set(_read(self.directory).get("excluded_comparisons", ())) if not self.request_id else set()

    def _records(self, ids):
        records = []
        for identifier in ids:
            record = self.lookup(identifier)
            if (
                not isinstance(record, dict)
                or record.get("id") != identifier
                or record.get("workbook_version") != self.version
            ):
                shown = identifier if re.fullmatch(r"[\w-]{1,120}", identifier) else "неизвестный ID"
                raise PublicationError(
                    f"Реестр этой версии книги требует действующий ID источника ({shown}).",
                    code="source_evidence", fields=("evidence_ids",),
                )
            if record["kind"] == "decision" and identifier in self.excluded_comparisons():
                raise PublicationError(
                    "Показатель этого сравнения отклонён при сверке с вопросом. Выберите другой показатель.",
                    code="decision_evidence", fields=("evidence_ids",),
                )
            records.append(record)
        return records

    def _purpose_evidence(self, text, evidence_ids):
        text = _require_text(text, "purpose", 800)
        if incomplete_purpose(text):
            raise PublicationError("Укажите собственный вывод о назначении по проверенным источникам.",
                                   code="purpose_incomplete", fields=("purpose",))
        ids = _ids(evidence_ids, "evidence_ids")
        if not 1 <= len(ids) <= 12:
            raise PublicationError("Для назначения нужны от одной до двенадцати проверенных ссылок.")
        records = self._records(ids)
        if any(not r.get("complete") or not _evidence([r]) or
               (r["kind"] == "cell" and (not r.get("present", True) or r.get("data_type") == "e" or
                                         (r.get("value") is None and not r.get("formula")))) for r in records):
            raise PublicationError("Для назначения нужны доступные источники с содержимым.")
        _check_calculation_scope({"purpose": text}, records)
        _check_numbers(text, records)
        return {"text": text, "evidence_ids": ids, "evidence": _evidence(records)}

    def record_verified_purpose(self, text, evidence_ids):
        """Persist the independently reviewed decision and its sources. Internal verifier entry point."""
        try:
            with self._transaction() as state:
                if self.request_id or state["revisions"]:
                    raise PublicationError("Назначение фиксируется в ходе первоначального исследования.")
                purpose = self._purpose_evidence(text, evidence_ids)
                state["verified_purpose"] = {"text": purpose["text"], "evidence_ids": purpose["evidence_ids"]}
                state.pop("rejected_purpose", None)
            return {"status": "recorded", **purpose}
        except PublicationError as exc:
            return exc.response()

    def reject_purpose(self, text):
        """A verifier's negative decision cannot be overturned by rephrasing in the final draft."""
        if self.request_id or not isinstance(text, str) or not text.strip():
            return
        with self._transaction() as state:
            if not state["revisions"]:
                saved = state.get("verified_purpose")
                if saved and saved["text"] == text.strip():
                    state.pop("verified_purpose")
                state["rejected_purpose"] = text.strip()[:800]

    def _saved_purpose(self, state):
        record = state.get("verified_purpose")
        if record:
            try:
                return self._purpose_evidence(record["text"], record["evidence_ids"])
            except PublicationError:
                # A lost or stale receipt may no longer support the decision.
                return None
        return None

    def verified_purpose(self):
        return self._saved_purpose(_read(self.directory))

    def set_question_plan(self, question: str, items: list[str | dict], *, require_kinds: bool = False) -> dict:
        from .question_answers import review, set_plan

        try:
            if self.request_id:
                raise PublicationError("План первоначального вопроса задаётся только при аудите.")
            with self._transaction() as state:
                status = set_plan(state, question, items, require_kinds=require_kinds)
                return {"status": status, "question_review": review(self, state)}
        except PublicationError as exc:
            return exc.response()

    def question_review(self) -> dict | None:
        from .question_answers import review

        state = _read(self.directory)
        return review(self, state) if state.get("workbook_version") == self.version else None

    def add_question_items(self, items: list[str | dict]) -> dict:
        from .question_answers import extend_plan, review

        try:
            with self._transaction() as state:
                plan = state.get("question_plan")
                if not plan or self.request_id or state["revisions"]:
                    raise PublicationError("Дополнение плана доступно до публикации первоначального аудита.")
                if not isinstance(items, list) or not 1 <= len(items) <= 10:
                    raise PublicationError("Передайте от одного до десяти дополнительных вопросов.")
                new = extend_plan(plan, items)
                return {"status": "recorded" if new else "existing", "question_review": review(self, state)}
        except PublicationError as exc:
            return exc.response()

    def question_operands(self) -> list[dict]:
        state = _read(self.directory)
        if state.get("workbook_version") != self.version:
            return []
        items = []
        for identifier in reversed(self._active(state)):
            entry = state["findings"][identifier]
            if entry.get("cell_value"):
                try:
                    self._observation(entry)
                except PublicationError:
                    continue
                items.append({"finding_id": identifier, "title": entry["title"], **entry["cell_value"]})
                if len(items) == 40:
                    break
        return list(reversed(items))

    def record_question_answers(self, answers: list[dict]) -> dict:
        from .question_answers import record

        try:
            with self._transaction() as state:
                return record(self, state, answers)
        except PublicationError as exc:
            return {**exc.response(), "accepted": [], "question_review": self.question_review()}

    def preview_question_answer(self, spec: dict) -> dict:
        from .question_answers import preview

        try:
            return preview(self, _read(self.directory), spec)
        except PublicationError as exc:
            return {"status": "needs_revision", "error": str(exc)}

    def preview_final_answers(self, answers):
        """Render a batch against the prerequisite graph without writing a draft."""
        from .question_answers import record

        state = _read(self.directory)
        if state.get("workbook_version") != self.version:
            raise PublicationError("Изменилась версия книги.")
        return record(self, state, answers)["question_review"]

    def commit_final_answers(self, answers, original, preview, *, missing, coverage):
        """Reproduce the reviewed subset under lock, including its inputs and prior answers."""
        from .question_answers import record, review

        with self._transaction() as state:
            if review(self, state) != original:
                raise PublicationError("План или его подтверждения изменились во время сверки.")
            # A previous failed search is stale once the final review has actually
            # verified a breakdown. Preserve open obligations without claiming that
            # their inputs could not be found anywhere in the workbook.
            updates = []
            if any(a.get("components") for a in answers):
                for item in original["items"]:
                    key = item["id"]
                    earlier = state["question_plan"]["answers"].get(key, {}).get("spec", {})
                    if (item.get("required_kind") == "value" and earlier.get("kind") == "unresolved"
                            and not any(a["id"] == key for a in answers)):
                        updates.append({"id": key, "kind": "unresolved",
                            "text": "Расчёт итоговой величины подтверждён. Для этого отдельного пункта "
                                    "требуется дополнительно сверить смысл показателя и его источник."})
            result = record(self, state, [*answers, *updates], missing_items=missing, coverage=coverage)
            expected = {i["id"]: i for i in preview["items"] if i["status"] == "answered"}
            current = {i["id"]: i for i in result["question_review"]["items"]}
            required = {a["id"] for a in answers}
            required.update(i["id"] for i in original["items"] if i["status"] == "answered")
            if (not required <= expected.keys() or set(result["accepted"]) != {a["id"] for a in [*answers, *updates]}
                    or any(current.get(k) != expected[k] for k in required)):
                raise PublicationError("Подтверждённый текст, источники или зависимости изменились.")
            if (result["question_review"]["complete"]
                    and re.search(r"\b(?:разниц\w*|difference)\b", original["question"], re.I)):
                from .question_answers import formula_terms

                def shows_difference(row):
                    spec = row["spec"]
                    if spec["kind"] == "difference" or spec.get("decision_id"):
                        return True
                    if not (spec.get("components") or spec.get("part_of")):
                        return False
                    total = spec.get("part_of", {}).get("total") or spec["left"]
                    target, = self._records([total["value_id"]])
                    terms = formula_terms(target.get("formula"))
                    return terms and terms[1] == "-"

                plan = state["question_plan"]
                if not any(shows_difference(row) for row in plan["answers"].values()):
                    plan["review_gap"] = "В исходном вопросе запрошена разница. Её расчёт пока не подтверждён."
                    result["question_review"] = review(self, state)
            return result

    def question_operations(self, original):
        """Return the ordered meaning of verified operations, without showing the model their numbers."""
        from .question_answers import operation_view, review

        state = _read(self.directory)
        if (self.request_id or state["revisions"] or state.get("workbook_version") != self.version
                or not original or review(self, state) != original):
            return {}
        operations = {}
        for item in original["items"]:
            if item["status"] != "answered" or item.get("artifact_ids"):
                continue
            spec = state["question_plan"]["answers"][item["id"]]["spec"]
            operation = operation_view(self, spec, item)
            if operation:
                operations[item["id"]] = operation
        return operations

    def confirm_interpretation(self, original, qid, text):
        """Append only the verified wording, under the same evidence lock as the calculation."""
        from .question_answers import interpretation_digest, review

        with self._transaction() as state:
            if self.request_id or state["revisions"] or not original or review(self, state) != original:
                raise PublicationError("Изменились ответы или источники вывода.")
            item = next((i for i in original["items"] if i["id"] == qid), None)
            if (not item or item["status"] != "answered" or item.get("conclusion")
                    or item["kind"] not in ("value", "difference") or not item.get("evidence_ids")):
                raise PublicationError("Для вывода нужен подтверждённый расчёт.")
            text = _require_text(text, "conclusion", 360)
            records = self._records(item["evidence_ids"])
            if re.search(r"[\d\r\n]", text) or has_unproven_choice(text, records):
                raise PublicationError("Вывод должен опираться на подтверждённый результат.")
            _check_numbers(text, records)
            if text != "Нет.":
                _check_numeric_conclusion(text, records)
            state["question_plan"]["interpretation"] = {
                "id": qid, "text": text, "digest": interpretation_digest(original, qid, text)
            }

    def preview_whole_answer(self, goal, spec):
        """Check the exact answer before the model reviews coverage. No draft is committed here."""
        from .question_answers import _render

        if self.request_id or spec.get("id") != "q1":
            raise PublicationError("Требуется исходный вопрос аудита.")
        rendered, signature = _render(self, spec, goal, scope=goal)
        if rendered["status"] != "answered":
            raise PublicationError("Нужен подтверждённый результат.")
        return rendered, signature

    def commit_whole_answer(self, goal, spec, preview, *, coverage=None):
        """Commit a reviewed result only if the question is still untouched and the evidence is identical."""
        from .question_answers import record, set_plan

        with self._transaction() as state:
            plan = state.get("question_plan")
            if (self.request_id or state["revisions"] or not plan or plan.get("question") != goal
                    or plan["items"] or plan["answers"] or plan.get("coverage_gap") or plan.get("review_gap")):
                raise PublicationError("План уже изменился. Сохранены существующие пункты вопроса.")
            if self.preview_whole_answer(goal, spec) != preview:
                raise PublicationError("После проверки изменились данные ответа.")
            set_plan(state, goal, [{"question": goal, "kind": spec["kind"], "depends_on": []}], require_kinds=True)
            result = record(self, state, [spec], missing_items=[], coverage=coverage)
            if (result["status"] != "recorded" or not result["question_review"]["complete"]
                    or result["question_review"]["items"][0]["answer"] != preview[0]["answer"]):
                raise PublicationError("Не удалось воспроизвести согласованный вывод.")
            return result

    def record_question_verdict(self, answers: list[dict], missing_items: list[str | dict], *, coverage=None) -> dict:
        from .question_answers import record

        try:
            if not isinstance(missing_items, list):
                raise PublicationError("missing_items должен содержать список дополнительных вопросов.")
            with self._transaction() as state:
                return record(self, state, answers, missing_items=missing_items, coverage=coverage)
        except PublicationError as exc:
            return {**exc.response(), "accepted": [], "added": [], "question_review": self.question_review()}

    def _active(self, state):
        base = state["revisions"][-1]["research"]["finding_ids"] if state["revisions"] else []
        ids = list(dict.fromkeys([*base, *state["drafts"].get(self.owner, [])]))
        replaced = {state["findings"][i].get("supersedes") for i in ids}
        return [i for i in ids if i not in replaced]

    def measured_finding(self, identifier):
        state = _read(self.directory)
        if self.request_id or state.get("workbook_version") != self.version or identifier not in self._active(state):
            return None
        entry = state["findings"][identifier]
        return entry if entry.get("measurement") else None

    def measured_answer(self, entry):
        """Render the stored action and its scope together with the actual change on the copy."""
        observation = self._observation(entry)
        effect = observation.get("measurement")
        if not effect or not entry.get("supersedes") or not all(
            isinstance(c, dict) and {"sheet", "cell", "old", "new"} <= c.keys() for c in effect["changes"]
        ):
            raise PublicationError("Нужны связанное решение и подтверждённое изменение.")
        changes = " ".join(
            f"{c['sheet']}!{c['cell']} {c['old']} → {c['new']}."
            for c in effect["changes"]
        )
        answer = f"{observation['detail']} На копии книги {changes} {observation['impact']}"
        # Repeat only the actual cited inputs to the decision. Statements about
        # the edited copy must stay separate from the original values.
        original = []
        for r in self._records(entry["evidence_ids"]):
            if r["kind"] != "cell" or not r.get("complete") or r.get("data_type") == "e":
                continue
            value = r.get("value")
            if isinstance(value, str) and 0 < len(value.strip()) <= 180:
                display = f"«{value.strip()}»"
            elif type(value) in (float, int) and math.isfinite(value):
                display = str(value)
            else:
                continue
            source = r.get("source", "main")
            prefix = "" if source == "main" else source + " · "
            original.append(f"{prefix}{r['sheet']}!{r['cell']} {display}")
        cited = "В исходной книге " + ", ".join(original) + "."
        if original and len(answer) + len(cited) < 1400:
            answer += " " + cited
        return answer

    def list_findings(self) -> dict:
        """List current finding IDs, categories, primary report section and concise titles."""
        state = _read(self.directory)
        return {
            "findings": [
                {k: state["findings"][i][k] for k in ("finding_id", "section", "kind", "title")}
                for i in self._active(state)
            ]
        }

    def record_finding(
        self,
        section: str,
        kind: str,
        title: str,
        detail: str,
        decision_relevance: str,
        evidence_ids: list[str],
        period: str = "",
        unit: str = "",
        basis: str = "unknown",
        limitation: str = "",
        measurement: Measurement | None = None,
        supersedes: str = "",
    ) -> dict:
        """Register a material finding or limitation. Use service-issued evidence IDs; to revise, specify supersedes."""
        try:
            with self._transaction() as state:
                identifier = self._stage_finding(
                    state,
                    section,
                    kind,
                    title,
                    detail,
                    decision_relevance,
                    evidence_ids,
                    period,
                    unit,
                    basis,
                    limitation,
                    measurement,
                    supersedes,
                )
                if measurement is not None and not self.request_id:
                    retained = state.setdefault("retained_audit_findings", [])
                    if identifier not in retained:
                        retained.append(identifier)
            return {"status": "recorded", "finding_id": identifier}
        except PublicationError as exc:
            return {**exc.response(), "finding_issues": exc.for_finding(section, title)}

    def _stage_finding(
        self,
        state,
        section,
        kind,
        title,
        detail,
        decision_relevance,
        evidence_ids,
        period="",
        unit="",
        basis="unknown",
        limitation="",
        measurement=None,
        supersedes="",
    ):
        if section not in SECTIONS:
            raise PublicationError(
                "Выберите section из " + ", ".join(SECTIONS) + ".", code="invalid_section", fields=("section",),
            )
        if kind not in KINDS:
            raise PublicationError(
                "Выберите kind из " + ", ".join(sorted(KINDS)) + ".", code="invalid_kind", fields=("kind",),
            )
        if basis not in BASIS:
            raise PublicationError(
                "basis описывает статус показателя за указанный период: actual (факт), forecast (прогноз), "
                "scenario (сценарий), unknown (статус неизвестен). Уточните статус по данным книги. "
                "Способ вычисления показателя, в том числе formula, относится к описанию расчёта.",
                code="invalid_basis", fields=("basis",),
            )
        title = _require_text(title, "title", 240)
        detail = _require_text(detail, "detail")
        relevance = _require_text(decision_relevance, "decision_relevance", 900)
        ids = _ids(evidence_ids, "evidence_ids")
        records = self._records(ids)
        _check_calculation_scope({"title": title, "detail": detail, "decision_relevance": relevance,
                                  "limitation": limitation, "period": period, "unit": unit}, records)
        if kind != "limitation" and not _evidence(records):
            raise PublicationError(
                "Нужен источник в книге. Для недоступного входа оформите limitation.",
                code="source_evidence", fields=("evidence_ids",),
            )
        if kind in {"hypothesis", "limitation"}:
            _require_text(limitation, "limitation: какой источник или проверка нужны", 900)
        if kind not in {"hypothesis", "limitation"} and not any(r.get("complete") for r in records):
            raise PublicationError(
                "Подтверждённая находка требует доступного полного источника.",
                code="source_evidence", fields=("evidence_ids",),
            )
        title_detail = _checked_prose(title + ". " + detail, records)
        _descriptive(_checked_prose(relevance, records), period, fields=("decision_relevance",))
        if kind in {"issue", "scenario"}:
            _descriptive(title_detail, period, fields=("title", "detail"))
        else:
            _effect_prose(title_detail, period, fields=("title", "detail"))
        _effect_prose(_checked_prose(limitation, records), period, fields=("limitation",))
        if (
            kind in {"fact", "assumption"}
            and (not period.strip() or not unit.strip())
            and any(_numbers(title_detail))
        ):
            raise PublicationError(
                "Для количественного показателя укажите period и unit "
                "или явно отметьте, какой контекст отсутствует.",
                fields=tuple(key for key, val in (("period", period), ("unit", unit)) if not val.strip()),
            )
        _check_finding_numbers(f"{title} {detail}", f"{relevance} {period} {limitation}", records, unit)
        effect = None
        if measurement is not None:
            if kind not in {"issue", "scenario"}:
                raise PublicationError("Измеренное изменение относится к issue или scenario.", fields=("measurement", "kind"))
            _require_text(period, "period", 120)
            _require_text(unit, "unit", 120)
            effect = _measurement(measurement, records, kind)
            _check_calculation_scope({k: effect.get(k) for k in ("method", "joint_reason")}, records)
            _check_measurement_unit(effect, unit, records)
        entry = {
            "section": section,
            "kind": kind,
            "title": title,
            "detail": detail,
            "impact": relevance,
            "evidence_ids": ids,
            "period": period,
            "unit": unit,
            "basis": basis,
            "limitation": limitation,
            "measurement": effect,
            "supersedes": supersedes,
        }
        if not supersedes and len(records) == 1 and records[0]["kind"] == "decision" and detail == records[0].get("statement"):
            for existing in self._active(state):
                old = state["findings"][existing]
                if all(old[k] == entry[k] for k in ("section", "kind", "detail", "evidence_ids", "unit", "period", "basis")):
                    return existing
        return self._save_finding(state, entry)

    def _save_finding(self, state, entry):
        supersedes = entry["supersedes"]
        digest = hashlib.sha256(
            json.dumps([self.version, entry], sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        identifier = "finding-" + digest[:24]
        if identifier not in self._active(state) and supersedes and supersedes not in self._active(state):
            raise PublicationError("supersedes должен указывать на действующий вывод этой версии.", fields=("supersedes",))
        state["findings"][identifier] = {**entry, "finding_id": identifier}
        draft = state["drafts"].setdefault(self.owner, [])
        if identifier not in draft:
            draft.append(identifier)
        return identifier

    def _cell_value_entry(self, section, value_id, label_ids):
        if not isinstance(section, str) or section not in SECTIONS:
            raise PublicationError("Укажите раздел отчёта.", fields=("section",))
        labels = _ids(label_ids, "label_ids")
        if not 1 <= len(labels) <= 4 or not isinstance(value_id, str) or value_id in labels:
            raise PublicationError("Выберите один ID числа и от одной до четырёх отдельных подписей.",
                                   fields=("value_id", "label_ids"))
        point, *headers = self._records([value_id, *labels])
        raw, fmt = point.get("value"), point.get("number_format") or "General"
        if (point["kind"] != "cell" or not point.get("complete") or not point.get("present")
                or point.get("data_type") in {"e", "b", "d"} or not _finite(raw) or is_date_format(fmt)):
            raise PublicationError("Нужна прочитанная ячейка с собственным сохранённым числом.",
                                   fields=("value_id",))
        column, row = _address_parts(point["cell"])
        scope = ("sheet", "source", "source_version")
        titles = []
        for header in headers:
            if (header["kind"] != "cell" or not header.get("present") or not header.get("complete")
                    or header.get("data_type") == "e"
                    or any(header.get(k) != point.get(k) for k in scope)):
                raise PublicationError("Подпись должна быть прочитана на том же листе той же версии книги.",
                                       fields=("label_ids",))
            x, y = _address_parts(header["cell"])
            text = header.get("value")
            if type(text) is int and 1900 <= text <= 2200:
                text = str(text)
            if (not isinstance(text, str) or not 0 < len(text.strip()) <= 180
                    or (x != column and y != row)):
                raise PublicationError("Выберите краткую подпись из строки или столбца самого значения.",
                                       fields=("label_ids",))
            titles.append(text.strip())
        # Only unambiguous percentage formats change the scale of the saved value.
        # For complex, localised or conditional formats report the raw workbook number.
        percent = re.fullmatch(r"0(?:\.(0{1,8}))?\s*%", fmt.strip())
        if percent:
            places = len(percent.group(1) or "")
            shown = f"{Decimal(str(raw)) * 100:.{places}f}".replace(".", ",") + "%"
        else:
            shown = format(Decimal(str(raw)), "f").replace(".", ",")
        return {
            "section": section, "kind": "fact", "title": " · ".join(titles),
            "detail": shown if percent else f"{shown} (сохранённое значение в единицах книги)",
            "impact": "", "evidence_ids": [value_id, *labels],
            "period": "", "unit": "", "basis": "unknown", "limitation": "",
            "measurement": None, "supersedes": "", "cell_value": {"value_id": value_id, "label_ids": labels},
        }

    def _stage_cell_value(self, state, section, value_id=None, label_ids=None, **extra):
        if self.request_id:
            raise PublicationError("Сохранение нового ячеечного факта доступно при первоначальном аудите.")
        if extra:
            raise PublicationError("Ячеечный факт принимает только value_id и label_ids. "
                                   "Интерпретацию передайте отдельной находкой.", fields=tuple(sorted(extra)))
        return self._save_finding(state, self._cell_value_entry(section, value_id, label_ids))

    def record_cell_value(self, section: str, value_id: str, label_ids: list[str]) -> dict:
        """Save one observed numeric result immediately. Pick the value cell ID and its row/column label IDs. Save each compared value separately."""
        response = self.record_cell_values(section, [{"value_id": value_id, "label_ids": label_ids}])
        if response["status"] == "recorded":
            item = response["accepted_findings"][0]
            return {"status": "recorded", "finding_id": item["finding_id"], "title": item["title"]}
        return response

    def record_cell_values(self, section: str, values: list[SkipValidation[CellValueInput]]) -> dict:
        """Save 1–12 independently selected workbook values now. Use one value_id and its label_ids per item. Returns accepted IDs and errors per item."""
        # Advertise the exact item schema; validate each item here so a malformed sibling
        # cannot make the tool framework reject an otherwise usable list before dispatch.
        try:
            if not isinstance(values, list) or not 1 <= len(values) <= 12:
                raise PublicationError("Укажите от одного до двенадцати значений.", fields=("values",))
            if not isinstance(section, str) or section not in SECTIONS:
                raise PublicationError("Укажите раздел отчёта.", fields=("section",))
            with self._transaction() as state:
                if self.request_id or state["revisions"]:
                    raise PublicationError("Доступно во время первоначального исследования книги.")
                accepted, failures = [], []
                for index, item in enumerate(values):
                    try:
                        if not isinstance(item, dict) or set(item) != {"value_id", "label_ids"}:
                            raise PublicationError("Для одного значения нужны только value_id и label_ids.",
                                                   fields=("value_id", "label_ids"))
                        identifier = self._stage_cell_value(state, section, **item)
                    except PublicationError as exc:
                        failures.extend(exc.for_finding(section, "", index))
                        continue
                    retained = state.setdefault("retained_audit_findings", [])
                    if identifier not in retained:
                        retained.append(identifier)
                    entry = state["findings"][identifier]
                    records = self._records(entry["evidence_ids"])
                    accepted.append({
                        "section": section, "index": index, "finding_id": identifier, "title": entry["title"],
                        "detail": _display_cell_value(records[0], entry["detail"]),
                        "evidence": [{k: ref[k] for k in ("source", "sheet", "cell")} for ref in _evidence(records)],
                    })
                if failures:
                    return {"status": "needs_revision", "accepted_findings": accepted, "finding_issues": failures,
                            "issues": [f"values[{issue['index']}]: {issue['reason']}" for issue in failures]}
                return {"status": "recorded", "accepted_findings": accepted}
        except PublicationError as exc:
            return {**exc.response(), "accepted_findings": []}

    def _observed_year(self, records):
        """A missing period may only come from the numeric cell's own observed axis."""
        if not self.year_axes or self.request_id:
            return None
        point = records[0]
        scope = point["source"], point["source_version"], point["sheet"]
        x, y = _address_parts(point["cell"])
        labels = [_address_parts(r["cell"]) for r in records[1:]]
        candidates = set()
        for horizontal, axis, distance in ((1, x, y), (0, y, x)):
            if not any((b == y and a < x) if horizontal else (a == x and b < y) for a,b in labels):
                continue
            for position, ref in self.year_axes.get((*scope, horizontal, axis), ()):
                if position < distance:
                    candidates.add(ref)
        if len(candidates) != 1:
            return None
        identifier, year = candidates.pop()
        header, = self._records([identifier])
        if ((header["source"],header["source_version"],header["sheet"]) != scope
                or not header.get("complete") or str(header.get("value")).strip()!=str(year)
                or header["id"] in {r["id"] for r in records}):
            return None
        return header

    def _observation(self, entry):
        records = self._records(entry["evidence_ids"])
        kind = entry["kind"]
        if "cell_value" in entry:
            source = self._cell_value_entry(entry["section"], **entry["cell_value"])
            if any(source[field] != entry[field] for field in ("title", "detail", "evidence_ids")):
                raise PublicationError("Содержимое источника изменилось после регистрации факта.",
                                       fields=("value_id", "label_ids"))
            # Legacy cell-value IDs and source-change checks use the canonical detail.
            # Format only the observation in the revision being assembled.
            entry = {**entry, "detail": _display_cell_value(records[0], source["detail"])}
            if not entry.get("period") and (header := self._observed_year(records)):
                records.append(header)
                entry = {**entry, "period": str(header["value"]).strip(),
                         "evidence_ids": [*entry["evidence_ids"], header["id"]]}
        else:
            if not self.request_id:
                _check_calculation_scope({"title": entry["title"], "detail": entry["detail"],
                                          "decision_relevance": entry["impact"], "limitation": entry["limitation"]},
                                         records)
            if not self.request_id:
                _check_calculation_scope({k: entry.get(k) for k in ("period", "unit")}, records)
            _check_numbers(entry["title"] + " " + entry["detail"], records, unit=entry["unit"])
            _check_numbers(" ".join((entry["impact"], entry["period"], entry["limitation"])), records)
        context = " · ".join(
            x
            for x in (
                entry["period"],
                entry["unit"],
                BASIS[entry["basis"]]
                if entry["basis"] != "unknown" or (kind in {"fact", "assumption"} and entry["period"])
                else "",
            )
            if x
        )
        detail = entry["detail"] + (" (" + context + ")" if context else "")
        if entry["limitation"]:
            detail += " " + entry["limitation"]
        impact = entry["impact"]
        effect = entry["measurement"]
        if effect:
            effect = _measurement(effect, records, kind)
            if not self.request_id:
                _check_calculation_scope({k: effect.get(k) for k in ("method", "joint_reason")}, records)
            label = {
                "conditional": "Условный сценарий",
                "single": "Проверенное исправление",
                "joint": "Совместный эффект исправлений",
            }[effect["scope"]]
            if effect["scope"] == "joint":
                edits = ", ".join(f"{change['sheet']}!{change['cell']}" for change in effect["changes"])
                label += f" ({edits}). {effect['joint_reason']}"
            impact += (
                f" {label}. База {effect['before']:.12g}, результат {effect['after']:.12g}, "
                f"изменение {effect['delta']:+.12g} {entry['unit'].rstrip('.')}. Сверка: {effect['method']}"
            )
        elif kind == "issue":
            impact += " Величина эффекта не подтверждена."
        return {
            **entry,
            "detail": detail,
            "impact": impact,
            "evidence": _evidence(records),
            "status": {"hypothesis": "hypothesis", "limitation": "not_verified"}.get(kind, "observation"),
            "artifact_ids": [r["id"] for r in records if r["kind"] != "cell"],
        }

    def _stage_item(self, state, section, item, keys):
        if not isinstance(item, dict):
            raise PublicationError("Нужен объект с полями пункта.")
        data = dict(item)
        key = data.pop("key", "")
        if not isinstance(key, str) or (key and (not re.fullmatch(r"[\w-]{1,50}", key) or key in keys)):
            raise PublicationError("Ключ нового пункта должен быть коротким и уникальным.", fields=("key",))
        cell_value = "value_id" in data
        required = {"value_id", "label_ids"} if cell_value else {"kind", "title", "detail", "decision_relevance", "evidence_ids"}
        missing = sorted(required - data.keys())
        if missing:
            raise PublicationError("Заполните " + ", ".join(missing), fields=missing)
        allowed = required if cell_value else FindingInput.__annotations__.keys()
        extra = sorted(data.keys() - allowed)
        if extra:
            raise PublicationError("Неизвестные поля " + ", ".join(extra), fields=extra)
        try:
            if cell_value:
                identifier = self._stage_cell_value(state, section, **data)
            else:
                identifier = self._stage_finding(state, section, **data)
        except (TypeError, AttributeError, KeyError) as exc:
            raise PublicationError("Уточните структуру полей пункта.") from exc
        if key:
            keys[key] = identifier
        return identifier

    def _batch(self, state, sections):
        """Resolve section-local findings in the publication transaction, including forward references."""
        if not isinstance(sections, list) or any(not isinstance(s, dict) for s in sections):
            raise PublicationError("sections должен быть списком из четырёх объектов.")
        if len(sections) != len(SECTIONS):
            raise PublicationError("Нужны четыре раздела: audit, assumptions, quality, business.")
        result, keys, issues, finding_issues = [], {}, [], []
        for s in sections:
            name = s.get("section")
            ids = _ids(s.get("finding_ids", []), f"{name}.finding_ids")
            findings = s.get("findings", [])
            if not isinstance(findings, list):
                raise PublicationError(f"{name}.findings: нужен список пунктов.")
            for idx, item in enumerate(findings):
                try:
                    ids.append(self._stage_item(state, name, item, keys))
                except PublicationError as exc:
                    issues.append(f"{name}.findings[{idx}]: {exc}")
                    if len(finding_issues) < 12:
                        title = item.get("title") if isinstance(item, dict) else None
                        finding_issues.extend(exc.for_finding(name, title, idx)[:12 - len(finding_issues)])
            result.append({"section": name, "summary": s.get("summary"), "finding_ids": ids})
        if issues:
            raise PublicationError("\n".join(issues), finding_issues=finding_issues)
        for spec in result:
            spec["finding_ids"] = list(
                dict.fromkeys(keys.get(i[1:], i) if i.startswith("@") else i for i in spec["finding_ids"])
            )
        return result

    def _retain_candidates(self, state, sections):
        """Keep individually valid initial-audit findings; replacements need the whole revision."""
        accepted, issues, keys = [], [], {}
        if self.request_id or state["revisions"] or not isinstance(sections, list):
            return accepted, issues
        for spec in sections:
            if not isinstance(spec, dict):
                continue
            section, findings = spec.get("section"), spec.get("findings")
            if not isinstance(section, str) or section not in SECTIONS or not isinstance(findings, list):
                continue
            for index, item in enumerate(findings):
                try:
                    if isinstance(item, dict) and item.get("supersedes"):
                        raise PublicationError("Для замены прежнего вывода требуется принять редакцию целиком.")
                    identifier = self._stage_item(state, section, item, keys)
                except PublicationError as exc:
                    issues.append(f"{SECTIONS[section]}, пункт {index + 1}: требуется проверка. {exc}")
                    continue
                if identifier not in self._active(state):
                    continue
                retained = state.setdefault("retained_audit_findings", [])
                if identifier not in retained:
                    retained.append(identifier)
                accepted.append({"section": section, "index": index, "title": state["findings"][identifier]["title"],
                                 "finding_id": identifier})
        return accepted, issues

    def preview_audit_issues(self, sections):
        """Check initial audit proposals against a disposable snapshot, before model review."""
        state = _read(self.directory)
        if self.request_id or state["revisions"] or state.get("workbook_version", self.version) != self.version:
            return {}
        errors = {}
        for section in sections:
            _, problems = self._retain_candidates(state, [section])
            if problems:
                errors[section["section"]] = problems[0]
        return errors

    def retain_candidates(self, sections):
        """Persist confirmed items from a rejected tool payload without publishing a revision."""
        with self._transaction() as state:
            accepted, _ = self._retain_candidates(state, sections)
            return accepted

    def _assemble(self, state, purpose, sections, *, partial_reason="", open_questions=None):
        from .question_answers import review

        verified_purpose = self._saved_purpose(state)
        missing_purpose = bool(not verified_purpose and (state.get("verified_purpose") or state.get("rejected_purpose")
                               or incomplete_purpose(purpose)))
        if verified_purpose:
            purpose = verified_purpose["text"]
        elif missing_purpose:
            purpose = "Назначение книги требует подтверждения."
        else:
            purpose = _require_text(purpose, "purpose", 800)
        if not isinstance(sections, list) or any(not isinstance(s, dict) for s in sections):
            raise PublicationError("sections должен быть списком из четырёх разделов.")
        by_section = {s.get("section"): s for s in sections if isinstance(s.get("section"), str)}
        if set(by_section) != set(SECTIONS) or len(sections) != len(SECTIONS):
            raise PublicationError("Нужны ровно четыре разных раздела: audit, assumptions, quality, business.")
        if partial_reason and unsupported_absence(partial_reason, []):
            partial_reason = "Проверка осталась незавершённой."
        active = self._active(state)
        ledger = {}
        for i in active:
            try:
                ledger[i] = self._observation(state["findings"][i])
            except PublicationError as exc:
                if not partial_reason:
                    if exc.code == "workbook_absence_scope":
                        saved = state["findings"][i]
                        exc.finding_issues = exc.for_finding(saved["section"], saved["title"])
                    raise
                ledger[i] = {
                    "finding_id": i,
                    "section": state["findings"][i]["section"],
                    "kind": "limitation",
                    "title": "Источник требует повторной проверки",
                    "detail": str(exc),
                    "impact": "Вывод по этому источнику остаётся открытым.",
                    "status": "not_verified",
                    "limitation": str(exc),
                    "evidence": [],
                    "evidence_ids": [],
                    "artifact_ids": [],
                    "period": "",
                    "unit": "",
                    "basis": "unknown",
                    "measurement": None,
                    "supersedes": "",
                }
        issues, scope_issues, stages, covered = [], [], [], set()
        seen_summaries = {}
        for key, title in SECTIONS.items():
            spec = by_section[key]
            summary = _require_text(spec.get("summary"), f"{key}.summary", 900)
            ids = _ids(spec.get("finding_ids"), f"{key}.finding_ids")
            invalid = [i for i in ids if i not in ledger]
            if invalid:
                issues.append(f"{key}: неизвестные или пересмотренные выводы {', '.join(invalid)}.")
            entries = [ledger[i] for i in ids if i in ledger]
            limits = [o["detail"] for o in entries if o["kind"] == "limitation"]
            if partial_reason:
                summary = entries[0]["title"] if entries else "Ответ по этому разделу остался открытым."
            else:
                if not any(o["section"] == key for o in entries):
                    issues.append(
                        f"{key}: зарегистрируйте основной вывод или конкретное ограничение по вопросу этого раздела."
                    )
                normalized = " ".join(re.findall(r"\w+", summary.casefold()))
                if normalized in seen_summaries:
                    issues.append(
                        f"{key}: резюме повторяет {seen_summaries[normalized]}. Ответьте на вопрос этого раздела."
                    )
                seen_summaries[normalized] = key
                records = self._records(
                    list(dict.fromkeys(i for entry in entries for i in entry["evidence_ids"]))
                )
                try:
                    _check_calculation_scope({"summary": summary}, records)
                    _check_numbers(summary, records)
                    summary_prose = _checked_prose(summary, records)
                    _effect_prose(summary_prose, " ".join(o["period"] for o in entries))
                    if any(o["kind"] in {"issue", "scenario"} for o in entries):
                        _descriptive(summary_prose, " ".join(o["period"] for o in entries))
                except PublicationError as exc:
                    issues.append(f"{key}: {exc}")
                    if exc.code == "workbook_absence_scope":
                        scope_issues.extend(exc.for_finding(key, ""))
            covered.update(i for i in ids if i in ledger and ledger[i]["section"] == key)
            stages.append(
                {
                    "id": key,
                    "title": title,
                    "summary": summary,
                    "observations": entries,
                    "status": "limited" if partial_reason or limits else "completed",
                    "completion": "incomplete" if partial_reason else "submitted",
                    "limitations": list(dict.fromkeys(([partial_reason] if partial_reason else []) + limits)),
                }
            )
        missing = [i for i in active if i not in covered]
        if missing:
            issues.append("Добавьте в их основной раздел существенные выводы: " + ", ".join(missing))
        if not partial_reason and not any(o["evidence"] for o in ledger.values()):
            issues.append("Назначение и выводы книги требуют хотя бы одного прочитанного источника.")
        elif not partial_reason:
            records = self._records(list(dict.fromkeys(
                identifier for observation in ledger.values() for identifier in observation["evidence_ids"]
            )))
            if not verified_purpose:
                _check_calculation_scope({"purpose": purpose}, records)
                _check_numbers(purpose, records)
        elif not verified_purpose and (unsupported_absence(purpose, []) or has_unproven_choice(purpose, [])):
            purpose = "Назначение книги требует подтверждения."
        question_review = review(self, state)
        if question_review and not partial_reason and not self.request_id:
            pending = [item["id"] for item in question_review["items"] if item["status"] == "pending"]
            if not question_review["items"] or pending:
                issues.append("До публикации разберите вопрос аналитика и зафиксируйте ответ или конкретный "
                              "открытый вопрос по каждому пункту. Ожидают проверки: " +
                              (", ".join(pending) if pending else "исходный вопрос"))
        if issues:
            raise PublicationError("\n".join(issues), finding_issues=scope_issues)
        coverage_limits = []
        if self.attachment_names:
            cited_sources = {ref.get("source") for item in ledger.values() for ref in item["evidence"]}
            coverage_limits = [
                f"К задаче приложен файл «{name}». В опубликованных пунктах нет ссылок на его ячейки."
                for name in self.attachment_names if name not in cited_sources
            ]
            if coverage_limits:
                quality = next(stage for stage in stages if stage["id"] == "quality")
                quality["limitations"].extend(coverage_limits)
                quality["status"] = "limited"
        rev = len(state["revisions"]) + 1
        questions = list(open_questions or [])
        if missing_purpose:
            questions.append(_PURPOSE_QUESTION)
            coverage_limits.append("Назначение модели требует подтверждения источниками.")
        incomplete_review = bool(question_review and not question_review["complete"])
        if incomplete_review:
            questions.extend(item["question"] for item in question_review["items"] if item["status"] != "answered")
            if not question_review["items"]:
                questions.append(question_review["question"])
            if question_review.get("coverage_gap"):
                questions.append(question_review["coverage_gap"])
                questions.extend(question_review.get("unplanned_questions", []))
            coverage_limits.append("По вопросу аналитика остались пункты, требующие проверки.")
        questions = [q for q in questions if isinstance(q, str) and not unsupported_absence(q, [])]
        questions.extend(o["limitation"] for o in ledger.values() if o["kind"] in {"hypothesis", "limitation"})
        if partial_reason and not questions:
            questions = [f"Завершить проверку раздела «{s['title']}»." for s in stages if not s["observations"]]
            if not questions:
                questions = ["Завершить сверку выводов и границ проведённых проверок."]
        from .calculation_path import selected_path_views

        cited = [i for entry in ledger.values() for i in entry.get("evidence_ids", [])]
        cited.extend(i for item in (question_review or {}).get("items", []) for i in item.get("evidence_ids", []))
        paths = selected_path_views([*cited, *(self.observed_path_ids() if self.observed_path_ids else ())], self.lookup)
        return {
            "schema_version": 2,
            "analysis": "autonomous",
            "mode": "gigachat",
            "source_sha256": self.version,
            "stages": stages,
            **({"calculation_paths": paths} if paths else {}),
            **({"question_review": question_review} if question_review else {}),
            "limitations": ([partial_reason] if partial_reason else []) + coverage_limits,
            "research": {
                "purpose": purpose,
                **({"purpose_evidence": verified_purpose["evidence"],
                    "purpose_evidence_ids": verified_purpose["evidence_ids"]} if verified_purpose else {}),
                "revision": rev,
                "previous_revision": rev - 1 if rev > 1 else None,
                "completion": "partial" if partial_reason or incomplete_review or missing_purpose else "complete",
                "finding_ids": active,
                "open_questions": list(dict.fromkeys(questions)),
            },
        }

    def publish_report(self, purpose: str, sections: list[ReportSection]) -> dict:
        """Publish four sections in one call. Each section has a distinct summary and its own findings or saved finding_ids."""
        try:
            with self._transaction() as state:
                # A rejected replacement must never retire a previously accepted finding.
                candidate = {**state, "findings": state["findings"].copy(),
                             "drafts": {**state["drafts"], self.owner: list(state["drafts"].get(self.owner, []))}}
                try:
                    specs = self._batch(candidate, sections)
                    active = set(self._active(candidate))
                    for spec in specs:
                        ids = spec["finding_ids"]
                        for identifier in state.get("retained_audit_findings", []):
                            if (identifier in active and candidate["findings"][identifier]["section"] == spec["section"]
                                    and identifier not in ids):
                                ids.append(identifier)
                    report = self._assemble(candidate, purpose, specs)
                except PublicationError as exc:
                    accepted, _ = self._retain_candidates(state, sections)
                    result = exc.response()
                    if accepted:
                        result["accepted_findings"] = accepted
                    return result
                state["findings"] = candidate["findings"]
                current = state["revisions"][-1] if state["revisions"] else None
                if (
                    current
                    and current["stages"] == report["stages"]
                    and current["research"]["purpose"] == report["research"]["purpose"]
                    and current["research"].get("purpose_evidence_ids") == report["research"].get("purpose_evidence_ids")
                    and current.get("question_review") == report.get("question_review")
                    and current.get("calculation_paths") == report.get("calculation_paths")
                ):
                    state["drafts"].pop(self.owner, None)
                    return {"status": "published", "revision": current["research"]["revision"]}
                state["revisions"].append(report)
                state["drafts"].pop(self.owner, None)
                return {"status": "published", "revision": report["research"]["revision"]}
        except PublicationError as exc:
            return exc.response()

    def publish_partial(self, reason: str, open_questions: list[str] | None = None) -> dict:
        """Preserve verified findings on a limit or interruption with the unexamined scope explicit."""
        reason = _require_text(reason, "reason", 2000)
        with self._transaction() as state:
            active = self._active(state)
            last = state["revisions"][-1] if state["revisions"] else None
            if last and not state["drafts"].get(self.owner):
                return published_purpose_view(last)
            sections = []
            for key in SECTIONS:
                ids = [i for i in active if state["findings"][i]["section"] == key]
                summary = (
                    state["findings"][ids[0]]["title"] if ids else "Ответ по этому разделу остался открытым."
                )
                sections.append({"section": key, "summary": summary, "finding_ids": ids})
            purpose = last["research"]["purpose"] if last else "Назначение книги требует подтверждения."
            report = self._assemble(
                state, purpose, sections, partial_reason=reason, open_questions=open_questions
            )
            state["revisions"].append(report)
            state["drafts"].pop(self.owner, None)
            state.pop("retained_audit_findings", None)
            return report

    def salvage_partial(
        self, reason: str, sections: list[ReportSection], open_questions: list[str] | None = None
    ) -> dict:
        """Preserve independently valid model-authored points when its last whole-report submission failed."""
        if self.request_id:
            raise PublicationError("Частичная публикация пунктов доступна только при аудите.")
        questions = list(open_questions or [])
        with self._transaction() as state:
            if state["revisions"] and not state["drafts"].get(self.owner):
                return published_purpose_view(state["revisions"][-1])
            _, issues = self._retain_candidates(state, sections)
            questions.extend(issues)
        return self.publish_partial(reason, list(dict.fromkeys(questions)))

    def answer_followup(
        self,
        answer: str,
        evidence_ids: list[str],
        limitation: str = "",
        affected_finding_ids: list[str] | None = None,
        revised_sections: list[ReportSection] | None = None,
    ) -> dict:
        """Answer this chat turn from sources. Include the changed old finding IDs and revised sections for a correction."""
        if not self.request_id:
            return {"status": "needs_revision", "issues": ["Ответ требует идентификатор вопроса."]}
        try:
            with self._transaction() as state:
                if self.request_id in state["answers"]:
                    return {
                        "status": "published",
                        "revision": state["answers"][self.request_id]["report_revision"],
                    }
                if not state["revisions"]:
                    raise PublicationError("Для чата требуется опубликованный отчёт.")
                prior = state["revisions"][-1]
                ids = _ids(evidence_ids, "evidence_ids")
                answer = _require_text(answer, "answer", 3500)
                records = self._records(ids)
                refs = _evidence(records)
                if not refs:
                    _require_text(limitation, "limitation: какой источник требуется для ответа")
                    # Never present free model conclusions as measured when there are no receipts.
                    answer = "Подтвердить ответ по источникам этой книги пока не удалось."
                _check_calculation_scope({"answer": answer, "limitation": limitation}, records)
                _check_numbers(answer + " " + limitation, records)
                _effect_prose(_checked_prose(answer + " " + limitation, records))
                affected = _ids(affected_finding_ids or [], "affected_finding_ids")
                old_ids = set(prior["research"]["finding_ids"])
                if revised_sections is not None:
                    revised_sections = self._batch(state, revised_sections)
                draft = state["drafts"].get(self.owner, [])
                replacements = {state["findings"][i]["supersedes"] for i in draft} & old_ids
                if not set(affected) <= old_ids or not replacements <= set(affected):
                    raise PublicationError("Укажите идентификаторы пересмотренных пунктов прежней редакции.")
                report = prior
                if affected or draft or revised_sections is not None:
                    if not revised_sections:
                        raise PublicationError(
                            "Приложите revised_sections и укажите затронутые пункты прежней редакции."
                        )
                    from .question_answers import invalidate_changed_evidence

                    invalidate_changed_evidence(state, affected)
                    report = self._assemble(state, prior["research"]["purpose"], revised_sections)
                    if affected and report["stages"] == prior["stages"]:
                        raise PublicationError("В пересмотренных разделах нет обновления затронутого ответа.")
                    state["revisions"].append(report)
                    state["drafts"].pop(self.owner, None)
                previous = prior["research"]["revision"]
                revision = report["research"]["revision"]
                text = answer + (" " + limitation.strip() if limitation else "")
                for finding in report["research"]["finding_ids"]:
                    entry = state["findings"][finding]
                    effect = entry.get("measurement")
                    if effect and {effect["scenario_id"], effect["check_id"]} <= set(ids):
                        text += " " + self._observation(entry)["impact"]
                if affected:
                    labels = [state["findings"][i]["title"] for i in affected]
                    text += f" Пересмотрены пункты редакции {previous}: " + "; ".join(labels) + "."
                state["answers"][self.request_id] = {
                    "answer": text,
                    "evidence": refs,
                    "evidence_ids": ids,
                    "artifact_ids": [r["id"] for r in records if r["kind"] != "cell"],
                    "affected_finding_ids": affected,
                    "previous_revision": previous,
                    "report_revision": revision,
                    "limitation": limitation,
                }
                return {"status": "published", "revision": revision}
        except PublicationError as exc:
            return exc.response()

    def load_report(self, revision: int | None = None) -> dict | None:
        return read_publication(self.directory, revision=revision)

    def last_answer(self, request_id: str) -> dict | None:
        return read_replies(self.directory).get(request_id)

    def publish_partial_answer(self, reason: str) -> dict:
        """Finish a bounded chat request without promoting its unreviewed working notes."""
        reason = _require_text(reason, "reason", 2000)
        if unsupported_absence(reason, []):
            reason = "Проверка осталась незавершённой."
        if not self.request_id:
            raise PublicationError("Ответ требует идентификатор вопроса.")
        with self._transaction() as state:
            if self.request_id in state["answers"]:
                return state["answers"][self.request_id]
            if not state["revisions"]:
                raise PublicationError("Для чата требуется опубликованный отчёт.")
            revision = state["revisions"][-1]["research"]["revision"]
            reply = {
                "answer": "Ответ по этому вопросу остался частичным. " + reason,
                "evidence": [],
                "evidence_ids": [],
                "artifact_ids": [],
                "affected_finding_ids": [],
                "previous_revision": revision,
                "report_revision": revision,
                "limitation": reason,
            }
            state["answers"][self.request_id] = reply
            return reply

    def agent_tools(self, mode: str = "audit") -> list:
        return [
            self.list_findings,
            self.record_finding,
            *([self.record_cell_value, self.record_cell_values] if mode == "audit" else []),
            self.answer_followup if mode == "chat" else self.publish_report,
        ]
