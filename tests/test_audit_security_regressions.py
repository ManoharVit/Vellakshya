"""Regression checks for shared auth state and public API boundaries."""

import json
import os
import subprocess
import sys

import fitz
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core import pdf_upload
from app.main import app
from app.models.db import AuthSession, User, create_db_engine, init_db
from app.services import auth, converter

client = TestClient(app)


def test_auth_session_survives_process_restart_and_supports_revocation(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'auth.db'}"
    engine = create_db_engine(database_url)
    init_db(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(auth, "SessionLocal", session_factory)
    email = "shared-account@example.test"
    password = "synthetic test password"
    registration = auth.register_user(email, password)

    def try_login_or_read(args):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import json
import sys
from app.services import auth

request = json.load(sys.stdin)
if "token" in request:
    response = auth.get_current_user_from_token(request["token"])
else:
    response = auth.login_user(request["email"], request["password"])
json.dump(response, sys.stdout)
""",
            ],
            input=json.dumps(args),
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
            env={**os.environ, "DATABASE_URL": database_url},
        )
        return json.loads(result.stdout.splitlines()[-1])

    session = try_login_or_read({"email": email, "password": password})
    token = session["token"]
    with session_factory() as db:
        user = db.get(User, registration["id"])
        assert user.hashed_password.startswith("$argon2id$")
        assert len(db.scalars(select(AuthSession)).all()) == 1
        assert db.get(AuthSession, token) is None

    assert try_login_or_read({"token": token})["email"] == email
    with session_factory.begin() as db:
        record = db.scalar(select(AuthSession))
        record.expires_at = 0
    assert try_login_or_read({"token": token}) is None

    renewed_token = try_login_or_read({"email": email, "password": password})["token"]
    assert auth.logout_user(renewed_token)
    assert try_login_or_read({"token": renewed_token}) is None
    engine.dispose()


def test_cors_preflight_accepts_only_configured_browser_origins():
    for origin, expected_status in [
        ("https://vellakshya-gcp.web.app", 200),
        ("https://unrelated.example.test", 400),
    ]:
        response = client.options(
            "/api/v2/documents",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization, X-Workspace-Session",
            },
        )
        assert response.status_code == expected_status
        assert response.headers.get("access-control-allow-origin") == (
            origin if expected_status == 200 else None
        )


def _one_page_pdf():
    with fitz.open() as pdf:
        pdf.new_page()
        return pdf.tobytes()


def test_pdf_upload_limit_is_shared_by_document_and_conversion_routes(monkeypatch):
    pdf = _one_page_pdf()
    limit = 1024 * 1024
    oversized_pdf = pdf.ljust(limit + 1, b" ")
    monkeypatch.setattr(pdf_upload, "MAX_UPLOAD_SIZE_BYTES", limit)
    for route in ("/api/v2/documents", "/api/convert/docx"):
        response = client.post(
            route,
            headers={"X-User-Id": "upload-limit-tester"},
            files={"file": ("example.pdf", oversized_pdf, "application/pdf")},
        )
        assert response.status_code == 413


def test_conversion_keeps_internal_failure_details_out_of_response(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic internal conversion detail")

    monkeypatch.setattr(converter, "pdf_to_docx", fail)
    response = client.post(
        "/api/convert/docx",
        files={"file": ("example.pdf", _one_page_pdf(), "application/pdf")},
    )
    assert response.status_code == 500
    assert response.json()["detail"] == "DOCX conversion failed."
    assert "synthetic internal conversion detail" in caplog.text
