"""Panel de administración: cuentas y workspaces, sin acceso al contenido de las reuniones."""

import logging
import secrets
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field, field_validator
from supabase_auth.errors import AuthError
from supabase_auth.types import User

from app.auth import CurrentUser, get_current_user, is_banned
from app.cuenta import (
    Confirmacion,
    Traspaso,
    delete_account,
    delete_workspace,
    deletion_preview,
    is_live,
    member_roles,
    set_role,
    transfer,
)
from app.database import TABLE_NAME, all_rows, supabase
from app.procesador import ESTADO_ERROR
from app.roles import PERMISSIONS, Rol, allowed_on, assignable, is_admin, role_of


logger = logging.getLogger(__name__)
PAGE_SIZE = 1000
# Supabase no tiene bloqueo indefinido: 100 años.
BAN_DURATION = "876000h"
# El panel compara hasta 13 semanas con las 13 anteriores.
ACTIVITY_DAYS = 182
# Sin los que se confunden al copiarlos a mano: 0/O, 1/l/I.
PASSWORD_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def require(permission: str) -> Callable[..., CurrentUser]:
    def check(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if permission not in PERMISSIONS[user.role]:
            raise HTTPException(403, "Tu rol no permite hacer esto")
        return user

    return check


account_router = APIRouter()
router = APIRouter(prefix="/admin", dependencies=[Depends(require("ver"))])


@account_router.get("/mi-cuenta")
def mi_cuenta(user: CurrentUser = Depends(get_current_user)) -> dict[str, Any]:
    return {"rol": user.role, "permisos": sorted(PERMISSIONS[user.role])}


def _all_users() -> list[User]:
    users: list[User] = []
    page = 1
    while True:
        found = supabase.auth.admin.list_users(page=page, per_page=PAGE_SIZE)
        users.extend(found)
        if len(found) < PAGE_SIZE:
            return users
        page += 1


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _usernames() -> dict[str, str]:
    return {row["id"]: row["username"] for row in all_rows("profiles", "id,username", "id")}


def _role(user: User) -> Rol:
    return role_of(user.email, user.app_metadata)


def _describe(user: User, username: str | None, meetings: int, workspaces: int) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "username": username,
        "creado": _iso(user.created_at),
        "ultimo_acceso": _iso(user.last_sign_in_at),
        "reuniones": meetings,
        "workspaces": workspaces,
        "bloqueado": is_banned(user),
        "rol": _role(user),
    }


def _activity(**created: list[str]) -> list[dict[str, Any]]:
    """Cuántas cosas se crearon cada día (UTC), del más antiguo a hoy."""
    counts = {name: Counter(date[:10] for date in dates) for name, dates in created.items()}
    today = datetime.now(timezone.utc).date()
    days = [(today - timedelta(days=n)).isoformat() for n in reversed(range(ACTIVITY_DAYS))]
    return [{"dia": day, **{name: found[day] for name, found in counts.items()}} for day in days]


def _auth_failure(error: AuthError, message: str) -> HTTPException:
    if getattr(error, "status", None) == 404:
        return HTTPException(404, "Ese usuario no existe")
    logger.error("%s: %s", message, error)
    return HTTPException(502, message)


def _user(user_id: UUID) -> User:
    try:
        return supabase.auth.admin.get_user_by_id(str(user_id)).user
    except AuthError as error:
        raise _auth_failure(error, "No se pudo leer la cuenta") from error


def _allowed(actor: CurrentUser, user: User) -> frozenset[str]:
    return allowed_on(actor.id, actor.role, user.id, _role(user))


def _target(user_id: UUID, actor: CurrentUser, permission: str) -> User:
    """La cuenta, si quien lo pide puede hacer eso con ella."""
    user = _user(user_id)
    if permission not in _allowed(actor, user):
        raise HTTPException(403, "No puedes hacer esto con esta cuenta")
    return user


# ----------------------------------------------------------------------- Usuarios


