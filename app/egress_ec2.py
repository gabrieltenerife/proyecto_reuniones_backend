"""Operaciones mínimas sobre la EC2 dedicada a LiveKit Egress."""

from typing import Any

import boto3

from app.recording_config import RecordingConfig


WAITER_CONFIG = {"Delay": 15, "MaxAttempts": 20}


class EgressEC2Error(RuntimeError):
    """La instancia no está en un estado válido para la operación."""


def _get_state(client: Any, instance_id: str) -> str:
    response = client.describe_instances(InstanceIds=[instance_id])
    instances = [
        instance
        for reservation in response.get("Reservations", [])
        for instance in reservation.get("Instances", [])
    ]
    if not instances:
        raise EgressEC2Error("No se encontró la instancia EC2 de Egress")
    return instances[0].get("State", {}).get("Name", "")


def ensure_egress_ec2_started(config: RecordingConfig) -> bool:
    """Espera transitorios y devuelve True si la instancia estaba fría."""
    client = boto3.client("ec2", region_name=config.aws_region)
    state = _get_state(client, config.ec2_instance_id)

    if state == "stopping":
        client.get_waiter("instance_stopped").wait(
            InstanceIds=[config.ec2_instance_id], WaiterConfig=WAITER_CONFIG
        )
        state = "stopped"

    cold_start = state in {"stopped", "pending"}
    if state == "stopped":
        client.start_instances(InstanceIds=[config.ec2_instance_id])
    elif state not in {"pending", "running"}:
        raise EgressEC2Error(
            f"No se puede arrancar la EC2 de Egress mientras está en estado {state}"
        )

    client.get_waiter("instance_running").wait(
        InstanceIds=[config.ec2_instance_id], WaiterConfig=WAITER_CONFIG
    )
    client.get_waiter("instance_status_ok").wait(
        InstanceIds=[config.ec2_instance_id], WaiterConfig=WAITER_CONFIG
    )
    return cold_start


def stop_egress_ec2(config: RecordingConfig) -> bool:
    """Solicita el apagado sin esperar. Devuelve si había algo que apagar."""
    client = boto3.client("ec2", region_name=config.aws_region)
    state = _get_state(client, config.ec2_instance_id)
    if state not in {"pending", "running"}:
        return False

    client.stop_instances(InstanceIds=[config.ec2_instance_id])
    return True
