import base64
import hashlib
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from livekit import api
from livekit.api.twirp_client import ServerError

from app.egress_ec2 import EgressEC2, EgressUnavailable
from app.livekit_egress import request_path, start_request
from app.recording_config import RecordingSettings
from app import recording_api, recording_service
from app.auth import CurrentUser, get_current_user


@pytest.fixture
def settings():
    return RecordingSettings(
        livekit_url="wss://livekit.example", livekit_key="test-key", livekit_secret="s" * 40,
        aws_region="eu-west-1", instance_id="i-123", health_url="http://172.31.4.39:8080/",
        s3_endpoint="https://example.supabase.co/storage/v1/s3", s3_access_key="s3key",
        s3_secret="s3secret", s3_region="eu-west-1", bucket="call-recordings",
        webhook_url="https://example.com/webhooks/livekit", start_timeout=5, stop_delay=300,
    )


@pytest.fixture
def row():
    return {"id": "00000000-0000-0000-0000-000000000001", "doc_id": 1,
            "room_name": "room", "bucket": "call-recordings",
            "object_path": "recordings/1/recording.ogg", "status": "preparing",
            "egress_id": None, "stop_requested": False}


def test_sdk_request_is_mixed_audio_only(settings, row):
    req = start_request(settings, row)
    assert req.room_name == "room"
    assert req.template.audio_only and not req.template.video_only
    assert not req.template.layout and not req.template.custom_base_url
    assert len(req.outputs) == 1
    assert req.outputs[0].file.file_type == api.EncodedFileType.OGG
    assert req.outputs[0].file.disable_manifest
    assert req.storage.s3.force_path_style
    assert req.storage.s3.endpoint == settings.s3_endpoint
    assert req.storage.s3.access_key == settings.s3_access_key
    info = api.EgressInfo(egress_id="EG_1", room_name="room", egress=req)
    assert request_path(info) == row["object_path"]


def test_ec2_stopped_starts_and_waits_for_health(settings, monkeypatch):
    aws = Mock()
    service = EgressEC2(settings, aws)
    monkeypatch.setattr(service, "state", Mock(side_effect=["stopped", "pending", "running", "running"]))
    monkeypatch.setattr(service, "status_ok", Mock(return_value=True))
    monkeypatch.setattr(service, "health_ok", Mock(side_effect=[False, True]))
    monkeypatch.setattr("app.egress_ec2.time.sleep", lambda _: None)
    service.ensure_ready()
    aws.start_instances.assert_called_once_with(InstanceIds=["i-123"])
    assert service.health_ok.call_count == 2


def test_ec2_running_reused(settings, monkeypatch):
    aws = Mock()
    service = EgressEC2(settings, aws)
    monkeypatch.setattr(service, "state", lambda: "running")
    monkeypatch.setattr(service, "status_ok", lambda: True)
    monkeypatch.setattr(service, "health_ok", lambda: True)
    service.ensure_ready()
    aws.start_instances.assert_not_called()


def test_ec2_never_running_only(settings, monkeypatch):
    service = EgressEC2(replace(settings, start_timeout=1), Mock())
    monkeypatch.setattr(service, "state", lambda: "running")
    monkeypatch.setattr(service, "status_ok", lambda: True)
    monkeypatch.setattr(service, "health_ok", lambda: False)
    values = iter([0, 0, 2])
    monkeypatch.setattr("app.egress_ec2.time.monotonic", lambda: next(values))
    monkeypatch.setattr("app.egress_ec2.time.sleep", lambda _: None)
    with pytest.raises(EgressUnavailable):
        service.ensure_ready()


def test_event_metadata_and_secret_redaction(settings, row):
    info = api.EgressInfo(egress_id="EG_1", room_name="room", status=api.EgressStatus.EGRESS_FAILED,
                          error="failed " + settings.s3_secret, error_code=500, updated_at=100)
    params = recording_service.event_params(row, info, "event-1", settings)
    assert params["p_status"] == "failed"
    assert settings.s3_secret not in params["p_error"]
    info.status = api.EgressStatus.EGRESS_COMPLETE
    info.file_results.add(duration=2_000_000_000, size=123)
    params = recording_service.event_params(row, info, "event-2", settings)
    assert params["p_status"] == "verifying"
    assert params["p_duration_ns"] == 2_000_000_000
    assert params["p_size"] == 123


