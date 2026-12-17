"""Prueba opt-in contra infraestructura real. Lee la documentación antes de ejecutar."""

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import boto3
import httpx
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()


def required(name):
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Falta {name}")
    return value


def main():
    if os.getenv("EGRESS_REAL_CONFIRM") != "YES":
        raise RuntimeError("Debes establecer EGRESS_REAL_CONFIRM=YES; se crearán grabaciones reales")
    base = required("EGRESS_REAL_API_URL").rstrip("/")
    token = required("EGRESS_REAL_USER_TOKEN")
    a, b = int(required("EGRESS_REAL_MEETING_A")), int(required("EGRESS_REAL_MEETING_B"))
    if a == b:
        raise RuntimeError("Se necesitan dos reuniones diferentes con participantes conectados")
    instance_id = required("EGRESS_EC2_INSTANCE_ID")
    aws = boto3.client("ec2", region_name=required("AWS_REGION"))
    supabase = create_client(required("SUPABASE_URL"), required("SUPABASE_SECRET_KEY"))
    headers = {"Authorization": f"Bearer {token}"}
    client = httpx.Client(base_url=base, headers=headers, timeout=httpx.Timeout(450, connect=20))
    started = set()

    def post(meeting, action):
        response = client.post(f"/reuniones/{meeting}/grabacion/{action}")
        response.raise_for_status()
        return response.json()

    def wait(meeting, wanted, timeout=420):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            response = client.get(f"/reuniones/{meeting}/grabacion/estado")
            response.raise_for_status()
            row = response.json()
            if row["status"] in wanted:
                return row
            if row["status"] in {"failed", "cancelled"}:
                raise RuntimeError(f"Grabación de reunión {meeting}: {row['status']}")
            time.sleep(3)
        raise TimeoutError(f"Tiempo agotado en reunión {meeting}")

    def ec2_state():
        reservations = aws.describe_instances(InstanceIds=[instance_id])["Reservations"]
        return reservations[0]["Instances"][0]["State"]["Name"]

    try:
        print("Estado inicial de EC2:", ec2_state())
        # Duplicate starts prove HTTP idempotency; both must return one reservation.
        started.add(a)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(post, a, "iniciar") for _ in range(2)]
            results = [future.result() for future in futures]
        assert results[0]["id"] == results[1]["id"], "Se crearon reservas duplicadas"
        first = wait(a, {"active"})
        assert first["egress_id"]
        print("Grabación A activa:", first["id"])
        started.add(b)
        second = post(b, "iniciar")
        second = wait(b, {"active"})
        assert second["egress_id"] and second["egress_id"] != first["egress_id"]
        print("Grabación B activa:", second["id"])
        print("Hablad ambos participantes en cada sala durante 20 segundos...")
        time.sleep(20)
        post(a, "detener")
        first = wait(a, {"complete"})
        assert wait(b, {"active", "starting"}, timeout=30)["status"] in {"active", "starting"}
        assert ec2_state() == "running", "EC2 se apagó mientras B seguía activa"
        post(b, "detener")
        second = wait(b, {"complete"})

        for meeting, row in ((a, first), (b, second)):
            assert row.get("duration_ns", 0) > 0 and row.get("size_bytes", 0) > 0
            info = supabase.storage.from_(row["bucket"]).info(row["object_path"])
            assert info, "El objeto no existe en Storage"
            persisted = (supabase.table("call_recordings").select("egress_id,status,object_path,duration_ns,size_bytes")
                         .eq("id", row["id"]).single().execute().data)
            assert persisted["egress_id"] == row["egress_id"] and persisted["status"] == "complete"
            assert persisted["object_path"] == row["object_path"]
            assert persisted["duration_ns"] == row["duration_ns"] and persisted["size_bytes"] == row["size_bytes"]
            deadline = time.monotonic() + 60
            events = []
            while time.monotonic() < deadline and not events:
                events = (supabase.table("livekit_webhook_events").select("event_id")
                          .eq("recording_id", row["id"]).eq("event_status", "verifying")
                          .limit(1).execute().data)
                if not events:
                    time.sleep(3)
            assert events, "No consta el webhook de finalización; revisar configuración"
            print(f"Reunión {meeting}: objeto y webhook verificados, duración {row['duration_seconds']:.1f}s")
            save_dir = os.getenv("EGRESS_REAL_SAVE_DIR")
            if save_dir:
                signed = client.get(f"/reuniones/{meeting}/grabacion/url")
                signed.raise_for_status()
                directory = Path(save_dir)
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / f"{row['id']}.ogg"
                with httpx.stream("GET", signed.json()["url"], timeout=120) as response:
                    response.raise_for_status()
                    with target.open("xb") as output:
                        for chunk in response.iter_bytes():
                            output.write(chunk)
                print("Escucha manualmente las voces en:", target)
                if shutil.which("ffprobe"):
                    result = subprocess.run(["ffprobe", "-v", "error", "-show_streams",
                                             "-of", "json", str(target)], check=True, capture_output=True, text=True)
                    streams = json.loads(result.stdout)["streams"]
                    assert any(stream["codec_type"] == "audio" for stream in streams)
                    assert not any(stream["codec_type"] == "video" for stream in streams)
        if os.getenv("EGRESS_REAL_EXPECT_AUTO_STOP") == "YES":
            timeout = int(os.getenv("EGRESS_REAL_WAIT_STOP_SECONDS", "480"))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and ec2_state() != "stopped":
                time.sleep(5)
            assert ec2_state() == "stopped", "No se confirmó el apagado automático"
            print("Apagado automático confirmado")
        print("Comprobación final: escucha ambos archivos y confirma que se oyen todas las voces.")
    finally:
        for meeting in started:
            try:
                post(meeting, "detener")
            except Exception:
                print(f"AVISO: revisa manualmente la grabación de la reunión {meeting}", file=sys.stderr)
        client.close()


if __name__ == "__main__":
    main()
