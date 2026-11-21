from __future__ import annotations

import threading
import time

import anyio
import pymupdf
from fastapi.testclient import TestClient

from app.ai import workspace_documents as workspace
from app.main import app

PATH = "/api/ai/workspace-documents"
OWNER = {"X-Workspace-Session": "1" * 64}
OTHER = {"X-Workspace-Session": "2" * 64}


def make_pdf(*lines: str) -> bytes:
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 90 + i * 30), line)
        return pdf.tobytes()


def upload(client: TestClient, data: bytes, headers=OWNER) -> str:
    result = client.post(
        PATH, headers=headers, files={"file": ("sample.pdf", data, "application/pdf")}
    )
    assert result.status_code == 202, result.text
    return result.json()["id"]


def wait_for_stage(client: TestClient, document_id: str, flag: str) -> dict:
    for _ in range(200):
        result = client.get(f"{PATH}/{document_id}", headers=OWNER)
        assert result.status_code == 200
        data = result.json()
        if data[flag]:
            return data
        assert data["stage"] not in {"processing_failed", "invalid_pdf", "summary_failed"}, data
        time.sleep(0.05)
    raise AssertionError(f"{flag} did not become ready")


def ask(client: TestClient, document_id: str, question: str):
    return client.post(f"{PATH}/{document_id}/ask", headers=OWNER, json={"question": question})


def test_upload_processes_once_and_chat_is_ready_before_summary(monkeypatch) -> None:
    counts: list[str] = []
    release = threading.Event()

    async def run_local(fn, *args, **kwargs):
        if fn is workspace._write_summary:
            assert await anyio.to_thread.run_sync(release.wait, 6)
        if fn is workspace.prepare_pdf:
            counts.append("parsed")
        return await anyio.to_thread.run_sync(fn, *args)

    monkeypatch.setattr(workspace.to_process, "run_sync", run_local)
    data = make_pdf(
        "The reservation limit is four hours per session.", "Approved budget: 47 credits."
    )
    with TestClient(app) as client:
        try:
            first = upload(client, data)
            assert upload(client, data) == first
            state = wait_for_stage(client, first, "chat_ready")
            assert not state["summary_ready"]
            assert client.post(f"{PATH}/{first}/report", headers=OWNER).status_code == 409
            first_answer = ask(client, first, "What is the reservation limit?")
            next_answer = ask(client, first, "What is the approved budget?")
            assert "four hours" in first_answer.json()["answer"]
            assert "47 credits" in next_answer.json()["answer"]
            assert next_answer.json()["citations"][0]["page"] == 1
            assert counts == ["parsed"]

            other = upload(client, make_pdf("The deposit is refundable."))
            assert other != first
            wait_for_stage(client, other, "chat_ready")
            response = ask(client, other, "What is the reservation limit?")
            assert response.json()["citations"] == []
            assert client.get(f"{PATH}/{first}", headers=OTHER).status_code == 404
            assert client.delete(f"{PATH}/{first}", headers=OTHER).status_code == 204
            assert client.get(f"{PATH}/{first}", headers=OWNER).status_code == 200
        finally:
            release.set()

        wait_for_stage(client, first, "summary_ready")
        report = client.post(f"{PATH}/{first}/report", headers=OWNER)
        assert report.status_code == 200
        overview = ask(client, first, "Summarize this document")
        assert overview.status_code == 200 and overview.json()["citations"]
        invalid = client.post(f"{PATH}/{first}/report", headers=OWNER, data={"page_range": "2"})
        assert invalid.status_code == 422
        assert client.delete(f"{PATH}/{first}", headers=OWNER).status_code == 204
        assert client.get(f"{PATH}/{first}", headers=OWNER).status_code == 404
        client.delete(f"{PATH}/{other}", headers=OWNER)


def test_worker_lease_recovery_and_delete_fence() -> None:
    data = make_pdf("The policy version is current.")
    with TestClient(app) as client:
        owner = workspace._owner(OWNER["X-Workspace-Session"])
        # Use a separate row already marked as recently claimed so the active worker leaves it alone.
        document_id = "f" * 64
        row = workspace.WorkspaceDocument(
            id=document_id,
            session_hash=owner,
            stage="indexing",
            expires_at=time.time() + 60,
            lease_until=time.time() + 60,
            lease="previous",
            pdf_data=data,
        )
        with workspace.SessionLocal() as db:
            db.add(row)
            db.commit()
        assert client.get(f"{PATH}/{document_id}", headers=OWNER).json()["stage"] == "indexing"
        assert client.delete(f"{PATH}/{document_id}", headers=OWNER).status_code == 204
        workspace._finish(document_id, "previous", "indexed", evidence="stale result")
        assert client.get(f"{PATH}/{document_id}", headers=OWNER).status_code == 404


def test_an_expired_worker_lease_can_be_claimed_by_another_worker() -> None:
    data = make_pdf("The retention period is 14 months.")
    document_id = "e" * 64
    with workspace.SessionLocal() as db:
        db.add(
            workspace.WorkspaceDocument(
                id=document_id,
                session_hash=workspace._owner(OWNER["X-Workspace-Session"]),
                stage="indexing",
                expires_at=time.time() + 60,
                lease_until=time.time() - 5,
                lease="expired-lease",
                pdf_data=data,
            )
        )
        db.commit()
    recovered = workspace._claim("indexing")
    assert recovered is not None
    doc_id, stage, lease, payload = recovered
    assert (doc_id, stage, payload) == (document_id, "indexing", data)
    assert lease != "expired-lease"
    workspace._finish(doc_id, "expired-lease", "indexed", evidence="stale")
    assert (
        workspace._lookup(doc_id, workspace._owner(OWNER["X-Workspace-Session"])).stage
        == "indexing"
    )
    with TestClient(app) as client:
        assert client.delete(f"{PATH}/{doc_id}", headers=OWNER).status_code == 204
