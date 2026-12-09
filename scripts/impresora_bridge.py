"""Puente de monitoreo de la impresora Bambu A1 para VideoRepo.

La impresora vive en CamNet (detrás del NAT del ESP32) y expone en modo LAN:
  - MQTT sobre TLS (8883, usuario `bblp`, clave = access code, cert autofirmado):
    publica telemetría en `device/<serial>/report` (temps de nozzle/cama, progreso...).
  - cámara de cuadros JPEG sobre TLS (6000): ~1 cuadro/seg, con un handshake propio.

Este proceso mantiene ambas conexiones vivas (con reconexión) en hilos aparte, guarda el
último estado y lo sirve por HTTP en la red del cluster para que el router de Elixir lo proxee:
  GET /health  -> "ok"
  GET /temps   -> JSON {ok, nozzle, nozzle_target, bed, bed_target, progress,
                        remaining_min, state, updated, fresh}
  GET /imagen  -> último JPEG (image/jpeg) o 503 si no hay

Sin dependencias fuera de la stdlib (misma imagen que la app; no hay pip). Las direcciones y
credenciales llegan por entorno (Secret `impresora`); NO van al repo. Si falta la config o la
impresora no está, el proceso igual arranca y responde ok:false / 503 (así desplegar antes de
tener los mapeos del ESP32 no deja el pod en CrashLoop).
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

# ---------------------------------------------------------------------------
# Config (del entorno; Secret `impresora`)
# ---------------------------------------------------------------------------
HOST = os.environ.get("PRINTER_HOST", "").strip()
SERIAL = os.environ.get("PRINTER_SERIAL", "").strip()
ACCESS_CODE = os.environ.get("PRINTER_ACCESS_CODE", "").strip()
MQTT_PORT = int(os.environ.get("PRINTER_MQTT_PORT", "8883"))
CAM_PORT = int(os.environ.get("PRINTER_CAM_PORT", "6000"))
BRIDGE_PORT = int(os.environ.get("BRIDGE_PORT", "8790"))
CAM_ENABLED = os.environ.get("CAM_ENABLED", "1") not in ("0", "false", "no", "")
TEMPS_MAX_AGE = int(os.environ.get("TEMPS_MAX_AGE", "30"))
MQTT_USER = os.environ.get("PRINTER_MQTT_USER", "bblp").strip()

# ---------------------------------------------------------------------------
# MQTT 3.1.1 mínimo (CONNECT / SUBSCRIBE / PUBLISH / PINGREQ) — funciones puras
# ---------------------------------------------------------------------------
PINGREQ = b"\xc0\x00"
DISCONNECT = b"\xe0\x00"


def encode_remaining_length(n: int) -> bytes:
    """Entero de longitud variable de MQTT (7 bits por byte, el 8º marca continuación)."""
    if n < 0:
        raise ValueError("longitud negativa")
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n > 0:
            byte |= 0x80
        out.append(byte)
        if n == 0:
            return bytes(out)


def decode_remaining_length(buf: bytes) -> tuple[int, int]:
    """Decodifica el entero de longitud variable al inicio de `buf`.

    Devuelve (valor, bytes_consumidos). Lanza ValueError si está incompleto o malformado.
    """
    value = 0
    multiplier = 1
    for i, byte in enumerate(buf[:4]):
        value += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            return value, i + 1
        multiplier *= 128
    raise ValueError("remaining length incompleto o inválido")


def _field(data: bytes) -> bytes:
    """Campo MQTT: 2 bytes de longitud (big-endian) + los datos."""
    return struct.pack(">H", len(data)) + data


def _packet(first_byte: int, payload: bytes) -> bytes:
    return bytes([first_byte]) + encode_remaining_length(len(payload)) + payload


def build_connect(client_id: str, username: str, password: str, keepalive: int = 60) -> bytes:
    """Paquete CONNECT con usuario y contraseña, sesión limpia."""
    var = _field(b"MQTT") + bytes([0x04])          # nombre y nivel de protocolo (3.1.1)
    var += bytes([0xC2])                            # flags: usuario + contraseña + clean session
    var += struct.pack(">H", keepalive)
    payload = _field(client_id.encode()) + _field(username.encode()) + _field(password.encode())
    return _packet(0x10, var + payload)


def build_subscribe(packet_id: int, topic: str, qos: int = 0) -> bytes:
    """Paquete SUBSCRIBE a un solo tópico."""
    payload = struct.pack(">H", packet_id) + _field(topic.encode()) + bytes([qos & 0x03])
    return _packet(0x82, payload)                   # 0x82: SUBSCRIBE exige flags 0b0010


def build_publish(topic: str, message: bytes, qos: int = 0) -> bytes:
    """Paquete PUBLISH QoS 0 (sin packet id)."""
    if qos != 0:
        raise ValueError("solo QoS 0")
    return _packet(0x30, _field(topic.encode()) + message)


def parse_publish(payload: bytes) -> tuple[str, bytes]:
    """De un cuerpo PUBLISH QoS 0 saca (tópico, mensaje)."""
    topic_len = struct.unpack(">H", payload[:2])[0]
    topic = payload[2:2 + topic_len].decode(errors="replace")
    return topic, payload[2 + topic_len:]


# ---------------------------------------------------------------------------
# Estado normalizado de la impresora — funciones puras
# ---------------------------------------------------------------------------
# Campos del objeto "print" del report de Bambu que nos interesan -> clave normalizada.
_FIELDS = {
    "nozzle_temper": "nozzle",
    "nozzle_target_temper": "nozzle_target",
    "bed_temper": "bed",
    "bed_target_temper": "bed_target",
    "mc_percent": "progress",
    "mc_remaining_time": "remaining_min",
    "gcode_state": "state",
}


def merge_report(prev: dict, report: dict, now: float) -> dict:
    """Mezcla un report (posiblemente parcial) sobre el estado previo.

    Bambu manda un snapshot completo tras `pushall` y luego deltas: se conserva lo último
    conocido y se piso solo lo que el mensaje trae. Devuelve un dict nuevo (no muta `prev`).
    """
    out = dict(prev)
    printed = report.get("print")
    if not isinstance(printed, dict):
        return out
    changed = False
    for raw, key in _FIELDS.items():
        if raw in printed and printed[raw] is not None:
            out[key] = printed[raw]
            changed = True
    if changed:
        out["updated"] = now
    return out


def is_fresh(updated: Optional[float], now: float, max_age: int) -> bool:
    """¿El último dato es reciente? Sin dato nunca es fresco."""
    return updated is not None and (now - updated) <= max_age


def snapshot_json(state: dict, now: float, max_age: int, configured: bool) -> dict:
    """Arma el cuerpo de /temps a partir del estado interno."""
    updated = state.get("updated")
    return {
        "ok": configured and updated is not None,
        "configured": configured,
        "nozzle": state.get("nozzle"),
        "nozzle_target": state.get("nozzle_target"),
        "bed": state.get("bed"),
        "bed_target": state.get("bed_target"),
        "progress": state.get("progress"),
        "remaining_min": state.get("remaining_min"),
        "state": state.get("state"),
        "updated": updated,
        "fresh": is_fresh(updated, now, max_age),
    }


# ---------------------------------------------------------------------------
# Cámara Bambu (puerto 6000): handshake de autenticación — función pura
# ---------------------------------------------------------------------------
def build_camera_auth(username: str, access_code: str) -> bytes:
    """Trama de 80 bytes que la A1/P1 espera para abrir el stream de cuadros JPEG.

    Formato (little-endian): cabecera [0x40, 0x3000, 0, 0] + usuario (32 bytes, relleno con
    ceros) + access code (32 bytes, relleno con ceros). Es el handshake usado por la comunidad
    (ha-bambulab / bambulabs_api). A verificar en vivo contra la impresora real.
    """
    data = bytearray()
    data += struct.pack("<IIII", 0x40, 0x3000, 0, 0)
    data += username.encode("ascii")[:32].ljust(32, b"\x00")
    data += access_code.encode("ascii")[:32].ljust(32, b"\x00")
    return bytes(data)


def read_exact(sock: ssl.SSLSocket, n: int) -> bytes:
    """Lee exactamente n bytes o lanza ConnectionError si el otro lado cerró."""
    chunks = []
    got = 0
    while got < n:
        chunk = sock.recv(n - got)
        if not chunk:
            raise ConnectionError("conexión cerrada")
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# Estado compartido entre hilos
# ---------------------------------------------------------------------------
class Shared:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict = {}
        self._jpeg: Optional[bytes] = None
        self._jpeg_at: float = 0.0

    def update_state(self, report: dict) -> None:
        with self._lock:
            self._state = merge_report(self._state, report, time.time())

    def state(self) -> dict:
        with self._lock:
            return dict(self._state)

    def set_jpeg(self, data: bytes) -> None:
        with self._lock:
            self._jpeg = data
            self._jpeg_at = time.time()

    def jpeg(self) -> tuple[Optional[bytes], float]:
        with self._lock:
            return self._jpeg, self._jpeg_at


def tls_context() -> ssl.SSLContext:
    """TLS sin validar el certificado: Bambu usa uno autofirmado por impresora."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# ---------------------------------------------------------------------------
