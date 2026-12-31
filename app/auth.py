"""Autenticación de usuarios mediante Supabase Auth."""

from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from supabase_auth.errors import AuthError
from supabase_auth.types import User

from app.database import supabase
from app.roles import Rol, role_of


bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentUser:
    id: str
    email: str | None
    role: Rol = "usuario"


def is_banned(user: User) -> bool:
    # La librería lo deja como texto, a diferencia de las demás fechas.
    until = user.banned_until
    return bool(until) and datetime.fromisoformat(until) > datetime.now(timezone.utc)


def _invalid_token() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Token de autenticación ausente o inválido",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> CurrentUser:
    """Valida el access token y devuelve el usuario autenticado."""
    if credentials is None:
        raise _invalid_token()

    try:
        response = supabase.auth.get_user(credentials.credentials)
    except AuthError as error:
        raise _invalid_token() from error

    if response is None or response.user is None:
        raise _invalid_token()

    # El token de una cuenta bloqueada sigue siendo válido hasta que caduca.
    if is_banned(response.user):
        raise HTTPException(status_code=403, detail="Esta cuenta está bloqueada")

    user = response.user
    return CurrentUser(
        id=str(user.id), email=user.email, role=role_of(user.email, user.app_metadata)
    )
