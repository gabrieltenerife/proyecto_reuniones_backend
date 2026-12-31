"""Roles de la app y lo que cada uno puede hacer en el panel de administración.

El rol se guarda en "app_metadata" de Supabase Auth, que solo cambia la clave secreta:
nadie puede ascenderse a sí mismo. Administrador solo es quien está en ADMIN_EMAILS:
ni se nombra ni se toca desde el panel.
"""

import os
from typing import Any, Literal, get_args


Rol = Literal["usuario", "empleado", "supervisor", "admin"]
# De menos a más: cada rol solo actúa sobre los que tiene por debajo.
ROLES: tuple[Rol, ...] = get_args(Rol)

SUPPORT = frozenset({"ver", "nombre", "correo", "contrasena", "workspaces"})
FULL = SUPPORT | {"crear", "bloquear", "desbloquear", "eliminar", "roles"}
PERMISSIONS: dict[Rol, frozenset[str]] = {
    "usuario": frozenset(),
    "empleado": SUPPORT,
    "supervisor": FULL,
    "admin": FULL,
}


def is_admin(email: str | None) -> bool:
    """Sin ADMIN_EMAILS no hay administradores."""
    raw = os.getenv("ADMIN_EMAILS") or ""
    admins = {item.strip().lower() for item in raw.split(",") if item.strip()}
    return bool(email) and email.strip().lower() in admins


def role_of(email: str | None, app_metadata: dict[str, Any] | None) -> Rol:
    if is_admin(email):
        return "admin"
    role = (app_metadata or {}).get("rol")
    return role if role in ("empleado", "supervisor") else "usuario"


def is_above(actor_role: Rol, target_role: Rol) -> bool:
    return ROLES.index(actor_role) > ROLES.index(target_role)


def assignable(actor_role: Rol) -> list[Rol]:
    """Los roles que puede dar: nadie nombra a alguien de su nivel."""
    if "roles" not in PERMISSIONS[actor_role]:
        return []
    return [role for role in ROLES if is_above(actor_role, role)]


def allowed_on(
    actor_id: str, actor_role: Rol, target_id: str, target_role: Rol
) -> frozenset[str]:
    """Qué puede hacer una persona con la cuenta de otra."""
    if target_id == actor_id:
        return PERMISSIONS[actor_role] & {"nombre"}
    return PERMISSIONS[actor_role] if is_above(actor_role, target_role) else frozenset()