@router.get("/resumen")
def resumen() -> dict[str, Any]:
    """Solo datos de uso: nunca el contenido ni los títulos de las reuniones."""
    try:
        users = _all_users()
    except AuthError as error:
        raise _auth_failure(error, "No se pudo leer la lista de usuarios") from error

    meetings = all_rows(TABLE_NAME, "id,owner_id,state,created_at", "id")
    calls = all_rows("calls", "doc_id,status,expires_at", "doc_id")
    workspaces = all_rows("workspaces", "id,created_by,created_at", "id")
    names = _usernames()
    meetings_by_user = Counter(row["owner_id"] for row in meetings)
    workspaces_by_user = Counter(row["created_by"] for row in workspaces)

    users.sort(key=lambda user: user.created_at, reverse=True)
    return {
        "totales": {
            "usuarios": len(users),
            "workspaces": len(workspaces),
            "reuniones": len(meetings),
            "llamadas_en_vivo": sum(is_live(row) for row in calls),
            "transcripciones_con_error": sum(row["state"] == ESTADO_ERROR for row in meetings),
        },
        "actividad": _activity(
            usuarios=[user.created_at.astimezone(timezone.utc).isoformat() for user in users],
            reuniones=[row["created_at"] for row in meetings],
            workspaces=[row["created_at"] for row in workspaces],
        ),
        "usuarios": [
            _describe(
                user, names.get(user.id), meetings_by_user[user.id], workspaces_by_user[user.id]
            )
            for user in users
        ],
    }


class DatosUsuario(BaseModel):
    # Las mismas reglas que el registro de la app.
    username: str = Field(pattern=r"^[A-Za-z0-9._]{3,30}$")
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

    @field_validator("username", "email", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


def _check_available(data: DatosUsuario, user_id: str | None = None) -> None:
    """La base de datos distingue mayúsculas en el nombre, pero las invitaciones no."""
    wanted = data.username.lower()
    if any((name or "").lower() == wanted for uid, name in _usernames().items() if uid != user_id):
        raise HTTPException(409, "Ese nombre de usuario ya está en uso")
    try:
        users = _all_users()
    except AuthError as error:
        raise _auth_failure(error, "No se pudo comprobar el correo") from error
    if any((user.email or "").lower() == data.email for user in users if user.id != user_id):
        raise HTTPException(409, "Ya hay una cuenta con ese correo")


def _refuse_admin_email(email: str) -> None:
    """Si no, quien ponga la contraseña de esa cuenta tendría un administrador nuevo."""
    if is_admin(email):
        raise HTTPException(409, "Ese correo está reservado para un administrador")


def _temporary_password() -> str:
    while True:
        groups = ("".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(4)) for _ in range(3))
        password = "-".join(groups)
        # Supabase puede exigir cada tipo de carácter.
        if all(any(map(kind, password)) for kind in (str.islower, str.isupper, str.isdigit)):
            return password


@router.post("/usuarios", status_code=201)
def crear_usuario(
    body: DatosUsuario, actor: CurrentUser = Depends(require("crear"))
) -> dict[str, str]:
    _refuse_admin_email(body.email)
    _check_available(body)
    password = _temporary_password()
    try:
        user = supabase.auth.admin.create_user(
            {
                "email": body.email,
                "password": password,
                "email_confirm": True,
                "user_metadata": {"username": body.username},
            }
        ).user
    except AuthError as error:
        if getattr(error, "code", None) == "email_exists":
            raise HTTPException(409, "Ya hay una cuenta con ese correo") from error
        raise _auth_failure(error, "No se pudo crear la cuenta") from error
    logger.info("Panel: %s creó la cuenta %s", actor.id, user.id)
    return {"id": user.id, "contrasena": password}


