from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api as api_module
import app.cuenta as cuenta
import app.database as database
from app.auth import CurrentUser, get_current_user
from app.recording_service import Recording
from fakes import Query, Storage

ME, ANA, LEO = (str(uuid4()) for _ in range(3))
ALONE, SHARED, OTHERS = (str(uuid4()) for _ in range(3))
LATER = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
BEFORE = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
client = TestClient(api_module.app)


def doc(i, owner, workspace, audio=None, video=None):
    return {
        "id": i, "owner_id": owner, "workspace_id": workspace,
        "audio_path": audio, "video_path": video,
    }


def member(workspace, user, role):
    return {"workspace_id": workspace, "user_id": user, "role": role}


def call(i, status, expires_at):
    return {"doc_id": i, "status": status, "expires_at": expires_at}


@pytest.fixture
def db(monkeypatch):
    tables = {
        "profiles": [{"id": ME, "username": "Yo"}, {"id": ANA, "username": "Ana"}],
        "workspaces": [
            {"id": ALONE, "name": "Solo", "created_by": ME},
            {"id": OTHERS, "name": "De Ana", "created_by": ANA},
        ],
        "workspace_members": [
            member(ALONE, ME, "owner"), member(OTHERS, ANA, "owner"), member(OTHERS, ME, "viewer"),
        ],
        "Docs": [
            doc(1, ME, ALONE, "mia.mp3", "mia.mp4"),
            doc(2, ME, None, "privada.mp3"),
            doc(3, ME, OTHERS, "equipo.mp3"),
            doc(4, ANA, OTHERS, "ana.mp3"),
            doc(5, LEO, ALONE, "leo.mp3"),
        ],
        "calls": [call(1, "en_vivo", BEFORE), call(2, "terminada", LATER)],
        "call_requests": [{"id": 1, "user_id": ME}, {"id": 2, "user_id": ANA}],
    }
    storage = Storage({
        ("meeting-audios", "mia.mp3"), ("meeting-videos", "mia.mp4"),
        ("meeting-audios", "privada.mp3"), ("meeting-audios", "equipo.mp3"),
        ("meeting-audios", "ana.mp3"), ("meeting-audios", "leo.mp3"),
        ("meeting-audios", "livekit/1/intento.mp3"), ("meeting-audios", "livekit/11/otra.mp3"),
        ("avatars", f"{ME}/avatar"), ("avatars", f"{ANA}/avatar"),
    })
    deleted = []
    fake = SimpleNamespace(
        table=lambda name: Query(tables, name),
        storage=storage,
        auth=SimpleNamespace(admin=SimpleNamespace(delete_user=deleted.append)),
    )
    monkeypatch.setattr(cuenta, "supabase", fake)
    monkeypatch.setattr(database, "supabase", fake)
    monkeypatch.setattr(database, "PAGE_SIZE", 2)
    login(ME)
    yield SimpleNamespace(tables=tables, storage=storage, deleted=deleted)
    api_module.app.dependency_overrides.clear()


def login(user_id):
    api_module.app.dependency_overrides[get_current_user] = lambda: CurrentUser(user_id, None)


def remove(username="Yo"):
    return client.post("/mi-cuenta/eliminar", json={"username": username})


def share(db):
    db.tables["workspaces"].append({"id": SHARED, "name": "Equipo", "created_by": ME})
    db.tables["workspace_members"] += [member(SHARED, ME, "owner"), member(SHARED, LEO, "viewer")]


def test_needs_session(db):
    api_module.app.dependency_overrides.clear()
    assert remove().status_code == 401
    assert client.get("/mi-cuenta/eliminacion").status_code == 401
    path = f"/workspaces/{ALONE}/transferir"
    assert client.post(path, json={"usuario_id": ANA}).status_code == 401


def test_deletes_only_what_is_mine(db):
    assert client.get("/mi-cuenta/eliminacion").json() == {
        "workspaces_compartidos": [], "llamadas_abiertas": 0, "workspaces": 1,
        "reuniones_borradas": 2, "reuniones_traspasadas": 1,
    }
    assert remove(" Yo ").status_code == 200
    docs = {d["id"]: (d["owner_id"], d["workspace_id"]) for d in db.tables["Docs"]}
    assert docs == {3: (ANA, OTHERS), 4: (ANA, OTHERS), 5: (LEO, None)}
    assert [w["id"] for w in db.tables["workspaces"]] == [OTHERS]
    assert [r["user_id"] for r in db.tables["call_requests"]] == [ANA]
    assert db.storage.files == {
        ("meeting-audios", "equipo.mp3"), ("meeting-audios", "ana.mp3"),
        ("meeting-audios", "leo.mp3"), ("meeting-audios", "livekit/11/otra.mp3"),
        ("avatars", f"{ANA}/avatar"),
    }
    assert db.deleted == [ME]


def assert_untouched(db):
    assert len(db.tables["Docs"]) == 5 and len(db.storage.files) == 10 and not db.deleted


@pytest.mark.parametrize("username", ["", "yo", "Ana"])
def test_needs_the_exact_username(db, username):
    assert remove(username).status_code == 422
    assert_untouched(db)


def test_shared_workspace_blocks_until_transferred(db):
    share(db)
    preview = client.get("/mi-cuenta/eliminacion").json()
    assert preview["workspaces_compartidos"] == [{"id": SHARED, "nombre": "Equipo"}]
    assert remove().status_code == 409
    assert_untouched(db)
    path = f"/workspaces/{SHARED}/transferir"
    assert client.post(path, json={"usuario_id": LEO}).status_code == 200
    assert remove().status_code == 200


def test_open_call_blocks(db):
    db.tables["calls"].append(call(3, "en_vivo", LATER))
    assert remove().status_code == 409
    assert_untouched(db)


@pytest.mark.parametrize("status, blocked", [("active", True), ("ending", True), ("failed", False)])
def test_unsaved_recording_blocks(db, monkeypatch, status, blocked):
    record = Recording(2, "sala", "x", "livekit/2/x.mp3", status=status)
    monkeypatch.setitem(cuenta.recording_service._recordings, 2, record)
    assert remove().status_code == (409 if blocked else 200)
    if blocked:
        assert_untouched(db)


def test_can_retry_after_a_failure(db):
    db.storage.fail = True
    assert remove().status_code == 502
    assert not db.deleted and {1, 2} <= {d["id"] for d in db.tables["Docs"]}
    db.storage.fail = False
    assert remove().status_code == 200
    assert db.deleted == [ME]


def test_transfer(db):
    share(db)
    path = f"/workspaces/{SHARED}/transferir"
    login(LEO)
    assert client.post(path, json={"usuario_id": LEO}).status_code == 403
    login(ME)
    assert client.post(path, json={"usuario_id": ANA}).status_code == 404
    assert client.post(path, json={"usuario_id": ME}).status_code == 409
    assert client.post(path, json={"usuario_id": LEO}).status_code == 200
    roles = {
        m["user_id"]: m["role"]
        for m in db.tables["workspace_members"]
        if m["workspace_id"] == SHARED
    }
    assert roles == {ME: "editor", LEO: "owner"}
    assert db.tables["workspaces"][-1]["created_by"] == LEO
