"""Schema migration and request-path regression checks for AI storage."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session

from app.ai.embeddings import get_embedding_with_metadata
from app.ai.models import DocumentChunk
from app.ai.storage import AIDocument, delete_ai_document, init_ai_tables, store_document_and_chunks
from app.models.db import SessionLocal


@pytest.fixture
def legacy_database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(
            text("""
            CREATE TABLE ai_documents (
                id VARCHAR(64) PRIMARY KEY,
                owner_id VARCHAR(64) NOT NULL,
                filename VARCHAR(255) NOT NULL,
                sha256 VARCHAR(64) NOT NULL,
                embedding_model VARCHAR(64) NOT NULL,
                embedding_dim INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL
            )
        """)
        )
        connection.execute(
            text("""
            INSERT INTO ai_documents VALUES (
                'legacy', 'owner', 'legacy.pdf', 'original-sha',
                'local-deterministic-hash-v1', 768, '2026-01-01 00:00:00'
            )
        """)
        )
    try:
        yield engine
    finally:
        engine.dispose()


def test_legacy_privacy_column_migration_preserves_rows_and_is_idempotent(legacy_database):
    alterations = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("ALTER TABLE"):
            alterations.append(statement)

    event.listen(legacy_database, "before_cursor_execute", record)
    try:
        with Session(legacy_database) as db:
            init_ai_tables(db)
            init_ai_tables(db)
            document = db.get(AIDocument, "legacy")
            assert document.sha256 == "original-sha"
            assert document.allow_external_ai is False
        assert len(alterations) == 1
    finally:
        event.remove(legacy_database, "before_cursor_execute", record)


def test_required_schema_migration_failure_is_not_hidden(legacy_database):
    def deny_alter(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("ALTER TABLE"):
            raise RuntimeError("migration denied")

    event.listen(legacy_database, "before_cursor_execute", deny_alter)
    try:
        with Session(legacy_database) as db, pytest.raises(RuntimeError, match="migration denied"):
            init_ai_tables(db)
    finally:
        event.remove(legacy_database, "before_cursor_execute", deny_alter)


def test_ingestion_does_not_change_schema_while_another_transaction_reads():
    with SessionLocal() as db:
        init_ai_tables(db)
        engine = db.get_bind()
    document_id = "schema-test-" + uuid.uuid4().hex
    chunk = DocumentChunk(
        id=document_id + "-chunk",
        document_id=document_id,
        page=1,
        rects=[],
        page_w=612,
        page_h=792,
        content="The approved budget is 713 credits.",
    )
    embedding = get_embedding_with_metadata(chunk.content)
    schema_statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("CREATE ", "ALTER ", "DROP ")):
            schema_statements.append(statement)

    try:
        with engine.connect() as reader:
            reader.execute(select(AIDocument.id).limit(1))
            event.listen(engine, "before_cursor_execute", record)
            try:
                with SessionLocal() as writer:
                    store_document_and_chunks(
                        writer,
                        document_id,
                        "schema-test-owner",
                        "test.pdf",
                        "test-sha",
                        embedding.model_name,
                        embedding.dimension,
                        [chunk],
                        [embedding.vector],
                    )
                assert schema_statements == []
            finally:
                event.remove(engine, "before_cursor_execute", record)
    finally:
        with SessionLocal() as db:
            delete_ai_document(db, document_id)
