"""
Comprehensive Phase 3 Test Suite: Real-Time WebSocket Collaboration & Presence Synchronization.
Tests two-user live synchronization, room state snapshots, presence updates,
synchronized comments with bounding box geometry, annotation broadcasting,
multi-room isolation, ping/pong heartbeats, and offline action reconciliation.
"""

from __future__ import annotations

import fitz
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import auth

client = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def shared_client_lifespan():
    """Keep peer WebSockets on the same application event loop."""
    with client:
        yield


def create_sample_pdf(num_pages: int = 2) -> bytes:
    doc = fitz.open()
    for i in range(num_pages):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 100), f"Collab PDF - Page {i + 1}", fontsize=14)
    data = doc.tobytes()
    doc.close()
    return data


def test_two_user_realtime_presence_and_cursor():
    r"""
    Validates Guidebook Milestone 4: Two-user real-time collaboration test.
    User A and User B connect simultaneously to the same document room:
    - User A receives initial room snapshot.
    - User B joins -> User A receives user_joined notification.
    - User B sends presence update -> User A receives live page and cursor updates.
    - User B disconnects -> User A receives user_left notification.
    """
    room_id = "local-demo:doc-sync-alpha"

    with client.websocket_connect(f"/ws/documents/{room_id}?user_id=alice&name=Alice") as ws_alice:
        # 1. Alice connects and receives initial room snapshot
        state_alice = ws_alice.receive_json()
        assert state_alice["type"] == "room_state"
        assert state_alice["doc_id"] == room_id
        assert len(state_alice["users"]) == 1
        assert state_alice["users"][0]["user_id"] == "alice"

        with client.websocket_connect(f"/ws/documents/{room_id}?user_id=bob&name=Bob") as ws_bob:
            # 2. Bob connects and receives snapshot containing both Alice and Bob
            state_bob = ws_bob.receive_json()
            assert state_bob["type"] == "room_state"
            assert len(state_bob["users"]) == 2
            user_ids = {u["user_id"] for u in state_bob["users"]}
            assert user_ids == {"alice", "bob"}

            # 3. Alice receives user_joined notification for Bob
            join_event = ws_alice.receive_json()
            assert join_event["type"] == "user_joined"
            assert join_event["user"]["user_id"] == "bob"
            assert join_event["user"]["display_name"] == "Bob"
            assert "color" in join_event["user"]

            # 4. Bob moves to page 2 and moves mouse cursor
            ws_bob.send_json(
                {
                    "type": "presence",
                    "page_no": 2,
                    "cursor": {"x": 185.5, "y": 420.0},
                }
            )

            # 5. Alice receives presence_update event
            pres_event = ws_alice.receive_json()
            assert pres_event["type"] == "presence_update"
            assert pres_event["user_id"] == "bob"
            assert pres_event["page_no"] == 2
            assert pres_event["cursor"] == {"x": 185.5, "y": 420.0}

        # 6. Bob disconnects (exiting with block) -> Alice receives user_left
        leave_event = ws_alice.receive_json()
        assert leave_event["type"] == "user_left"
        assert leave_event["user_id"] == "bob"


def test_realtime_comment_and_annotation_broadcasting():
    r"""
    Validates synchronized comment and drawing annotation delivery across active peers.
    """
    room_id = "local-demo:doc-sync-annotations"

    with client.websocket_connect(f"/ws/documents/{room_id}?user_id=charlie&name=Charlie") as ws_c:
        ws_c.receive_json()  # room_state

        with client.websocket_connect(f"/ws/documents/{room_id}?user_id=diana&name=Diana") as ws_d:
            ws_d.receive_json()  # room_state
            ws_c.receive_json()  # user_joined Diana

            # 1. Charlie adds a contextual comment with bounding box
            ws_c.send_json(
                {
                    "type": "comment",
                    "page_no": 1,
                    "anchor": {"x": 72.0, "y": 140.0, "w": 200.0, "h": 50.0},
                    "body": "Header font weight requires WCAG 2.2 AA audit.",
                }
            )

            # Both peers receive the comment broadcast
            c_msg = ws_c.receive_json()
            d_msg = ws_d.receive_json()
            assert c_msg["type"] == "comment_added"
            assert d_msg["type"] == "comment_added"
            assert d_msg["comment"]["author_id"] == "charlie"
            assert d_msg["comment"]["page_no"] == 1
            assert d_msg["comment"]["anchor"] == {"x": 72.0, "y": 140.0, "w": 200.0, "h": 50.0}
            assert "WCAG 2.2" in d_msg["comment"]["body"]

            # 2. Diana broadcasts a drawing overlay (highlight)
            ws_d.send_json(
                {
                    "type": "annotation",
                    "page_no": 2,
                    "tool": "highlight",
                    "data": {"rect": [50, 100, 300, 130], "color": "#FACC15"},
                }
            )

            annot_c = ws_c.receive_json()
            annot_d = ws_d.receive_json()
            assert annot_c["type"] == "annotation_drawn"
            assert annot_d["type"] == "annotation_drawn"
            assert annot_c["user_id"] == "diana"
            assert annot_c["annotation"]["tool"] == "highlight"


