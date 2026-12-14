"""Local FastAPI service; analysis runs in the separate durable worker process."""

from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from threading import Lock
from typing import Annotated, Any
from urllib.parse import urlsplit
import uuid
from zipfile import BadZipFile, ZipFile

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .gigachat import GigaChatClient, GigaChatError
from .jobs import ChatConflict, JobStore
from .providers import ProviderError
from .storage import LocalStorage, StorageError, atomic_write, make_storage
from .workbook import WorkbookReadError, load_workbook


MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 1024 * 1024
logger = logging.getLogger(__name__)


class RequestTooLarge(HTTPException):
    def __init__(self):
        super().__init__(413, "Максимальный размер файла — 20 МиБ.")


class UploadLimitMiddleware:
    """Bound multipart bytes before Starlette spools the complete upload."""
    def __init__(self, app, maximum: int = MAX_REQUEST_BYTES):
        self.app = app
        self.maximum = maximum

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in {"POST", "PUT", "PATCH"}:
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        length = headers.get(b"content-length")
        if length:
            try:
                if int(length) > self.maximum:
                    return await JSONResponse({"detail": "Максимальный размер файла — 20 МиБ."}, 413)(scope, receive, send)
            except ValueError:
                return await JSONResponse({"detail": "Некорректный Content-Length."}, 400)(scope, receive, send)
        consumed = 0
        response_started = False

        async def limited_receive():
            nonlocal consumed
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > self.maximum:
                    raise RequestTooLarge()
            return message

        async def tracked_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except RequestTooLarge:
            if not response_started:
                await JSONResponse({"detail": "Максимальный размер файла — 20 МиБ."}, 413)(scope, receive, send)


def validate_upload(path: Path) -> None:
    try:
        with ZipFile(path) as archive:
            names = archive.namelist()
            if any("vbaproject" in name.lower() or "macrosheets/" in name.lower() for name in names):
                raise WorkbookReadError("Macro-enabled workbooks are not supported")
            # The OOXML reader enforces archive, XML and cell bounds.
        load_workbook(path)
    except (BadZipFile, WorkbookReadError, KeyError, OSError, ValueError):
        raise HTTPException(422, "Файл не является поддерживаемой книгой XLSX или содержит макросы.") from None


def _job_or_404(store: JobStore, job_id: str) -> dict[str, Any]:
    try:
        job_id = str(uuid.UUID(job_id))
    except ValueError:
        raise HTTPException(404, "Задача не найдена.") from None
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "Задача не найдена.")
    return job


class ReportQuestion(BaseModel):
    request_id: uuid.UUID
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def _completed_job(request: Request, job_id: str) -> dict[str, Any]:
    job = _job_or_404(request.app.state.jobs, job_id)
    if job["status"] != "completed":
        raise HTTPException(409, "Отчёт будет доступен после завершения анализа.")
    return job


def _saved_report(storage: LocalStorage, job_id: str) -> dict:
    path = storage.report_path(job_id, "json")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise HTTPException(503, "Сохранённый отчёт недоступен.") from None
    if not isinstance(report, dict):
        raise HTTPException(503, "Сохранённый отчёт недоступен.")
    if report.get("engine") == "deepagents":
        from .research_report import published_purpose_view
        return published_purpose_view(report)
    return report


def _report_revision(storage: LocalStorage, job_id: str, revision: int | None) -> dict:
    original = _saved_report(storage, job_id)
    if original.get("engine") != "deepagents":
        if revision not in (None, 1):
            raise HTTPException(404, "Редакция отсутствует.")
        return original
    from .research_report import read_publication
    updated = read_publication(storage.output_dir(job_id), revision=revision)
    if updated is None:
        if revision not in (None, 1):
            raise HTTPException(404, "Редакция отсутствует.")
        return original
    return {**original, **updated, **{key: original[key] for key in
            ("job_id", "source", "source_sha256", "source_unchanged", "engine", "usage", "provider") if key in original}}


