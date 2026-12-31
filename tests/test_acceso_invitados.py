import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from livekit import api as livekit_api

import app.acceso as acceso
import app.api as api_module
import app.invitados as invitados
import app.livekit_tokens as livekit_tokens
from app.auth import CurrentUser, get_current_user

WORKSPACE = "11111111-1111-1111-1111-111111111111"
CODE = "aaaa-bbbb-cccc"


class Query:
    def __init__(self, rows):
        self.rows, self.filters, self.action, self.values, self.max = rows, [], None, None, None

    def select(self, *_):
        return self

    def order(self, *_):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, n):
        self.max = n
        return self

    def update(self, values):
        self.action, self.values = "update", values
        return self

    def insert(self, values):
        self.action, self.values = "insert", values
        return self

    def execute(self):
        if self.action == "insert":
            row = {"id": str(uuid4()), **self.values}
            self.rows.append(row)
            return SimpleNamespace(data=[row])
        found = [r for r in self.rows if all(r.get(k) == v for k, v in self.filters)]
        if self.action == "update":
            for row in found:
                row.update(self.values)
        return SimpleNamespace(data=found[: self.max])


@pytest.fixture
def db(monkeypatch):
    later = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    tables = {
        "Docs": [
            {"id": 1, "titulo": "Demo", "owner_id": "owner", "workspace_id": WORKSPACE, "texto_bruto": "hola"},
            {"id": 2, "titulo": "Nueva", "owner_id": "owner", "workspace_id": WORKSPACE, "texto_bruto": None},
        ],
        "workspace_members": [
            {"workspace_id": WORKSPACE, "user_id": "editor", "role": "editor"},
            {"workspace_id": WORKSPACE, "user_id": "viewer", "role": "viewer"},
        ],
        "profiles": [{"id": "owner", "username": "Ana"}],
        "calls": [
            {
                "doc_id": 1, "code": CODE, "room_name": "sala-1", "status": "en_vivo",
                "expires_at": later, "scheduled_at": None, "started_at": None,
                "auto_record": True, "record_video": False, "transcribe": True,
                "waiting_room": True,
            }
        ],
        "call_requests": [],
    }
    fake = SimpleNamespace(table=lambda name: Query(tables[name]))
    monkeypatch.setattr(acceso, "supabase", fake)
    monkeypatch.setattr(invitados, "supabase", fake)
    monkeypatch.setattr(livekit_tokens, "supabase", fake)
    monkeypatch.setattr(api_module, "reservar_procesamiento", lambda _: None)
    monkeypatch.setattr(api_module, "ejecutar_procesamiento", lambda _: None)
    monkeypatch.setattr(api_module, "obtener_estado", lambda i: {"id": i})
    monkeypatch.setattr(api_module, "answer_meeting_question", lambda *_: "respuesta")
    monkeypatch.setattr(api_module, "list_recurring_themes", lambda _: [])
    invitados._hits.clear()
    yield tables
    api_module.app.dependency_overrides.clear()


# Sin "with": así no se ejecuta lifespan, que escribe en la base de datos.
client = TestClient(api_module.app)


def login(user_id):
    api_module.app.dependency_overrides[get_current_user] = lambda: CurrentUser(user_id, None)


def logout():
    api_module.app.dependency_overrides.clear()


PRIVATE = [
    ("POST", "/reuniones/1/procesar", None),
    ("GET", "/reuniones/1/estado", None),
    ("POST", "/reuniones/1/preguntar", {"pregunta": "x"}),
    ("GET", f"/workspaces/{WORKSPACE}/temas-recurrentes", None),
    ("GET", "/reuniones/1/sala-espera", None),
    ("POST", f"/reuniones/1/solicitudes/{uuid4()}/admitir", None),
    ("POST", f"/reuniones/1/solicitudes/{uuid4()}/rechazar", None),
    ("POST", "/reuniones/1/cerrar-sala", None),
]


@pytest.mark.parametrize("method,path,body", PRIVATE)
def test_private_routes_need_session_and_access(db, method, path, body):
    key = {"X-API-Key": "la-clave-publica"}
    assert client.request(method, path, json=body, headers=key).status_code == 401
    login("extraño")
    assert client.request(method, path, json=body, headers=key).status_code == 403


@pytest.mark.parametrize("user,expected", [("owner", 202), ("editor", 202), ("viewer", 403)])
def test_only_editors_replace_a_transcript(db, user, expected):
    login(user)
    assert client.post("/reuniones/1/procesar").status_code == expected


def test_viewer_can_use_meeting_and_request_first_transcript(db):
    login("viewer")
    assert client.post("/reuniones/2/procesar").status_code == 202
    assert client.get("/reuniones/1/estado").status_code == 200
    assert client.post("/reuniones/1/preguntar", json={"pregunta": "x"}).status_code == 200
    assert client.get(f"/workspaces/{WORKSPACE}/temas-recurrentes").status_code == 200
    assert client.get("/reuniones/1/sala-espera").status_code == 403
    assert client.get("/reuniones/99/estado").status_code == 404


def ask(name="Luis", accept=True):
    return client.post(
        f"/invitados/{CODE}/solicitudes", json={"nombre": name, "acepta_grabacion": accept}
    )


