import asyncio
import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.protobuf.json_format import MessageToJson
from livekit import api

import app.egress_ec2 as ec2_module
import app.livekit_egress as livekit_egress_module
import app.recording_service as service_module
from app.auth import CurrentUser
from app.egress_ec2 import ensure_egress_ec2_started
from app.livekit_egress import decode_livekit_webhook, start_audio_egress
from app.recording_config import RecordingConfig
from app.recording_service import (
    Recording,
    RecordingConflictError,
    RecordingService,
    RecordingUnavailableError,
)


@pytest.fixture
def config() -> RecordingConfig:
    return RecordingConfig(
        livekit_url="wss://livekit.example.test",
        livekit_api_key="test-api-key",
        livekit_api_secret="test-secret-with-at-least-32-characters",
        ec2_instance_id="i-0123456789abcdef0",
        aws_region="eu-west-1",
        s3_endpoint="https://project.storage.supabase.co/storage/v1/s3",
        s3_region="eu-west-1",
        s3_access_key="supabase-access-key",
        s3_secret_key="supabase-secret-key",
        bucket="meeting-audios",
        webhook_url="https://backend.example.test/webhooks/livekit",
        idle_shutdown_delay_seconds=0,
    )


@pytest.fixture
def user() -> CurrentUser:
    return CurrentUser(id="user-1", email="user@example.test")


def configure_service(monkeypatch: pytest.MonkeyPatch, config: RecordingConfig) -> None:
    monkeypatch.setattr(service_module, "load_recording_config", lambda: config)
    monkeypatch.setattr(
        service_module,
        "get_authorized_call",
        lambda meeting_id, user: {"room_name": f"room-{meeting_id}"},
    )


def make_record(meeting_id: int = 1, status: str = "active") -> Recording:
    return Recording(
        meeting_id=meeting_id,
        room_name=f"room-{meeting_id}",
        request_id="request-1",
        storage_path=f"livekit/{meeting_id}/request-1.mp3",
        egress_id="EG_1",
        status=status,
    )


def test_start_recording_starts_ec2_and_egress(monkeypatch, config, user) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    ensure_started = Mock()
    monkeypatch.setattr(service_module, "ensure_egress_ec2_started", ensure_started)

    async def fake_start(config_arg, room_name, storage_path):
        assert room_name == "room-1"
        assert storage_path.startswith("livekit/1/")
        assert storage_path.endswith(".mp3")
        return api.EgressInfo(egress_id="EG_1", status=api.EGRESS_STARTING)

    monkeypatch.setattr(service_module, "start_audio_egress", fake_start)
    result = asyncio.run(service.start_recording(1, user))

    ensure_started.assert_called_once_with(config)
    assert result["egress_id"] == "EG_1"
    assert result["status"] == "starting"
    assert result["audio_path"] is None


def test_start_recording_rejects_duplicates(monkeypatch, config, user) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    service._recordings[1] = make_record()
    ensure_started = Mock()
    monkeypatch.setattr(service_module, "ensure_egress_ec2_started", ensure_started)

    with pytest.raises(RecordingConflictError):
        asyncio.run(service.start_recording(1, user))
    ensure_started.assert_not_called()


def test_stop_recording_waits_for_final_webhook(monkeypatch, config, user) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    service._recordings[1] = make_record()

    async def fake_stop(config_arg, egress_id):
        assert egress_id == "EG_1"
        return api.EgressInfo(egress_id=egress_id, status=api.EGRESS_ENDING)

    monkeypatch.setattr(service_module, "stop_audio_egress", fake_stop)
    result = asyncio.run(service.stop_recording(1, user))

    assert result["status"] == "ending"
    assert result["audio_path"] is None


def test_fast_webhook_can_attach_egress_id(config) -> None:
    service = RecordingService()
    record = make_record(status="starting")
    record.egress_id = None
    service._recordings[1] = record
    event = api.WebhookEvent(
        id="EV_1",
        event="egress_started",
        egress_info=api.EgressInfo(
            egress_id="EG_fast",
            room_name="room-1",
            status=api.EGRESS_ACTIVE,
            room_composite=api.RoomCompositeEgressRequest(
                room_name="room-1",
                file_outputs=[
                    api.EncodedFileOutput(filepath=record.storage_path)
                ],
            ),
        ),
    )

    finished = service.handle_egress_event(event, config)

    assert not finished
    assert record.egress_id == "EG_fast"
    assert record.status == "active"


def test_complete_webhook_sets_existing_audio_path(monkeypatch, config) -> None:
    service = RecordingService()
    record = make_record()
    service._recordings[1] = record
    supabase = Mock()
    (
        supabase.table.return_value.update.return_value.eq.return_value.execute
        .return_value
    ) = SimpleNamespace(data=[{"id": 1}])
    monkeypatch.setattr(service_module, "supabase", supabase)
    event = api.WebhookEvent(
        id="EV_complete",
        event="egress_ended",
        egress_info=api.EgressInfo(
            egress_id="EG_1",
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(filename=record.storage_path, size=1000)],
        ),
    )

    assert service.handle_egress_event(event, config)
    assert record.status == "complete"
    assert record.audio_path == record.storage_path
    supabase.table.return_value.update.assert_called_once_with(
        {"audio_path": record.storage_path}
    )

    # Un reintento del mismo evento no vuelve a actualizar Docs.
    assert service.handle_egress_event(event, config)
    assert supabase.table.return_value.update.call_count == 1


