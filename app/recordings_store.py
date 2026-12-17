"""Acceso a la persistencia de Egress; las transiciones críticas son RPC SQL."""

from typing import Any
from uuid import uuid4

from app.database import supabase


ACTIVE = ("reserved", "preparing", "submitting", "starting", "active", "ending", "verifying", "unknown")


def rpc(name: str, **params: Any) -> Any:
    return supabase.rpc(name, params).execute().data


def first(data: Any) -> dict[str, Any] | None:
    return data[0] if isinstance(data, list) and data else None


def reserve(doc_id: int, room: str, bucket: str) -> dict[str, Any]:
    recording_id = str(uuid4())
    path = f"recordings/{doc_id}/{recording_id}.ogg"
    result = first(rpc("recording_reserve", p_id=recording_id, p_doc_id=doc_id,
                       p_room=room, p_bucket=bucket, p_path=path))
    if result is None:
        raise RuntimeError("No se pudo reservar la grabación")
    return result


def latest(doc_id: int) -> dict[str, Any] | None:
    return first(supabase.table("call_recordings").select("*").eq("doc_id", doc_id)
                 .order("created_at", desc=True).limit(1).execute().data)


def get(recording_id: str) -> dict[str, Any] | None:
    return first(supabase.table("call_recordings").select("*").eq("id", recording_id).limit(1).execute().data)


def find_egress(egress_id: str, room: str, path: str | None) -> dict[str, Any] | None:
    found = first(supabase.table("call_recordings").select("*").eq("egress_id", egress_id).limit(1).execute().data)
    if found or not path:
        return found
    return first(supabase.table("call_recordings").select("*").eq("room_name", room)
                 .eq("object_path", path).is_("egress_id", "null").limit(1).execute().data)


def pending() -> list[dict[str, Any]]:
    return supabase.table("call_recordings").select("*").in_("status", list(ACTIVE)).execute().data


def instance_state() -> dict[str, Any]:
    return first(supabase.table("egress_instance_state").select("*").eq("singleton", True).execute().data) or {}


def public_recording(row: dict[str, Any]) -> dict[str, Any]:
    fields = ("id", "doc_id", "egress_id", "status", "duration_ns", "size_bytes",
              "created_at", "updated_at", "stop_requested")
    result = {key: row.get(key) for key in fields}
    result["duration_seconds"] = (row["duration_ns"] / 1_000_000_000
                                  if row.get("duration_ns") is not None else None)
    if row.get("status") == "failed":
        result["error"] = "Falló la grabación; consulta los registros del servidor"
        result["error_code"] = row.get("error_code")
    if row.get("status") == "complete":
        result["bucket"] = row.get("bucket")
        result["object_path"] = row.get("object_path")
    return result