# Hilo MQTT: suscribe al report y actualiza el estado
# ---------------------------------------------------------------------------
def mqtt_loop(shared: Shared, stop: threading.Event) -> None:
    topic_report = f"device/{SERIAL}/report"
    topic_request = f"device/{SERIAL}/request"
    pushall = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}).encode()
    backoff = 2
    while not stop.is_set():
        try:
            raw = socket.create_connection((HOST, MQTT_PORT), timeout=10)
            sock = tls_context().wrap_socket(raw, server_hostname=HOST)
            sock.sendall(build_connect("videorepo-impresora", MQTT_USER, ACCESS_CODE))
            # CONNACK: 0x20 0x02 flags rc
            ack = read_exact(sock, 4)
            if ack[0] != 0x20 or ack[3] != 0x00:
                raise ConnectionError(f"CONNECT rechazado (rc={ack[3] if len(ack) > 3 else '?'})")
            sock.sendall(build_subscribe(1, topic_report))
            sock.sendall(build_publish(topic_request, pushall))
            print(f"[mqtt] conectado a {HOST}:{MQTT_PORT}, suscripto a {topic_report}", flush=True)
            backoff = 2
            _mqtt_read_loop(sock, shared, stop)
        except Exception as exc:  # noqa: BLE001 — cualquier fallo: reconectar con backoff
            print(f"[mqtt] {type(exc).__name__}: {exc} (reintento en {backoff}s)", flush=True)
            stop.wait(backoff)
            backoff = min(backoff * 2, 60)
        finally:
            try:
                sock.close()  # type: ignore[has-type]
            except Exception:  # noqa: BLE001
                pass


