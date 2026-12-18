"""Configuración necesaria para grabar llamadas con LiveKit Egress."""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")


class RecordingConfigurationError(RuntimeError):
    """La configuración de grabación está incompleta o es inválida."""


@dataclass(frozen=True)
class RecordingConfig:
    livekit_url: str
    livekit_api_key: str
    livekit_api_secret: str
    ec2_instance_id: str
    aws_region: str
    s3_endpoint: str
    s3_region: str
    s3_access_key: str
    s3_secret_key: str
    bucket: str
    webhook_url: str
    idle_shutdown_delay_seconds: float


def load_recording_config() -> RecordingConfig:
    names = (
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "EGRESS_EC2_INSTANCE_ID",
        "AWS_REGION",
        "SUPABASE_S3_ENDPOINT",
        "SUPABASE_S3_REGION",
        "SUPABASE_S3_ACCESS_KEY",
        "SUPABASE_S3_SECRET_KEY",
        "LIVEKIT_WEBHOOK_URL",
    )
    values = {name: (os.getenv(name) or "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise RecordingConfigurationError(
            "Faltan variables de configuración de Egress: " + ", ".join(missing)
        )

    raw_delay = os.getenv("EGRESS_IDLE_SHUTDOWN_DELAY_SECONDS", "60")
    try:
        idle_delay = float(raw_delay)
    except ValueError as error:
        raise RecordingConfigurationError(
            "EGRESS_IDLE_SHUTDOWN_DELAY_SECONDS debe ser un número"
        ) from error
    if idle_delay < 0:
        raise RecordingConfigurationError(
            "EGRESS_IDLE_SHUTDOWN_DELAY_SECONDS no puede ser negativo"
        )

    return RecordingConfig(
        livekit_url=values["LIVEKIT_URL"],
        livekit_api_key=values["LIVEKIT_API_KEY"],
        livekit_api_secret=values["LIVEKIT_API_SECRET"],
        ec2_instance_id=values["EGRESS_EC2_INSTANCE_ID"],
        aws_region=values["AWS_REGION"],
        s3_endpoint=values["SUPABASE_S3_ENDPOINT"],
        s3_region=values["SUPABASE_S3_REGION"],
        s3_access_key=values["SUPABASE_S3_ACCESS_KEY"],
        s3_secret_key=values["SUPABASE_S3_SECRET_KEY"],
        bucket=(os.getenv("SUPABASE_STORAGE_BUCKET") or "meeting-audios").strip(),
        webhook_url=values["LIVEKIT_WEBHOOK_URL"],
        idle_shutdown_delay_seconds=idle_delay,
    )
