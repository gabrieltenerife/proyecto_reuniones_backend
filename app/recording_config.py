"""Configuración de grabaciones: se valida solo al utilizar esta funcionalidad."""

import os
from dataclasses import dataclass
from urllib.parse import urlparse


class RecordingConfigurationError(ValueError):
    pass


def _required(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise RecordingConfigurationError(f"Falta {name}")
    return value


def _integer(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.getenv(name, str(default)))
        if value < minimum:
            raise ValueError
        return value
    except ValueError as error:
        raise RecordingConfigurationError(f"{name} debe ser un entero >= {minimum}") from error


def auto_stop_enabled() -> bool:
    value = os.getenv("EGRESS_AUTO_STOP_ENABLED", "false").strip().lower()
    if value not in {"true", "false"}:
        raise RecordingConfigurationError("EGRESS_AUTO_STOP_ENABLED debe ser true o false")
    return value == "true"


@dataclass(frozen=True)
class RecordingSettings:
    livekit_url: str
    livekit_key: str
    livekit_secret: str
    aws_region: str
    instance_id: str
    health_url: str
    s3_endpoint: str
    s3_access_key: str
    s3_secret: str
    s3_region: str
    bucket: str
    webhook_url: str
    start_timeout: int
    stop_delay: int

    @classmethod
    def load(cls) -> "RecordingSettings":
        health = _required("EGRESS_HEALTH_URL")
        webhook = _required("LIVEKIT_WEBHOOK_PUBLIC_URL")
        s3 = _required("SUPABASE_S3_ENDPOINT")
        if urlparse(health).scheme != "http" or not urlparse(health).hostname:
            raise RecordingConfigurationError("EGRESS_HEALTH_URL debe ser una URL HTTP privada")
        if urlparse(webhook).scheme != "https" or not urlparse(webhook).hostname:
            raise RecordingConfigurationError("LIVEKIT_WEBHOOK_PUBLIC_URL debe ser HTTPS")
        if urlparse(s3).scheme != "https" or not urlparse(s3).hostname:
            raise RecordingConfigurationError("SUPABASE_S3_ENDPOINT debe ser HTTPS")
        return cls(
            livekit_url=_required("LIVEKIT_URL"), livekit_key=_required("LIVEKIT_API_KEY"),
            livekit_secret=_required("LIVEKIT_API_SECRET"), aws_region=_required("AWS_REGION"),
            instance_id=_required("EGRESS_EC2_INSTANCE_ID"), health_url=health,
            s3_endpoint=s3, s3_access_key=_required("SUPABASE_S3_ACCESS_KEY"),
            s3_secret=_required("SUPABASE_S3_SECRET_KEY"), s3_region=_required("SUPABASE_S3_REGION"),
            bucket=(os.getenv("SUPABASE_RECORDINGS_BUCKET") or "call-recordings").strip(),
            webhook_url=webhook, start_timeout=_integer("EGRESS_START_TIMEOUT_SECONDS", 300),
            stop_delay=_integer("EGRESS_AUTO_STOP_DELAY_SECONDS", 300),
        )