def _mqtt_read_loop(sock: ssl.SSLSocket, shared: Shared, stop: threading.Event) -> None:
    """Lee paquetes, atiende PUBLISH y manda PINGREQ periódico para el keepalive."""
    sock.settimeout(1.0)
    buf = bytearray()
    last_ping = time.time()
    while not stop.is_set():
        try:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("conexión cerrada")
            buf += chunk
        except socket.timeout:
            pass
        # Procesa todos los paquetes completos que haya en el buffer.
        while True:
            if len(buf) < 2:
                break
            try:
                remaining, header_len = decode_remaining_length(bytes(buf[1:5]))
            except ValueError:
                break
            total = 1 + header_len + remaining
            if len(buf) < total:
                break
            packet_type = buf[0] >> 4
            payload = bytes(buf[1 + header_len:total])
            del buf[:total]
            if packet_type == 3:  # PUBLISH
                _, message = parse_publish(payload)
                try:
                    shared.update_state(json.loads(message.decode(errors="replace")))
                except (ValueError, KeyError):
                    pass
        if time.time() - last_ping >= 30:
            sock.sendall(PINGREQ)
            last_ping = time.time()


# ---------------------------------------------------------------------------
# Hilo cámara: lee cuadros JPEG del puerto 6000
# ---------------------------------------------------------------------------
def camera_loop(shared: Shared, stop: threading.Event) -> None:
    backoff = 2
    while not stop.is_set():
        try:
            raw = socket.create_connection((HOST, CAM_PORT), timeout=10)
            sock = tls_context().wrap_socket(raw, server_hostname=HOST)
            sock.sendall(build_camera_auth(MQTT_USER, ACCESS_CODE))
            sock.settimeout(10)
            print(f"[cam] conectado a {HOST}:{CAM_PORT}", flush=True)
            backoff = 2
            while not stop.is_set():
                header = read_exact(sock, 16)
                size = struct.unpack("<I", header[:4])[0]
                if size <= 0 or size > 8_000_000:
                    raise ConnectionError(f"tamaño de cuadro inválido ({size})")
                jpeg = read_exact(sock, size)
                if jpeg[:3] == b"\xff\xd8\xff":
                    shared.set_jpeg(jpeg)
        except Exception as exc:  # noqa: BLE001
            print(f"[cam] {type(exc).__name__}: {exc} (reintento en {backoff}s)", flush=True)
            stop.wait(backoff)
            backoff = min(backoff * 2, 60)
        finally:
            try:
                sock.close()  # type: ignore[has-type]
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Servidor HTTP (la "vida" del pod): responde aunque la impresora no esté
# ---------------------------------------------------------------------------
def make_handler(shared: Shared, configured: bool) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args) -> None:  # silencioso: k8s ya registra
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 (firma de BaseHTTPRequestHandler)
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send(200, b"ok", "text/plain")
            elif path == "/temps":
                body = json.dumps(snapshot_json(shared.state(), time.time(), TEMPS_MAX_AGE, configured)).encode()
                self._send(200, body, "application/json")
            elif path == "/imagen":
                jpeg, _ = shared.jpeg()
                if jpeg:
                    self._send(200, jpeg, "image/jpeg")
                else:
                    self._send(503, b"sin imagen", "text/plain")
            else:
                self._send(404, b"not found", "text/plain")

        do_HEAD = do_GET

    return Handler


def main() -> None:
    shared = Shared()
    stop = threading.Event()
    configured = bool(HOST and SERIAL and ACCESS_CODE)
    if configured:
        threading.Thread(target=mqtt_loop, args=(shared, stop), daemon=True).start()
        if CAM_ENABLED:
            threading.Thread(target=camera_loop, args=(shared, stop), daemon=True).start()
        print(f"[bridge] monitoreando {HOST} (serial {SERIAL[:4]}…)", flush=True)
    else:
        print("[bridge] sin PRINTER_HOST/SERIAL/ACCESS_CODE: sirvo ok:false hasta tener el Secret", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", BRIDGE_PORT), make_handler(shared, configured))
    print(f"[bridge] HTTP en :{BRIDGE_PORT}", flush=True)
    try:
        server.serve_forever()
    finally:
        stop.set()


if __name__ == "__main__":
    main()
