"""API HTTP para iniciar el procesamiento de una reunión ya subida."""

import logging
import os
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.acceso import (
    require_can_process,
    require_meeting_access,
    require_workspace_access,
)
from app.admin import account_router, router as admin_router
from app.auth import CurrentUser, get_current_user
from app.consultas import (
    OpenAIConfigurationError,
    TranscriptNotFoundError,
    answer_meeting_question,
)
from app.cuenta import router as own_account_router
from app.invitados import router as guests_router
from app.livekit_tokens import (
    CallUnavailableError,
    LiveKitConfigurationError,
    MeetingAccessDeniedError,
    create_livekit_token,
)
from app.recording_api import router as recording_router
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


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    marcar_procesos_interrumpidos()
    yield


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
        # Ya no se usa: se admite mientras quede algún frontend antiguo que la envíe.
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


@app.post("/reuniones/{meeting_id}/procesar", status_code=202)
def procesar_reunion(
    meeting_id: int,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    try:
        require_can_process(meeting_id, current_user)
        reservar_procesamiento(meeting_id)
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MeetingAccessDeniedError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except (AudioNotFoundError, ProcesoEnCursoError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    background_tasks.add_task(ejecutar_procesamiento, meeting_id)
    return {"id": meeting_id, "state": ESTADO_EN_PROCESO}


@app.get("/reuniones/{meeting_id}/estado")
def estado_reunion(
    meeting_id: int,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    try:
        require_meeting_access(meeting_id, current_user)
        return obtener_estado(meeting_id)
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MeetingAccessDeniedError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


@app.post("/reuniones/{meeting_id}/preguntar")
def preguntar_sobre_reunion(
    meeting_id: int,
    body: PreguntaRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    question = body.pregunta.strip()
    if not question:
        raise HTTPException(
            status_code=422,
            detail="La pregunta no puede estar vacía",
        )

    try:
        require_meeting_access(meeting_id, current_user)
        answer = answer_meeting_question(meeting_id, question)
        return {"id": meeting_id, "pregunta": question, "respuesta": answer}
    except MeetingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MeetingAccessDeniedError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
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
    workspace_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    try:
        require_workspace_access(str(workspace_id), current_user)
    except MeetingAccessDeniedError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    return {
        "workspace_id": str(workspace_id),
        "temas": list_recurring_themes(str(workspace_id)),
    }


app.include_router(guests_router)
app.include_router(account_router)
app.include_router(own_account_router)
app.include_router(admin_router)
