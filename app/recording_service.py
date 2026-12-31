"""Casos de uso para iniciar, consultar y finalizar grabaciones."""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from livekit import api

from app.auth import CurrentUser
from app.database import TABLE_NAME, supabase
from app.egress_ec2 import ensure_egress_ec2_started, stop_egress_ec2
from app.livekit_egress import (
    find_egress_by_storage_path,
    get_egress,
    list_active_egresses,
    start_audio_egress,
    stop_audio_egress,
)
from app.livekit_tokens import get_authorized_call
from app.recording_config import RecordingConfig, load_recording_config


logger = logging.getLogger(__name__)

UNFINISHED_STATUSES = {"starting", "active", "ending"}
TERMINAL_STATUSES = {"complete", "failed"}
WORKER_BOOT_DELAY_SECONDS = 15

STATUS_BY_EGRESS_STATUS = {
    api.EGRESS_STARTING: "starting",
    api.EGRESS_ACTIVE: "active",
    api.EGRESS_ENDING: "ending",
    api.EGRESS_COMPLETE: "complete",
    api.EGRESS_LIMIT_REACHED: "complete",
    api.EGRESS_FAILED: "failed",
    api.EGRESS_ABORTED: "failed",
}


class RecordingConflictError(RuntimeError):
    """La operación no es válida para el estado actual de la grabación."""


class RecordingUnavailableError(RuntimeError):
    """AWS o LiveKit no han podido completar la operación."""


@dataclass
class Recording:
    meeting_id: int
    room_name: str
    request_id: str
    storage_path: str
    egress_id: str | None = None
    status: str = "starting"
    audio_path: str | None = None
    error: str | None = None
    event_ids: set[str] = field(default_factory=set, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.meeting_id,
            "recording_id": self.request_id,
            "egress_id": self.egress_id,
            "status": self.status,
            "audio_path": self.audio_path,
            "error": self.error,
        }


