"""Eliminar la propia cuenta y traspasar la propiedad de un workspace."""

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth import CurrentUser, get_current_user
from app.database import TABLE_NAME, all_rows, supabase
from app.procesador import AUDIO_BUCKET
from app.recording_service import recording_service


logger = logging.getLogger(__name__)
router = APIRouter()

VIDEO_BUCKET = "meeting-videos"
AVATAR_BUCKET = "avatars"
BATCH = 100


def is_live(call: dict[str, Any]) -> bool:
    """Las que nadie termina siguen "en_vivo", pero al caducar ya no se puede entrar."""
    if call["status"] != "en_vivo":
        return False
    expires_at = datetime.fromisoformat(call["expires_at"].replace("Z", "+00:00"))
    return expires_at > datetime.now(timezone.utc)


# ------------------------------------------------------------ Traspasar workspace


class Traspaso(BaseModel):
    usuario_id: UUID


def set_role(workspace_id: str, user_id: str, role: str) -> bool:
    updated = (
        supabase.table("workspace_members")
        .update({"role": role})
        .eq("workspace_id", workspace_id)
        .eq("user_id", user_id)
        .execute()
        .data
    )
    return bool(updated)


def member_roles(workspace_id: str) -> dict[str, str]:
    members = all_rows("workspace_members", "user_id,role", "user_id", workspace_id=workspace_id)
    return {row["user_id"]: row["role"] for row in members}


def transfer(workspace: str, owner: str, target: str, roles: dict[str, str]) -> None:
    """Quien lo cede se queda como editor."""
    if target == owner:
        raise HTTPException(409, "Esa persona ya es la propietaria")
    # Primero se nombra al nuevo: si algo falla a medias, nunca queda sin propietario.
    if target not in roles or not set_role(workspace, target, "owner"):
        raise HTTPException(404, "Esa persona no es miembro del workspace")
    try:
        supabase.table("workspaces").update({"created_by": target}).eq("id", workspace).execute()
        set_role(workspace, owner, "editor")
    except Exception as error:
        logger.exception("Falló el traspaso del workspace %s", workspace)
        supabase.table("workspaces").update({"created_by": owner}).eq("id", workspace).execute()
        set_role(workspace, target, roles[target])
        raise HTTPException(502, "No se pudo traspasar el workspace") from error


def delete_workspace(workspace: str) -> None:
    """Sus reuniones no se borran: vuelven a ser privadas de su autor."""
    supabase.table(TABLE_NAME).update({"workspace_id": None}).eq(
        "workspace_id", workspace
    ).execute()
    supabase.table("workspaces").delete().eq("id", workspace).execute()


@router.post("/workspaces/{workspace_id}/transferir")
def transferir_workspace(
    workspace_id: UUID, body: Traspaso, user: CurrentUser = Depends(get_current_user)
) -> dict[str, bool]:
    workspace = str(workspace_id)
    roles = member_roles(workspace)
    if roles.get(user.id) != "owner":
        raise HTTPException(403, "Solo el propietario puede traspasar el workspace")
    transfer(workspace, user.id, str(body.usuario_id), roles)
    return {"ok": True}


# ---------------------------------------------------------------- Eliminar cuenta


class Confirmacion(BaseModel):
    username: str = Field(max_length=100)


def _plan(user_id: str) -> dict[str, Any]:
    """Qué pasa con cada cosa: lo compartido se conserva y lo demás se borra."""
    owned = [
        row["workspace_id"]
        for row in all_rows(
            "workspace_members", "workspace_id,role", "workspace_id", user_id=user_id
        )
        if row["role"] == "owner"
    ]
    shared, alone = [], []
    for workspace in owned:
        members = all_rows("workspace_members", "user_id", "user_id", workspace_id=workspace)
        (shared if len(members) > 1 else alone).append(workspace)

    delete, hand_over, busy = [], [], 0
    for doc in all_rows(TABLE_NAME, "id,workspace_id,audio_path,video_path", "id", owner_id=user_id):
        calls = all_rows("calls", "doc_id,status,expires_at", "doc_id", doc_id=doc["id"])
        busy += any(map(is_live, calls)) or recording_service.has_unfinished(doc["id"])
        if doc["workspace_id"] is None or doc["workspace_id"] in alone:
            delete.append(doc)
        elif doc["workspace_id"] not in shared:
            hand_over.append(doc)
    return {
        "shared": shared,
        "alone": alone,
        "delete": delete,
        "hand_over": hand_over,
        "busy": busy,
    }


