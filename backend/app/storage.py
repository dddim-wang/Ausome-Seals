"""Private, durable request archive. No public history endpoints are exposed."""

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb


def timestamp():
    return datetime.now(timezone.utc)


class RecordStore:
    def __init__(self, database_url=None):
        self.database_url = database_url or os.getenv("DATABASE_URL", "").strip()

    def initialize(self):
        with self.connect() as db:
            # Serialize first-time schema creation across application workers.
            db.execute("SELECT pg_advisory_xact_lock(731204819)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS contact_inquiries (
                    id UUID PRIMARY KEY,
                    name TEXT NOT NULL,
                    company TEXT NOT NULL,
                    email TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed'))
                );
                CREATE TABLE IF NOT EXISTS chat_records (
                    id UUID PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    request_messages JSONB NOT NULL,
                    assistant_content TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed', 'interrupted'))
                );
                CREATE INDEX IF NOT EXISTS chat_conversation_time
                    ON chat_records(conversation_id, created_at);
                CREATE INDEX IF NOT EXISTS inquiry_time
                    ON contact_inquiries(created_at);
            """)

    @contextmanager
    def connect(self):
        if not self.database_url:
            raise psycopg.OperationalError("DATABASE_URL is required for PostgreSQL storage")
        with psycopg.connect(self.database_url, connect_timeout=10,
                             options="-c statement_timeout=15000 -c lock_timeout=10000") as db:
            yield db

    def save_inquiry(self, inquiry):
        record_id = str(uuid4())
        with self.connect() as db:
            db.execute(
                "INSERT INTO contact_inquiries "
                "(id, name, company, email, message, created_at, updated_at, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (record_id, inquiry["name"], inquiry["company"], inquiry["email"],
                 inquiry["message"], inquiry["created_at"], timestamp(), "pending"),
            )
        return record_id

    def finish_inquiry(self, record_id, status):
        with self.connect() as db:
            db.execute("UPDATE contact_inquiries SET status=%s, updated_at=%s WHERE id=%s",
                       (status, timestamp(), record_id))

    def start_chat(self, payload, model):
        record_id = str(uuid4())
        now = timestamp()
        messages = Jsonb([m.model_dump() for m in payload.messages])
        with self.connect() as db:
            db.execute(
                "INSERT INTO chat_records "
                "(id, conversation_id, request_messages, assistant_content, model, created_at, updated_at, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (record_id, payload.conversation_id, messages, "", model, now, now, "pending"),
            )
        return record_id

    def finish_chat(self, record_id, content, status):
        with self.connect() as db:
            db.execute(
                "UPDATE chat_records SET assistant_content=%s, status=%s, updated_at=%s WHERE id=%s",
                (content, status, timestamp(), record_id),
            )
