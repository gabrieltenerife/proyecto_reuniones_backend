"""Une los tramos de una grabación (pausar y volver a grabar) sin recodificar."""

from pathlib import Path

import av


def unir(parts: list[Path], output: Path) -> Path:
    if len(parts) == 1:
        return parts[0]
    with av.open(str(output), "w") as target:
        streams = {}
        last_dts: dict[str, int] = {}
        offset = 0.0
        for part in parts:
            with av.open(str(part)) as source:
                for stream in source.streams:
                    if stream.type not in streams:
                        streams[stream.type] = target.add_stream_from_template(stream)
                end = offset
                start = None
                for packet in source.demux():
                    if packet.dts is None:
                        continue
                    kind = packet.stream.type
                    base = packet.time_base
                    # Cada tramo empieza donde acabó el anterior, aunque sus marcas
                    # de tiempo arranquen en negativo (pasa con Opus).
                    if start is None:
                        start = float(packet.dts * base)
                    shift = int(round((offset - start) / base))
                    dts = packet.dts + shift
                    # Los contenedores exigen que dts no retroceda nunca.
                    if kind in last_dts and dts <= last_dts[kind]:
                        dts = last_dts[kind] + 1
                    pts = max(packet.pts + shift, dts)
                    packet.pts, packet.dts = pts, dts
                    last_dts[kind] = dts
                    end = max(end, float((pts + (packet.duration or 0)) * base))
                    packet.stream = streams[kind]
                    target.mux(packet)
                offset = end
    return output