def test_multi_room_isolation():
    r"""
    Validates multi-tenant / multi-document boundary isolation.
    Events in Room A MUST NEVER leak into Room B.
    """
    room_a = "local-demo:doc-isolated-A"
    room_b = "local-demo:doc-isolated-B"

    with client.websocket_connect(f"/ws/documents/{room_a}?user_id=userA&name=UserA") as ws_a:
        ws_a.receive_json()  # room_state A

        with client.websocket_connect(f"/ws/documents/{room_b}?user_id=userB&name=UserB") as ws_b:
            state_b = ws_b.receive_json()  # room_state B
            # Room B should only contain userB
            assert len(state_b["users"]) == 1
            assert state_b["users"][0]["user_id"] == "userB"

            # userA performs action in Room A
            ws_a.send_json(
                {
                    "type": "presence",
                    "page_no": 5,
                    "cursor": {"x": 50, "y": 50},
                }
            )

            # Send ping on userB to confirm no leaked messages in ws_b queue
            ws_b.send_json({"type": "ping"})
            pong = ws_b.receive_json()
            assert pong["type"] == "pong", "User B should only receive pong, not Room A events"


def test_websocket_heartbeat_ping_pong():
    r"""
    Validates keep-alive heartbeat ping/pong mechanism.
    """
    room_id = "local-demo:doc-heartbeat"
    with client.websocket_connect(f"/ws/documents/{room_id}?user_id=ping_user") as ws:
        ws.receive_json()  # room_state
        ws.send_json({"type": "ping"})
        res = ws.receive_json()
        assert res["type"] == "pong"
        assert "timestamp" in res


def test_active_collaborators_rest_endpoint():
    """Authenticated document members can see active collaborators."""
    owner_token = auth.create_session_for_user("roster@example.test", user_id="roster_owner")
    headers = {"Authorization": f"Bearer {owner_token}"}
    created = client.post(
        "/api/v2/documents",
        headers=headers,
        files={"file": ("test.pdf", create_sample_pdf(), "application/pdf")},
    )
    assert created.status_code == 201, created.text
    doc_id = created.json()["document"]["id"]
    roster_url = f"/api/v2/documents/{doc_id}/collaborators"
    assert client.get(roster_url, headers=headers).json()["count"] == 0

    with client.websocket_connect(
        f"/ws/documents/{doc_id}?name=Emma", headers=headers
    ) as websocket:
        assert websocket.receive_json()["type"] == "room_state"
        roster = client.get(roster_url, headers=headers)
        assert roster.status_code == 200
        assert roster.json()["count"] == 1
        assert roster.json()["collaborators"][0]["user_id"] == "roster_owner"
        assert roster.json()["collaborators"][0]["display_name"] == "Emma"

    assert client.get(roster_url, headers=headers).json()["count"] == 0