def test_webhook_validates_signature_and_raw_body(settings, monkeypatch):
    monkeypatch.setenv("LIVEKIT_API_KEY", settings.livekit_key)
    monkeypatch.setenv("LIVEKIT_API_SECRET", settings.livekit_secret)
    monkeypatch.setattr(recording_api, "settings_or_503", lambda: settings)
    handler = AsyncMock()
    monkeypatch.setattr(recording_api, "receive_event", handler)
    app = FastAPI()
    app.include_router(recording_api.router)
    http = TestClient(app)
    body = json.dumps({"id": "event-1", "event": "egress_ended", "egressInfo": {
        "egressId": "EG_1", "roomName": "room"}}, separators=(",", ":"))
    digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    token = api.AccessToken(settings.livekit_key, settings.livekit_secret).with_sha256(digest).to_jwt()
    response = http.post("/webhooks/livekit", content=body,
                         headers={"Authorization": token, "Content-Type": "application/webhook+json"})
    assert response.status_code == 200
    handler.assert_awaited_once()
    response = http.post("/webhooks/livekit", content=body + " ", headers={"Authorization": token})
    assert response.status_code == 401
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_timeout_start_never_retries(settings, row, monkeypatch):
    calls = []
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            calls.append(args[0])
            if args[0] in ("recording_claim", "recording_begin_submit"):
                return [row]
            return True
        return fn(*args, **kwargs)
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "instance_state", lambda: {})
    monkeypatch.setattr(recording_service, "EgressEC2", lambda _: Mock(ensure_ready=lambda: None))
    lk = Mock()
    lk.egress.start_egress = AsyncMock(side_effect=TimeoutError())
    ctx = Mock()
    ctx.__aenter__ = AsyncMock(return_value=lk)
    ctx.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(recording_service, "client", lambda _: ctx)
    await recording_service.process_recording(row["id"], settings)
    lk.egress.start_egress.assert_awaited_once()
    assert "recording_reject_submit" not in calls
    assert calls == ["recording_claim", "recording_begin_submit", "recording_release"]


@pytest.mark.asyncio
async def test_definitive_rejection_marked_failed(settings, row, monkeypatch):
    calls = []
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            calls.append(args[0])
            return [row] if args[0] in ("recording_claim", "recording_begin_submit") else True
        return fn(*args, **kwargs)
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "instance_state", lambda: {})
    monkeypatch.setattr(recording_service, "EgressEC2", lambda _: Mock(ensure_ready=lambda: None))
    lk = Mock()
    lk.egress.start_egress = AsyncMock(side_effect=ServerError("invalid_argument", "bad", status=400))
    ctx = Mock()
    ctx.__aenter__ = AsyncMock(return_value=lk)
    ctx.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(recording_service, "client", lambda _: ctx)
    await recording_service.process_recording(row["id"], settings)
    assert "recording_reject_submit" in calls


@pytest.mark.asyncio
async def test_ec2_failure_marks_preparing_failed_without_start(settings, row, monkeypatch):
    calls = []
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            calls.append((args[0], kwargs))
            return [row] if args[0] == "recording_claim" else True
        return fn(*args, **kwargs)
    ec2 = Mock()
    ec2.ensure_ready.side_effect = EgressUnavailable("no readiness")
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "instance_state", lambda: {})
    monkeypatch.setattr(recording_service, "EgressEC2", lambda _: ec2)
    lk = Mock()
    monkeypatch.setattr(recording_service, "client", lk)
    await recording_service.process_recording(row["id"], settings)
    assert any(name == "recording_finish" and params["p_status"] == "failed" for name, params in calls)
    lk.assert_not_called()


@pytest.mark.asyncio
async def test_auto_stop_does_not_stop_if_livekit_has_work(settings, monkeypatch):
    calls = []
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            calls.append(args[0])
            return True
        return fn(*args, **kwargs)
    ec2 = Mock()
    ec2.state.return_value = "running"
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "instance_state", lambda: {})
    monkeypatch.setattr(recording_service, "auto_stop_enabled", lambda: True)
    monkeypatch.setattr(recording_service, "EgressEC2", lambda _: ec2)
    monkeypatch.setattr(recording_service, "list_all", AsyncMock(return_value=[object()]))
    ctx = Mock()
    ctx.__aenter__ = AsyncMock(return_value=Mock())
    ctx.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(recording_service, "client", lambda _: ctx)
    await recording_service.auto_stop_tick(settings)
    ec2.stop.assert_not_called()
    assert "egress_issue_stop" not in calls
    assert "egress_release_stop" in calls