def status(entry, secret=None):
    return client.post(
        f"/invitados/{CODE}/solicitudes/{entry['solicitud_id']}/estado",
        json={"secreto": secret or entry["secreto"]},
    )


def test_guest_waits_and_is_admitted(db):
    info = client.get(f"/invitados/{CODE}").json()
    assert (info["titulo"], info["anfitrion"], info["sala_espera"]) == ("Demo", "Ana", True)

    entry = ask().json()
    assert entry["estado"] == "esperando" and "token" not in entry
    assert entry["secreto"] not in str(db["call_requests"])
    assert status(entry).json() == {"estado": "esperando"}
    assert status(entry, "otro").status_code == 404

    login("owner")
    waiting = client.get("/reuniones/1/sala-espera").json()["en_espera"]
    assert waiting == [{"id": entry["solicitud_id"], "nombre": "Luis", "externo": True}]
    # Una solicitud de otra reunión no se puede admitir desde esta.
    assert client.post(f"/reuniones/2/solicitudes/{entry['solicitud_id']}/admitir").status_code == 404
    assert client.post(f"/reuniones/1/solicitudes/{entry['solicitud_id']}/admitir").status_code == 200
    assert client.get("/reuniones/1/sala-espera").json() == {"en_espera": []}
    logout()

    admitted = status(entry).json()
    claims = livekit_api.TokenVerifier("test-key", "test-secret-with-at-least-32-characters").verify(
        admitted["token"]
    )
    assert claims.video.room == "sala-1" and not claims.video.room_admin
    assert claims.metadata == '{"externo": true}'

    db["calls"][0].update(status="terminada", code=None)
    assert status(entry).json() == {"estado": "terminada"}


def test_guest_rejected(db):
    entry = ask().json()
    login("owner")
    assert client.post(f"/reuniones/1/solicitudes/{entry['solicitud_id']}/rechazar").status_code == 200
    assert client.post(f"/reuniones/1/solicitudes/{entry['solicitud_id']}/admitir").status_code == 404
    assert status(entry).json() == {"estado": "rechazado"}


def test_guest_validation_and_limits(db):
    assert client.get("/invitados/no-existe").status_code == 404
    assert ask(accept=False).status_code == 422
    assert ask(name="  ").status_code == 422
    codes = [ask().status_code for _ in range(9)]
    assert codes == [200] * 8 + [429]


def test_without_waiting_room(db):
    call = db["calls"][0]
    call["waiting_room"] = False
    assert ask().json()["estado"] == "admitido"
    call["status"] = "programada"
    call["scheduled_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    assert ask().status_code == 409


def test_expired_link(db):
    db["calls"][0]["expires_at"] = "2020-01-01T00:00:00Z"
    assert client.get(f"/invitados/{CODE}").status_code == 404
    assert ask().status_code == 404


@pytest.mark.parametrize(
    "error,expected",
    [(None, 200), (livekit_api.TwirpErrorCode.NOT_FOUND, 200), (livekit_api.TwirpErrorCode.INTERNAL, 502)],
)
def test_close_room(db, monkeypatch, error, expected):
    deleted = []

    class FakeLiveKit:
        def __init__(self, *_):
            self.room = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def list_participants(self, _):
            kind = livekit_api.ParticipantInfo.Kind
            people = [("owner", kind.STANDARD), ("invitado-1", kind.STANDARD), ("EG_1", kind.EGRESS)]
            return SimpleNamespace(
                participants=[SimpleNamespace(identity=i, kind=k) for i, k in people]
            )

        async def delete_room(self, request):
            deleted.append(request.room)
            if error:
                raise livekit_api.TwirpError(error, "x", status=500)

    monkeypatch.setattr(invitados.api, "LiveKitAPI", FakeLiveKit)
    call = db["calls"][0]
    call["started_at"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    login("owner")
    assert client.post("/reuniones/1/cerrar-sala").status_code == expected
    assert deleted == ["sala-1"]
    if expected == 200:
        assert (call["participants"], call["externals"]) == (2, 1)
        assert 600 <= call["duration_seconds"] < 610
    else:
        assert "participants" not in call


@pytest.mark.parametrize("listing", ["vacía", "falla"])
def test_close_room_without_people_keeps_the_summary(db, monkeypatch, listing):
    async def empty(*_):
        if listing == "falla":
            raise RuntimeError("LiveKit no responde")
        return SimpleNamespace(participants=[])

    async def delete(*_):
        pass

    class FakeLiveKit:
        def __init__(self, *_):
            self.room = SimpleNamespace(list_participants=empty, delete_room=delete)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(invitados.api, "LiveKitAPI", FakeLiveKit)
    db["calls"][0].update(participants=3, duration_seconds=60)
    login("owner")
    assert client.post("/reuniones/1/cerrar-sala").status_code == 200
    assert (db["calls"][0]["participants"], db["calls"][0]["duration_seconds"]) == (3, 60)


@pytest.mark.parametrize("user, is_host", [("owner", True), ("editor", False)])
def test_call_token_marks_only_the_host(db, user, is_host):
    login(user)
    response = client.post("/reuniones/1/livekit-token")
    assert response.status_code == 200
    claims = livekit_api.TokenVerifier(
        "test-key", "test-secret-with-at-least-32-characters"
    ).verify(response.json()["token"])
    assert claims.identity == user
    assert json.loads(claims.metadata) == {"anfitrion": is_host}