def _remove_files(bucket: str, paths: list[str]) -> None:
    for start in range(0, len(paths), BATCH):
        supabase.storage.from_(bucket).remove(paths[start : start + BATCH])


def _remove_folder(bucket: str, folder: str) -> None:
    files = supabase.storage.from_(bucket).list(folder, {"limit": 1000})
    _remove_files(bucket, [f"{folder}/{file['name']}" for file in files])


def workspace_owner(workspace_id: str) -> str:
    return next(user for user, role in member_roles(workspace_id).items() if role == "owner")


def _delete_account(user_id: str, plan: dict[str, Any]) -> None:
    """Cada paso se puede repetir: si uno falla, al reintentar sigue donde se quedó.
    Los archivos van antes que sus reuniones, que son las que saben dónde están."""
    for doc in plan["hand_over"]:
        owner = workspace_owner(doc["workspace_id"])
        supabase.table(TABLE_NAME).update({"owner_id": owner}).eq("id", doc["id"]).execute()

    _remove_files(AUDIO_BUCKET, [d["audio_path"] for d in plan["delete"] if d["audio_path"]])
    _remove_files(VIDEO_BUCKET, [d["video_path"] for d in plan["delete"] if d["video_path"]])
    for doc in plan["delete"]:
        _remove_folder(AUDIO_BUCKET, f"livekit/{doc['id']}")
        supabase.table(TABLE_NAME).delete().eq("id", doc["id"]).execute()

    for workspace in plan["alone"]:
        delete_workspace(workspace)

    supabase.table("call_requests").delete().eq("user_id", user_id).execute()
    _remove_folder(AVATAR_BUCKET, user_id)
    supabase.auth.admin.delete_user(user_id)


def deletion_preview(user_id: str) -> dict[str, Any]:
    plan = _plan(user_id)
    names = {
        row["id"]: row["name"]
        for row in all_rows("workspaces", "id,name", "id", created_by=user_id)
    }
    return {
        "workspaces_compartidos": [
            {"id": workspace, "nombre": names.get(workspace, "Workspace")}
            for workspace in plan["shared"]
        ],
        "llamadas_abiertas": plan["busy"],
        "workspaces": len(plan["alone"]),
        "reuniones_borradas": len(plan["delete"]),
        "reuniones_traspasadas": len(plan["hand_over"]),
    }


def delete_account(user_id: str) -> None:
    plan = _plan(user_id)
    if plan["shared"]:
        raise HTTPException(409, "Antes hay que traspasar o eliminar los workspaces compartidos")
    if plan["busy"]:
        raise HTTPException(409, "Antes hay que terminar las llamadas y grabaciones en curso")
    try:
        _delete_account(user_id, plan)
    except Exception as error:
        logger.exception("No se pudo eliminar del todo la cuenta %s", user_id)
        raise HTTPException(
            502, "No se pudo eliminar la cuenta del todo. Inténtalo otra vez."
        ) from error
    logger.info("Cuenta %s eliminada", user_id)


@router.get("/mi-cuenta/eliminacion")
def previsualizar_eliminacion(user: CurrentUser = Depends(get_current_user)) -> dict[str, Any]:
    return deletion_preview(user.id)


@router.post("/mi-cuenta/eliminar")
def eliminar_cuenta(
    body: Confirmacion, user: CurrentUser = Depends(get_current_user)
) -> dict[str, bool]:
    profiles = all_rows("profiles", "username", "id", id=user.id)
    if not profiles or body.username.strip() != profiles[0]["username"]:
        raise HTTPException(422, "El nombre de usuario no coincide")
    delete_account(user.id)
    return {"ok": True}