@router.get("/usuarios/{user_id}")
def ver_usuario(
    user_id: UUID, actor: CurrentUser = Depends(require("ver"))
) -> dict[str, Any]:
    user = _user(user_id)
    profiles = all_rows("profiles", "username", "id", id=user.id)
    meetings = all_rows(TABLE_NAME, "id", "id", owner_id=user.id)
    memberships = all_rows(
        "workspace_members", "workspace_id,role", "workspace_id", user_id=user.id
    )
    names = {row["id"]: row["name"] for row in all_rows("workspaces", "id,name", "id")}
    owned = sum(row["role"] == "owner" for row in memberships)
    username = profiles[0]["username"] if profiles else None
    return {
        **_describe(user, username, len(meetings), owned),
        "puede": sorted(_allowed(actor, user)),
        "roles_posibles": assignable(actor.role),
        "acceso": (user.app_metadata or {}).get("providers") or [],
        "miembro_de": [
            {
                "id": row["workspace_id"],
                "nombre": names.get(row["workspace_id"], "Workspace"),
                "rol": row["role"],
            }
            for row in memberships
        ],
    }


@router.post("/usuarios/{user_id}")
def editar_usuario(
    user_id: UUID, body: DatosUsuario, actor: CurrentUser = Depends(require("nombre"))
) -> dict[str, str]:
    user = _target(user_id, actor, "nombre")
    old_email = user.email or ""
    new_email = body.email != old_email.lower()
    if new_email:
        if "correo" not in _allowed(actor, user):
            raise HTTPException(403, "No puedes cambiar el correo de esta cuenta")
        _refuse_admin_email(body.email)
    _check_available(body, user.id)

    if new_email:
        _set_email(user.id, body.email)
    try:
        # "profiles" guarda su propia copia del correo y Supabase no la actualiza.
        changes = {"username": body.username, "email": body.email}
        if not supabase.table("profiles").update(changes).eq("id", user.id).execute().data:
            raise HTTPException(404, "Esa cuenta no tiene perfil")
    except Exception as error:
        if new_email and old_email:
            _set_email(user.id, old_email)
        if isinstance(error, HTTPException):
            raise
        if isinstance(error, APIError) and error.code == "23505":
            raise HTTPException(409, "Ese nombre de usuario ya está en uso") from error
        logger.exception("No se pudo guardar el perfil %s", user.id)
        raise HTTPException(502, "No se pudieron guardar los cambios") from error
    logger.info("Panel: %s editó la cuenta %s", actor.id, user.id)
    return {"id": user.id, "username": body.username, "email": body.email}


def _set_email(user_id: str, email: str) -> None:
    try:
        supabase.auth.admin.update_user_by_id(user_id, {"email": email, "email_confirm": True})
    except AuthError as error:
        raise _auth_failure(error, "No se pudo cambiar el correo") from error


@router.post("/usuarios/{user_id}/contrasena")
def nueva_contrasena(
    user_id: UUID, actor: CurrentUser = Depends(require("contrasena"))
) -> dict[str, str]:
    """Supabase cierra las sesiones que esa persona tuviera abiertas."""
    user = _target(user_id, actor, "contrasena")
    password = _temporary_password()
    try:
        supabase.auth.admin.update_user_by_id(user.id, {"password": password})
    except AuthError as error:
        raise _auth_failure(error, "No se pudo cambiar la contraseña") from error
    logger.info("Panel: %s cambió la contraseña de %s", actor.id, user.id)
    return {"contrasena": password}


def _set_ban(user: User, duration: str, actor: CurrentUser) -> dict[str, Any]:
    try:
        updated = supabase.auth.admin.update_user_by_id(user.id, {"ban_duration": duration}).user
    except AuthError as error:
        raise _auth_failure(error, "No se pudo cambiar el bloqueo de la cuenta") from error
    logger.info("Panel: %s cambió el bloqueo de %s a %s", actor.id, user.id, duration)
    return {"id": user.id, "bloqueado": is_banned(updated)}


@router.post("/usuarios/{user_id}/bloquear")
def bloquear(user_id: UUID, actor: CurrentUser = Depends(require("bloquear"))) -> dict[str, Any]:
    return _set_ban(_target(user_id, actor, "bloquear"), BAN_DURATION, actor)


@router.post("/usuarios/{user_id}/desbloquear")
def desbloquear(user_id: UUID, actor: CurrentUser = Depends(require("desbloquear"))) -> dict[str, Any]:
    return _set_ban(_target(user_id, actor, "desbloquear"), "none", actor)


