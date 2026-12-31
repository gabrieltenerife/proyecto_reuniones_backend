import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from supabase_auth.errors import AuthApiError

import app.admin as admin
import app.api as api_module
import app.auth as auth
import app.cuenta as cuenta
import app.database as database
from app.roles import FULL, PERMISSIONS, ROLES, role_of
from fakes import Query, Storage

BOSS, BOSS2, ANA, LEO, EMP, SUP = (str(uuid4()) for _ in range(6))
TEAM, SOLO = (str(uuid4()) for _ in range(2))
NOW = datetime.now(timezone.utc)
LATER, BEFORE = ((NOW + timedelta(hours=h)).isoformat() for h in (1, -1))
ROUTES = [
    (method, route.path) for route in admin.router.routes for method in sorted(route.methods)
]
PASSWORD = re.compile(r"^\w{4}-\w{4}-\w{4}$")
assert ROUTES
client = TestClient(api_module.app)


def as_text(date):
    """Así llega "banned_until": la librería no lo convierte en fecha."""
    return date.isoformat().replace("+00:00", "Z")


class FakeAuth:
    def __init__(self):
        self.users, self.passwords, self.fail = {}, {}, False
        for i, email in [(BOSS, "Boss@x.com"), (BOSS2, "boss2@x.com"), (ANA, "ana@x.com"), (LEO, "leo@x.com")]:
            self.add(i, email)

    def add(self, i, email, role=None):
        self.users[i] = SimpleNamespace(
            id=i, email=email, created_at=NOW, last_sign_in_at=None, banned_until=None,
            app_metadata={"providers": ["email"], "rol": role},
        )

    def list_users(self, page, per_page):
        return list(self.users.values())[(page - 1) * per_page : page * per_page]

    def get_user_by_id(self, uid):
        if uid not in self.users:
            raise AuthApiError("User not found", 404, "user_not_found")
        return SimpleNamespace(user=self.users[uid])

    def create_user(self, attributes):
        if self.fail:
            raise AuthApiError("Database error creating new user", 500, "unexpected_failure")
        assert attributes["email_confirm"] is True
        i = str(uuid4())
        self.add(i, attributes["email"])
        self.passwords[i] = attributes["password"]
        return SimpleNamespace(user=self.users[i])

    def update_user_by_id(self, uid, attributes):
        user = self.users[uid]
        if "ban_duration" in attributes:
            banned = attributes["ban_duration"] != "none"
            user.banned_until = as_text(NOW + timedelta(days=9)) if banned else None
        if "email" in attributes:
            assert attributes["email_confirm"] is True
            user.email = attributes["email"]
        if "app_metadata" in attributes:
            user.app_metadata |= attributes["app_metadata"]
        if "password" in attributes:
            self.passwords[uid] = attributes["password"]
        return SimpleNamespace(user=user)

    def delete_user(self, uid):
        del self.users[uid]


def doc(i, owner, workspace, state=None):
    return {
        "id": i, "owner_id": owner, "workspace_id": workspace, "state": state,
        "audio_path": None, "video_path": None, "titulo": "SECRETO",
        "created_at": (NOW - timedelta(days=i)).isoformat(),
    }


@pytest.fixture
def db(monkeypatch):
    tables = {
        "Docs": [doc(1, ANA, TEAM, "error"), doc(2, ANA, None), doc(3, BOSS, None), doc(4, LEO, TEAM)],
        "calls": [
            {"doc_id": 1, "status": "en_vivo", "expires_at": BEFORE},
            {"doc_id": 2, "status": "terminada", "expires_at": LATER},
            {"doc_id": 3, "status": "en_vivo", "expires_at": LATER},
        ],
        "call_requests": [],
        "workspaces": [
            {"id": TEAM, "name": "Equipo", "created_by": ANA, "created_at": BEFORE},
            {"id": SOLO, "name": "Solo", "created_by": LEO, "created_at": LATER},
        ],
        "workspace_members": [
            {"workspace_id": TEAM, "user_id": ANA, "role": "owner"},
            {"workspace_id": TEAM, "user_id": LEO, "role": "viewer"},
            {"workspace_id": SOLO, "user_id": LEO, "role": "owner"},
        ],
        "profiles": [
            {"id": BOSS, "username": "boss", "email": "boss@x.com"},
            {"id": ANA, "username": "a_b", "email": "antiguo@x.com"},
            {"id": LEO, "username": "Leo", "email": "leo@x.com"},
        ],
    }
    users = FakeAuth()
    fake = SimpleNamespace(
        table=lambda name: Query(tables, name), storage=Storage(set()), auth=SimpleNamespace(admin=users)
    )
    for module in (admin, cuenta, database):
        monkeypatch.setattr(module, "supabase", fake)
    for module in (admin, database):
        monkeypatch.setattr(module, "PAGE_SIZE", 2)
    monkeypatch.setenv("ADMIN_EMAILS", " boss@x.com, ,BOSS2@x.com,futuro@x.com")
    login(BOSS, "boss@x.com")
    yield SimpleNamespace(tables=tables, users=users.users, passwords=users.passwords, auth=users)
    api_module.app.dependency_overrides.clear()


