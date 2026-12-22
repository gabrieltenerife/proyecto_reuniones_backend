"""Comprueba qué puede hacer cada usuario con una reunión o un workspace."""

from typing import Any

from app.auth import CurrentUser
from app.database import TABLE_NAME, supabase
from app.livekit_tokens import MeetingAccessDeniedError
from app.procesador import MeetingNotFoundError


EDIT_ROLES = {"owner", "editor"}


def _workspace_role(workspace_id: str | None, user: CurrentUser) -> str | None:
    if not workspace_id:
        return None
    response = (
        supabase.table("workspace_members")
        .select("role")
        .eq("workspace_id", workspace_id)
        .eq("user_id", user.id)
        .limit(1)
        .execute()
    )
    return response.data[0]["role"] if response.data else None


def _get_meeting(meeting_id: int, fields: str) -> dict[str, Any]:
    response = (
        supabase.table(TABLE_NAME)
        .select(fields)
        .eq("id", meeting_id)
        .limit(1)
        .execute()
    )
    if not response.data:
        raise MeetingNotFoundError(f"No existe la reunión {meeting_id}")
    return response.data[0]


def _meeting_role(meeting: dict[str, Any], user: CurrentUser) -> str:
    if meeting["owner_id"] == user.id:
        return "owner"
    role = _workspace_role(meeting.get("workspace_id"), user)
    if not role:
        raise MeetingAccessDeniedError("No tienes acceso a esta reunión")
    return role


def require_meeting_access(meeting_id: int, user: CurrentUser) -> None:
    """Exige ser dueño de la reunión o miembro de su workspace."""
    _meeting_role(_get_meeting(meeting_id, "owner_id,workspace_id"), user)


def require_meeting_owner(meeting_id: int, user: CurrentUser) -> dict[str, Any]:
    """Exige ser quien organiza la reunión."""
    meeting = _get_meeting(meeting_id, "owner_id,workspace_id,titulo")
    if meeting["owner_id"] != user.id:
        raise MeetingAccessDeniedError("Solo quien organiza puede hacer esto")
    return meeting


def require_can_process(meeting_id: int, user: CurrentUser) -> None:
    """Cualquier miembro puede pedir la primera transcripción (la pide quien detiene
    la grabación); solo dueños y editores pueden sustituir una que ya existe."""
    meeting = _get_meeting(meeting_id, "owner_id,workspace_id,texto_bruto")
    role = _meeting_role(meeting, user)
    if (meeting.get("texto_bruto") or "").strip() and role not in EDIT_ROLES:
        raise MeetingAccessDeniedError("No puedes volver a transcribir esta reunión")


def require_workspace_access(workspace_id: str, user: CurrentUser) -> None:
    if not _workspace_role(workspace_id, user):
        raise MeetingAccessDeniedError("No tienes acceso a este workspace")
