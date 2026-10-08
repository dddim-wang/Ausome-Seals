import asyncio
import os
import sys
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["AI_PROVIDER"] = "stub"
os.environ["RAG_ENABLED"] = "false"
os.environ["RATELIMIT_ENABLED"] = "false"

from app import create_app
from app.models import ChatRequest
from app.retention import retention_loop
from app.storage import RecordStore, CLEANUP_BATCH_SIZE


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.store = RecordStore("postgresql://unused")
        self.connect = patch.object(self.store, "connect").start()
        self.addCleanup(patch.stopall)
        self.db = self.connect.return_value.__enter__.return_value
        self.now = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)

    def configure(self, batch_counts):
        self.queries = []
        counts = iter(batch_counts)

        def execute(query, params=None):
            sql = query if isinstance(query, str) else query.as_string()
            self.queries.append((sql, params))
            cursor = MagicMock()
            if "pg_try_advisory_lock" in sql:
                cursor.fetchone.return_value = (True,)
            elif "CURRENT_TIMESTAMP" in sql:
                cursor.fetchone.return_value = (self.now,)
            elif "DELETE" in sql:
                cursor.rowcount = next(counts)
            return cursor

        self.db.execute.side_effect = execute

    def test_separate_cutoffs_and_vacuum_only_changed_tables(self):
        self.configure([2, 0])
        self.assertEqual(self.store.cleanup_expired(), {"chat_records": 2, "contact_inquiries": 0})
        deletes = [(sql, params) for sql, params in self.queries if "DELETE" in sql]
        self.assertEqual(deletes[0][1], (self.now - timedelta(days=180), CLEANUP_BATCH_SIZE))
        self.assertEqual(deletes[1][1], (self.now - timedelta(days=60), CLEANUP_BATCH_SIZE))
        for sql, _ in deletes:
            self.assertIn("created_at < %s", sql)
        self.assertEqual([sql for sql, _ in self.queries if "VACUUM" in sql], ['VACUUM "chat_records"'])
        self.connect.assert_called_once_with(autocommit=True)

    def test_another_worker_holds_lock_so_cleanup_skips(self):
        self.db.execute.return_value.fetchone.return_value = (False,)
        self.assertEqual(self.store.cleanup_expired(), {"chat_records": 0, "contact_inquiries": 0})
        self.assertEqual(self.db.execute.call_count, 1)

    def test_deletes_backlog_in_batches(self):
        self.configure([CLEANUP_BATCH_SIZE, 3, 1])
        self.assertEqual(self.store.cleanup_expired(),
                         {"chat_records": CLEANUP_BATCH_SIZE + 3, "contact_inquiries": 1})

    def test_batch_limit_bounds_each_run(self):
        self.configure([CLEANUP_BATCH_SIZE, CLEANUP_BATCH_SIZE, 0])
        with patch("app.storage.CLEANUP_MAX_BATCHES", 2):
            counts = self.store.cleanup_expired()
        self.assertEqual(counts["chat_records"], 2 * CLEANUP_BATCH_SIZE)

    def test_vacuum_failure_does_not_skip_inquiry_cleanup(self):
        self.configure([1, 1])
        execute = self.db.execute.side_effect

        def vacuum_fails(query, params=None):
            if not isinstance(query, str) and "VACUUM" in query.as_string():
                raise psycopg.OperationalError("offline")
            return execute(query, params)

        self.db.execute.side_effect = vacuum_fails
        with self.assertLogs("app.storage", level="WARNING"):
            counts = self.store.cleanup_expired()
        self.assertEqual(counts, {"chat_records": 1, "contact_inquiries": 1})

    def test_application_starts_cleanup_and_shuts_down_promptly(self):
        records = MagicMock(spec=RecordStore)
        called = threading.Event()
        records.cleanup_expired.side_effect = called.set
        with TestClient(create_app(records=records)):
            self.assertTrue(called.wait(timeout=3))
        records.initialize.assert_called_once()
        records.cleanup_expired.assert_called_once()


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_runs_again_after_interval_and_stops(self):
        stop = asyncio.Event()
        count = 0

        async def run(_):
            nonlocal count
            count += 1
            if count == 2:
                stop.set()

        with patch("app.retention.run_in_threadpool", side_effect=run):
            await asyncio.wait_for(retention_loop(MagicMock(), stop, interval=0.001), timeout=2)
        self.assertEqual(count, 2)

    async def test_failure_is_retried_at_next_interval(self):
        stop = asyncio.Event()
        count = 0

        async def run(_):
            nonlocal count
            count += 1
            if count == 1:
                raise psycopg.OperationalError("private connection detail")
            stop.set()

        with patch("app.retention.run_in_threadpool", side_effect=run):
            with self.assertLogs("app.retention", level="ERROR") as logs:
                await asyncio.wait_for(retention_loop(MagicMock(), stop, interval=0.001), timeout=2)
        self.assertEqual(count, 2)
        self.assertNotIn("private connection detail", "".join(logs.output))

    async def test_stopped_scheduler_does_not_start_cleanup(self):
        stop = asyncio.Event()
        stop.set()
        with patch("app.retention.run_in_threadpool", new_callable=AsyncMock) as run:
            await retention_loop(MagicMock(), stop)
        run.assert_not_called()


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL to a dedicated PostgreSQL test database")
class PostgresRetentionTests(unittest.TestCase):
    def setUp(self):
        self.schema = "retention_test_" + uuid4().hex
        self.admin = RecordStore(os.environ["TEST_DATABASE_URL"])
        with self.admin.connect() as db:
            db.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(self.schema)))
        self.addCleanup(self.drop_schema)
        schema = self.schema

        class IsolatedStore(RecordStore):
            @contextmanager
            def connect(self, *, autocommit=False):
                with super().connect(autocommit=autocommit) as db:
                    db.execute(psycopg.sql.SQL("SET search_path TO {}").format(psycopg.sql.Identifier(schema)))
                    yield db

        self.store = IsolatedStore(os.environ["TEST_DATABASE_URL"])
        self.store.initialize()

    def drop_schema(self):
        with self.admin.connect() as db:
            db.execute(psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(psycopg.sql.Identifier(self.schema)))

    def test_expired_records_removed_recent_records_preserved(self):
        with self.store.connect() as db:
            now = db.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
        expected = {}
        for table, days in (("chat_records", 180), ("contact_inquiries", 60)):
            ids = []
            for age in (days + 1, days - 1):
                if table == "chat_records":
                    record_id = self.store.start_chat(ChatRequest(messages=[{"role": "user", "content": "hello"}]), "test")
                else:
                    record_id = self.store.save_inquiry({"name": "test", "company": "", "email": "a@example.com",
                                                         "message": "quote", "created_at": now})
                with self.store.connect() as db:
                    db.execute(psycopg.sql.SQL("UPDATE {} SET created_at=%s WHERE id=%s").format(
                        psycopg.sql.Identifier(table)), (now - timedelta(days=age), record_id))
                ids.append(record_id)
            expected[table] = ids[1]
        self.assertEqual(self.store.cleanup_expired(), {"chat_records": 1, "contact_inquiries": 1})
        for table, record_id in expected.items():
            with self.store.connect() as db:
                rows = db.execute(psycopg.sql.SQL("SELECT id FROM {}").format(psycopg.sql.Identifier(table))).fetchall()
            self.assertEqual([str(row[0]) for row in rows], [record_id])
        self.assertEqual(self.store.cleanup_expired(), {"chat_records": 0, "contact_inquiries": 0})