def test_failed_webhook_does_not_set_audio_path(monkeypatch, config) -> None:
    service = RecordingService()
    record = make_record()
    service._recordings[1] = record
    supabase = Mock()
    monkeypatch.setattr(service_module, "supabase", supabase)
    event = api.WebhookEvent(
        id="EV_failed",
        event="egress_ended",
        egress_info=api.EgressInfo(
            egress_id="EG_1", status=api.EGRESS_FAILED, error="worker failed"
        ),
    )

    assert service.handle_egress_event(event, config)
    assert record.status == "failed"
    assert record.error == "worker failed"
    assert record.audio_path is None
    supabase.table.assert_not_called()


def test_idle_shutdown_does_not_stop_with_unfinished_recording(
    monkeypatch, config
) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    service._recordings[1] = make_record()
    stop_ec2 = Mock()
    monkeypatch.setattr(service_module, "stop_egress_ec2", stop_ec2)

    asyncio.run(service.stop_ec2_if_idle(delay_seconds=0))

    stop_ec2.assert_not_called()


def test_idle_shutdown_stops_when_livekit_has_no_active_egress(
    monkeypatch, config
) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    stop_ec2 = Mock(return_value=True)
    monkeypatch.setattr(service_module, "stop_egress_ec2", stop_ec2)

    async def no_active_egresses(config_arg):
        return []

    monkeypatch.setattr(service_module, "list_active_egresses", no_active_egresses)
    asyncio.run(service.stop_ec2_if_idle(delay_seconds=0))

    stop_ec2.assert_called_once_with(config)


def test_start_does_not_retry_an_ambiguous_timeout(
    monkeypatch, config, user
) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    monkeypatch.setattr(
        service_module, "ensure_egress_ec2_started", Mock(return_value=False)
    )
    start = Mock()

    async def timeout_start(*args):
        start(*args)
        raise asyncio.TimeoutError()

    async def no_egress(*args):
        return []

    async def not_found(*args):
        return None

    monkeypatch.setattr(service_module, "start_audio_egress", timeout_start)
    monkeypatch.setattr(service_module, "find_egress_by_storage_path", not_found)
    monkeypatch.setattr(service_module, "list_active_egresses", no_egress)
    monkeypatch.setattr(service_module, "stop_egress_ec2", Mock())

    with pytest.raises(RecordingUnavailableError):
        asyncio.run(service.start_recording(1, user))
    assert start.call_count == 1


def test_early_webhook_preserves_accepted_recording_after_rpc_timeout(
    monkeypatch, config, user
) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    monkeypatch.setattr(
        service_module, "ensure_egress_ec2_started", Mock(return_value=False)
    )

    async def timeout_after_webhook(*args):
        record = service._recordings[1]
        record.egress_id = "EG_early"
        record.status = "active"
        raise asyncio.TimeoutError()

    async def active_egress(config_arg, egress_id):
        return api.EgressInfo(egress_id=egress_id, status=api.EGRESS_ACTIVE)

    monkeypatch.setattr(service_module, "start_audio_egress", timeout_after_webhook)
    monkeypatch.setattr(service_module, "get_egress", active_egress)

    result = asyncio.run(service.start_recording(1, user))

    assert result["egress_id"] == "EG_early"
    assert result["status"] == "active"


def test_late_event_from_same_room_is_not_attached_to_new_recording(config) -> None:
    service = RecordingService()
    new_record = make_record(status="starting")
    new_record.egress_id = None
    new_record.storage_path = "livekit/1/new-request.mp3"
    service._recordings[1] = new_record
    event = api.WebhookEvent(
        id="EV_old",
        event="egress_ended",
        egress_info=api.EgressInfo(
            egress_id="EG_old",
            room_name="room-1",
            status=api.EGRESS_COMPLETE,
            room_composite=api.RoomCompositeEgressRequest(
                room_name="room-1",
                file_outputs=[
                    api.EncodedFileOutput(filepath="livekit/1/old-request.mp3")
                ],
            ),
        ),
    )

    assert not service.handle_egress_event(event, config)
    assert new_record.egress_id is None
    assert new_record.status == "starting"


def test_later_complete_event_can_correct_a_failure(monkeypatch, config) -> None:
    service = RecordingService()
    record = make_record(status="failed")
    service._recordings[1] = record
    supabase = Mock()
    monkeypatch.setattr(service_module, "supabase", supabase)
    event = api.WebhookEvent(
        id="EV_corrected",
        event="egress_ended",
        egress_info=api.EgressInfo(
            egress_id="EG_1",
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(filename=record.storage_path)],
        ),
    )

    assert service.handle_egress_event(event, config)
    assert record.status == "complete"
    assert record.audio_path == record.storage_path