class CambioRol(BaseModel):
    rol: Rol


@router.post("/usuarios/{user_id}/rol")
def cambiar_rol_usuario(
    user_id: UUID, body: CambioRol, actor: CurrentUser = Depends(require("roles"))
) -> dict[str, str]:
    """Vale desde la siguiente petición: el rol se lee de Supabase cada vez."""
    if body.rol not in assignable(actor.role):
        raise HTTPException(403, "No puedes dar ese rol")
    user = _target(user_id, actor, "roles")
    # Con null, Supabase borra la clave: "usuario" es no tener rol.
    role = None if body.rol == "usuario" else body.rol
    try:
        supabase.auth.admin.update_user_by_id(user.id, {"app_metadata": {"rol": role}})
    except AuthError as error:
        raise _auth_failure(error, "No se pudo cambiar el rol") from error
    logger.info("Panel: %s dio el rol %s a %s", actor.id, body.rol, user.id)
    return {"id": user.id, "rol": body.rol}


@router.get("/usuarios/{user_id}/eliminacion")
def previsualizar_eliminacion(
    user_id: UUID, actor: CurrentUser = Depends(require("eliminar"))
) -> dict[str, Any]:
    return deletion_preview(_target(user_id, actor, "eliminar").id)


@router.post("/usuarios/{user_id}/eliminar")
def eliminar_usuario(
    user_id: UUID, body: Confirmacion, actor: CurrentUser = Depends(require("eliminar"))
) -> dict[str, bool]:
    user = _target(user_id, actor, "eliminar")
    profiles = all_rows("profiles", "username", "id", id=user.id)
    if body.username.strip() != (profiles[0]["username"] if profiles else user.email):
        raise HTTPException(422, "El nombre de usuario no coincide")
    delete_account(user.id)
    logger.info("Panel: %s eliminó la cuenta %s", actor.id, user.id)
    return {"ok": True}


# --------------------------------------------------------------------- Workspaces


