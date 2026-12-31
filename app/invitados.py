"""Entrada de invitados sin cuenta a una llamada, y su sala de espera.

El invitado solo conoce el código del enlace. Al pedir entrada recibe un secreto
propio, y con él consulta si le han admitido. Solo entonces obtiene un token de
LiveKit, válido únicamente para esa sala.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from livekit import api
from pydantic import BaseModel, Field

from app.acceso import require_meeting_owner
from app.auth import CurrentUser, get_current_user
from app.database import TABLE_NAME, supabase
from app.livekit_tokens import TOKEN_TTL, MeetingAccessDeniedError
from app.procesador import MeetingNotFoundError


logger = logging.getLogger(__name__)
router = APIRouter()

OPEN_STATES = {"programada", "en_vivo"}
EARLY_ENTRY = timedelta(minutes=5)
MAX_WAITING = 50
CALL_FIELDS = (
    "doc_id,code,room_name,status,expires_at,scheduled_at,started_at,"
    "auto_record,record_video,transcribe,waiting_room"
)

# En memoria: vale para un solo proceso de uvicorn.
_hits: dict[str, deque[float]] = defaultdict(deque)


def _limit(request: Request, name: str, per_minute: int) -> None:
    now = time.monotonic()
    if len(_hits) > 10_000:
        for key in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
            del _hits[key]
    hits = _hits[f"{name}:{request.client.host if request.client else '-'}"]
    while hits and now - hits[0] > 60:
        hits.popleft()
    if len(hits) >= per_minute:
        raise HTTPException(429, "Demasiadas peticiones. Espera un minuto.")
    hits.append(now)


def _first(query: Any) -> dict[str, Any] | None:
    data = query.limit(1).execute().data
    return data[0] if data else None


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _is_open(call: dict[str, Any]) -> bool:
    return call["status"] in OPEN_STATES and _parse(call["expires_at"]) > datetime.now(
        timezone.utc
    )


def _open_call(code: str) -> dict[str, Any]:
    call = _first(supabase.table("calls").select(CALL_FIELDS).eq("code", code))
    if not call or not _is_open(call):
        raise HTTPException(404, "Ese enlace no existe o ha caducado.")
    return call


def _livekit_config() -> tuple[str, str, str]:
    values = tuple(
        (os.getenv(name) or "").strip()
        for name in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    )
    if not all(values):
        raise HTTPException(503, "El backend no tiene configurado LiveKit")
    return values  # type: ignore[return-value]


def _guest_access(call: dict[str, Any], entry: dict[str, Any]) -> dict[str, str]:
    url, key, secret = _livekit_config()
    token = (
        api.AccessToken(key, secret)
        .with_identity(f"invitado-{entry['id']}")
        .with_name(entry["name"])
        .with_metadata(json.dumps({"externo": True}))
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
    return {"estado": "admitido", "url": url, "token": token}


# ---------------------------------------------------------------- Invitado


class Solicitud(BaseModel):
    nombre: str = Field(min_length=1, max_length=80)
    acepta_grabacion: bool = False


class Secreto(BaseModel):
    secreto: str = Field(min_length=1, max_length=200)


@router.get("/invitados/{codigo}")
def ver_invitacion(codigo: str, request: Request) -> dict[str, object]:
    _limit(request, "info", 60)
    call = _open_call(codigo)
    doc = _first(
        supabase.table(TABLE_NAME).select("titulo,owner_id").eq("id", call["doc_id"])
    ) or {}
    host = _first(
        supabase.table("profiles").select("username").eq("id", doc.get("owner_id"))
    ) or {}
    started_at = call.get("started_at")
    return {
        "titulo": (doc.get("titulo") or "").strip() or "Llamada",
        "anfitrion": host.get("username") or "",
        # Quién está dentro no se cuenta a quien aún no ha sido admitido.
        "dentro": [],
        "grabar": call["auto_record"],
        "grabar_video": call["record_video"],
        "transcribir": call["transcribe"],
        "sala_espera": call["waiting_room"],
        "estado": call["status"],
        "iniciada_ms": int(_parse(started_at).timestamp() * 1000) if started_at else None,
    }


@router.post("/invitados/{codigo}/solicitudes")
def pedir_entrada(codigo: str, body: Solicitud, request: Request) -> dict[str, object]:
    _limit(request, "solicitud", 10)
    name = body.nombre.strip()
    if not name:
        raise HTTPException(422, "Escribe tu nombre.")
    if not body.acepta_grabacion:
        raise HTTPException(422, "Para entrar tienes que aceptar la grabación.")

    call = _open_call(codigo)
    now = datetime.now(timezone.utc)
    if call["waiting_room"]:
        waiting = (
            supabase.table("call_requests")
            .select("id")
            .eq("doc_id", call["doc_id"])
            .eq("status", "esperando")
            .limit(MAX_WAITING)
            .execute()
            .data
        )
        if len(waiting) >= MAX_WAITING:
            raise HTTPException(429, "La sala de espera está llena.")
    elif (
        call["status"] == "programada"
        and call.get("scheduled_at")
        and now < _parse(call["scheduled_at"]) - EARLY_ENTRY
    ):
        raise HTTPException(409, "La llamada todavía no está abierta.")

    secret = secrets.token_urlsafe(32)
    entry = (
        supabase.table("call_requests")
        .insert(
            {
                "doc_id": call["doc_id"],
                "name": name,
                "secret_hash": hashlib.sha256(secret.encode()).hexdigest(),
                "consent_at": now.isoformat(),
                "status": "esperando" if call["waiting_room"] else "admitido",
            }
        )
        .execute()
        .data[0]
    )
    access = (
        {"estado": "esperando"} if call["waiting_room"] else _guest_access(call, entry)
    )
    return {"solicitud_id": entry["id"], "secreto": secret, **access}


@router.post("/invitados/{codigo}/solicitudes/{solicitud_id}/estado")
def estado_de_solicitud(
    codigo: str, solicitud_id: UUID, body: Secreto, request: Request
) -> dict[str, str]:
    _limit(request, "estado", 300)
    entry = _first(
        supabase.table("call_requests")
        .select("id,doc_id,name,secret_hash,status")
        .eq("id", str(solicitud_id))
    )
    given = hashlib.sha256(body.secreto.encode()).hexdigest()
    if not entry or not hmac.compare_digest(entry["secret_hash"], given):
        raise HTTPException(404, "Esa solicitud no existe.")

    # Se busca por la solicitud: al terminar, la base de datos borra el código.
    call = _first(
        supabase.table("calls").select(CALL_FIELDS).eq("doc_id", entry["doc_id"])
    )
    if not call or not _is_open(call):
        return {"estado": "terminada"}
    if call["code"] != codigo:
        raise HTTPException(404, "Esa solicitud no existe.")
    if entry["status"] != "admitido":
        return {"estado": entry["status"]}
    return _guest_access(call, entry)


# ---------------------------------------------------------------- Quien organiza


def _require_host(
    meeting_id: int, current_user: CurrentUser = Depends(get_current_user)
) -> int:
    try:
        require_meeting_owner(meeting_id, current_user)
    except MeetingNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except MeetingAccessDeniedError as error:
        raise HTTPException(403, str(error)) from error
    return meeting_id


@router.get("/reuniones/{meeting_id}/sala-espera")
def sala_de_espera(meeting_id: int = Depends(_require_host)) -> dict[str, object]:
    waiting = (
        supabase.table("call_requests")
        .select("id,name")
        .eq("doc_id", meeting_id)
        .eq("status", "esperando")
        .order("created_at")
        .execute()
        .data
    )
    return {
        "en_espera": [
            {"id": row["id"], "nombre": row["name"], "externo": True} for row in waiting
        ]
    }


def _answer(meeting_id: int, solicitud_id: UUID, status: str) -> dict[str, bool]:
    updated = (
        supabase.table("call_requests")
        .update({"status": status})
        .eq("id", str(solicitud_id))
        .eq("doc_id", meeting_id)
        .eq("status", "esperando")
        .execute()
        .data
    )
    if not updated:
        raise HTTPException(404, "Esa solicitud ya no está en espera.")
    return {"ok": True}


@router.post("/reuniones/{meeting_id}/solicitudes/{solicitud_id}/admitir")
def admitir(
    solicitud_id: UUID, meeting_id: int = Depends(_require_host)
) -> dict[str, bool]:
    return _answer(meeting_id, solicitud_id, "admitido")


@router.post("/reuniones/{meeting_id}/solicitudes/{solicitud_id}/rechazar")
def rechazar(
    solicitud_id: UUID, meeting_id: int = Depends(_require_host)
) -> dict[str, bool]:
    return _answer(meeting_id, solicitud_id, "rechazado")


async def _people(client: api.LiveKitAPI, room_name: str) -> list[Any]:
    """Quién sigue dentro, sin contar el grabador. Si falla, se cierra igual sin contarlos."""
    try:
        found = await client.room.list_participants(api.ListParticipantsRequest(room=room_name))
    except Exception:
        logger.warning("No se pudo contar a la gente de %s", room_name, exc_info=True)
        return []
    return [p for p in found.participants if p.kind == api.ParticipantInfo.Kind.STANDARD]


async def _delete_room(room_name: str) -> list[Any]:
    """Cierra la sala y devuelve a quienes estaban dentro."""
    url, key, secret = _livekit_config()
    async with api.LiveKitAPI(url, key, secret) as client:
        people = await _people(client, room_name)
        try:
            await client.room.delete_room(api.DeleteRoomRequest(room=room_name))
        except api.TwirpError as error:
            # Nadie llegó a entrar, o la sala ya se había cerrado.
            if error.code != api.TwirpErrorCode.NOT_FOUND:
                raise
    return people


def _save_summary(meeting_id: int, started_at: str | None, people: list[Any]) -> None:
    """Si falla no importa: la llamada ya está cerrada."""
    # Al reintentar, la sala ya está vacía: no hay que pisar lo guardado.
    if not people:
        return
    summary = {
        "participants": len(people),
        "externals": sum(p.identity.startswith("invitado-") for p in people),
    }
    if started_at:
        elapsed = datetime.now(timezone.utc) - _parse(started_at)
        summary["duration_seconds"] = max(0, int(elapsed.total_seconds()))
    try:
        supabase.table("calls").update(summary).eq("doc_id", meeting_id).execute()
    except Exception:
        logger.exception("No se pudo guardar el resumen de la llamada %s", meeting_id)


@router.post("/reuniones/{meeting_id}/cerrar-sala")
def cerrar_sala(meeting_id: int = Depends(_require_host)) -> dict[str, bool]:
    """Desconecta a todos, también a los invitados. Se llama al terminar la llamada."""
    call = _first(
        supabase.table("calls").select("room_name,started_at").eq("doc_id", meeting_id)
    )
    if not call:
        raise HTTPException(404, "La reunión no tiene una llamada")
    try:
        people = asyncio.run(_delete_room(call["room_name"]))
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo cerrar la sala de la reunión %s", meeting_id)
        raise HTTPException(502, "No se pudo cerrar la sala") from error
    _save_summary(meeting_id, call["started_at"], people)
    return {"ok": True}