def test_status_reactivates_an_ambiguous_failed_start(
    monkeypatch, config, user
) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    record = make_record(status="failed")
    service._recordings[1] = record

    async def active_egress(config_arg, egress_id):
        return api.EgressInfo(egress_id=egress_id, status=api.EGRESS_ACTIVE)

    monkeypatch.setattr(service_module, "get_egress", active_egress)
    result = asyncio.run(service.get_recording_status(1, user))

    assert result["status"] == "active"
    assert result["egress_id"] == "EG_1"


def test_status_reconciles_a_missing_terminal_webhook(
    monkeypatch, config, user
) -> None:
    service = RecordingService()
    configure_service(monkeypatch, config)
    record = make_record()
    service._recordings[1] = record
    supabase = Mock()
    monkeypatch.setattr(service_module, "supabase", supabase)

    async def finished_egress(config_arg, egress_id):
        return api.EgressInfo(
            egress_id=egress_id,
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(filename=record.storage_path)],
        )

    stop_idle = Mock()
    monkeypatch.setattr(service_module, "get_egress", finished_egress)

    async def fake_stop_idle(delay_seconds=0):
        stop_idle(delay_seconds)

    monkeypatch.setattr(service, "stop_ec2_if_idle", fake_stop_idle)
    result = asyncio.run(service.get_recording_status(1, user))

    assert result["status"] == "complete"
    assert result["audio_path"] == record.storage_path
    stop_idle.assert_called_once_with(0)


def test_livekit_request_is_audio_mp3_in_existing_bucket(monkeypatch, config) -> None:
    class FakeEgress:
        request = None

        async def start_room_composite_egress(self, request):
            self.request = request
            return api.EgressInfo(egress_id="EG_1", status=api.EGRESS_STARTING)

    class FakeClient:
        def __init__(self):
            self.egress = FakeEgress()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            return None

    client = FakeClient()
    monkeypatch.setattr(
        livekit_egress_module, "_create_client", lambda config_arg: client
    )

    asyncio.run(start_audio_egress(config, "room-1", "livekit/1/test.mp3"))

    request = client.egress.request
    assert request.room_name == "room-1"
    assert request.audio_only
    assert not request.layout
    assert not request.custom_base_url
    output = request.file_outputs[0]
    assert output.file_type == api.MP3
    assert output.filepath == "livekit/1/test.mp3"
    assert output.disable_manifest
    assert output.s3.bucket == "meeting-audios"
    assert output.s3.force_path_style
    assert request.webhooks[0].url == config.webhook_url


def test_webhook_receiver_validates_body_and_signature(config) -> None:
    original = api.WebhookEvent(
        id="EV_1",
        event="egress_started",
        egress_info=api.EgressInfo(egress_id="EG_1", status=api.EGRESS_ACTIVE),
    )
    body = MessageToJson(original).encode()
    body_hash = base64.b64encode(hashlib.sha256(body).digest()).decode()
    token = api.AccessToken(config.livekit_api_key, config.livekit_api_secret)
    token.claims.sha256 = body_hash
    authorization = token.to_jwt()

    decoded = decode_livekit_webhook(config, body, authorization)

    assert decoded.id == "EV_1"
    assert decoded.egress_info.egress_id == "EG_1"
    with pytest.raises(Exception):
        decode_livekit_webhook(config, body + b" ", authorization)


def test_ec2_is_started_only_when_stopped(monkeypatch, config) -> None:
    client = Mock()
    client.describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "stopped"}}]}]
    }
    monkeypatch.setattr(ec2_module.boto3, "client", lambda *args, **kwargs: client)

    cold_start = ensure_egress_ec2_started(config)

    assert cold_start
    client.start_instances.assert_called_once_with(
        InstanceIds=[config.ec2_instance_id]
    )
    assert client.get_waiter.call_args_list[0].args[0] == "instance_running"
    assert client.get_waiter.call_args_list[1].args[0] == "instance_status_ok"


def test_ec2_waits_for_an_in_progress_stop(monkeypatch, config) -> None:
    client = Mock()
    client.describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "stopping"}}]}]
    }
    monkeypatch.setattr(ec2_module.boto3, "client", lambda *args, **kwargs: client)

    cold_start = ensure_egress_ec2_started(config)

    assert cold_start
    assert client.get_waiter.call_args_list[0].args[0] == "instance_stopped"
    client.start_instances.assert_called_once_with(
        InstanceIds=[config.ec2_instance_id]
    )


def test_recording_routes_are_registered() -> None:
    from app.api import app

    paths = set(app.openapi()["paths"])
    assert "/reuniones/{meeting_id}/grabacion/iniciar" in paths
    assert "/reuniones/{meeting_id}/grabacion/detener" in paths
    assert "/reuniones/{meeting_id}/grabacion/estado" in paths
    assert "/webhooks/livekit" in paths