class NombreWorkspace(BaseModel):
    nombre: str = Field(min_length=1, max_length=60)

    @field_validator("nombre", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class RolMiembro(BaseModel):
    rol: Literal["editor", "viewer"]


def _workspace(workspace_id: UUID) -> dict[str, Any]:
    found = all_rows("workspaces", "id,name,created_by,created_at", "id", id=str(workspace_id))
    if not found:
        raise HTTPException(404, "Ese workspace no existe")
    return found[0]


def _owner_id(workspace: dict[str, Any], roles: dict[str, str]) -> str:
    # Manda el rol: "created_by" solo sirve si nadie figura como propietario.
    owners = (user_id for user_id, role in roles.items() if role == "owner")
    return next(owners, workspace["created_by"])


def _can_manage(actor: CurrentUser, owner_id: str) -> bool:
    """Los suyos y los de quien esté por debajo."""
    if "workspaces" not in PERMISSIONS[actor.role]:
        return False
    if owner_id == actor.id:
        return True
    return "workspaces" in _allowed(actor, _user(UUID(owner_id)))


def _managed(workspace_id: UUID, actor: CurrentUser) -> dict[str, Any]:
    workspace = _workspace(workspace_id)
    if not _can_manage(actor, _owner_id(workspace, member_roles(workspace["id"]))):
        raise HTTPException(403, "No puedes gestionar este workspace")
    return workspace


def _require_removable(workspace: str, user_id: str) -> None:
    role = member_roles(workspace).get(user_id)
    if role is None:
        raise HTTPException(404, "Esa persona no es miembro del workspace")
    if role == "owner":
        raise HTTPException(409, "Antes hay que nombrar a otro propietario")


@router.get("/workspaces")
def listar_workspaces() -> list[dict[str, Any]]:
    names = _usernames()
    members = Counter(
        row["workspace_id"]
        for row in all_rows("workspace_members", "workspace_id,user_id", "workspace_id,user_id")
    )
    meetings = Counter(row["workspace_id"] for row in all_rows(TABLE_NAME, "id,workspace_id", "id"))
    workspaces = all_rows("workspaces", "id,name,created_by,created_at", "id")
    return [
        {
            "id": row["id"],
            "nombre": row["name"],
            "creado": row["created_at"],
            "propietario": names.get(row["created_by"]),
            "miembros": members[row["id"]],
            "reuniones": meetings[row["id"]],
        }
        for row in sorted(workspaces, key=lambda row: row["created_at"], reverse=True)
    ]


@router.get("/workspaces/{workspace_id}")
def ver_workspace(
    workspace_id: UUID, actor: CurrentUser = Depends(require("ver"))
) -> dict[str, Any]:
    workspace = _workspace(workspace_id)
    roles = member_roles(workspace["id"])
    manages = _can_manage(actor, _owner_id(workspace, roles))
    profiles = {
        row["id"]: row for row in all_rows("profiles", "id,username,email", "id") if row["id"] in roles
    }
    return {
        "id": workspace["id"],
        "nombre": workspace["name"],
        "creado": workspace["created_at"],
        "puede_gestionar": manages,
        "puede_eliminar": manages and "eliminar" in PERMISSIONS[actor.role],
        "reuniones": len(all_rows(TABLE_NAME, "id", "id", workspace_id=workspace["id"])),
        "miembros": [
            {
                "id": user_id,
                "username": profiles.get(user_id, {}).get("username"),
                "email": profiles.get(user_id, {}).get("email"),
                "rol": role,
            }
            for user_id, role in roles.items()
        ],
    }


@router.post("/workspaces/{workspace_id}")
def renombrar_workspace(
    workspace_id: UUID, body: NombreWorkspace, actor: CurrentUser = Depends(require("workspaces"))
) -> dict[str, bool]:
    workspace = _managed(workspace_id, actor)["id"]
    supabase.table("workspaces").update({"name": body.nombre}).eq("id", workspace).execute()
    logger.info("Panel: %s renombró el workspace %s", actor.id, workspace)
    return {"ok": True}


@router.post("/workspaces/{workspace_id}/propietario")
def cambiar_propietario(
    workspace_id: UUID, body: Traspaso, actor: CurrentUser = Depends(require("workspaces"))
) -> dict[str, bool]:
    workspace = _managed(workspace_id, actor)
    target = str(body.usuario_id)
    roles = member_roles(workspace["id"])
    transfer(workspace["id"], _owner_id(workspace, roles), target, roles)
    logger.info("Panel: %s dio el workspace %s a %s", actor.id, workspace["id"], target)
    return {"ok": True}


@router.post("/workspaces/{workspace_id}/miembros/{user_id}")
def cambiar_rol(
    workspace_id: UUID, user_id: UUID, body: RolMiembro, actor: CurrentUser = Depends(require("workspaces"))
) -> dict[str, bool]:
    workspace, member = _managed(workspace_id, actor)["id"], str(user_id)
    _require_removable(workspace, member)
    set_role(workspace, member, body.rol)
    logger.info("Panel: %s hizo %s a %s en %s", actor.id, body.rol, member, workspace)
    return {"ok": True}


@router.post("/workspaces/{workspace_id}/miembros/{user_id}/quitar")
def quitar_miembro(
    workspace_id: UUID, user_id: UUID, actor: CurrentUser = Depends(require("workspaces"))
) -> dict[str, bool]:
    """Como en la app: las reuniones que compartió se quedan en el workspace."""
    workspace, member = _managed(workspace_id, actor)["id"], str(user_id)
    _require_removable(workspace, member)
    supabase.table("workspace_members").delete().eq("workspace_id", workspace).eq(
        "user_id", member
    ).execute()
    logger.info("Panel: %s quitó a %s de %s", actor.id, member, workspace)
    return {"ok": True}


@router.post("/workspaces/{workspace_id}/eliminar")
def eliminar_workspace(
    workspace_id: UUID, actor: CurrentUser = Depends(require("eliminar"))
) -> dict[str, bool]:
    workspace = _managed(workspace_id, actor)["id"]
    delete_workspace(workspace)
    logger.info("Panel: %s eliminó el workspace %s", actor.id, workspace)
    return {"ok": True}