def test_managed_collaboration_requires_document_permissions(monkeypatch):
    """Only document members can join a managed room and actions require their own roles."""
    from starlette.websockets import WebSocketDisconnect

    owner_headers = {"X-User-Id": "perm_owner_collab"}
    viewer_id = "perm_viewer_collab"
    view_token = auth.create_session_for_user("viewer@example.test", user_id=viewer_id)
    outsider_token = auth.create_session_for_user("outsider@example.test")
    created = client.post(
        "/api/v2/documents",
        headers=owner_headers,
        files={"file": ("test.pdf", create_sample_pdf(), "application/pdf")},
    )
    assert created.status_code == 201
    doc_id = created.json()["document"]["id"]
    base_url = f"/api/v2/documents/{doc_id}"
    assert (
        client.post(
            f"{base_url}/share",
            headers=owner_headers,
            json={"user_id": viewer_id, "role": "viewer"},
        ).status_code
        == 200
    )
    monkeypatch.setenv("ENVIRONMENT", "production")

    viewer_headers = {"Authorization": f"Bearer {view_token}"}
    outsider_headers = {"Authorization": f"Bearer {outsider_token}"}
    assert client.get(f"{base_url}/collaborators").status_code == 401
    assert client.get(f"{base_url}/collaborators", headers=outsider_headers).status_code == 403
    assert client.get(f"{base_url}/collaborators", headers=viewer_headers).status_code == 200

    requests = {
        "sync-offline": {"actions": []},
        "merge-comments": {"commentsUserA": [], "commentsUserB": []},
    }
    for route, body in requests.items():
        assert client.post(f"{base_url}/{route}", json=body).status_code == 401
        assert (
            client.post(f"{base_url}/{route}", json=body, headers=outsider_headers).status_code
            == 403
        )
        assert (
            client.post(f"{base_url}/{route}", json=body, headers=viewer_headers).status_code == 403
        )

    with pytest.raises(WebSocketDisconnect) as rejected:
        with client.websocket_connect(f"/ws/documents/{doc_id}", headers=outsider_headers):
            pytest.fail("An unrelated user joined the room")
    assert rejected.value.code == 4003

    with client.websocket_connect(f"/ws/documents/{doc_id}", headers=viewer_headers) as ws:
        assert ws.receive_json()["type"] == "room_state"
        ws.send_json({"type": "annotation"})
        with pytest.raises(WebSocketDisconnect) as rejected_action:
            ws.receive_json()
        assert rejected_action.value.code == 4003


def test_offline_reconciliation_and_comment_merge_endpoints():
    r"""
    Validates offline sync replay and concurrent comment merging endpoints.
    """
    pdf_bytes = create_sample_pdf(num_pages=3)
    headers = {"X-User-Id": "collab_owner"}

    # 1. Create document
    create_res = client.post(
        "/api/v2/documents",
        headers=headers,
        data={"title": "Reconciliation Test"},
        files={"file": ("sync.pdf", pdf_bytes, "application/pdf")},
    )
    assert create_res.status_code == 201
    doc_id = create_res.json()["document"]["id"]

    # 2. Test offline sync replay
    offline_actions = [
        {
            "type": "add_comment",
            "page": 1,
            "text": "Offline annotation notes",
            "author": "Field Worker",
        },
        {"type": "rotate_page", "page": 2, "angle": 90},
        {"type": "highlight", "page": 1, "text": "Collab"},
    ]
    sync_res = client.post(
        f"/api/v2/documents/{doc_id}/sync-offline",
        headers=headers,
        json={"actions": offline_actions, "baseVersion": 1},
    )
    assert sync_res.status_code == 200
    sync_data = sync_res.json()
    assert sync_data["status"] == "reconciled"
    assert sync_data["actions_processed"] == 3
    assert sync_data["summary"]["status"] == "SYNCED"

    # 3. Test concurrent comment set merge
    comments_a = [
        {
            "id": "c1",
            "user": "Alice",
            "page": 1,
            "text": "Review title",
            "rect": [72, 72, 100, 100],
        },
        {"id": "c2", "user": "Alice", "page": 2, "text": "Check table", "rect": [72, 72, 100, 100]},
    ]
    comments_b = [
        {
            "id": "c2",
            "user": "Alice",
            "page": 2,
            "text": "Check table",
            "rect": [72, 72, 100, 100],
        },  # Duplicate
        {
            "id": "c3",
            "user": "Bob",
            "page": 1,
            "text": "Approve figure",
            "rect": [72, 72, 100, 100],
        },
    ]
    merge_res = client.post(
        f"/api/v2/documents/{doc_id}/merge-comments",
        headers=headers,
        json={"commentsUserA": comments_a, "commentsUserB": comments_b, "baseVersion": 1},
    )
    assert merge_res.status_code == 200
    merge_data = merge_res.json()
    assert merge_data["status"] == "merged"
    summary = merge_data["summary"]
    assert summary["total_comments_applied"] == 3  # c1, c2, c3 (duplicate c2 suppressed)
    assert summary["duplicates_suppressed"] == 1