def login(user_id, email, role=None):
    if role == "admin":
        email = "boss@x.com"
    api_module.app.dependency_overrides[auth.get_current_user] = lambda: auth.CurrentUser(
        user_id, email, role_of(email, {"rol": role})
    )


@pytest.fixture
def staff(db):
    """Un empleado y un supervisor, además de los administradores."""
    for i, role in ((EMP, "empleado"), (SUP, "supervisor")):
        db.auth.add(i, f"{role}@x.com", role)
        db.tables["profiles"].append({"id": i, "username": role, "email": f"{role}@x.com"})
    return db


def post(path, **body):
    return client.post(f"/admin/{path}", json=body)


def row(db, table, i):
    return next(r for r in db.tables[table] if r["id"] == i)


def roles(db, workspace=TEAM):
    return {
        m["user_id"]: m["role"]
        for m in db.tables["workspace_members"]
        if m["workspace_id"] == workspace
    }


# ------------------------------------------------------------------------ Permisos


@pytest.mark.parametrize("method, path", ROUTES)
def test_only_admins(db, method, path):
    before = repr((db.tables, db.users))
    path = path.replace("{user_id}", LEO).replace("{workspace_id}", TEAM)
    api_module.app.dependency_overrides.clear()
    assert client.request(method, path).status_code == 401
    for email in ("ana@x.com", "", None):
        login(ANA, email)
        assert client.request(method, path).status_code == 403
    assert repr((db.tables, db.users)) == before


