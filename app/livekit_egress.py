"""SDK LiveKit asíncrono; no registra ni devuelve configuraciones S3."""

import aiohttp
from livekit import api

from app.recording_config import RecordingSettings


def client(settings: RecordingSettings) -> api.LiveKitAPI:
    # The SDK otherwise retries 5xx/transport failures, unsafe for StartEgress.
    return api.LiveKitAPI(url=settings.livekit_url, api_key=settings.livekit_key,
                          api_secret=settings.livekit_secret, failover=False,
                          timeout=aiohttp.ClientTimeout(total=30))


def start_request(settings: RecordingSettings, row: dict) -> api.StartEgressRequest:
    return api.StartEgressRequest(
        room_name=row["room_name"], template=api.TemplateSource(audio_only=True),
        outputs=[api.Output(file=api.FileOutput(file_type=api.EncodedFileType.OGG,
                                                filepath=row["object_path"], disable_manifest=True))],
        storage=api.StorageConfig(s3=api.S3Upload(
            endpoint=settings.s3_endpoint, region=settings.s3_region,
            access_key=settings.s3_access_key, secret=settings.s3_secret,
            bucket=row["bucket"], force_path_style=True)),
        webhooks=[api.WebhookConfig(url=settings.webhook_url, signing_key=settings.livekit_key)],
    )


async def room_exists(settings: RecordingSettings, name: str) -> bool:
    async with client(settings) as lk:
        response = await lk.room.list_rooms(api.ListRoomsRequest(names=[name]))
        return any(room.name == name for room in response.rooms)


def request_path(info) -> str | None:
    """Get the unique requested object path, never the storage credentials."""
    kind = info.WhichOneof("request")
    if kind == "egress":
        for output in info.egress.outputs:
            if output.WhichOneof("config") == "file":
                return output.file.filepath
    if kind == "room_composite":
        if info.room_composite.file_outputs:
            return info.room_composite.file_outputs[0].filepath
        if info.room_composite.HasField("file"):
            return info.room_composite.file.filepath
    return None


async def list_all(lk, room: str = "", egress_id: str = "", active: bool = False) -> list:
    request = api.ListEgressRequest(room_name=room, egress_id=egress_id, active=active)
    results = []
    # Never silently truncate: an incomplete list is not safe for shutdown.
    for _ in range(100):
        response = await lk.egress.list_egress(request)
        results.extend(response.items)
        if not response.HasField("next_page_token"):
            return results
        request.page_token.CopyFrom(response.next_page_token)
    raise RuntimeError("ListEgress excedió el límite de páginas")
