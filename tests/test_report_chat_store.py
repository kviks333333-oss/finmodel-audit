"""Conversation durability and request replay without model calls."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from finmodel_audit.jobs import ChatConflict, JobStore, ReportChatTurn, utcnow


class ReportChatStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database_url = f"sqlite:///{self.temp.name}/jobs.sqlite3"
        self.store = JobStore(self.database_url, data_dir=self.temp.name)
        self.addCleanup(self.store.close)
        self.job = self.completed_job()
        self.result = {"answer": "В книге сохранено число 42.", "evidence": [{"sheet": "DCF", "cell": "B2"}]}

    def completed_job(self):
        job = self.store.create(filename="model.xlsx", size_bytes=10, sha256="0" * 64, mode="local")
        self.store.claim()
        self.store.finish(job["id"], "completed")
        return job["id"]

    def test_existing_jobs_get_history_table_and_keep_pairs_after_restart(self):
        # Simulate a database created before the conversation feature.
        ReportChatTurn.__table__.drop(self.store.engine)
        reopened = JobStore(self.database_url, data_dir=self.temp.name)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.chat_history(self.job), [])
        pairs = []
        for question in ("Что записано в ячейке?", "Какая единица?", "А за какой год?"):
            request = str(uuid4())
            lease, cached = reopened.begin_chat(self.job, request, question)
            self.assertIsNone(cached)
            pair = reopened.finish_chat(self.job, request, lease, self.result)
            self.assertEqual(pair["question"], question)
            self.assertEqual(pair["answer"], self.result["answer"])
            self.assertEqual(pair["evidence"], self.result["evidence"])
            self.assertEqual(pair["request_id"], request)
            pairs.append(pair)
        self.assertEqual(self.store.chat_history(self.job), pairs)
        self.assertEqual(self.store.chat_history(self.job, limit=2), pairs[-2:])
        self.assertEqual(self.store.begin_chat(self.job, request, question), (None, pairs[-1]))
        with self.assertRaises(ChatConflict):
            self.store.begin_chat(self.job, request, "Другой вопрос с тем же UUID")

    def test_pending_turn_is_scoped_to_one_completed_job_and_abort_is_retryable(self):
        request = str(uuid4())
        question = "Проверь значение."
        lease, _ = self.store.begin_chat(self.job, request, question)
        self.assertEqual(self.store.chat_history(self.job), [])
        with self.assertRaises(ChatConflict):
            self.store.begin_chat(self.job, request, question)
        with self.assertRaises(ChatConflict):
            self.store.begin_chat(self.job, str(uuid4()), "Другой вопрос")
        other_job = self.completed_job()
        other_lease, _ = self.store.begin_chat(other_job, request, question)
        self.store.finish_chat(other_job, request, other_lease, self.result)
        self.assertEqual(self.store.chat_history(self.job), [])
        self.store.abort_chat(self.job, request, lease)
        retried, _ = self.store.begin_chat(self.job, request, question)
        self.assertNotEqual(lease, retried)
        self.store.abort_chat(self.job, request, lease)
        with self.assertRaises(ChatConflict):
            self.store.finish_chat(self.job, request, lease, self.result)
        self.store.finish_chat(self.job, request, retried, self.result)
        pending = self.store.create(filename="new.xlsx", size_bytes=1, sha256="0"*64, mode="local")
        with self.assertRaises(ChatConflict):
            self.store.begin_chat(pending["id"], request, question)
        with self.assertRaises(KeyError):
            self.store.begin_chat(str(uuid4()), request, question)

    def test_simultaneous_questions_only_claim_one_slot(self):
        barrier = Barrier(4)

        def claim(request):
            barrier.wait(timeout=10)
            try:
                return self.store.begin_chat(self.job, request, "Вопрос")[0]
            except ChatConflict:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(claim, [str(uuid4()) for _ in range(4)]))
        self.assertEqual(sum(lease is not None for lease in claims), 1)

    def test_crashed_request_expires_and_cannot_overwrite_new_answer(self):
        request = str(uuid4())
        with patch("finmodel_audit.jobs.utcnow", return_value=utcnow() - timedelta(minutes=20)):
            old, _ = self.store.begin_chat(self.job, request, "Какое значение?")
        new, _ = self.store.begin_chat(self.job, request, "Какое значение?")
        self.assertNotEqual(new, old)
        with self.assertRaises(ChatConflict):
            self.store.finish_chat(self.job, request, old, self.result)
        pair = self.store.finish_chat(self.job, request, new, self.result)
        self.assertEqual(self.store.chat_history(self.job), [pair])
