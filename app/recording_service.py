"""Coordinación durable de Egress y recuperación tras reinicios."""

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone
from uuid import uuid4

from botocore.exceptions import ClientError
from livekit import api
from livekit.api.twirp_client import ServerError

from app import recordings_store as store
from app.egress_ec2 import EgressEC2
from app.livekit_egress import client, list_all, request_path, start_request
from app.recording_config import RecordingConfigurationError, RecordingSettings, auto_stop_enabled

logger = logging.getLogger(__name__)


async def db(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


def event_params(row: dict, info, event_id: str | None, settings: RecordingSettings) -> dict:
    status_map = {
        api.EgressStatus.EGRESS_STARTING: "starting",
        api.EgressStatus.EGRESS_ACTIVE: "active",
        api.EgressStatus.EGRESS_ENDING: "ending",
        api.EgressStatus.EGRESS_COMPLETE: "verifying",
        api.EgressStatus.EGRESS_FAILED: "failed",
        api.EgressStatus.EGRESS_ABORTED: "failed",
        api.EgressStatus.EGRESS_LIMIT_REACHED: "failed",
    }
    status = status_map.get(info.status, "unknown")
    if info.backup_storage_used:
        status = "failed"
    file_info = info.file_results[0] if info.file_results else (info.file if info.HasField("file") else None)
    error = info.error or ""
    for secret in (settings.s3_secret, settings.s3_access_key, settings.livekit_secret):
        if secret:
            error = error.replace(secret, "[redactado]")
    error = re.sub(r"https?://\S+", "[url]", error)
    error = re.sub(r"(?i)bearer\s+\S+", "Bearer [redactado]", error)[:1000]
    if info.backup_storage_used:
        error = "Egress utilizó almacenamiento de respaldo; subida no confirmada"
    return {
        "p_id": row["id"], "p_event_id": event_id, "p_egress_id": info.egress_id,
        "p_status": status, "p_updated_ns": info.updated_at, "p_started_ns": info.started_at,
        "p_ended_ns": info.ended_at, "p_duration_ns": file_info.duration if file_info else 0,
        "p_size": file_info.size if file_info else 0, "p_error_code": info.error_code,
        "p_error": error,
    }


async def apply_info(row: dict, info, settings: RecordingSettings, event_id: str | None = None) -> None:
    if not info.egress_id or info.room_name != row["room_name"]:
        raise ValueError("Identidad Egress o sala incorrecta")
    await db(store.rpc, "recording_apply_event", **event_params(row, info, event_id, settings))


async def receive_event(event, settings: RecordingSettings) -> None:
    if event.event not in {"egress_started", "egress_updated", "egress_ended"}:
        return
    if not event.id or not event.HasField("egress_info") or not event.egress_info.egress_id:
        raise ValueError("Evento Egress incompleto")
    info = event.egress_info
    row = await db(store.find_egress, info.egress_id, info.room_name, request_path(info))
    if row is None:
        # May have arrived before the start response; LiveKit should retry.
        raise LookupError("La grabación todavía no puede asociarse")
    await apply_info(row, info, settings, event.id)


async def process_recording(row_id: str, settings: RecordingSettings) -> None:
    owner = str(uuid4())
    claimed = await db(store.rpc, "recording_claim", p_id=row_id, p_owner=owner,
                       p_lease_seconds=settings.start_timeout + 120)
    row = store.first(claimed)
    if not row:
        return
    try:
        status = row["status"]
        if status == "preparing":
            # An issued stop barrier is durable even if its original owner crashed.
            instance = await db(store.instance_state)
            if instance.get("stop_phase"):
                return
            try:
                await asyncio.to_thread(EgressEC2(settings).ensure_ready)
            except Exception as exc:
                code = exc.response.get("Error", {}).get("Code", "AWS") if isinstance(exc, ClientError) else type(exc).__name__
                logger.warning("EC2 Egress no lista para grabación %s: %s", row_id, code)
                await db(store.rpc, "recording_finish", p_id=row_id, p_owner=owner,
                         p_status="failed", p_error=f"No se pudo preparar EC2/Egress ({code})")
                return
            # Persist this barrier before sending anything to LiveKit.
            row = store.first(await db(store.rpc, "recording_begin_submit", p_id=row_id, p_owner=owner))
            if not row:
                return
            try:
                async with client(settings) as lk:
                    info = await lk.egress.start_egress(start_request(settings, row))
                await apply_info(row, info, settings)
            except ServerError as exc:
                if exc.code in {"invalid_argument", "malformed", "unauthenticated", "permission_denied", "unimplemented"}:
                    await db(store.rpc, "recording_reject_submit", p_id=row_id, p_owner=owner,
                             p_error=f"LiveKit rechazó la solicitud: {exc.code}")
                else:
                    logger.warning("Inicio Egress incierto para %s (%s); se reconciliará", row_id, exc.code)
            except Exception as exc:
                logger.warning("Inicio Egress incierto para %s (%s); no se reintentará", row_id, type(exc).__name__)
            return

        if status == "verifying":
            # Object existence is verified via Supabase Storage, with no audio download.
            try:
                metadata = await db(lambda: store.supabase.storage.from_(row["bucket"]).info(row["object_path"]))
                size = metadata.get("size") or (metadata.get("metadata") or {}).get("size")
                if size is not None and (int(size) <= 0 or
                                         (row.get("size_bytes") and int(size) != row["size_bytes"])):
                    raise ValueError("Tamaño de objeto incompatible")
            except Exception as exc:
                logger.warning("Objeto aún no verificable para %s (%s)", row_id, type(exc).__name__)
                return
            await db(store.rpc, "recording_finish", p_id=row_id, p_owner=owner,
                     p_status="complete", p_error=None)
            return

        async with client(settings) as lk:
            infos = await list_all(lk, room=row["room_name"] if not row.get("egress_id") else "",
                                   egress_id=row.get("egress_id") or "")
            if not row.get("egress_id"):
                infos = [info for info in infos if request_path(info) == row["object_path"]]
            if len(infos) != 1:
                # No match is NOT proof that a timed-out request did not create a job.
                if len(infos) > 1:
                    logger.error("Más de un Egress coincide con la grabación %s", row_id)
                return
            info = infos[0]
            await apply_info(row, info, settings)
            fresh = await db(store.get, row_id)
            if fresh and fresh["stop_requested"] and info.status in (
                api.EgressStatus.EGRESS_STARTING, api.EgressStatus.EGRESS_ACTIVE
            ):
                await lk.egress.stop_egress(api.StopEgressRequest(egress_id=info.egress_id))
    finally:
        await db(store.rpc, "recording_release", p_id=row_id, p_owner=owner)


async def auto_stop_tick(settings: RecordingSettings) -> None:
    state = await db(store.instance_state)
    phase, token = state.get("stop_phase"), state.get("stop_token")
    if phase == "issued":
        # A lost StopInstances response is uncertain; only a confirmed stopped clears it.
        if await asyncio.to_thread(EgressEC2(settings).state) == "stopped":
            await db(store.rpc, "egress_release_stop", p_token=token, p_stopped=True)
        return
    if phase == "checking":
        expiry = state.get("lease_until")
        if expiry and datetime.fromisoformat(expiry.replace("Z", "+00:00")) < datetime.now(timezone.utc):
            await db(store.rpc, "egress_release_stop", p_token=token, p_stopped=False)
        return
    if not auto_stop_enabled():
        return
    await db(store.rpc, "egress_schedule_idle", p_delay_seconds=settings.stop_delay)
    token = str(uuid4())
    claimed = await db(store.rpc, "egress_claim_stop", p_token=token, p_lease_seconds=90)
    if not claimed:
        return
    issued = False
    try:
        ec2 = EgressEC2(settings)
        current = await asyncio.to_thread(ec2.state)
        if current == "stopped":
            return
        if current != "running":
            return
        async with client(settings) as lk:
            if await list_all(lk, active=True):
                return
        # Atomically recheck *all* DB reservations after the remote listing.
        issued = bool(await db(store.rpc, "egress_issue_stop", p_token=token))
        if issued:
            # Never retry ambiguous failures: the persistent issued barrier blocks starts.
            await asyncio.to_thread(ec2.stop)
    finally:
        if not issued:
            await db(store.rpc, "egress_release_stop", p_token=token, p_stopped=False)


async def supervisor() -> None:
    """Multiple FastAPI workers may run this; SQL claims decide who does work."""
    tasks: dict[str, asyncio.Task] = {}
    last_warning = 0.0
    try:
        while True:
            try:
                settings = RecordingSettings.load()
                for row in await db(store.pending):
                    key = str(row["id"])
                    if key not in tasks:
                        tasks[key] = asyncio.create_task(process_recording(key, settings))
                for key, task in list(tasks.items()):
                    if task.done():
                        try:
                            task.result()
                        except Exception:
                            logger.exception("Falló la supervisión de la grabación %s", key)
                        del tasks[key]
                await auto_stop_tick(settings)
            except Exception as exc:
                # Missing optional settings must not break the existing API; log operational
                # failures at a bounded rate without including potentially sensitive payloads.
                if (not isinstance(exc, RecordingConfigurationError) or os.getenv("EGRESS_EC2_INSTANCE_ID")) and time.monotonic() - last_warning > 60:
                    logger.warning("Supervisor Egress no disponible: %s", type(exc).__name__)
                    last_warning = time.monotonic()
            await asyncio.sleep(5)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
