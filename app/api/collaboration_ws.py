"""
WebSocket Collaboration & Real-Time Presence Router.
Implements Guidebook Milestone 4: Multi-user presence, synchronized comments,
real-time annotation overlays, and offline action replay.
"""

from __future__ import annotations

import secrets
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.identity import get_current_actor
from app.core.config import browser_origins, config
from app.models.db import Document, DocumentVersion, SessionLocal, get_db
from app.services import auth
from app.services.collaboration import (
    collaboration_manager,
    merge_concurrent_comments,
    sync_offline_actions,
)
from app.services.document_service import DocumentService, PermissionDeniedError
from app.services.storage import ObjectNotFoundError, storage_instance

router = APIRouter(tags=["Real-Time Collaboration & WebSockets"])


def _document_access(db: Session, doc_id: str, actor_id: str, role: str) -> Document:
    try:
        DocumentService.check_permission(db, doc_id, actor_id, required_role=role)
    except PermissionDeniedError as error:
        raise HTTPException(403, "Insufficient document permission.") from error

    doc = db.query(Document).filter_by(id=doc_id, status="active").first()
    if doc is None:
        raise HTTPException(404, "Document not found.")
    return doc


def _active_pdf(db: Session, doc: Document) -> bytes:
    version = (
        db.query(DocumentVersion)
        .filter_by(document_id=doc.id, version_no=doc.current_version)
        .first()
    )
    if version is None:
        raise HTTPException(404, "Document has no active version.")
    try:
        return storage_instance.get_object(version.object_key)
    except ObjectNotFoundError as error:
        raise HTTPException(404, "Stored document version not found.") from error


def _websocket_actor(token: str | None, doc_id: str, role: str) -> str | None:
    user = auth.get_current_user_from_token(token)
    if user is None:
        return None
    with SessionLocal() as db:
        _document_access(db, doc_id, user["user_id"], role)
    return user["user_id"]


class OfflineSyncRequest(BaseModel):
    actions: list[dict[str, Any]] = Field(
        ..., description="Ordered list of mutations executed while offline"
    )
    baseVersion: int = Field(1, ge=1, description="Base version before disconnect")


class MergeCommentsRequest(BaseModel):
    commentsUserA: list[dict[str, Any]] = Field(..., description="Comments authored by client A")
    commentsUserB: list[dict[str, Any]] = Field(..., description="Comments authored by client B")
    baseVersion: int = Field(1, ge=1)


@router.websocket("/ws/documents/{doc_id}")
async def websocket_document_collaboration(
    websocket: WebSocket,
    doc_id: str,
    token: Optional[str] = Query(None),
    user_id: Optional[str] = Query(None),
    name: Optional[str] = Query(None),
    color: Optional[str] = Query(None),
):
    """
    Real-time bi-directional WebSocket gateway for collaborative document viewing.
    Validates Origin header and authenticates participant session.
    """
    origin = websocket.headers.get("origin")
    if origin and origin not in browser_origins():
        await websocket.close(code=4003, reason="Forbidden Origin")
        return

    session_token = auth.bearer_token(websocket.headers.get("authorization")) or token
    local_demo = (
        not config.is_prod
        and not session_token
        and (doc_id == "workspace_default" or doc_id.startswith("local-demo:"))
    )
    if local_demo:
        assigned_user_id = user_id or f"user_{secrets.token_hex(4)}"
    else:
        try:
            authenticated_actor = await run_in_threadpool(
                _websocket_actor, session_token, doc_id, "viewer"
            )
        except HTTPException:
            await websocket.close(code=4003, reason="Forbidden Document")
            return
        if authenticated_actor is None:
            await websocket.close(code=4001, reason="Authentication required")
            return
        assigned_user_id = authenticated_actor

    await websocket.accept()
    assigned_name = name or f"Collaborator {assigned_user_id[-4:].upper()}"

    await collaboration_manager.join_room(
        doc_id=doc_id,
        websocket=websocket,
        user_id=assigned_user_id,
        display_name=assigned_name,
        color=color,
    )

    try:
        while True:
            data = await websocket.receive_json()
            if not isinstance(data, dict):
                await websocket.close(code=1008, reason="Invalid collaboration message")
                break
            if not local_demo:
                message_type = data.get("type")
                required_role = (
                    "reviewer"
                    if message_type == "comment"
                    else "editor"
                    if message_type == "annotation"
                    else "viewer"
                )
                try:
                    current_actor = await run_in_threadpool(
                        _websocket_actor, session_token, doc_id, required_role
                    )
                except HTTPException:
                    await websocket.close(code=4003, reason="Forbidden Document Operation")
                    break
                if not current_actor:
                    await websocket.close(code=4001, reason="Authentication required")
                    break
            await collaboration_manager.handle_client_message(doc_id, websocket, data)
    except WebSocketDisconnect:
        pass
    finally:
        await collaboration_manager.leave_room(doc_id, websocket)


@router.get("/api/v2/documents/{doc_id}/collaborators")
async def get_active_collaborators(
    doc_id: str,
    actor_id: str = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    """
    Returns live list of active users currently viewing and collaborating on the document.
    """
    await run_in_threadpool(_document_access, db, doc_id, actor_id, "viewer")
    active_users = collaboration_manager.get_active_users(doc_id)
    return {
        "document_id": doc_id,
        "count": len(active_users),
        "collaborators": active_users,
    }


@router.post("/api/v2/documents/{doc_id}/sync-offline")
def sync_offline_mutations(
    doc_id: str,
    sync_req: OfflineSyncRequest,
    actor_id: str = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    """
    Reconciles queued actions performed during temporary network disconnects or mobile sessions.
    """
    doc = _document_access(db, doc_id, actor_id, "editor")
    _, summary = sync_offline_actions(
        pdf_bytes=_active_pdf(db, doc),
        offline_actions_queue=sync_req.actions,
        current_version=doc.current_version,
    )

    return {
        "status": "reconciled",
        "document_id": doc_id,
        "summary": summary,
        "actions_processed": len(sync_req.actions),
    }


@router.post("/api/v2/documents/{doc_id}/merge-comments")
def merge_concurrent_user_comments(
    doc_id: str,
    merge_req: MergeCommentsRequest,
    actor_id: str = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    """
    Non-destructive merge of two diverging concurrent comment sets with deduplication.
    """
    doc = _document_access(db, doc_id, actor_id, "reviewer")
    _, summary = merge_concurrent_comments(
        pdf_bytes=_active_pdf(db, doc),
        comments_user_a=merge_req.commentsUserA,
        comments_user_b=merge_req.commentsUserB,
        base_version=merge_req.baseVersion,
    )

    return {
        "status": "merged",
        "document_id": doc_id,
        "summary": summary,
    }
