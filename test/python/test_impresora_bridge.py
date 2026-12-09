"""Tests de las funciones puras del puente de la impresora (sin red ni hilos)."""
import json
import os
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import impresora_bridge as ib  # noqa: E402


class RemainingLength(unittest.TestCase):
    # Vectores del estándar MQTT 3.1.1 (2.2.3).
    VECTORS = [
        (0, b"\x00"),
        (127, b"\x7f"),
        (128, b"\x80\x01"),
        (16383, b"\xff\x7f"),
        (16384, b"\x80\x80\x01"),
        (2097151, b"\xff\xff\x7f"),
        (2097152, b"\x80\x80\x80\x01"),
    ]

    def test_encode(self):
        for value, expected in self.VECTORS:
            self.assertEqual(ib.encode_remaining_length(value), expected)

    def test_decode_roundtrip_and_consumed(self):
        for value, encoded in self.VECTORS:
            decoded, consumed = ib.decode_remaining_length(encoded + b"\xaa")
            self.assertEqual(decoded, value)
            self.assertEqual(consumed, len(encoded))

    def test_encode_negative_raises(self):
        with self.assertRaises(ValueError):
            ib.encode_remaining_length(-1)

    def test_decode_incomplete_raises(self):
        with self.assertRaises(ValueError):
            ib.decode_remaining_length(b"\xff\xff\xff\xff")


class ConnectPacket(unittest.TestCase):
    def test_structure(self):
        pkt = ib.build_connect("cli", "bblp", "secret", keepalive=60)
        self.assertEqual(pkt[0], 0x10)
        remaining, hlen = ib.decode_remaining_length(pkt[1:5])
        self.assertEqual(len(pkt), 1 + hlen + remaining)
        body = pkt[1 + hlen:]
        self.assertEqual(body[:6], b"\x00\x04MQTT")  # nombre de protocolo
        self.assertEqual(body[6], 0x04)              # nivel 3.1.1
        self.assertEqual(body[7], 0xC2)              # usuario + clave + clean session
        self.assertEqual(body[8:10], struct.pack(">H", 60))
        self.assertIn(b"bblp", body)
        self.assertIn(b"secret", body)
        self.assertIn(b"cli", body)


class SubscribePacket(unittest.TestCase):
    def test_structure(self):
        pkt = ib.build_subscribe(1, "device/ABC/report", qos=0)
        self.assertEqual(pkt[0], 0x82)  # SUBSCRIBE exige los flags 0b0010
        remaining, hlen = ib.decode_remaining_length(pkt[1:5])
        body = pkt[1 + hlen:]
        self.assertEqual(body[:2], struct.pack(">H", 1))  # packet id
        self.assertIn(b"device/ABC/report", body)
        self.assertEqual(body[-1], 0x00)  # QoS pedido


class PublishPacket(unittest.TestCase):
    def test_roundtrip(self):
        msg = b'{"pushing":{"command":"pushall"}}'
        pkt = ib.build_publish("device/ABC/request", msg)
        self.assertEqual(pkt[0], 0x30)
        remaining, hlen = ib.decode_remaining_length(pkt[1:5])
        topic, payload = ib.parse_publish(pkt[1 + hlen:])
        self.assertEqual(topic, "device/ABC/request")
        self.assertEqual(payload, msg)

    def test_qos_distinto_de_cero_falla(self):
        with self.assertRaises(ValueError):
            ib.build_publish("t", b"x", qos=1)


