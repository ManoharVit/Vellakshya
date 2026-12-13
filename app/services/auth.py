"""
Authentication, Role-Based Access Control (RBAC), and Session Lifecycle Service.
Implements:
- User registration, login, logout, and token validation.
- Role permissions (Admin, Editor, Viewer).
- Document lifecycle (storage, retrieval, deletion, 404 enforcement).
- Session draft preservation against sudden expiry.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any, Optional

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.models.db import AuthAccount, AuthSession, SessionLocal, User

# Legacy document and draft stores.
_DOCUMENTS_DB: dict[str, dict[str, Any]] = {}
_DRAFTS_DB: dict[str, dict[str, Any]] = {}

SESSION_TTL_SECONDS = 3600


_password_hasher = PasswordHasher()


def bearer_token(authorization: str | None) -> str | None:
    scheme, _, credential = (authorization or "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return credential.strip() or None


def _user_id(email: str) -> str:
    return f"usr_{hashlib.sha256(email.encode('utf-8')).hexdigest()[:16]}"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def register_user(email: str, password: str, role: str = "viewer") -> dict[str, Any]:
    """Register a password-backed user in the managed identity registry."""
    email_clean = email.strip().lower()
    if not email_clean or len(email_clean) > 255:
        raise ValueError("Enter an email address of up to 255 characters.")
    if not password or len(password) > 1024:
        raise ValueError("Enter a password of up to 1024 characters.")
    user_id = _user_id(email_clean)
    with SessionLocal() as db:
        if db.scalar(select(User.id).where(User.email == email_clean)) is not None:
            raise ValueError("User with this email already exists.")
        db.add(
            User(
                id=user_id,
                email=email_clean,
                display_name=email_clean,
                hashed_password=_password_hasher.hash(password),
                salt="",
            )
        )
        try:
            db.flush()
            db.add(AuthAccount(user_id=user_id, role=role))
            db.commit()
        except IntegrityError as error:
            db.rollback()
            if db.scalar(select(User.id).where(User.email == email_clean)) is not None:
                raise ValueError("User with this email already exists.") from error
            raise
    return {"id": user_id, "email": email_clean, "role": role}


def login_user(email: str, password: str) -> dict[str, Any]:
    """Verify credentials and issue a database-backed session."""
    email_clean = email.strip().lower()
    if not email_clean or len(email_clean) > 255 or not password or len(password) > 1024:
        raise ValueError("Invalid email or password.")
    with SessionLocal() as db:
        row = db.execute(
            select(User.id, User.hashed_password, AuthAccount.role)
            .join(AuthAccount, AuthAccount.user_id == User.id)
            .where(User.email == email_clean)
        ).one_or_none()
    if row is None:
        raise ValueError("Invalid email or password.")
    user_id, password_hash, role = row
    try:
        _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError) as error:
        raise ValueError("Invalid email or password.") from error

    token = create_session_for_user(email_clean, role, user_id)
    return {
        "token": token,
        "user_id": user_id,
        "email": email_clean,
        "role": role,
        "expires_in": SESSION_TTL_SECONDS,
    }


def create_session_for_user(email: str, role: str = "editor", user_id: str | None = None) -> str:
    """Issue a session for an identity already verified by a trusted caller."""
    token = secrets.token_urlsafe(32)
    email_clean = email.strip().lower()
    now = int(time.time())
    with SessionLocal() as db:
        db.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
        db.add(
            AuthSession(
                token_hash=_token_hash(token),
                user_id=user_id or _user_id(email_clean),
                email=email_clean,
                role=role,
                expires_at=now + SESSION_TTL_SECONDS,
            )
        )
        db.commit()
    return token


def logout_user(token: str) -> bool:
    """Revoke the session for all application instances."""
    with SessionLocal() as db:
        revoked = db.execute(
            delete(AuthSession)
            .where(AuthSession.token_hash == _token_hash(token))
            .returning(AuthSession.token_hash)
        ).scalar_one_or_none()
        db.commit()
        return revoked is not None


def get_current_user_from_token(token: str | None) -> dict[str, Any] | None:
    """Read the active session without storing the bearer credential in the database."""
    if not token:
        return None
    with SessionLocal() as db:
        session = db.get(AuthSession, _token_hash(token))
        if session is None or session.expires_at <= int(time.time()):
            return None
        return {"user_id": session.user_id, "email": session.email, "role": session.role}


def verify_role_permission(role: str, action: str) -> bool:
    """
    Enforces Role-Based Access Control (RBAC):
    - Admin: All actions permitted.
    - Editor: View, upload, edit, annotate, convert, sign, download.
    - Viewer: View, render, and upload (cannot edit, annotate, sign, or download restricted content).
    """
    if role == "admin":
        return True
    if role == "editor":
        return action in ("view", "upload", "edit", "annotate", "convert", "sign", "download")
    if role == "viewer":
        return action in ("view", "render", "upload")
    return False


def store_document(doc_id: str, content: bytes, owner: str) -> dict[str, Any]:
    """
    Stores document in managed storage with versioning.
    """
    doc_record = {
        "doc_id": doc_id,
        "content": content,
        "owner": owner,
        "size_bytes": len(content),
        "created_at": time.time(),
        "is_deleted": False,
        "version": 1,
    }
    _DOCUMENTS_DB[doc_id] = doc_record
    return {"doc_id": doc_id, "size_bytes": len(content), "owner": owner, "version": 1}


def get_document_record(doc_id: str) -> Optional[dict[str, Any]]:
    """
    Retrieves document metadata record if not deleted.
    """
    doc_record = _DOCUMENTS_DB.get(doc_id)
    if not doc_record or doc_record.get("is_deleted"):
        return None
    return doc_record


def get_document(doc_id: str) -> Optional[bytes]:
    """
    Retrieves document content if not deleted.
    """
    doc_record = get_document_record(doc_id)
    if not doc_record:
        return None
    return doc_record["content"]


def update_document_content(
    doc_id: str,
    new_content: bytes,
    expected_version: int,
) -> dict[str, Any]:
    """
    Updates document content ensuring optimistic concurrency control (OCC).
    Rejects concurrent silent overwrites if expected_version != current version.
    """
    doc_record = get_document_record(doc_id)
    if not doc_record:
        raise KeyError("Document not found or has been deleted.")

    current_version = doc_record.get("version", 1)
    if expected_version != current_version:
        raise ValueError(
            f"Concurrent edit conflict detected. Base version {expected_version} does not match current version {current_version}."
        )

    doc_record["version"] = current_version + 1
    doc_record["content"] = new_content
    doc_record["size_bytes"] = len(new_content)
    doc_record["updated_at"] = time.time()
    return {
        "doc_id": doc_id,
        "new_version": doc_record["version"],
        "size_bytes": len(new_content),
    }


def delete_document(doc_id: str) -> bool:
    """
    Soft-deletes document, ensuring subsequent direct URLs return 404.
    """
    if doc_id in _DOCUMENTS_DB and not _DOCUMENTS_DB[doc_id].get("is_deleted"):
        _DOCUMENTS_DB[doc_id]["is_deleted"] = True
        _DOCUMENTS_DB[doc_id]["content"] = b""
        return True
    return False


def save_session_draft(
    session_id: str, draft_state: dict[str, Any], owner: Optional[str] = None
) -> None:
    """
    Saves work-in-progress edits to prevent data loss upon session expiry.
    Optionally binds the draft to an authenticated owner.
    """
    _DRAFTS_DB[session_id] = {
        "draft_state": draft_state,
        "owner": owner,
        "updated_at": time.time(),
    }


def recover_session_draft(
    session_id: str, requester: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """
    Restores uncommitted draft edits. Enforces ownership if draft is bound to a user.
    """
    record = _DRAFTS_DB.get(session_id)
    if not record:
        return None
    draft_owner = record.get("owner")
    if draft_owner and requester and draft_owner != requester and requester != "admin":
        raise PermissionError("Access denied: You do not own this session draft.")
    if draft_owner and not requester:
        raise PermissionError("Authentication required: This session draft is user-protected.")
    return record["draft_state"]