class RecordingService:
    """Coordina la grabación. Su estado es temporal hasta añadir persistencia."""

    def __init__(self) -> None:
        self._recordings: dict[int, Recording] = {}
        self._ec2_lock = asyncio.Lock()

    def has_unfinished(self, meeting_id: int) -> bool:
        """Su audio todavía está por guardarse, aunque la llamada haya terminado."""
        record = self._recordings.get(meeting_id)
        return record is not None and record.status in UNFINISHED_STATUSES

    async def start_recording(self, meeting_id: int, user: CurrentUser) -> dict[str, Any]:
        config = load_recording_config()
        call = await asyncio.to_thread(get_authorized_call, meeting_id, user)
        room_name = call["room_name"]

        try:
            # También serializa arranques simultáneos de la única EC2 de Egress.
            async with self._ec2_lock:
                current = self._recordings.get(meeting_id)
                if current and current.status in UNFINISHED_STATUSES:
                    raise RecordingConflictError(
                        "La reunión ya tiene una grabación en curso"
                    )

                request_id = uuid4().hex
                record = Recording(
                    meeting_id=meeting_id,
                    room_name=room_name,
                    request_id=request_id,
                    storage_path=f"livekit/{meeting_id}/{request_id}.mp3",
                )
                self._recordings[meeting_id] = record

                cold_start = await asyncio.to_thread(
                    ensure_egress_ec2_started, config
                )
                if cold_start:
                    await asyncio.sleep(WORKER_BOOT_DELAY_SECONDS)

            # Una sola llamada evita duplicar trabajos ante respuestas ambiguas.
            info = await start_audio_egress(
                config, record.room_name, record.storage_path
            )
            if record.egress_id and record.egress_id != info.egress_id:
                raise RuntimeError("LiveKit devolvió un ID de Egress inesperado")
            record.egress_id = info.egress_id
            if record.status not in TERMINAL_STATUSES:
                record.status = STATUS_BY_EGRESS_STATUS.get(info.status, "starting")
                record.error = info.error or None
            return record.as_dict()
        except RecordingConflictError:
            raise
        except Exception as error:
            logger.exception("Falló el inicio de Egress para la reunión %s", meeting_id)
            try:
                reconciled = await self._reconcile_record(config, record)
            except Exception:
                logger.warning("No se pudo reconciliar el inicio de la reunión %s", meeting_id)
            else:
                if reconciled:
                    if record.status in TERMINAL_STATUSES:
                        await self.stop_ec2_if_idle(delay_seconds=0)
                    return record.as_dict()

            # Un webhook temprano ya confirma que el trabajo fue aceptado.
            if record.egress_id:
                return record.as_dict()

            record.status = "failed"
            record.error = "No se pudo iniciar la grabación"
            await self.stop_ec2_if_idle(delay_seconds=0)
            raise RecordingUnavailableError(
                "No se pudo iniciar la grabación; inténtalo de nuevo"
            ) from error

    async def stop_recording(self, meeting_id: int, user: CurrentUser) -> dict[str, Any]:
        config = load_recording_config()
        await asyncio.to_thread(get_authorized_call, meeting_id, user)
        record = self._recordings.get(meeting_id)
        if not record:
            raise RecordingConflictError("La reunión no tiene una grabación activa")

        if record.status == "failed" or not record.egress_id:
            try:
                reconciled = await self._reconcile_record(config, record)
            except Exception as error:
                raise RecordingUnavailableError(
                    "No se pudo comprobar el estado de la grabación"
                ) from error
            if reconciled and record.status in TERMINAL_STATUSES:
                await self.stop_ec2_if_idle(delay_seconds=0)

        if record.status in TERMINAL_STATUSES:
            raise RecordingConflictError("La reunión no tiene una grabación activa")
        if record.status == "ending":
            return record.as_dict()
        if not record.egress_id:
            raise RecordingConflictError(
                "La grabación todavía está arrancando; inténtalo de nuevo en unos segundos"
            )

        try:
            info = await stop_audio_egress(config, record.egress_id)
        except Exception as error:
            logger.exception("Falló la parada de Egress %s", record.egress_id)
            raise RecordingUnavailableError(
                "No se pudo detener la grabación; inténtalo de nuevo"
            ) from error

        if record.status not in TERMINAL_STATUSES:
            record.status = STATUS_BY_EGRESS_STATUS.get(info.status, "ending")
            record.error = info.error or None
        return record.as_dict()

    async def get_recording_status(
        self, meeting_id: int, user: CurrentUser
    ) -> dict[str, Any]:
        await asyncio.to_thread(get_authorized_call, meeting_id, user)
        record = self._recordings.get(meeting_id)
        if not record:
            return {
                "id": meeting_id,
                "recording_id": None,
                "egress_id": None,
                "status": "idle",
                "audio_path": None,
                "error": None,
            }

        # También busca por sala+ruta si la RPC no devolvió el ID de Egress.
        if record.status != "complete":
            config = load_recording_config()
            try:
                reconciled = await self._reconcile_record(config, record)
            except Exception:
                logger.warning(
                    "No se pudo reconciliar la grabación de la reunión %s",
                    meeting_id,
                )
            else:
                if reconciled and record.status in TERMINAL_STATUSES:
                    await self.stop_ec2_if_idle(delay_seconds=0)
        return record.as_dict()

    async def _reconcile_record(
        self, config: RecordingConfig, record: Recording
    ) -> bool:
        if record.egress_id:
            info = await get_egress(config, record.egress_id)
        else:
            info = await find_egress_by_storage_path(
                config, record.room_name, record.storage_path
            )
        if not info:
            return False

        event = api.WebhookEvent(event="egress_updated", egress_info=info)
        await asyncio.to_thread(self.handle_egress_event, event, config)
        return True

    def handle_egress_event(
        self, event: api.WebhookEvent, config: RecordingConfig
    ) -> bool:
        """Actualiza un evento firmado. Devuelve True cuando ya no hay trabajo."""
        if event.event not in {"egress_started", "egress_updated", "egress_ended"}:
            return False

        info = event.egress_info
        if not info.egress_id:
            return False
        record = self._find_record(info)
        if not record:
            logger.info("Se ignora el evento de un Egress desconocido: %s", info.egress_id)
            return False
        if event.id and event.id in record.event_ids:
            return record.status in TERMINAL_STATUSES

        new_status = STATUS_BY_EGRESS_STATUS.get(info.status)
        if new_status == "complete" and record.status != "complete":
            # LiveKit puede corregir un resultado fallido con un evento posterior.
            self._complete_recording(record, info, config)
        elif new_status == "failed" and record.status != "complete":
            record.status = "failed"
            record.error = (
                info.error or info.details or "LiveKit Egress no completó la grabación"
            )[:500]
        elif new_status and record.status != "complete":
            # Un ListEgress actual también puede reactivar un fallo ambiguo de inicio.
            record.status = new_status
            record.error = info.error or None

        if event.id:
            record.event_ids.add(event.id)
        return record.status in TERMINAL_STATUSES

    def _find_record(self, info: api.EgressInfo) -> Recording | None:
        for record in self._recordings.values():
            if record.egress_id == info.egress_id:
                return record

        # La ruta de la petición evita confundir eventos antiguos de la misma sala.
        requested_path = next(
            (
                output.filepath
                for output in info.room_composite.file_outputs
                if output.filepath
            ),
            "",
        )
        if not requested_path:
            return None
        for record in self._recordings.values():
            if record.storage_path != requested_path:
                continue
            if record.egress_id and record.egress_id != info.egress_id:
                return None
            if not record.egress_id:
                record.egress_id = info.egress_id
                if record.status == "failed":
                    # La respuesta RPC falló, pero el trabajo sí fue aceptado.
                    record.status = "starting"
                    record.error = None
            return record
        return None

    @staticmethod
    def _complete_recording(
        record: Recording, info: api.EgressInfo, config: RecordingConfig
    ) -> None:
        if not info.file_results:
            record.status = "failed"
            record.error = "Egress terminó sin generar ningún archivo"
            return

        returned_name = info.file_results[0].filename.lstrip("/")
        valid_names = {record.storage_path, f"{config.bucket}/{record.storage_path}"}
        if returned_name and returned_name not in valid_names:
            record.status = "failed"
            record.error = "Egress devolvió una ruta de archivo inesperada"
            logger.error(
                "Ruta inesperada para Egress %s: %s", record.egress_id, returned_name
            )
            return

        # A partir de aquí se reutiliza el flujo ya existente de procesamiento.
        (
            supabase.table(TABLE_NAME)
            .update({"audio_path": record.storage_path})
            .eq("id", record.meeting_id)
            .execute()
        )
        record.audio_path = record.storage_path
        record.status = "complete"
        record.error = None

    async def stop_ec2_if_idle(self, delay_seconds: float | None = None) -> None:
        """Apaga la EC2 solo si no hay trabajos propios ni activos en LiveKit."""
        try:
            config = load_recording_config()
            delay = (
                config.idle_shutdown_delay_seconds
                if delay_seconds is None
                else delay_seconds
            )
            if delay:
                await asyncio.sleep(delay)

            async with self._ec2_lock:
                if any(
                    record.status in UNFINISHED_STATUSES
                    for record in self._recordings.values()
                ):
                    return
                if await list_active_egresses(config):
                    return
                if await asyncio.to_thread(stop_egress_ec2, config):
                    logger.info("Se solicitó el apagado de la EC2 de Egress por inactividad")
        except Exception:
            # Ante una comprobación fallida es más seguro dejar la instancia encendida.
            logger.exception("No se pudo comprobar el apagado de la EC2 de Egress")


recording_service = RecordingService()
