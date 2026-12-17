"""HTTP de grabaciones y webhook autenticado de LiveKit."""

import asyncio
import logging
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from livekit import api

from app.auth import CurrentUser, get_current_user
from app.livekit_egress import room_exists
from app.livekit_tokens import (CallUnavailableError, MeetingAccessDeniedError,
                                authorize_meeting, authorized_call)
from app.procesador import MeetingNotFoundError
from app.recording_config import RecordingConfigurationError, RecordingSettings
from app.recording_service import receive_event
from app import recordings_store as store

router = APIRouter()
logger = logging.getLogger(__name__)


def settings_or_503() -> RecordingSettings:
    try:
        return RecordingSettings.load()
    except RecordingConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def authorize(meeting_id: int, user: CurrentUser, *, require_call: bool = False):
    try:
        return authorized_call(meeting_id, user) if require_call else authorize_meeting(meeting_id, user)
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MeetingAccessDeniedError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except CallUnavailableError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


async def wait_for_egress(row: dict, settings: RecordingSettings) -> dict:
    """Return an Egress ID when known; timeouts never trigger a second start."""
    deadline = time.monotonic() + settings.start_timeout + 45
    while True:
        if row["status"] in {"failed", "cancelled"}:
            raise HTTPException(status_code=503, detail={"message": "No se pudo iniciar la grabación",
                                                         "recording_id": row["id"],
                                                         "egress_id": row.get("egress_id")})
        if row.get("egress_id"):
            return store.public_recording(row)
        if time.monotonic() >= deadline:
            raise HTTPException(status_code=503, detail={
                "message": "Inicio pendiente de reconciliación; consulta el estado antes de reintentar",
                "recording_id": row["id"],
            })
        await asyncio.sleep(1)
        updated = await asyncio.to_thread(store.get, row["id"])
        if not updated:
            raise HTTPException(status_code=503, detail="La reserva de grabación no está disponible")
        row = updated


@router.post("/reuniones/{meeting_id}/grabacion/iniciar", status_code=202)
async def iniciar_grabacion(meeting_id: int, user: CurrentUser = Depends(get_current_user)):
    call = await asyncio.to_thread(authorize, meeting_id, user, require_call=True)
    settings = settings_or_503()
    existing = await asyncio.to_thread(store.latest, meeting_id)
    if existing and existing["status"] in store.ACTIVE:
        return await wait_for_egress(existing, settings)
    try:
        if not await room_exists(settings, call["room_name"]):
            raise HTTPException(status_code=409, detail="La sala LiveKit no está activa")
    except HTTPException:
        raise
    except Exception as error:
        logger.warning("No se pudo comprobar la sala LiveKit: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="LiveKit no está disponible") from error
    row = await asyncio.to_thread(store.reserve, meeting_id, call["room_name"], settings.bucket)
    return await wait_for_egress(row, settings)


@router.post("/reuniones/{meeting_id}/grabacion/detener", status_code=202)
def detener_grabacion(meeting_id: int, user: CurrentUser = Depends(get_current_user)):
    authorize(meeting_id, user)
    row = store.first(store.rpc("recording_request_stop", p_doc_id=meeting_id))
    if row is None:
        row = store.latest(meeting_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No hay grabación para esta llamada")
    return store.public_recording(row)


@router.get("/reuniones/{meeting_id}/grabacion/estado")
def estado_grabacion(meeting_id: int, user: CurrentUser = Depends(get_current_user)):
    authorize(meeting_id, user)
    row = store.latest(meeting_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No hay grabación para esta llamada")
    return store.public_recording(row)


@router.get("/reuniones/{meeting_id}/grabacion/url")
def url_grabacion(meeting_id: int, user: CurrentUser = Depends(get_current_user)):
    authorize(meeting_id, user)
    row = store.latest(meeting_id)
    if not row or row["status"] != "complete":
        raise HTTPException(status_code=409, detail="La grabación no está disponible")
    result = store.supabase.storage.from_(row["bucket"]).create_signed_url(row["object_path"], 60)
    return {"url": result["signedURL"], "expires_in": 60}


@router.post("/webhooks/livekit")
async def livekit_webhook(request: Request):
    authorization = request.headers.get("Authorization", "").strip()
    if authorization.lower().startswith("bearer "):
        authorization = authorization[7:].strip()
    key, secret = os.getenv("LIVEKIT_API_KEY"), os.getenv("LIVEKIT_API_SECRET")
    if not key or not secret:
        raise HTTPException(status_code=503, detail="LiveKit no está configurado")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 1024 * 1024:
            raise HTTPException(status_code=413, detail="Webhook demasiado grande")
    try:
        receiver = api.WebhookReceiver(api.TokenVerifier(key, secret))
        event = receiver.receive(body.decode("utf-8"), authorization)
    except Exception as error:
        raise HTTPException(status_code=401, detail="Firma de webhook inválida") from error
    try:
        await receive_event(event, settings_or_503())
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Evento Egress inválido") from error
    except HTTPException:
        raise
    except Exception as error:
        logger.warning("No se pudo procesar el webhook LiveKit: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="Webhook pendiente de reconciliación") from error
    return {"status": "ok"}