@pytest.mark.asyncio
async def test_pending_stop_barrier_blocks_new_starts(settings, row, monkeypatch):
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            return [row] if args[0] == "recording_claim" else None
        return fn(*args, **kwargs)
    ec2 = Mock()
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "instance_state", lambda: {"stop_phase": "issued"})
    monkeypatch.setattr(recording_service, "EgressEC2", lambda _: ec2)
    await recording_service.process_recording(row["id"], settings)
    ec2.ensure_ready.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_start_reconciles_by_unique_path(settings, row, monkeypatch):
    row = {**row, "status": "submitting"}
    info = api.EgressInfo(egress_id="EG_1", room_name="room", status=api.EgressStatus.EGRESS_ACTIVE,
                          egress=start_request(settings, row))
    applied = AsyncMock()
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            return [row] if args[0] == "recording_claim" else None
        return fn(*args, **kwargs)
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "get", lambda _: row)
    monkeypatch.setattr(recording_service, "list_all", AsyncMock(return_value=[info]))
    monkeypatch.setattr(recording_service, "apply_info", applied)
    lk = Mock()
    lk.egress.start_egress = AsyncMock()
    ctx = Mock()
    ctx.__aenter__ = AsyncMock(return_value=lk)
    ctx.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(recording_service, "client", lambda _: ctx)
    await recording_service.process_recording(row["id"], settings)
    applied.assert_awaited_once()
    lk.egress.start_egress.assert_not_called()


@pytest.mark.asyncio
async def test_stop_requested_uses_specific_egress_id(settings, row, monkeypatch):
    row = {**row, "status": "ending", "egress_id": "EG_1", "stop_requested": True}
    info = api.EgressInfo(egress_id="EG_1", room_name="room", status=api.EgressStatus.EGRESS_ACTIVE)
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            return [row] if args[0] == "recording_claim" else None
        return fn(*args, **kwargs)
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "get", lambda _: row)
    monkeypatch.setattr(recording_service, "list_all", AsyncMock(return_value=[info]))
    monkeypatch.setattr(recording_service, "apply_info", AsyncMock())
    lk = Mock()
    lk.egress.stop_egress = AsyncMock()
    ctx = Mock()
    ctx.__aenter__ = AsyncMock(return_value=lk)
    ctx.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(recording_service, "client", lambda _: ctx)
    await recording_service.process_recording(row["id"], settings)
    request = lk.egress.stop_egress.await_args.args[0]
    assert request.egress_id == "EG_1"


@pytest.mark.asyncio
async def test_autostop_is_disabled_by_default(settings, monkeypatch):
    calls = []
    async def fake_db(fn, *args, **kwargs):
        if fn is recording_service.store.rpc:
            calls.append(args[0])
        else:
            return fn(*args, **kwargs)
    monkeypatch.setattr(recording_service, "db", fake_db)
    monkeypatch.setattr(recording_service.store, "instance_state", lambda: {})
    monkeypatch.delenv("EGRESS_AUTO_STOP_ENABLED", raising=False)
    await recording_service.auto_stop_tick(settings)
    assert not calls


def test_recording_routes_require_auth_and_preserve_egress_id(settings, row, monkeypatch):
    app = FastAPI()
    app.include_router(recording_api.router)
    http = TestClient(app)
    assert http.get("/reuniones/1/grabacion/estado").status_code == 401
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(id="user-1", email=None)
    ready = {**row, "status": "active", "egress_id": "EG_1"}
    monkeypatch.setattr(recording_api, "authorize", lambda *args, **kwargs: {"room_name": "room"})
    monkeypatch.setattr(recording_api, "settings_or_503", lambda: settings)
    monkeypatch.setattr(recording_api.store, "latest", lambda _: ready)
    monkeypatch.setattr(recording_api.store, "rpc", lambda *args, **kwargs: [ready])
    response = http.post("/reuniones/1/grabacion/iniciar")
    assert response.status_code == 202
    assert response.json()["egress_id"] == "EG_1"
    assert "s3secret" not in response.text
    response = http.post("/reuniones/1/grabacion/detener")
    assert response.status_code == 202
    assert response.json()["egress_id"] == "EG_1"


def test_start_rejects_unavailable_room(settings, row, monkeypatch):
    app = FastAPI()
    app.include_router(recording_api.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(id="user-1", email=None)
    monkeypatch.setattr(recording_api, "authorize", lambda *args, **kwargs: {"room_name": "room"})
    monkeypatch.setattr(recording_api, "settings_or_503", lambda: settings)
    monkeypatch.setattr(recording_api.store, "latest", lambda _: None)
    reserve = Mock()
    monkeypatch.setattr(recording_api.store, "reserve", reserve)
    monkeypatch.setattr(recording_api, "room_exists", AsyncMock(return_value=False))
    response = TestClient(app).post("/reuniones/1/grabacion/iniciar")
    assert response.status_code == 409
    reserve.assert_not_called()
