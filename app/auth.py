"""Autenticación de usuarios mediante Supabase Auth."""

from dataclasses import dataclass

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from supabase_auth.errors import AuthError

from app.database import supabase


bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentUser:
    id: str
    email: str | None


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

    return CurrentUser(id=str(response.user.id), email=response.user.email)
