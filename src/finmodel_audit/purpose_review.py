"""Independently verify workbook purpose even when question planning left it open."""

from .question_review import _ask, _finish


def review_open_purpose(model, functions):
    if not functions or model.meter.mode != "audit":
        return
    used = model.meter.summary()["requests"]
    report = model.publication.report
    if used < (12 if model.publication.goal else 8) or model.meter.max_calls - used < 10 or not hasattr(report, "verified_purpose"):
        return
    if model.meter.reason() or report.verified_purpose() or any(
        entry.get("generation") == "purpose_proposal" for entry in model.meter.trace()
    ):
        return
    material = model.publication.material()
    if not material:
        return
    context, aliases = material
    groups = context["inspected_cells"]
    options = {cell["ref"]: {"sheet": group["sheet"], "source": group["source"], **cell}
               for group in groups for cell in group["cells"]}
    if not options:
        return
    from .research_tools import TEXT, obj, array
    purpose_form = {"name":"propose_purpose", "description":"Identify the decision supported by the workbook.",
                    "parameters":obj({"text":TEXT, "refs":array(TEXT)}, ("text","refs"))}
    draft, revision = _ask(model,
        'Какое деловое решение помогает принять эта книга? Используй фактические надписи и связанные '
        'с ними входы и выходы. Верни {"text":"одно предложение","refs":["e1","e2"]}. '
        'Опиши назначение, а не итог, победителя, экстремум или отдельные цифры. Без дат и сумм. '
        'Каждая ссылка должна подтверждать формулировку. Если это пока только догадка, верни {}.',
        {"sources": list(options.values())}, 650, function=purpose_form)
    if draft is None:
        return
    _finish(model, revision, "purpose_proposal")
    text, refs = draft.get("text"), draft.get("refs")
    if not isinstance(text, str) or not text.strip() or not isinstance(refs, list) or not 1 <= len(refs) <= 12:
        return
    if any(not isinstance(ref, str) or ref not in options for ref in refs):
        return
    verdict_form = {"name":"verify_purpose", "description":"Accept only a purpose supported by the selected cells.",
                    "parameters":obj({"supported":{"type":"boolean"}}, ("supported",))}
    verdict, revision = _ask(model,
        'Проверь назначение книги по выбранным автором источникам. Окружающие строки дают контекст. '
        'Проверь точное решение, стороны и область модели. Одного подходящего названия или совпадающего числа '
        'недостаточно, если они не подтверждают вывод. Верни {"supported":true} только если формулировка '
        'подтверждена, иначе {"supported":false}.',
        {"text": text, "citations": [options[ref] for ref in refs], "context": groups}, 300, function=verdict_form)
    if verdict is not None:
        status = "purpose_unconfirmed"
        if verdict.get("supported") is True:
            result = report.record_verified_purpose(text, [aliases[ref] for ref in refs])
            status = "purpose_verified" if result.get("status") == "recorded" else "purpose_rejected"
        elif verdict.get("supported") is False:
            report.reject_purpose(text)
        _finish(model, revision, status)
