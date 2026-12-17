"""Gestión EC2 independiente. Boto3 obtiene credenciales de su cadena estándar."""

import time

import boto3
import httpx
from botocore.config import Config

from app.recording_config import RecordingSettings


class EgressUnavailable(RuntimeError):
    pass


class EgressEC2:
    def __init__(self, settings: RecordingSettings, client=None):
        self.settings = settings
        self.client = client or boto3.client(
            "ec2", region_name=settings.aws_region,
            config=Config(connect_timeout=5, read_timeout=10,
                          retries={"max_attempts": 3, "mode": "standard"}),
        )

    def state(self) -> str:
        result = self.client.describe_instances(InstanceIds=[self.settings.instance_id])
        instances = [i for reservation in result["Reservations"] for i in reservation["Instances"]]
        if len(instances) != 1:
            raise EgressUnavailable("No se encontró la instancia Egress")
        return instances[0]["State"]["Name"]

    def status_ok(self) -> bool:
        result = self.client.describe_instance_status(InstanceIds=[self.settings.instance_id])
        statuses = result.get("InstanceStatuses", [])
        return bool(statuses and statuses[0]["InstanceStatus"]["Status"] == "ok"
                    and statuses[0]["SystemStatus"]["Status"] == "ok")

    def health_ok(self) -> bool:
        try:
            response = httpx.get(self.settings.health_url, timeout=3, trust_env=False)
            response.raise_for_status()
            body = response.json()
            return isinstance(body, dict) and bool(body.get("NodeId")) and isinstance(
                body.get("CpuLoad"), (int, float))
        except (httpx.HTTPError, ValueError):
            return False

    def ensure_ready(self) -> None:
        deadline = time.monotonic() + self.settings.start_timeout
        started = False
        while time.monotonic() < deadline:
            state = self.state()
            if state == "stopped" and not started:
                self.client.start_instances(InstanceIds=[self.settings.instance_id])
                started = True
            elif state == "running" and self.status_ok() and self.health_ok():
                return
            elif state not in {"pending", "stopping", "stopped", "running"}:
                raise EgressUnavailable(f"Estado EC2 no válido: {state}")
            time.sleep(3)
        raise EgressUnavailable("Tiempo agotado esperando EC2 y health de Egress")

    def stop(self) -> None:
        self.client.stop_instances(InstanceIds=[self.settings.instance_id])
