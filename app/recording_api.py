"""Endpoints HTTP para controlar grabaciones y recibir eventos de LiveKit."""

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request

from app.auth import CurrentUser, get_current_user
from app.livekit_egress import decode_livekit_webhook
from app.livekit_tokens import CallUnavailableError, MeetingAccessDeniedError
from app.procesador import MeetingNotFoundError
from app.recording_config import (
    RecordingConfigurationError,
    load_recording_config,
)
from app.recording_service import (
    RecordingConflictError,
    RecordingUnavailableError,
    recording_service,
)


logger = logging.getLogger(__name__)
router = APIRouter()


def _recording_http_error(error: Exception) -> HTTPException:
    if isinstance(error, MeetingNotFoundError):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, MeetingAccessDeniedError):
        return HTTPException(status_code=403, detail=str(error))
    if isinstance(error, (CallUnavailableError, RecordingConflictError)):
        return HTTPException(status_code=409, detail=str(error))
    if isinstance(error, RecordingConfigurationError):
        return HTTPException(status_code=503, detail=str(error))
    if isinstance(error, RecordingUnavailableError):
        return HTTPException(status_code=503, detail=str(error))
    return HTTPException(status_code=500, detail="No se pudo completar la operación")


@router.post("/reuniones/{meeting_id}/grabacion/iniciar", status_code=202)
async def iniciar_grabacion(
    meeting_id: int,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    try:
        return await recording_service.start_recording(meeting_id, current_user)
    except Exception as error:
        mapped_error = _recording_http_error(error)
        if mapped_error.status_code == 500:
            logger.exception("Error inesperado al iniciar la reunión %s", meeting_id)
        raise mapped_error from error


@router.post("/reuniones/{meeting_id}/grabacion/detener", status_code=202)
async def detener_grabacion(
    meeting_id: int,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    try:
        return await recording_service.stop_recording(meeting_id, current_user)
    except Exception as error:
        mapped_error = _recording_http_error(error)
        if mapped_error.status_code == 500:
            logger.exception("Error inesperado al detener la reunión %s", meeting_id)
        raise mapped_error from error


@router.get("/reuniones/{meeting_id}/grabacion/estado")
async def estado_grabacion(
    meeting_id: int,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    try:
        return await recording_service.get_recording_status(meeting_id, current_user)
    except Exception as error:
        raise _recording_http_error(error) from error


@router.post("/webhooks/livekit")
async def recibir_webhook_livekit(
    request: Request,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(default=None),
) -> dict[str, str]:
    if not authorization:
        raise HTTPException(status_code=401, detail="Falta la firma del webhook")

    try:
        config = load_recording_config()
    except RecordingConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error

    try:
        event = decode_livekit_webhook(
            config, await request.body(), authorization
        )
    except Exception as error:
        logger.warning("Se rechazó un webhook de LiveKit con firma inválida")
        raise HTTPException(status_code=401, detail="Firma del webhook inválida") from error

    try:
        finished = await asyncio.to_thread(
            recording_service.handle_egress_event, event, config
        )
    except Exception as error:
        logger.exception("Falló el procesamiento del webhook de LiveKit %s", event.id)
        raise HTTPException(
            status_code=500, detail="No se pudo procesar el evento"
        ) from error

    if finished:
        background_tasks.add_task(recording_service.stop_ec2_if_idle)
    return {"status": "ok"}
