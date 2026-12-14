"""Exercise the public HTTP API, worker, persisted graph, Excel reader and actual exporters."""

import hashlib
import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import Workbook
from test_autonomous_graph import Script

from finmodel_audit.gigachat import GigaChatClient
from finmodel_audit.jobs import JobStore
from finmodel_audit.server import create_app
from finmodel_audit.storage import LocalStorage
from finmodel_audit.worker import Worker


def workbook(sheets):
    book = Workbook()
    for index, (sheet_name, cells) in enumerate(sheets.items()):
        sheet = book.active if index == 0 else book.create_sheet()
        sheet.title = sheet_name
        for address, value in cells.items():
            sheet[address] = value
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def last_result(messages, tool):
    return json.loads(
        next(m["content"] for m in reversed(messages) if m.get("name") == tool)
    )


class ResearchApiTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = JobStore(data_dir=self.root)
        self.addCleanup(self.store.close)
        self.storage = LocalStorage(self.root)
        env = {
            "GIGACHAT_CREDENTIALS": "synthetic-integration-test",
            "FINMODEL_ENV_FILE": str(self.root / "unused.env"),
        }
        self.enterContext(patch.dict("os.environ", env))
        app = create_app(
            store=self.store,
            storage=self.storage,
            data_dir=self.root,
            allowed_hosts=["testserver"],
            load_environment=False,
        )
        self.api = self.enterContext(TestClient(app))
        self.model = Script()
        self.enterContext(
            patch.object(GigaChatClient, "chat", side_effect=self.model.chat)
        )
        self.main = workbook({"Реестр": {"A1": "Платёж поставщику"}})
        self.attachment = workbook(
            {"Договор": {"A1": "Оплата после поставки"}, "Даты": {"B3": "Сентябрь"}}
        )

    def upload(self):
        response = self.api.post(
            "/api/jobs",
            files=[
                ("file", ("Реестр.xlsx", self.main)),
                ("attachments", ("Приложение.xlsx", self.attachment)),
            ],
            data={"goal": "Проверь срок оплаты поставщику."},
        )
        self.assertEqual(response.status_code, 202, response.text)
        job = response.json()
        self.url = "/api/jobs/" + job["id"]
        self.assertEqual(job["sha256"], hashlib.sha256(self.main).hexdigest())
        self.assertEqual(self.api.get(self.url + "/report").status_code, 409)
        return job["id"]

    def execute(self):
        self.assertTrue(Worker(self.store, self.storage).run_once())
        status = self.api.get(self.url).json()
        self.assertEqual(status["status"], "completed", status)
        return self.api.get(self.url + "/report").json()

    def test_report_chat_new_sheet_revisions_and_real_downloads(self):
        job = self.upload()
        sections = {
            "audit": "Реестр содержит платёж поставщику.",
            "assumptions": "Оплата привязана к поставке.",
            "quality": "Факт поставки требует подтверждения.",
            "business": "По проверенным данным не удалось подтвердить срок оплаты.",
        }
        ids = {}
        proofs = {}

        def fact(section, source_tool="read_range", changed=False):
            def step(messages):
                row = last_result(messages, source_tool)["cells"][0]
                proofs[section] = row["id"]
                return "record_finding", {
                    "section": section,
                    "kind": "fact",
                    "title": sections[section],
                    "detail": row["value"],
                    "decision_relevance": "Условие определяет оплату.",
                    "evidence_ids": [row["id"]],
                    **({"supersedes": ids[section]} if changed else {}),
                }

            return step

        def limitation(section):
            return "record_finding", {
                "section": section,
                "kind": "limitation",
                "title": sections[section],
                "detail": sections[section],
                "decision_relevance": "Срок требует подтверждения.",
                "evidence_ids": [],
                "limitation": "Нужен актуальный график поставок.",
            }

        def specifications():
            return [
                {"section": section, "summary": summary, "finding_ids": [ids[section]]}
                for section, summary in sections.items()
            ]

        def submit(messages):
            findings = [
                json.loads(m["content"])["finding_id"]
                for m in messages
                if m.get("name") == "record_finding"
            ]
            ids.update(zip(sections, findings, strict=True))
            return "publish_report", {
                "purpose": "Контроль оплат",
                "sections": specifications(),
            }

        def draft_answer(messages):
            cells = json.loads(messages[-1]["content"])["cells"]
            source = next(ref for ref, cell in cells.items()
                          if cell.get("source") == "Приложение.xlsx" and cell["sheet"] == "Договор"
                          and cell["cell"] == "A1")
            return json.dumps({"answers": [{
                "id": "q1", "kind": "explanation", "text": "Оплата после поставки.",
                "evidence_ids": [source],
            }]}, ensure_ascii=False)

        self.model.steps = [
            ("read_range", {"sheet": "Реестр", "range": "A1"}),
            fact("audit"),
            (
                "read_range",
                {"source": "Приложение.xlsx", "sheet": "Договор", "range": "A1"},
            ),
            fact("assumptions"),
            limitation("quality"),
            limitation("business"),
            submit,
            ("submit_question_plan", {"items": [{
                "question": "Какое условие оплаты указано в договоре?",
                "kind": "explanation",
                "depends_on": [],
            }]}),
            draft_answer,
            json.dumps({"supported": ["q1"], "gaps": [], "missing_items": []}),
            lambda _: ("publish_report", {"purpose": "Контроль оплат", "sections": specifications()}),
        ]
        original = self.execute()
        self.assertEqual(original["engine"], "deepagents")
        self.assertEqual(original["research"]["completion"], "complete")
        self.assertEqual(original["research"]["revision"], 1)
        self.assertEqual(original["usage"]["requests"], len(self.model.calls))
        self.assertTrue(original["question_review"]["complete"])
        approved, = original["question_review"]["items"]
        self.assertEqual(approved["answer"], "Оплата после поставки.")
        self.assertEqual(approved["evidence"][0]["sheet"], "Договор")
        self.assertIn("Проверь срок оплаты поставщику.", str(self.model.calls[0][0]))
        initial_file = self.storage.report_path(job, "json").read_bytes()
        ref = original["stages"][1]["observations"][0]["evidence"][0]
        self.assertEqual(
            ref["source_version"], hashlib.sha256(self.attachment).hexdigest()
        )
        lookup = {
            "source": ref["source"],
            "version": ref["source_version"],
            "range": ref["cell"],
            "sheet": ref["sheet"],
        }
        self.assertEqual(
            self.api.get(self.url + "/cells", params=lookup).json()["cells"][0][
                "value"
            ],
            "Оплата после поставки",
        )
        self.assertEqual(
            self.api.get(
                self.url + "/cells", params={**lookup, "version": "0" * 64}
            ).status_code,
            409,
        )
        record = self.api.get(self.url + "/artifacts/" + proofs["assumptions"])
        self.assertEqual(record.status_code, 200)
        self.assertEqual(record.json()["source_version"], ref["source_version"])

        changed = "Срок оплаты уточнён по приложению."
        sections["business"] = changed
        previous = ids["business"]

        def revise(messages):
            ids["business"] = last_result(messages, "record_finding")["finding_id"]
            return "answer_followup", {
                "answer": "Оплата запланирована на сентябрь.",
                "evidence_ids": [proofs["business"]],
                "affected_finding_ids": [previous],
                "revised_sections": specifications(),
            }

        self.model.steps = [
            (
                "read_range",
                {"source": "Приложение.xlsx", "sheet": "Даты", "range": "B3"},
            ),
            fact("business", changed=True),
            revise,
        ]
        question = {
            "question": "Какой месяц указан на листе Даты?",
            "request_id": str(uuid.uuid4()),
        }
        response = self.api.post(self.url + "/chat", json=question)
        self.assertEqual(response.status_code, 200, response.text)
        turn = response.json()
        self.assertEqual(turn["previous_revision"], 1)
        self.assertEqual(turn["report_revision"], 2)
        self.assertEqual(turn["affected_finding_ids"], [previous])
        self.assertEqual(turn["evidence"][0]["sheet"], "Даты")
        self.assertEqual(turn["evidence"][0]["cell"], "B3")
        self.assertIn("Проверь срок оплаты поставщику.", str(self.model.calls[-1][0]))
        count = len(self.model.calls)
        self.assertEqual(self.api.post(self.url + "/chat", json=question).json(), turn)
        self.assertEqual(
            self.api.post(
                self.url + "/chat", json={**question, "question": "Другой?"}
            ).status_code,
            409,
        )
        self.assertEqual(self.api.get(self.url + "/chat").json(), {"turns": [turn]})
        self.assertEqual(self.api.get(self.url + "/report?revision=1").json(), original)
        latest = self.api.get(self.url + "/report").json()
        self.assertEqual(latest["research"]["revision"], 2)
        self.assertEqual(self.api.get(self.url + "/report?revision=2").json(), latest)
        self.assertEqual(self.api.get(self.url + "/report?revision=3").status_code, 404)
        self.assertEqual(
            self.storage.report_path(job, "json").read_bytes(), initial_file
        )
        for revision, report in [(1, original), (2, latest)]:
            with self.subTest(revision=revision):
                self.assertEqual(
                    self.api.get(
                        self.url + "/download",
                        params={"format": "json", "revision": revision},
                    ).json(),
                    report,
                )
                html = self.api.get(
                    self.url + "/download",
                    params={"format": "html", "revision": revision},
                )
                self.assertEqual(html.status_code, 200)
                self.assertIn(report["stages"][3]["summary"], html.text)
                pptx = self.api.get(
                    self.url + "/download",
                    params={"format": "pptx", "revision": revision},
                )
                self.assertEqual(
                    pptx.status_code, 200, pptx.text if pptx.status_code != 200 else ""
                )
                with ZipFile(io.BytesIO(pptx.content)) as archive:
                    slides = [
                        name
                        for name in archive.namelist()
                        if name.startswith("ppt/slides/slide") and name.endswith(".xml")
                    ]
                    text = [
                        t.text
                        for name in slides
                        for t in ElementTree.fromstring(archive.read(name)).findall(
                            ".//{*}t"
                        )
                    ]
                self.assertTrue(
                    any(
                        report["stages"][3]["summary"] in item for item in text if item
                    ),
                    text,
                )
        self.assertEqual(len(self.model.calls), count)

    def test_budget_before_first_call_preserves_explicit_partial_result(self):
        self.upload()
        with patch.dict("os.environ", {"FINMODEL_AGENT_MAX_TOKENS": "5"}):
            report = self.execute()
        self.assertEqual(report["research"]["completion"], "partial")
        job = self.api.get(self.url).json()
        self.assertTrue(job["report_available"])
        self.assertEqual(job["stage"], "partial_report")
        quality = next(s for s in report["stages"] if s["id"] == "quality")
        self.assertTrue(any("Приложение.xlsx" in message for message in quality["limitations"]))
        self.assertTrue(report["limitations"])
        self.assertTrue(report["research"]["open_questions"])
        self.assertEqual(report["usage"]["requests"], 0)
        self.assertEqual(self.model.calls, [])
        self.assertEqual(
            self.api.get(self.url + "/download?format=json").json()["research"],
            report["research"],
        )