@pytest.mark.parametrize("value", ["", " , ", None])
def test_without_configuration_nobody_is_admin(db, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("ADMIN_EMAILS")
    else:
        monkeypatch.setenv("ADMIN_EMAILS", value)
    for email in ("boss@x.com", "", None):
        login(BOSS, email)
        assert client.get("/mi-cuenta").json() == {"rol": "usuario", "permisos": []}
        assert client.get("/admin/resumen").status_code == 403


@pytest.mark.parametrize("target", [BOSS, BOSS2])
@pytest.mark.parametrize("action", ["bloquear", "contrasena", "eliminar"])
def test_admins_are_protected(db, target, action):
    assert post(f"usuarios/{target}/{action}", username="boss").status_code == 403
    assert client.get(f"/admin/usuarios/{target}/eliminacion").status_code == 403
    assert post(f"usuarios/{target}/rol", rol="usuario").status_code == 403
    assert db.users[target].banned_until is None and not db.passwords


# Qué contesta cada acción sobre la cuenta de Ana o su workspace, por permiso.
ACTIONS = [
    ("nombre", f"usuarios/{ANA}", {"username": "ana2", "email": "ana@x.com"}),
    ("correo", f"usuarios/{ANA}", {"username": "a_b", "email": "ana2@x.com"}),
    ("contrasena", f"usuarios/{ANA}/contrasena", {}),
    ("bloquear", f"usuarios/{ANA}/bloquear", {}),
    ("desbloquear", f"usuarios/{ANA}/desbloquear", {}),
    ("roles", f"usuarios/{ANA}/rol", {"rol": "empleado"}),
    ("crear", "usuarios", {"username": "nueva", "email": "nueva@x.com"}),
    ("workspaces", f"workspaces/{TEAM}", {"nombre": "Otro"}),
    ("workspaces", f"workspaces/{TEAM}/propietario", {"usuario_id": LEO}),
    ("workspaces", f"workspaces/{TEAM}/miembros/{LEO}", {"rol": "editor"}),
    ("workspaces", f"workspaces/{TEAM}/miembros/{LEO}/quitar", {}),
    ("eliminar", f"workspaces/{TEAM}/eliminar", {}),
    ("eliminar", f"usuarios/{LEO}/eliminar", {"username": "Leo"}),
]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("permission, path, body", ACTIONS)
def test_each_role_does_only_what_it_may(staff, role, permission, path, body):
    login(str(uuid4()), "alguien@x.com", role)
    ok = permission in PERMISSIONS[role]
    assert post(path, **body).status_code in ((200, 201) if ok else (403,))


def test_support_has_fewer_permissions():
    assert PERMISSIONS["supervisor"] == PERMISSIONS["admin"] == FULL
    assert FULL - PERMISSIONS["empleado"] == {"crear", "bloquear", "desbloquear", "eliminar", "roles"}


@pytest.mark.parametrize(
    "role, target",
    [("empleado", i) for i in (EMP, SUP, BOSS)]
    + [("supervisor", i) for i in (SUP, BOSS)]
    + [("admin", BOSS2)],
)
def test_nobody_reaches_their_level_or_above(staff, role, target):
    login(str(uuid4()), "otro@x.com", role)
    for action in ("bloquear", "desbloquear", "eliminar", "rol"):
        assert post(f"usuarios/{target}/{action}", username="x", rol="usuario").status_code == 403
    assert client.get(f"/admin/usuarios/{target}").json()["puede"] == []
    assert post(f"usuarios/{target}", username="x_x", email="x@x.com").status_code == 403
    assert post(f"usuarios/{target}/contrasena").status_code == 403
    row(staff, "workspaces", TEAM)["created_by"] = target
    staff.tables["workspace_members"][0]["user_id"] = target
    detail = client.get(f"/admin/workspaces/{TEAM}").json()
    assert (detail["puede_gestionar"], detail["puede_eliminar"]) == (False, False)
    assert post(f"workspaces/{TEAM}", nombre="X").status_code == 403
    assert post(f"workspaces/{TEAM}/eliminar").status_code == 403


@pytest.mark.parametrize("me, email, role", [(SUP, "supervisor@x.com", "supervisor"), (BOSS, "boss@x.com", "admin")])
def test_nobody_locks_themselves_out(staff, me, email, role):
    login(me, email, role)
    assert client.get(f"/admin/usuarios/{me}").json()["puede"] == ["nombre"]
    assert post(f"usuarios/{me}/rol", rol="usuario").status_code == 403
    assert post(f"usuarios/{me}/bloquear").status_code == 403
    assert post(f"usuarios/{me}/eliminar", username="x").status_code == 403


@pytest.mark.parametrize(
    "role, gives",
    [("empleado", []), ("supervisor", ["usuario", "empleado"]), ("admin", ["usuario", "empleado", "supervisor"])],
)
def test_roles_each_one_may_give(staff, role, gives):
    login(str(uuid4()), "otro@x.com", role)
    for new in ROLES:
        for target in (ANA, EMP):
            staff.users[EMP].app_metadata["rol"] = "empleado"
            staff.users[ANA].app_metadata["rol"] = None
            status = post(f"usuarios/{target}/rol", rol=new).status_code
            assert status == (200 if new in gives else 403)
    assert client.get(f"/admin/usuarios/{ANA}").json()["roles_posibles"] == gives


def test_admin_changes_every_role_below(staff):
    login(BOSS, "boss@x.com")
    for target in (EMP, SUP):
        assert post(f"usuarios/{target}/rol", rol="usuario").status_code == 200


def test_change_role(staff):
    login(BOSS, "boss@x.com")
    assert post(f"usuarios/{ANA}/rol", rol="jefe").status_code == 422
    for role in ("empleado", "supervisor", "usuario"):
        assert post(f"usuarios/{ANA}/rol", rol=role).json()["rol"] == role
        assert client.get(f"/admin/usuarios/{ANA}").json()["rol"] == role
    assert staff.users[ANA].app_metadata["providers"] == ["email"]


def test_only_the_env_makes_an_admin(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "")
    for metadata in (None, {}, {"rol": None}, {"rol": "root"}, {"rol": "admin"}, {"rol": ["admin"]}):
        assert role_of("x@x.com", metadata) == "usuario"


def test_no_route_shows_meeting_titles(db):
    for path in ("resumen", f"usuarios/{ANA}", f"usuarios/{ANA}/eliminacion", "workspaces", f"workspaces/{TEAM}"):
        response = client.get(f"/admin/{path}")
        assert response.status_code == 200 and "SECRETO" not in response.text


# ------------------------------------------------------------------------ Usuarios


def test_summary_counts_across_pages(db):
    data = client.get("/admin/resumen").json()
    assert data["totales"] == {
        "usuarios": 4, "workspaces": 2, "reuniones": 4,
        "llamadas_en_vivo": 1, "transcripciones_con_error": 1,
    }
    days = data["actividad"]
    assert len(days) == admin.ACTIVITY_DAYS and days[-1]["dia"] == NOW.date().isoformat()
    assert [day["reuniones"] for day in days[-6:]] == [0, 1, 1, 1, 1, 0]
    assert days[-1]["usuarios"] == 4 and sum(day["usuarios"] for day in days) == 4
    ana = next(user for user in data["usuarios"] if user["id"] == ANA)
    assert (ana["username"], ana["reuniones"], ana["workspaces"]) == ("a_b", 2, 1)


def test_user_detail(db):
    data = client.get(f"/admin/usuarios/{LEO}").json()
    assert (data["username"], data["reuniones"], data["workspaces"]) == ("Leo", 1, 1)
    assert data["acceso"] == ["email"]
    assert {(w["nombre"], w["rol"]) for w in data["miembro_de"]} == {("Equipo", "viewer"), ("Solo", "owner")}
    assert client.get(f"/admin/usuarios/{uuid4()}").status_code == 404


def test_create(db):
    response = post("usuarios", username=" nueva ", email=" Nueva@X.com ")
    assert response.status_code == 201
    created, password = response.json()["id"], response.json()["contrasena"]
    assert db.users[created].email == "nueva@x.com"
    assert PASSWORD.match(password) and db.passwords[created] == password


@pytest.mark.parametrize(
    "username, email, status",
    [
        ("LEO", "otra@x.com", 409),
        ("otra", "LEO@x.com", 409),
        ("otra", " Futuro@x.com", 409),
        ("no", "otra@x.com", 422),
        ("con espacio", "otra@x.com", 422),
        ("otra", "sin-arroba", 422),
    ],
)
def test_create_and_edit_refuse_bad_data(db, username, email, status):
    assert post("usuarios", username=username, email=email).status_code == status
    assert post(f"usuarios/{ANA}", username=username, email=email).status_code == status
    assert len(db.users) == 4 and db.users[ANA].email == "ana@x.com"
    assert row(db, "profiles", ANA)["username"] == "a_b"


def test_profiles_without_a_name_do_not_get_in_the_way(db):
    row(db, "profiles", BOSS)["username"] = None
    assert post("usuarios", username="nueva", email="nueva@x.com").status_code == 201


def test_create_failure(db):
    db.auth.fail = True
    assert post("usuarios", username="nueva", email="nueva@x.com").status_code == 502


def test_edit_updates_the_account_and_the_profile(db):
    # "_" no es un comodín: "axb" no choca con "a_b".
    assert post(f"usuarios/{LEO}", username="axb", email="Leo2@x.com").status_code == 200
    assert db.users[LEO].email == "leo2@x.com"
    profile = row(db, "profiles", LEO)
    assert (profile["username"], profile["email"]) == ("axb", "leo2@x.com")
    # Cambiar solo las mayúsculas del nombre propio no es un duplicado.
    assert post(f"usuarios/{LEO}", username="AXB", email="leo2@x.com").status_code == 200


def test_edit_undoes_the_email_if_the_profile_fails(db):
    db.tables["profiles"] = [p for p in db.tables["profiles"] if p["id"] != LEO]
    assert post(f"usuarios/{LEO}", username="leo3", email="leo3@x.com").status_code == 404
    assert db.users[LEO].email == "leo@x.com"


def test_admin_can_be_renamed_but_keeps_the_email(db):
    assert post(f"usuarios/{BOSS}", username="jefa", email="boss@x.com").status_code == 200
    assert post(f"usuarios/{BOSS}", username="jefa", email="otro@x.com").status_code == 403
    assert db.users[BOSS].email == "Boss@x.com"


def test_new_password(db):
    password = post(f"usuarios/{ANA}/contrasena").json()["contrasena"]
    assert PASSWORD.match(password) and db.passwords == {ANA: password}


def test_block_and_unblock(db):
    assert post(f"usuarios/{ANA}/bloquear").json()["bloqueado"] is True
    listed = {u["id"]: u["bloqueado"] for u in client.get("/admin/resumen").json()["usuarios"]}
    assert listed == {ANA: True, LEO: False, BOSS: False, BOSS2: False}
    assert post(f"usuarios/{ANA}/desbloquear").json()["bloqueado"] is False


def test_delete_follows_the_same_rules_as_the_own_account(db):
    assert client.get(f"/admin/usuarios/{ANA}/eliminacion").json()["workspaces_compartidos"] == [
        {"id": TEAM, "nombre": "Equipo"}
    ]
    assert post(f"usuarios/{ANA}/eliminar", username="a_b").status_code == 409
    assert post(f"workspaces/{TEAM}/propietario", usuario_id=LEO).status_code == 200
    assert post(f"usuarios/{ANA}/eliminar", username="A_B").status_code == 422
    assert ANA in db.users
    assert post(f"usuarios/{ANA}/eliminar", username="a_b").status_code == 200
    assert ANA not in db.users
    assert {d["id"]: d["owner_id"] for d in db.tables["Docs"]} == {1: LEO, 3: BOSS, 4: LEO}


# ---------------------------------------------------------------------- Workspaces


def test_workspace_list_and_detail(db):
    listed = client.get("/admin/workspaces").json()
    assert [(w["nombre"], w["propietario"], w["miembros"], w["reuniones"]) for w in listed] == [
        ("Solo", "Leo", 1, 0), ("Equipo", "a_b", 2, 2),
    ]
    detail = client.get(f"/admin/workspaces/{TEAM}").json()
    assert detail["reuniones"] == 2
    assert {(m["username"], m["rol"]) for m in detail["miembros"]} == {("a_b", "owner"), ("Leo", "viewer")}


def test_missing_workspace(db):
    other = uuid4()
    assert client.get(f"/admin/workspaces/{other}").status_code == 404
    assert post(f"workspaces/{other}", nombre="X").status_code == 404
    assert post(f"workspaces/{other}/eliminar").status_code == 404
    assert post(f"workspaces/{other}/propietario", usuario_id=LEO).status_code == 404


def test_rename_workspace(db):
    assert post(f"workspaces/{TEAM}", nombre="  ").status_code == 422
    assert post(f"workspaces/{TEAM}", nombre="x" * 61).status_code == 422
    assert post(f"workspaces/{TEAM}", nombre=" Ventas ").status_code == 200
    assert row(db, "workspaces", TEAM)["name"] == "Ventas"


def test_change_owner(db):
    assert post(f"workspaces/{TEAM}/propietario", usuario_id=BOSS).status_code == 404
    assert post(f"workspaces/{TEAM}/propietario", usuario_id=ANA).status_code == 409
    assert post(f"workspaces/{TEAM}/propietario", usuario_id=LEO).status_code == 200
    assert roles(db) == {ANA: "editor", LEO: "owner"}


def test_change_owner_follows_the_role_not_the_creator(db):
    row(db, "workspaces", TEAM)["created_by"] = LEO
    assert post(f"workspaces/{TEAM}/propietario", usuario_id=LEO).status_code == 200
    assert roles(db) == {ANA: "editor", LEO: "owner"}


def test_members(db):
    assert post(f"workspaces/{TEAM}/miembros/{LEO}", rol="owner").status_code == 422
    assert post(f"workspaces/{TEAM}/miembros/{ANA}", rol="viewer").status_code == 409
    assert post(f"workspaces/{TEAM}/miembros/{ANA}/quitar").status_code == 409
    assert post(f"workspaces/{TEAM}/miembros/{BOSS}/quitar").status_code == 404
    assert post(f"workspaces/{TEAM}/miembros/{LEO}", rol="editor").status_code == 200
    assert roles(db) == {ANA: "owner", LEO: "editor"}
    assert post(f"workspaces/{TEAM}/miembros/{LEO}/quitar").status_code == 200
    assert roles(db) == {ANA: "owner"} and roles(db, SOLO) == {LEO: "owner"}


def test_delete_workspace_keeps_the_meetings(db):
    assert post(f"workspaces/{TEAM}/eliminar").status_code == 200
    assert [w["id"] for w in db.tables["workspaces"]] == [SOLO]
    assert [d["workspace_id"] for d in db.tables["Docs"]] == [None] * 4


# --------------------------------------------------------------- Sesiones bloqueadas


@pytest.mark.parametrize("banned, allowed", [(None, True), (-1, True), (1, False)])
def test_blocked_session_is_rejected(monkeypatch, banned, allowed):
    until = None if banned is None else as_text(NOW + timedelta(hours=banned))
    user = SimpleNamespace(
        id=ANA, email="ana@x.com", banned_until=until, app_metadata={"rol": "empleado"}
    )
    fake_auth = SimpleNamespace(get_user=lambda _: SimpleNamespace(user=user))
    monkeypatch.setattr(auth, "supabase", SimpleNamespace(auth=fake_auth))
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="x")
    if allowed:
        current = auth.get_current_user(credentials)
        assert (current.id, current.role) == (ANA, "empleado")
    else:
        with pytest.raises(HTTPException) as error:
            auth.get_current_user(credentials)
        assert error.value.status_code == 403
