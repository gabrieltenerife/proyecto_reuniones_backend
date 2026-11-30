"""Descarga y procesa el audio asociado a una reunión existente."""

import logging
import mimetypes
import os
from io import BytesIO
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import OpenAI

from app.database import TABLE_NAME, supabase
from app.temas import extract_themes, get_workspace_theme_names, save_meeting_themes


ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

AUDIO_BUCKET = os.getenv("SUPABASE_STORAGE_BUCKET", "meeting-audios")
TRANSCRIPTION_MODEL = os.getenv(
    "OPENAI_TRANSCRIPTION_MODEL", "gpt-4o-transcribe-diarize"
)
SUMMARY_MODEL = os.getenv("OPENAI_SUMMARY_MODEL", "gpt-6-luna")

ESTADO_EN_PROCESO = "En proceso"
ESTADO_ERROR = "error"
ESTADO_COMPLETADO = "completado"

logger = logging.getLogger(__name__)


class MeetingNotFoundError(LookupError):
    """La reunión no existe en la tabla Docs."""


class AudioNotFoundError(ValueError):
    """La reunión no tiene una ruta de audio asociada."""


class ProcesoEnCursoError(RuntimeError):
    """La reunión ya se está procesando."""


def _get_field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value[name]
    return getattr(value, name)


def _format_transcript(segments: list[dict[str, Any]]) -> str:
    ordered_segments = sorted(segments, key=lambda segment: segment["start"])
    blocks: list[str] = []
    current_speaker: Any = None
    current_phrases: list[str] = []

    for segment in ordered_segments:
        speaker = segment.get("speaker") or "desconocido"
        phrase = segment.get("text", "").strip()
        if not phrase:
            continue

        if speaker != current_speaker:
            if current_phrases:
                blocks.append(
                    f"Hablante {current_speaker}: {' '.join(current_phrases)}"
                )
            current_speaker = speaker
            current_phrases = [phrase]
        else:
            current_phrases.append(phrase)

    if current_phrases:
        blocks.append(f"Hablante {current_speaker}: {' '.join(current_phrases)}")

    return "\n\n".join(blocks)


def _obtener_fila(meeting_id: int, campos: str) -> dict[str, Any]:
    respuesta = (
        supabase.table(TABLE_NAME)
        .select(campos)
        .eq("id", meeting_id)
        .limit(1)
        .execute()
    )
    if not respuesta.data:
        raise MeetingNotFoundError(f"No existe la reunión {meeting_id}")
    return respuesta.data[0]


def _actualizar(meeting_id: int, datos: dict[str, Any]) -> None:
    supabase.table(TABLE_NAME).update(datos).eq("id", meeting_id).execute()


def reservar_procesamiento(meeting_id: int) -> None:
    """Marca la reunión como en proceso, salvo que ya lo esté."""
    reunion = _obtener_fila(meeting_id, "audio_path")
    if not reunion.get("audio_path"):
        raise AudioNotFoundError("La reunión todavía no tiene audio_path")

    respuesta = (
        supabase.table(TABLE_NAME)
        .update({"state": ESTADO_EN_PROCESO, "step": None})
        .eq("id", meeting_id)
        .or_(f"state.is.null,state.neq.{ESTADO_EN_PROCESO}")
        .execute()
    )
    if not respuesta.data:
        raise ProcesoEnCursoError(f"La reunión {meeting_id} ya se está procesando")


def ejecutar_procesamiento(meeting_id: int) -> None:
    """Procesa la reunión en segundo plano y deja el resultado en Docs."""
    try:
        _procesar(meeting_id)
        _actualizar(meeting_id, {"state": ESTADO_COMPLETADO, "step": None})
    except Exception:
        logger.exception("Falló el procesamiento de la reunión %s", meeting_id)
        _actualizar(meeting_id, {"state": ESTADO_ERROR})


def _procesar(meeting_id: int) -> None:
    reunion = _obtener_fila(meeting_id, "audio_path,workspace_id")
    audio_path = reunion["audio_path"]
    workspace_id = reunion.get("workspace_id")

    _actualizar(meeting_id, {"step": "descargando"})
    audio_bytes = supabase.storage.from_(AUDIO_BUCKET).download(audio_path)
    if not audio_bytes:
        raise AudioNotFoundError("El archivo de audio está vacío o no existe")

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("Falta OPENAI_API_KEY en la configuración del backend")
    client = OpenAI(api_key=api_key)

    filename = Path(audio_path).name
    content_type = mimetypes.guess_type(filename)[0] or "audio/mpeg"

    _actualizar(meeting_id, {"step": "transcribiendo"})
    transcription_result = client.audio.transcriptions.create(
        model=TRANSCRIPTION_MODEL,
        file=(filename, BytesIO(audio_bytes), content_type),
        response_format="diarized_json",
        chunking_strategy="auto",
    )

    segments = [
        {
            "speaker": _get_field(segment, "speaker"),
            "start": _get_field(segment, "start"),
            "end": _get_field(segment, "end"),
            "text": _get_field(segment, "text"),
        }
        for segment in transcription_result.segments
    ]
    if not segments:
        raise ValueError("El servicio de transcripción no devolvió segmentos")

    raw_transcript = _format_transcript(segments)
    if not raw_transcript:
        raise ValueError("La transcripción completa está vacía")

    _actualizar(
        meeting_id,
        {"transcripcion": {"segments": segments}, "texto_bruto": raw_transcript},
    )

    _actualizar(meeting_id, {"step": "resumiendo"})
    summary_result = client.responses.create(
        model=SUMMARY_MODEL,
        instructions=(
            "Analiza la transcripción de una reunión y responde en español. "
            "Organiza el resultado con estos apartados: Resumen, Temas e ideas clave, "
            "Decisiones, Tareas y compromisos, Preguntas abiertas, y Bloqueos o riesgos. "
            "No inventes información: si no se indica responsable o fecha, escribe "
            "'No especificado'. Distingue las propuestas de las decisiones acordadas. "
            "Si un apartado no aplica, indícalo brevemente."
        ),
        input=raw_transcript,
    )
    summary = summary_result.output_text.strip()
    if not summary:
        raise ValueError("El servicio de resumen devolvió un resultado vacío")
    _actualizar(meeting_id, {"texto_resumido": summary})

    if workspace_id:
        _actualizar(meeting_id, {"step": "extrayendo_temas"})
        temas = extract_themes(
            client,
            SUMMARY_MODEL,
            raw_transcript,
            get_workspace_theme_names(workspace_id),
        )
        save_meeting_themes(workspace_id, meeting_id, temas)


def obtener_estado(meeting_id: int) -> dict[str, Any]:
    return {"id": meeting_id, **_obtener_fila(meeting_id, "state,step")}


def marcar_procesos_interrumpidos() -> None:
    """Al arrancar no hay tareas vivas: lo que siga 'En proceso' se interrumpió."""
    (
        supabase.table(TABLE_NAME)
        .update({"state": ESTADO_ERROR})
        .eq("state", ESTADO_EN_PROCESO)
        .execute()
    )
