"""Cliente de LiveKit para grabaciones de audio y sus webhooks."""

from livekit import api

from app.recording_config import RecordingConfig


def _create_client(config: RecordingConfig) -> api.LiveKitAPI:
    return api.LiveKitAPI(
        config.livekit_url,
        config.livekit_api_key,
        config.livekit_api_secret,
        failover=False,
    )


async def start_audio_egress(
    config: RecordingConfig, room_name: str, storage_path: str
) -> api.EgressInfo:
    request = api.RoomCompositeEgressRequest(
        room_name=room_name,
        audio_only=True,
        file_outputs=[
            api.EncodedFileOutput(
                file_type=api.MP3,
                filepath=storage_path,
                disable_manifest=True,
                s3=api.S3Upload(
                    access_key=config.s3_access_key,
                    secret=config.s3_secret_key,
                    region=config.s3_region,
                    endpoint=config.s3_endpoint,
                    bucket=config.bucket,
                    force_path_style=True,
                ),
            )
        ],
        webhooks=[
            api.WebhookConfig(
                url=config.webhook_url,
                signing_key=config.livekit_api_key,
            )
        ],
    )
    async with _create_client(config) as client:
        return await client.egress.start_room_composite_egress(request)


async def stop_audio_egress(config: RecordingConfig, egress_id: str) -> api.EgressInfo:
    async with _create_client(config) as client:
        return await client.egress.stop_egress(
            api.StopEgressRequest(egress_id=egress_id)
        )


async def list_active_egresses(config: RecordingConfig) -> list[api.EgressInfo]:
    async with _create_client(config) as client:
        response = await client.egress.list_egress(
            api.ListEgressRequest(active=True)
        )
    return list(response.items)


async def get_egress(config: RecordingConfig, egress_id: str) -> api.EgressInfo | None:
    async with _create_client(config) as client:
        response = await client.egress.list_egress(
            api.ListEgressRequest(egress_id=egress_id)
        )
    return response.items[0] if response.items else None


async def find_egress_by_storage_path(
    config: RecordingConfig, room_name: str, storage_path: str
) -> api.EgressInfo | None:
    """Recupera un trabajo aceptado aunque la respuesta RPC no devolviera su ID."""
    async with _create_client(config) as client:
        response = await client.egress.list_egress(
            api.ListEgressRequest(room_name=room_name)
        )
    for info in response.items:
        if any(
            output.filepath == storage_path
            for output in info.room_composite.file_outputs
        ):
            return info
    return None


def decode_livekit_webhook(
    config: RecordingConfig, body: bytes, authorization: str
) -> api.WebhookEvent:
    """Valida la firma y el hash del cuerpo antes de interpretar el evento."""
    receiver = api.WebhookReceiver(
        api.TokenVerifier(config.livekit_api_key, config.livekit_api_secret)
    )
    return receiver.receive(body.decode("utf-8"), authorization)
