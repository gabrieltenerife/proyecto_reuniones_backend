"""Llamadas en vivo con LiveKit y grabación en el servidor con Egress.

El contrato con el frontend está en su docs/llamadas-api.md.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from livekit import api as lk
from pydantic import BaseModel, Field

from app.database import TABLE_NAME, supabase
from app.procesador import AUDIO_BUCKET, process_meeting
from app.union import unir


ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

logger = logging.getLogger(__name__)
router = APIRouter()

VIDEO_BUCKET = os.getenv("SUPABASE_VIDEO_BUCKET", "meeting-videos")
# La carpeta que el contenedor de Egress ve como /out.
RECORDINGS_DIR = Path(os.getenv("EGRESS_DIR", ROOT_DIR / "grabaciones"))
OPEN_STATES = ("programada", "en_vivo")

# Un solo proceso de uvicorn: basta con un cerrojo para no grabar dos veces.
_recording_lock = threading.RLock()
_paused: set[int] = set()
_finishing: set[int] = set()
_people: dict[int, dict[str, bool]] = defaultdict(dict)


# ---------------------------------------------------------------- LiveKit


def _config(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise HTTPException(503, f"Falta {name} en el .env del backend.")
    return value


def _livekit(operation):
    """Ejecuta una operación contra la API de LiveKit desde código síncrono."""
    url = _config("LIVEKIT_URL").replace("ws", "http", 1)
    key, secret = _config("LIVEKIT_API_KEY"), _config("LIVEKIT_API_SECRET")

    async def run():
        async with lk.LiveKitAPI(url, key, secret) as client:
            return await operation(client)

    try:
        return asyncio.run(run())
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("LiveKit no respondió")
        raise HTTPException(502, "No se pudo contactar con el servidor de llamadas.") from error


def _room(name: str):
    rooms = _livekit(lambda c: c.room.list_rooms(lk.ListRoomsRequest(names=[name]))).rooms
    return rooms[0] if rooms else None


def _ensure_room(call: dict, title: str):
    room = _room(call["room_name"])
    if room:
        return room
    metadata = {
        "titulo": title,
        "iniciada_en": call.get("started_at"),
        "transcribir": call["transcribe"],
        "grabado_segundos": 0,
        "grabando_desde": None,
    }
    return _livekit(
        lambda c: c.room.create_room(
            lk.CreateRoomRequest(
                name=call["room_name"],
                empty_timeout=10 * 60,
                # Salir no termina la llamada: hay margen para volver.
                departure_timeout=5 * 60,
                metadata=json.dumps(metadata),
            )
        )
    )


def _token(room: str, identity: str, name: str, external: bool, host: bool) -> str:
    return (
        lk.AccessToken(_config("LIVEKIT_API_KEY"), _config("LIVEKIT_API_SECRET"))
        .with_identity(identity)
        .with_name(name)
        .with_metadata(json.dumps({"externo": external, "anfitrion": host}))
        .with_ttl(timedelta(hours=12))
        .with_grants(
            lk.VideoGrants(
                room_join=True,
                room=room,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
            )
        )
        .to_jwt()
    )


# ---------------------------------------------------------------- Grabación


def _active_egresses(room_name: str) -> list:
    return list(
        _livekit(
            lambda c: c.egress.list_egress(lk.ListEgressRequest(room_name=room_name, active=True))
        ).items
    )


def _set_recording_state(call: dict, recording: bool) -> None:
    supabase.table("calls").update({"recording": recording}).eq("doc_id", call["doc_id"]).execute()
    room = _room(call["room_name"])
    if not room:
        return
    metadata = json.loads(room.metadata or "{}")
    since = metadata.get("grabando_desde")
    if recording:
        metadata["grabando_desde"] = since or _now()
    else:
        if since:
            elapsed = datetime.now(timezone.utc) - _parse(since)
            metadata["grabado_segundos"] = metadata.get("grabado_segundos", 0) + int(
                elapsed.total_seconds()
            )
        metadata["grabando_desde"] = None
    _livekit(
        lambda c: c.room.update_room_metadata(
            lk.UpdateRoomMetadataRequest(room=call["room_name"], metadata=json.dumps(metadata))
        )
    )


def _start_egress(room_name: str, path: str, video: bool) -> None:
    if video:
        # Poco bitrate a propósito: Supabase gratuito no admite más de 50 MB.
        output = lk.EncodedFileOutput(file_type=lk.EncodedFileType.MP4, filepath=path)
        options = lk.EncodingOptions(
            width=1280, height=720, framerate=15, video_bitrate=800, audio_bitrate=64
        )
    else:
        # OpenAI no admite más de 25 MB: a 32 kbps caben unos 100 minutos.
        output = lk.EncodedFileOutput(file_type=lk.EncodedFileType.OGG, filepath=path)
        options = lk.EncodingOptions(audio_bitrate=32, audio_frequency=48000)
    _livekit(
        lambda c: c.egress.start_room_composite_egress(
            lk.RoomCompositeEgressRequest(
                room_name=room_name,
                audio_only=not video,
                file_outputs=[output],
                advanced=options,
            )
        )
    )


def start_recording(call: dict) -> None:
    with _recording_lock:
        _paused.discard(call["doc_id"])
        if _active_egresses(call["room_name"]):
            return
        folder = RECORDINGS_DIR / str(call["doc_id"])
        folder.mkdir(parents=True, exist_ok=True)
        # Egress corre con otro usuario dentro del contenedor.
        folder.chmod(0o777)
        stamp = int(time.time() * 1000)
        base = f"/out/{call['doc_id']}"
        _start_egress(call["room_name"], f"{base}/audio-{stamp}.ogg", video=False)
        if call["record_video"]:
            try:
                _start_egress(call["room_name"], f"{base}/video-{stamp}.mp4", video=True)
            except HTTPException:
                logger.error("No se pudo grabar el vídeo de la reunión %s", call["doc_id"])
        _set_recording_state(call, True)


def stop_recording(call: dict) -> None:
    with _recording_lock:
        for egress in _active_egresses(call["room_name"]):
            try:
                _livekit(
                    lambda c, i=egress.egress_id: c.egress.stop_egress(
                        lk.StopEgressRequest(egress_id=i)
                    )
                )
            except HTTPException:
                # Ya se había parado solo.
                logger.warning("No se pudo detener el egress %s", egress.egress_id)
        _set_recording_state(call, False)


# ---------------------------------------------------------------- Al terminar


def _upload(bucket: str, path: Path, object_name: str, content_type: str) -> str:
    with path.open("rb") as file:
        supabase.storage.from_(bucket).upload(
            object_name, file, {"content-type": content_type, "upsert": "true"}
        )
    return object_name


def finish_call(doc_id: int) -> None:
    """Junta lo grabado, lo sube a Supabase y lo transcribe. Se ejecuta una vez."""
    with _recording_lock:
        call = _call(doc_id)
        if not call or doc_id in _finishing or call["status"] in ("terminada", "error"):
            return
        _finishing.add(doc_id)

    try:
        duration = None
        if call.get("started_at"):
            duration = int(
                (datetime.now(timezone.utc) - _parse(call["started_at"])).total_seconds()
            )
        _update_call(doc_id, status="procesando", recording=False, duration_seconds=duration)

        # Egress tarda unos segundos en cerrar los archivos.
        for _ in range(90):
            if not _active_egresses(call["room_name"]):
                break
            time.sleep(2)

        folder = RECORDINGS_DIR / str(doc_id)
        stored: dict[str, str] = {}
        for kind, extension, bucket, content_type, column in (
            ("audio", "ogg", AUDIO_BUCKET, "audio/ogg", "audio_path"),
            ("video", "mp4", VIDEO_BUCKET, "video/mp4", "video_path"),
        ):
            parts = sorted(
                p for p in folder.glob(f"{kind}-*.{extension}") if p.stat().st_size > 0
            )
            if not parts:
                continue
            try:
                whole = unir(parts, folder / f"{kind}.{extension}")
                # Suelto en el bucket y con un id propio, igual que los archivos
                # que sube la aplicación.
                stored[column] = _upload(bucket, whole, f"{uuid.uuid4()}.{extension}", content_type)
            except Exception:
                # El archivo se queda en la carpeta para subirlo a mano.
                logger.exception("No se pudo subir el %s de la reunión %s", kind, doc_id)
                if kind == "audio":
                    raise

        if stored:
            supabase.table(TABLE_NAME).update(stored).eq("id", doc_id).execute()

        if "audio_path" in stored and call["transcribe"]:
            process_meeting(doc_id)
            supabase.table(TABLE_NAME).update({"state": "Transcripción hecha"}).eq(
                "id", doc_id
            ).execute()

        _update_call(doc_id, status="terminada")
    except Exception:
        logger.exception("Falló el cierre de la llamada %s", doc_id)
        _update_call(doc_id, status="error")
    finally:
        _finishing.discard(doc_id)
        _people.pop(doc_id, None)
        _paused.discard(doc_id)


# ---------------------------------------------------------------- Datos y permisos


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _first(query) -> Optional[dict]:
    data = query.limit(1).execute().data
    return data[0] if data else None


def _call(doc_id: int) -> Optional[dict]:
    return _first(supabase.table("calls").select("*").eq("doc_id", doc_id))


def _doc(doc_id: int) -> Optional[dict]:
    return _first(
        supabase.table(TABLE_NAME).select("id, titulo, owner_id, workspace_id").eq("id", doc_id)
    )


def _update_call(doc_id: int, **values: Any) -> None:
    supabase.table("calls").update(values).eq("doc_id", doc_id).execute()


def _user(authorization: Optional[str]):
    token = (authorization or "").removeprefix("Bearer ").strip()
    if token:
        try:
            response = supabase.auth.get_user(token)
            if response and response.user:
                return response.user
        except Exception:
            logger.info("Sesión no válida", exc_info=True)
    return None


def _require_user(authorization: Optional[str]):
    user = _user(authorization)
    if not user:
        raise HTTPException(401, "Inicia sesión otra vez.")
    return user


def _username(user_id: str) -> str:
    profile = _first(supabase.table("profiles").select("username").eq("id", user_id))
    return (profile or {}).get("username") or "Participante"


def _workspace_role(workspace_id: Optional[str], user_id: str) -> Optional[str]:
    if not workspace_id:
        return None
    workspace = _first(supabase.table("workspaces").select("created_by").eq("id", workspace_id))
    if workspace and workspace["created_by"] == user_id:
        return "owner"
    member = _first(
        supabase.table("workspace_members")
        .select("role")
        .eq("workspace_id", workspace_id)
        .eq("user_id", user_id)
    )
    return member["role"] if member else None


def _can_edit(doc: dict, user_id: str) -> bool:
    return doc["owner_id"] == user_id or _workspace_role(doc["workspace_id"], user_id) in (
        "owner",
        "editor",
    )


def _can_join(doc: dict, call: dict, user) -> bool:
    if doc["owner_id"] == user.id or _workspace_role(doc["workspace_id"], user.id):
        return True
    # Sin correo confirmado, registrarse con el de otro daría sus invitaciones.
    return bool(user.email_confirmed_at) and (user.email or "").lower() in call["invitees"]


def _host_call(meeting_id: int, authorization: Optional[str]) -> tuple[dict, dict]:
    user = _require_user(authorization)
    call, doc = _call(meeting_id), _doc(meeting_id)
    if not call or not doc:
        raise HTTPException(404, "Esa llamada no existe.")
    if not _can_edit(doc, user.id):
        raise HTTPException(403, "Solo quien organiza puede hacer esto.")
    return call, doc


def _require_open(call: dict) -> None:
    if call["status"] not in OPEN_STATES:
        raise HTTPException(409, "La llamada ya ha terminado.")


# ---------------------------------------------------------------- Rutas del anfitrión


class NuevaLlamada(BaseModel):
    codigo: str = Field(pattern=r"^[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}$")
    titulo: str = Field(min_length=1, max_length=200)
    workspace_id: Optional[str] = None
    programada_para: Optional[datetime] = None
    invitados: list[str] = Field(default_factory=list, max_length=50)
    grabar: bool = True
    grabar_video: bool = False
    transcribir: bool = True
    sala_espera: bool = True


@router.post("/llamadas")
def crear_llamada(
    body: NuevaLlamada, authorization: Optional[str] = Header(default=None)
) -> dict[str, object]:
    user = _require_user(authorization)
    if body.workspace_id and _workspace_role(body.workspace_id, user.id) not in (
        "owner",
        "editor",
    ):
        raise HTTPException(403, "No puedes crear reuniones en ese espacio de trabajo.")
    if _first(supabase.table("calls").select("doc_id").eq("code", body.codigo)):
        raise HTTPException(409, "Ese enlace ya está en uso. Vuelve a abrir el formulario.")

    invited = sorted({email.strip().lower() for email in body.invitados if email.strip()})
    if invited:
        accounts = supabase.rpc("find_accounts_by_email", {"p_emails": invited}).execute().data
        missing = set(invited) - {account["email"] for account in accounts or []}
        if missing:
            raise HTTPException(422, f"No tienen cuenta: {', '.join(sorted(missing))}")

    title = body.titulo.strip()
    doc_id = (
        supabase.table(TABLE_NAME)
        .insert({"titulo": title, "owner_id": user.id, "workspace_id": body.workspace_id})
        .execute()
        .data[0]["id"]
    )
    scheduled = body.programada_para.isoformat() if body.programada_para else None
    try:
        call = (
            supabase.table("calls")
            .insert(
                {
                    "doc_id": doc_id,
                    "code": body.codigo,
                    "room_name": f"call-{doc_id}",
                    "status": "programada" if scheduled else "en_vivo",
                    "auto_record": body.grabar,
                    "record_video": body.grabar_video,
                    "transcribe": body.transcribir,
                    "waiting_room": body.sala_espera,
                    "scheduled_at": scheduled,
                    "invitees": invited,
                }
            )
            .execute()
            .data[0]
        )
        if not scheduled:
            _ensure_room(call, title)
    except Exception:
        # Sin llamada no debe quedar una reunión vacía en la lista.
        supabase.table(TABLE_NAME).delete().eq("id", doc_id).execute()
        raise
    return {"meeting_id": doc_id, "codigo": body.codigo}


@router.post("/llamadas/{meeting_id}/token")
def token_de_llamada(
    meeting_id: int, authorization: Optional[str] = Header(default=None)
) -> dict[str, object]:
    user = _require_user(authorization)
    call, doc = _call(meeting_id), _doc(meeting_id)
    if not call or not doc or not _can_join(doc, call, user):
        raise HTTPException(404, "Esa llamada no existe o no puedes entrar.")
    _require_open(call)
    _ensure_room(call, doc["titulo"])
    host = _can_edit(doc, user.id)
    return {
        "url": _config("LIVEKIT_URL"),
        "token": _token(call["room_name"], f"u-{user.id}", _username(user.id), False, host),
        "titulo": doc["titulo"],
        "codigo": call["code"],
        "anfitrion": host,
    }


@router.get("/llamadas/{meeting_id}")
def estado_de_llamada(
    meeting_id: int, authorization: Optional[str] = Header(default=None)
) -> dict[str, object]:
    _host_call(meeting_id, authorization)
    waiting = (
        supabase.table("call_requests")
        .select("id, name, user_id")
        .eq("doc_id", meeting_id)
        .eq("status", "esperando")
        .order("created_at")
        .execute()
        .data
    )
    return {
        "en_espera": [
            {"id": r["id"], "nombre": r["name"], "externo": r["user_id"] is None} for r in waiting
        ]
    }


@router.post("/llamadas/{meeting_id}/solicitudes/{request_id}/admitir")
def admitir(
    meeting_id: int, request_id: str, authorization: Optional[str] = Header(default=None)
) -> dict[str, bool]:
    _host_call(meeting_id, authorization)
    supabase.table("call_requests").update({"status": "admitido"}).eq("id", request_id).eq(
        "doc_id", meeting_id
    ).execute()
    return {"ok": True}


class Grabacion(BaseModel):
    grabar: bool


@router.post("/llamadas/{meeting_id}/grabacion")
def grabacion(
    meeting_id: int, body: Grabacion, authorization: Optional[str] = Header(default=None)
) -> dict[str, bool]:
    call, _ = _host_call(meeting_id, authorization)
    _require_open(call)
    if body.grabar:
        start_recording(call)
    else:
        _paused.add(meeting_id)
        stop_recording(call)
    return {"ok": True}


@router.post("/llamadas/{meeting_id}/terminar")
def terminar(
    meeting_id: int,
    tasks: BackgroundTasks,
    authorization: Optional[str] = Header(default=None),
) -> dict[str, bool]:
    call, _ = _host_call(meeting_id, authorization)
    if call["status"] in OPEN_STATES:
        _paused.add(meeting_id)
        stop_recording(call)
        if _room(call["room_name"]):
            _livekit(
                lambda c: c.room.delete_room(lk.DeleteRoomRequest(room=call["room_name"]))
            )
        tasks.add_task(finish_call, meeting_id)
    return {"ok": True}


# ---------------------------------------------------------------- Rutas de invitados

_hits: dict[str, deque] = defaultdict(deque)


def _limit(request: Request, name: str, per_minute: int) -> None:
    key = f"{name}:{request.client.host if request.client else '-'}"
    now = time.monotonic()
    hits = _hits[key]
    while hits and now - hits[0] > 60:
        hits.popleft()
    if len(hits) >= per_minute:
        raise HTTPException(429, "Demasiadas peticiones. Espera un minuto.")
    hits.append(now)


def _open_call_by_code(code: str) -> tuple[dict, dict]:
    call = _first(supabase.table("calls").select("*").eq("code", code))
    if not call or _parse(call["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(404, "Ese enlace no existe o ha caducado.")
    return call, _doc(call["doc_id"])


@router.get("/invitados/{codigo}")
def invitacion(codigo: str, request: Request) -> dict[str, object]:
    _limit(request, "info", 60)
    call, doc = _open_call_by_code(codigo)
    inside = []
    if _room(call["room_name"]):
        participants = _livekit(
            lambda c: c.room.list_participants(
                lk.ListParticipantsRequest(room=call["room_name"])
            )
        ).participants
        inside = [p.name for p in participants if p.identity.startswith(("u-", "g-"))]
    return {
        "titulo": doc["titulo"],
        "anfitrion": _username(doc["owner_id"]),
        "dentro": inside,
        "grabar": call["auto_record"],
        "grabar_video": call["record_video"],
        "transcribir": call["transcribe"],
        "sala_espera": call["waiting_room"],
        "estado": call["status"],
    }


class Solicitud(BaseModel):
    nombre: str = Field(min_length=1, max_length=80)
    acepta_grabacion: bool = False


def _guest_access(call: dict, doc: dict, entry: dict) -> dict[str, object]:
    _ensure_room(call, doc["titulo"])
    identity = f"g-{entry['id']}"
    return {
        "estado": "admitido",
        "url": _config("LIVEKIT_URL"),
        "token": _token(
            call["room_name"], identity, entry["name"], entry["user_id"] is None, False
        ),
    }


@router.post("/invitados/{codigo}/solicitudes")
def pedir_entrada(
    codigo: str,
    body: Solicitud,
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> dict[str, object]:
    _limit(request, "solicitud", 10)
    if not body.acepta_grabacion:
        raise HTTPException(422, "Para entrar tienes que aceptar la grabación.")
    name = body.nombre.strip()
    if not name:
        raise HTTPException(422, "Escribe tu nombre.")
    call, doc = _open_call_by_code(codigo)
    _require_open(call)

    user = _user(authorization)
    team = bool(user and _can_join(doc, call, user))
    secret = secrets.token_urlsafe(32)
    admitted = team or not call["waiting_room"]
    entry = (
        supabase.table("call_requests")
        .insert(
            {
                "doc_id": call["doc_id"],
                "name": name,
                "secret_hash": hashlib.sha256(secret.encode()).hexdigest(),
                "user_id": user.id if team else None,
                "consent_at": _now(),
                "status": "admitido" if admitted else "esperando",
            }
        )
        .execute()
        .data[0]
    )
    access = _guest_access(call, doc, entry) if admitted else {"estado": "esperando"}
    return {"solicitud_id": entry["id"], "secreto": secret, **access}


class Secreto(BaseModel):
    secreto: str = Field(max_length=200)


@router.post("/invitados/{codigo}/solicitudes/{request_id}/estado")
def estado_de_solicitud(
    codigo: str, request_id: str, body: Secreto, request: Request
) -> dict[str, object]:
    _limit(request, "estado", 300)
    entry = _first(supabase.table("call_requests").select("*").eq("id", request_id))
    given = hashlib.sha256(body.secreto.encode()).hexdigest()
    if not entry or not hmac.compare_digest(entry["secret_hash"], given):
        raise HTTPException(404, "Esa solicitud no existe.")
    # Se busca por la solicitud: al terminar, la base de datos borra el código.
    call = _call(entry["doc_id"])
    if not call or call["status"] not in OPEN_STATES:
        return {"estado": "terminada"}
    if call["code"] != codigo:
        raise HTTPException(404, "Esa solicitud no existe.")
    if entry["status"] != "admitido":
        return {"estado": entry["status"]}
    return _guest_access(call, _doc(entry["doc_id"]), entry)


# ---------------------------------------------------------------- Avisos de LiveKit


def handle_event(event) -> None:
    room_name = event.room.name or event.egress_info.room_name
    if not room_name.startswith("call-") or not room_name[5:].isdigit():
        return
    doc_id = int(room_name[5:])
    call = _call(doc_id)
    if not call:
        return

    if event.event == "participant_joined":
        identity = event.participant.identity
        # Egress también entra en la sala, pero no es una persona.
        if not identity.startswith(("u-", "g-")) or call["status"] not in OPEN_STATES:
            return
        metadata = json.loads(event.participant.metadata or "{}")
        people = _people[doc_id]
        people[identity] = bool(metadata.get("externo"))
        _update_call(
            doc_id,
            status="en_vivo",
            participants=max(call["participants"], len(people)),
            externals=max(call["externals"], sum(people.values())),
        )
        call = _call(doc_id)
        room = _room(room_name)
        if room and call.get("started_at"):
            metadata = json.loads(room.metadata or "{}")
            if not metadata.get("iniciada_en"):
                metadata["iniciada_en"] = call["started_at"]
                _livekit(
                    lambda c: c.room.update_room_metadata(
                        lk.UpdateRoomMetadataRequest(
                            room=room_name, metadata=json.dumps(metadata)
                        )
                    )
                )
        if call["auto_record"] and doc_id not in _paused:
            start_recording(call)

    elif event.event == "participant_left":
        if not event.participant.identity.startswith(("u-", "g-")):
            return
        # Sin nadie dentro no se graba el vacío. No cuenta como pausa: al volver
        # alguien, la grabación automática empieza otra vez.
        if call["status"] in OPEN_STATES and _room(room_name):
            inside = _livekit(
                lambda c: c.room.list_participants(lk.ListParticipantsRequest(room=room_name))
            ).participants
            if not any(p.identity.startswith(("u-", "g-")) for p in inside):
                stop_recording(call)

    elif event.event == "egress_ended":
        if event.egress_info.error:
            logger.error("Egress de la reunión %s: %s", doc_id, event.egress_info.error)
        with _recording_lock:
            if call["status"] in OPEN_STATES and not _active_egresses(room_name):
                _set_recording_state(call, False)

    elif event.event == "room_finished":
        # Una sala vieja que se cierra no debe terminar la que se acaba de abrir.
        if call["status"] == "en_vivo" and not _room(room_name):
            finish_call(doc_id)


@router.post("/livekit/webhook")
async def webhook(
    request: Request,
    tasks: BackgroundTasks,
    authorization: str = Header(default=""),
) -> dict[str, bool]:
    body = (await request.body()).decode()
    receiver = lk.WebhookReceiver(
        lk.TokenVerifier(_config("LIVEKIT_API_KEY"), _config("LIVEKIT_API_SECRET"))
    )
    try:
        event = receiver.receive(body, authorization)
    except Exception as error:
        raise HTTPException(401, "Firma no válida.") from error
    # Se responde ya: LiveKit no espera a que termine la transcripción.
    tasks.add_task(handle_event, event)
    return {"ok": True}