class MergeReport(unittest.TestCase):
    def test_full_then_partial(self):
        full = {"print": {
            "nozzle_temper": 210.5, "nozzle_target_temper": 210,
            "bed_temper": 60.0, "bed_target_temper": 60,
            "mc_percent": 42, "mc_remaining_time": 31, "gcode_state": "RUNNING",
        }}
        state = ib.merge_report({}, full, now=1000.0)
        self.assertEqual(state["nozzle"], 210.5)
        self.assertEqual(state["bed_target"], 60)
        self.assertEqual(state["progress"], 42)
        self.assertEqual(state["state"], "RUNNING")
        self.assertEqual(state["updated"], 1000.0)

        # Delta parcial: solo cambia el nozzle; lo demás se conserva.
        delta = ib.merge_report(state, {"print": {"nozzle_temper": 205.0}}, now=1005.0)
        self.assertEqual(delta["nozzle"], 205.0)
        self.assertEqual(delta["bed"], 60.0)
        self.assertEqual(delta["progress"], 42)
        self.assertEqual(delta["updated"], 1005.0)

    def test_no_muta_el_previo(self):
        prev = {"nozzle": 200.0, "updated": 1.0}
        ib.merge_report(prev, {"print": {"nozzle_temper": 250.0}}, now=2.0)
        self.assertEqual(prev["nozzle"], 200.0)
        self.assertEqual(prev["updated"], 1.0)

    def test_mensaje_sin_print_no_cambia_updated(self):
        prev = {"nozzle": 200.0, "updated": 1.0}
        out = ib.merge_report(prev, {"system": {"foo": 1}}, now=2.0)
        self.assertEqual(out["updated"], 1.0)

    def test_valores_nulos_se_ignoran(self):
        prev = {"bed": 60.0, "updated": 1.0}
        out = ib.merge_report(prev, {"print": {"bed_temper": None}}, now=2.0)
        self.assertEqual(out["bed"], 60.0)
        self.assertEqual(out["updated"], 1.0)


class Freshness(unittest.TestCase):
    def test_sin_dato_no_es_fresco(self):
        self.assertFalse(ib.is_fresh(None, now=100.0, max_age=30))

    def test_reciente_vs_viejo(self):
        self.assertTrue(ib.is_fresh(100.0, now=120.0, max_age=30))
        self.assertFalse(ib.is_fresh(100.0, now=200.0, max_age=30))


class SnapshotJson(unittest.TestCase):
    def test_sin_configurar_no_ok(self):
        snap = ib.snapshot_json({}, now=100.0, max_age=30, configured=False)
        self.assertFalse(snap["ok"])
        self.assertFalse(snap["configured"])
        self.assertIsNone(snap["nozzle"])

    def test_configurado_sin_datos_no_ok(self):
        snap = ib.snapshot_json({}, now=100.0, max_age=30, configured=True)
        self.assertTrue(snap["configured"])
        self.assertFalse(snap["ok"])

    def test_con_datos_ok_y_json_serializable(self):
        state = {"nozzle": 210.0, "bed": 60.0, "progress": 42, "state": "RUNNING", "updated": 90.0}
        snap = ib.snapshot_json(state, now=100.0, max_age=30, configured=True)
        self.assertTrue(snap["ok"])
        self.assertTrue(snap["fresh"])
        self.assertEqual(snap["nozzle"], 210.0)
        json.dumps(snap)  # no debe lanzar


class CameraAuth(unittest.TestCase):
    def test_layout(self):
        frame = ib.build_camera_auth("bblp", "12345678")
        self.assertEqual(len(frame), 80)
        self.assertEqual(frame[:16], struct.pack("<IIII", 0x40, 0x3000, 0, 0))
        self.assertEqual(frame[16:20], b"bblp")
        self.assertEqual(frame[20:48], b"\x00" * 28)   # relleno del usuario
        self.assertEqual(frame[48:56], b"12345678")
        self.assertEqual(frame[56:80], b"\x00" * 24)   # relleno del access code

    def test_recorta_a_32(self):
        frame = ib.build_camera_auth("u" * 40, "c" * 40)
        self.assertEqual(len(frame), 80)
        self.assertEqual(frame[16:48], b"u" * 32)
        self.assertEqual(frame[48:80], b"c" * 32)


if __name__ == "__main__":
    unittest.main()