def create_app(*, data_dir: Path | str | None = None, database_url: str | None = None,
               store: JobStore | None = None, storage: LocalStorage | None = None,
               allowed_hosts: list[str] | None = None, frontend_dir: Path | str | None = None,
               load_environment: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if load_environment:
            from .gigachat import load_env_file
            load_env_file(os.environ.get("FINMODEL_ENV_FILE", ".env"))
        directory = Path(data_dir or os.environ.get("DATA_DIR", ".data")).resolve()
        application.state.jobs = store or JobStore(database_url, data_dir=directory)
        application.state.storage = storage or make_storage(directory)
        application.state.chat_slot = Lock()
        try:
            yield
        finally:
            if store is None:
                application.state.jobs.close()

    application = FastAPI(title="Аудит финансовых моделей", version="0.2.0", lifespan=lifespan)
    hosts = allowed_hosts or [part.strip() for part in os.environ.get(
        "ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(",") if part.strip()]
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts, www_redirect=False)
    application.add_middleware(UploadLimitMiddleware)

    @application.middleware("http")
    async def same_origin(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            if origin:
                try:
                    parsed = urlsplit(origin)
                    valid_origin = parsed.scheme in {"http", "https"} and parsed.netloc.lower() == request.url.netloc.lower()
                except ValueError:
                    valid_origin = False
                if not valid_origin:
                    return JSONResponse({"detail": "Запрос разрешён только из интерфейса этого сервиса."}, 403)
            elif request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "Межсайтовый запрос запрещён."}, 403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @application.exception_handler(StorageError)
    async def storage_error(request: Request, exc: StorageError):
        return JSONResponse({"detail": "Файл недоступен или не прошёл проверку целостности."}, 503)

    @application.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError):
        return JSONResponse({"detail": "Хранилище задач временно недоступно."}, 503)

    @application.exception_handler(ChatConflict)
    async def chat_conflict(request: Request, exc: ChatConflict):
        return JSONResponse({"detail": str(exc)}, 409)

    @application.get("/api/health")
    def health(request: Request):
        return {"status": "ok", "provider": {"name": "gigachat", "configured": bool(
            os.environ.get("GIGACHAT_CREDENTIALS", "").strip())},
            "storage": request.app.state.storage.backend,
            "worker": request.app.state.jobs.worker_status()}

    @application.get("/api/jobs")
    def list_jobs(request: Request, limit: int = Query(default=50, ge=1, le=100)):
        return {"jobs": request.app.state.jobs.list(limit=limit)}

    @application.post("/api/jobs", status_code=202)
    async def upload_job(request: Request, file: UploadFile = File(...), mode: str = Form(default="gigachat"),
                         goal: str = Form(default="", max_length=2000),
                         attachments: list[UploadFile] | None = File(default=None)):
        if mode not in {"local", "gigachat"}:
            raise HTTPException(422, "Режим должен быть gigachat или local.")
        if mode == "gigachat" and not os.environ.get("GIGACHAT_CREDENTIALS", "").strip():
            raise HTTPException(503, "GigaChat не настроен. Добавьте ключ в локальную конфигурацию сервиса.")
        supporting = attachments or []
        if mode == "local" and (goal.strip() or supporting):
            raise HTTPException(422, "Вопрос и расшифровки доступны в автономном анализе.")
        current_storage = request.app.state.storage
        uploads = [file, *supporting]
        try:
            with tempfile.TemporaryDirectory(prefix="upload-", dir=current_storage.root / "uploads") as tmp:
                books = []
                names = set()
                total = 0
                for index, upload in enumerate(uploads):
                    filename = Path((upload.filename or "").replace(chr(92), "/")).name
                    filename = re.sub(r"[\x00-\x1f\x7f]", "_", filename)[:240]
                    if not filename.lower().endswith(".xlsx"):
                        raise HTTPException(415, "Поддерживаются только файлы .xlsx.")
                    if filename.casefold() in names:
                        raise HTTPException(422, "Укажите разные имена для книги и её приложений.")
                    names.add(filename.casefold())
                    path = Path(tmp) / f"{index}.xlsx"
                    digest = hashlib.sha256()
                    with path.open("wb") as dest:
                        while chunk := await upload.read(64 * 1024):
                            total += len(chunk)
                            if total > MAX_UPLOAD_BYTES:
                                raise HTTPException(413, "Общий размер книг должен быть не больше 20 МиБ.")
                            digest.update(chunk)
                            dest.write(chunk)
                    await run_in_threadpool(validate_upload, path)
                    books.append((path, {"name": filename, "sha256": digest.hexdigest(), "size": path.stat().st_size}))
                identifier = str(uuid.uuid4())
                main_path, main = books[0]
                await run_in_threadpool(current_storage.save_original, identifier, main_path)
                for index, (path, _) in enumerate(books[1:]):
                    await run_in_threadpool(current_storage.save_attachment, identifier, index, path)
                assignment = {"goal": goal.strip(), "attachments": [meta for _, meta in books[1:]]}
                return await run_in_threadpool(request.app.state.jobs.create, job_id=identifier,
                    filename=main["name"], size_bytes=main["size"], sha256=main["sha256"], mode=mode,
                    research_input=assignment if mode == "gigachat" else None)
        finally:
            for upload in uploads:
                await upload.close()

    @application.get("/api/jobs/{job_id}")
    def get_job(request: Request, job_id: str):
        return _job_or_404(request.app.state.jobs, job_id)

    @application.post("/api/jobs/{job_id}/cancel")
    def cancel_job(request: Request, job_id: str):
        job = _job_or_404(request.app.state.jobs, job_id)
        if job["status"] not in {"queued", "running", "cancelled"}:
            raise HTTPException(409, "Завершённую задачу нельзя отменить.")
        return request.app.state.jobs.cancel(job["id"])

    @application.post("/api/jobs/{job_id}/retry", status_code=202)
    def retry_job(request: Request, job_id: str):
        job = _job_or_404(request.app.state.jobs, job_id)
        try:
            return request.app.state.jobs.retry(job["id"])
        except ValueError:
            raise HTTPException(409, "Повторить можно только ошибочную или отменённую задачу.") from None

    @application.get("/api/jobs/{job_id}/report")
    def get_report(request: Request, job_id: str, revision: int | None = Query(default=None, ge=1)):
        job = _completed_job(request, job_id)
        report = _report_revision(request.app.state.storage, job["id"], revision)
        if report.get("engine") == "deepagents":
            return report
        from .presentation import build_presentation
        from .decision import build_decision_assessment
        return {**report, "decision_assessment": build_decision_assessment(report), "presentation": build_presentation(report)}

    @application.get("/api/jobs/{job_id}/chat")
    def get_chat(request: Request, job_id: str):
        job = _completed_job(request, job_id)
        turns = request.app.state.jobs.chat_history(job["id"])
        if turns and request.app.state.jobs.research_input(job["id"]) is not None:
            from .research_report import read_replies
            replies = read_replies(request.app.state.storage.output_dir(job["id"]))
            turns = [{**turn, **replies.get(turn["request_id"], {})} for turn in turns]
        return {"turns": turns}

    @application.post("/api/jobs/{job_id}/chat")
    def ask_question(request: Request, job_id: str, body: ReportQuestion):
        from .report_chat import answer_question

        job = _completed_job(request, job_id)
        job_id, request_id = job["id"], str(body.request_id)
        jobs, storage = request.app.state.jobs, request.app.state.storage
        lease, cached = jobs.begin_chat(job_id, request_id, body.question)
        if cached is not None:
            if jobs.research_input(job_id) is not None:
                from .research_report import read_replies
                cached.update(read_replies(storage.output_dir(job_id)).get(request_id, {}))
            return cached
        committed = False
        try:
            if not os.environ.get("GIGACHAT_CREDENTIALS", "").strip():
                raise HTTPException(503, "Для новых вопросов требуется настроить GigaChat.")
            # A workbook is expanded in API memory while the model uses the tools.
            slot = request.app.state.chat_slot
            if not slot.acquire(blocking=False):
                raise HTTPException(409, "Сервис отвечает на другой вопрос. Повторите отправку немного позже.")
            try:
                report = _saved_report(storage, job_id)
                if report.get("job_id") not in (None, job_id) or report.get("source_sha256") not in (None, job["sha256"]):
                    raise HTTPException(503, "Не удалось сопоставить отчёт с исходной книгой задачи.")
                client = GigaChatClient(timeout=60, request_lock_dir=storage.root)
                path = storage.source_path(job_id, job["sha256"])
                if report.get("engine") == "deepagents":
                    from .autonomous import continue_autonomous
                    assignment = jobs.research_input(job_id) or {"attachments": []}
                    result = continue_autonomous(path, storage.output_dir(job_id), client=client,
                        question=body.question, request_id=request_id, attachments=storage.attachments_for(job_id, assignment))
                else:
                    result = answer_question(load_workbook(path), report, jobs.chat_history(job_id, limit=6), body.question, client)
                turn = jobs.finish_chat(job_id, request_id, lease, result)
                committed = True
                return {**turn, **result}
            finally:
                slot.release()
        except (GigaChatError, ProviderError) as exc:
            # These provider exceptions contain sanitized diagnostics, never the payload.
            logger.warning("Report chat failed for job %s: %s", job_id, exc)
            raise HTTPException(503, "Не удалось получить ответ от GigaChat. Попробуйте ещё раз.") from None
        except WorkbookReadError:
            raise HTTPException(503, "Не удалось прочитать исходную книгу задачи.") from None
        finally:
            if not committed:
                jobs.abort_chat(job_id, request_id, lease)

    @application.get("/api/jobs/{job_id}/download")
    def download_report(request: Request, job_id: str, format: str = Query(default="html", pattern="^(json|html|pptx)$"),
                        revision: int | None = Query(default=None, ge=1)):
        job = _completed_job(request, job_id)
        storage = request.app.state.storage
        report = _report_revision(storage, job["id"], revision)
        if format == "pptx":
            from .export_service import cached_pptx, ExportError
            source = storage.report_path(job["id"], "json")
            if report.get("engine") == "deepagents":
                payload = json.dumps(report, ensure_ascii=False, allow_nan=False).encode("utf-8")
                source = storage.output_dir(job["id"]) / ("export-" + hashlib.sha256(payload).hexdigest() + ".json")
                if not source.exists():
                    atomic_write(source, payload)
            try:
                path = cached_pptx(source, request.app.state.storage.output_dir(job["id"]))
            except ExportError as exc:
                raise HTTPException(503, str(exc)) from None
            return FileResponse(path, filename=f"analysis-{job['id']}.pptx",
                media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation")
        if format == "html":
            # Render the current reader view from saved results; never rerun the
            # agent or overwrite either original JSON or historic HTML exports.
            from .report import render_html
            return HTMLResponse(render_html(report), headers={
                "Content-Disposition": f'attachment; filename="analysis-{job["id"]}.html"',
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"})
        if report.get("engine") == "deepagents":
            return JSONResponse(report, headers={"Content-Disposition": f'attachment; filename="analysis-{job["id"]}.json"'})
        path = storage.report_path(job["id"], "json")
        return FileResponse(path, filename=f"analysis-{job['id']}.{format}", media_type=(
            "application/json" if format == "json" else "text/html"), headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"})

    @application.get("/api/jobs/{job_id}/artifacts/{artifact_id}")
    def get_artifact_record(request: Request, job_id: str, artifact_id: str):
        from .research_tools import get_artifact
        job = _completed_job(request, job_id)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", artifact_id):
            raise HTTPException(404, "Расчёт не найден.")
        record = get_artifact(request.app.state.storage.output_dir(job["id"]) / "investigation", artifact_id)
        if not record:
            raise HTTPException(404, "Расчёт не найден.")
        return record

    @application.get("/api/jobs/{job_id}/artifacts/{artifact_id}/workbook")
    def download_scenario(request: Request, job_id: str, artifact_id: str):
        from .research_tools import scenario_artifact_path
        job = _completed_job(request, job_id)
        path = scenario_artifact_path(request.app.state.storage.output_dir(job["id"]) / "investigation", artifact_id)
        if not path:
            raise HTTPException(404, "Подтверждённая сценарная копия отсутствует.")
        return FileResponse(path, filename=f"{artifact_id}.xlsx",
                            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @application.get("/api/jobs/{job_id}/cells")
    def evidence_cells(request: Request, job_id: str, sheet: str = Query(min_length=1, max_length=128),
                       range: str = Query(min_length=1, max_length=32), source: str = Query(default="main", max_length=240),
                       version: str | None = Query(default=None, max_length=64)):
        job = _job_or_404(request.app.state.jobs, job_id)
        storage = request.app.state.storage
        if source == "main":
            digest = job["sha256"]
            path = storage.source_path(job["id"], digest)
        else:
            assignment = request.app.state.jobs.research_input(job["id"]) or {"attachments": []}
            match = next(((i, item) for i, item in enumerate(assignment["attachments"]) if item["name"] == source), None)
            if match is None:
                raise HTTPException(404, "Источник не найден.")
            index, meta = match
            digest = meta["sha256"]
            path = storage.attachment_path(job["id"], index, digest)
        if version is not None and version != digest:
            raise HTTPException(409, "Ссылка относится к другой версии книги.")
        from .tools import WorkbookTools
        result = WorkbookTools(load_workbook(path)).call("read_cells", {"sheet": sheet, "range": range})
        if result.get("error"):
            return JSONResponse(result, status_code=422)
        return result

    # Mount built assets after API routes; unknown API routes never return the SPA.
    frontend = Path(frontend_dir or os.environ.get("FRONTEND_DIR", "frontend/dist")).resolve()
    if (frontend / "assets").is_dir():
        application.mount("/assets", StaticFiles(directory=frontend / "assets"), name="assets")

    @application.get("/{path:path}", include_in_schema=False)
    def frontend_fallback(path: str):
        if path.startswith("api/") or path == "api":
            raise HTTPException(404, "Endpoint не найден.")
        index = frontend / "index.html"
        if index.is_file():
            return FileResponse(index)
        return JSONResponse({"detail": "API работает. Для интерфейса соберите frontend или запустите dev-сервер."})

    return application


app = create_app()
