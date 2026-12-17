"""Autorización y generación de tokens para llamadas de LiveKit."""

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from livekit import api

from app.auth import CurrentUser
from app.database import supabase
from app.procesador import MeetingNotFoundError


TOKEN_TTL = timedelta(minutes=15)


class LiveKitConfigurationError(RuntimeError):
    """La configuración del servicio LiveKit está incompleta."""


class MeetingAccessDeniedError(PermissionError):
    """El usuario no tiene acceso a la reunión."""


class CallUnavailableError(ValueError):
    """La reunión no tiene una llamada disponible."""


def _get_meeting(meeting_id: int) -> dict[str, Any]:
    response = (
        supabase.table("Docs")
        .select("id,owner_id,workspace_id")
        .eq("id", meeting_id)
        .limit(1)
        .execute()
    )
    if not response.data:
        raise MeetingNotFoundError(f"No existe la reunión {meeting_id}")
    return response.data[0]


def _check_meeting_access(meeting: dict[str, Any], user: CurrentUser) -> None:
    if meeting.get("owner_id") == user.id:
        return

    workspace_id = meeting.get("workspace_id")
    if workspace_id:
        response = (
            supabase.table("workspace_members")
            .select("user_id")
            .eq("workspace_id", workspace_id)
            .eq("user_id", user.id)
            .limit(1)
            .execute()
        )
        if response.data:
            return

    raise MeetingAccessDeniedError("No tienes acceso a esta reunión")


def _get_call(meeting_id: int) -> dict[str, Any]:
    response = (
        supabase.table("calls")
        .select("room_name,expires_at")
        .eq("doc_id", meeting_id)
        .limit(1)
        .execute()
    )
    if not response.data or not response.data[0].get("room_name"):
        raise CallUnavailableError("La reunión no tiene una llamada configurada")

    call = response.data[0]
    try:
        expires_at = datetime.fromisoformat(str(call["expires_at"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError) as error:
        raise CallUnavailableError("La llamada no tiene una caducidad válida") from error
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        raise CallUnavailableError("La llamada ha caducado")

    return call


def authorize_meeting(meeting_id: int, user: CurrentUser) -> dict[str, Any]:
    """Comprueba acceso sin exigir que la llamada siga activa (p. ej. para detener)."""
    meeting = _get_meeting(meeting_id)
    _check_meeting_access(meeting, user)
    return meeting


def authorized_call(meeting_id: int, user: CurrentUser) -> dict[str, Any]:
    authorize_meeting(meeting_id, user)
    return _get_call(meeting_id)


def _get_display_name(user: CurrentUser) -> str:
    response = (
        supabase.table("profiles")
        .select("username")
        .eq("id", user.id)
        .limit(1)
        .execute()
    )
    if response.data:
        username = (response.data[0].get("username") or "").strip()
        if username:
            return username
    return user.email or user.id


def create_livekit_token(meeting_id: int, user: CurrentUser) -> dict[str, str]:
    """Comprueba el acceso del usuario y crea un token limitado a su llamada."""
    server_url = (os.getenv("LIVEKIT_URL") or "").strip()
    api_key = (os.getenv("LIVEKIT_API_KEY") or "").strip()
    api_secret = (os.getenv("LIVEKIT_API_SECRET") or "").strip()
    if not server_url or not api_key or not api_secret:
        raise LiveKitConfigurationError(
            "Faltan LIVEKIT_URL, LIVEKIT_API_KEY o LIVEKIT_API_SECRET"
        )

    call = authorized_call(meeting_id, user)
    display_name = _get_display_name(user)

    token = (
        api.AccessToken(api_key, api_secret)
        .with_identity(user.id)
        .with_name(display_name)
        .with_ttl(TOKEN_TTL)
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=call["room_name"],
                can_publish=True,
                can_subscribe=True,
            )
        )
        .to_jwt()
    )
    return {"serverUrl": server_url, "token": token}
