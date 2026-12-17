"""API HTTP para iniciar el procesamiento de una reunión ya subida."""

import hmac
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.auth import CurrentUser, get_current_user
from app.consultas import (
    OpenAIConfigurationError,
    TranscriptNotFoundError,
    answer_meeting_question,
)
from app.livekit_tokens import (
    CallUnavailableError,
    LiveKitConfigurationError,
    MeetingAccessDeniedError,
    create_livekit_token,
)
from app.procesador import (
    ESTADO_EN_PROCESO,
    AudioNotFoundError,
    MeetingNotFoundError,
    ProcesoEnCursoError,
    ejecutar_procesamiento,
    marcar_procesos_interrumpidos,
    obtener_estado,
    reservar_procesamiento,
)
from app.temas import list_recurring_themes
from app.recording_api import router as recording_router
from app.recording_service import supervisor as recording_supervisor


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    marcar_procesos_interrumpidos()
    task = asyncio.create_task(recording_supervisor())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(title="API de reuniones", lifespan=lifespan)
app.include_router(recording_router)


class PreguntaRequest(BaseModel):
    pregunta: str = Field(min_length=1, max_length=2000)


allowed_origins = [
    origin.strip().rstrip("/")
    for origin in os.getenv("CORS_ORIGINS", "*").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["POST", "GET"],
    allow_headers=[
        "Authorization",
        "X-API-Key",
        "Content-Type",
        "ngrok-skip-browser-warning",
    ],
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/reuniones/{meeting_id}/livekit-token")
def obtener_token_livekit(
    meeting_id: int,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, str]:
    try:
        return create_livekit_token(meeting_id, current_user)
    except LiveKitConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MeetingAccessDeniedError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except CallUnavailableError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


def _validar_api_key(x_api_key: Optional[str]) -> None:
    expected_key = os.getenv("REUNIONES_API_KEY")
    if not expected_key:
        raise HTTPException(
            status_code=503,
            detail="El backend no tiene configurada la clave de acceso",
        )
    if not x_api_key or not hmac.compare_digest(x_api_key, expected_key):
        raise HTTPException(status_code=401, detail="API key inválida")


@app.post("/reuniones/{meeting_id}/procesar", status_code=202)
def procesar_reunion(
    meeting_id: int,
    background_tasks: BackgroundTasks,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> dict[str, object]:
    _validar_api_key(x_api_key)

    try:
        reservar_procesamiento(meeting_id)
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (AudioNotFoundError, ProcesoEnCursoError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    background_tasks.add_task(ejecutar_procesamiento, meeting_id)
    return {"id": meeting_id, "state": ESTADO_EN_PROCESO}


@app.get("/reuniones/{meeting_id}/estado")
def estado_reunion(
    meeting_id: int,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> dict[str, object]:
    _validar_api_key(x_api_key)

    try:
        return obtener_estado(meeting_id)
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/reuniones/{meeting_id}/preguntar")
def preguntar_sobre_reunion(
    meeting_id: int,
    body: PreguntaRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> dict[str, object]:
    _validar_api_key(x_api_key)
    question = body.pregunta.strip()
    if not question:
        raise HTTPException(
            status_code=422,
            detail="La pregunta no puede estar vacía",
        )

    try:
        answer = answer_meeting_question(meeting_id, question)
        return {"id": meeting_id, "pregunta": question, "respuesta": answer}
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except TranscriptNotFoundError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except OpenAIConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except Exception as error:
        logger.exception("Falló la consulta de la reunión %s", meeting_id)
        raise HTTPException(
            status_code=500,
            detail="No se pudo responder la pregunta",
        ) from error


@app.get("/workspaces/{workspace_id}/temas-recurrentes")
def temas_recurrentes(
    workspace_id: str,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> dict[str, object]:
    _validar_api_key(x_api_key)
    return {
        "workspace_id": workspace_id,
        "temas": list_recurring_themes(workspace_id),
    }
