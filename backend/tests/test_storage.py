import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import anyio
import psycopg
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["AI_PROVIDER"] = "stub"
os.environ["RATELIMIT_ENABLED"] = "false"
os.environ["RAG_ENABLED"] = "false"

from app import create_app
from app.ai.providers import AIProviderError
from app.storage import RecordStore
from app.models import ChatRequest


class ArchiveApiTests(unittest.TestCase):
    def setUp(self):
        self.records = MagicMock(spec=RecordStore)
        self.records.save_inquiry.return_value = "inquiry-id"
        self.records.start_chat.return_value = "chat-id"
        self.app = create_app(records=self.records)
        limit_patch = patch.object(self.app.state.limiter, "enabled", False)
        limit_patch.start()
        self.addCleanup(limit_patch.stop)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.payload = {"messages": [{"role": "user", "content": "你好"}]}
        self.inquiry = {"name": "客户", "email": "test@example.com", "message": "报价"}

    @patch("app.api.contact.send_contact_email")
    def test_contact_saved_before_sending_and_marked_sent(self, send):
        send.side_effect = lambda _: self.records.save_inquiry.assert_called_once()
        self.assertEqual(self.client.post("/api/contact", json=self.inquiry).status_code, 201)
        self.records.finish_inquiry.assert_called_once_with("inquiry-id", "sent")
        self.records.initialize.assert_called_once()

    @patch("app.api.contact.send_contact_email", side_effect=RuntimeError("offline"))
    def test_email_failure_retains_inquiry(self, send):
        self.assertEqual(self.client.post("/api/contact", json=self.inquiry).status_code, 503)
        self.records.save_inquiry.assert_called_once()
        self.records.finish_inquiry.assert_called_once_with("inquiry-id", "failed")

    @patch("app.api.contact.send_contact_email")
    def test_storage_failure_prevents_email(self, send):
        self.records.save_inquiry.side_effect = psycopg.OperationalError("secret connection detail")
        response = self.client.post("/api/contact", json=self.inquiry)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("secret", response.text)
        send.assert_not_called()

    def test_honeypot_not_archived(self):
        self.client.post("/api/contact", json={**self.inquiry, "website": "spam"})
        self.records.save_inquiry.assert_not_called()

    def test_chat_reply_is_archived(self):
        response = self.client.post("/api/chat", json=self.payload)
        self.assertEqual(response.status_code, 200)
        self.records.finish_chat.assert_called_once_with(
            "chat-id", response.json()["message"]["content"], "completed")

    def test_provider_failure_archived(self):
        with patch.object(self.app.state.ai_service, "chat", side_effect=AIProviderError("offline")):
            response = self.client.post("/api/chat", json=self.payload)
        self.assertEqual(response.status_code, 503)
        self.records.finish_chat.assert_called_once_with("chat-id", "", "failed")

    def test_stream_archives_exact_reply(self):
        response = self.client.post("/api/chat/stream", json=self.payload)
        parts = [json.loads(block.split("data: ")[1])["content"]
                 for block in response.text.split("\n\n") if block.startswith("event: delta")]
        self.records.finish_chat.assert_called_once_with("chat-id", "".join(parts), "completed")
        self.assertIn("event: done", response.text)

    def test_stream_failure_retains_partial_reply(self):
        def chunks(_):
            yield "partial"
            raise AIProviderError("offline")
        with patch.object(self.app.state.ai_service.provider, "stream", side_effect=chunks):
            response = self.client.post("/api/chat/stream", json=self.payload)
        self.records.finish_chat.assert_called_once_with("chat-id", "partial", "failed")
        self.assertIn("event: error", response.text)
        self.assertNotIn("event: done", response.text)

    def test_stream_save_failure_does_not_report_done(self):
        self.records.finish_chat.side_effect = psycopg.OperationalError("offline")
        response = self.client.post("/api/chat/stream", json=self.payload)
        self.assertIn("event: error", response.text)
        self.assertNotIn("event: done", response.text)

    def test_disconnect_archives_partial_reply(self):
        from app.api.chat import chat_stream
        request = MagicMock()
        request.app = self.app
        response = chat_stream.__wrapped__(request, ChatRequest(**self.payload))

        async def disconnect():
            iterator = response.body_iterator
            await anext(iterator)  # meta
            delta = await anext(iterator)
            await iterator.aclose()
            return json.loads(delta.split("data: ")[1])["content"]

        content = anyio.run(disconnect)
        self.records.finish_chat.assert_called_once_with("chat-id", content, "interrupted")


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL to a dedicated PostgreSQL test database")
class PostgresIntegrationTests(unittest.TestCase):
    def test_roundtrip_and_reconnect(self):
        store = RecordStore(os.environ["TEST_DATABASE_URL"])
        store.initialize()
        store.initialize()
        ids = []
        try:
            inquiry_id = store.save_inquiry({"name": "O'Brien 客户", "company": "", "email": "a@example.com",
                                             "message": "报价", "created_at": "2026-10-08T00:00:00Z"})
            ids.append(inquiry_id)
            store.finish_inquiry(inquiry_id, "sent")
            payload = ChatRequest(conversation_id=str(uuid4()), messages=[{"role": "user", "content": "你好"}])
            chat_id = store.start_chat(payload, "test")
            ids.append(chat_id)
            store.finish_chat(chat_id, "你好！", "completed")
            reopened = RecordStore(os.environ["TEST_DATABASE_URL"])
            with reopened.connect() as db:
                row = db.execute("SELECT name, status FROM contact_inquiries WHERE id=%s", (inquiry_id,)).fetchone()
                self.assertEqual(row, ("O'Brien 客户", "sent"))
                row = db.execute("SELECT request_messages, assistant_content, status FROM chat_records WHERE id=%s", (chat_id,)).fetchone()
                self.assertEqual(row, ([{"role": "user", "content": "你好"}], "你好！", "completed"))
        finally:
            with store.connect() as db:
                for record_id in ids:
                    db.execute("DELETE FROM chat_records WHERE id=%s", (record_id,))
                    db.execute("DELETE FROM contact_inquiries WHERE id=%s", (record_id,))
