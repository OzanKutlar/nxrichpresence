"""Unit tests for nxrpc.py packet codec, Discord IPC framing, tracker, and security checks."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import tempfile
import unittest

import nxrpc


class FakeIpcTransport(nxrpc._BaseIpcTransport):
    def __init__(self, responses: list[bytes] | None = None) -> None:
        self.connected = False
        self.sent: list[bytes] = []
        self._rx = bytearray()
        for chunk in responses or []:
            self._rx.extend(chunk)

    def queue_frame(self, opcode: int, payload: dict[str, object]) -> None:
        self._rx.extend(nxrpc.encode_ipc_frame(opcode, payload))

    def connect(self) -> None:
        self.connected = True

    def write_all(self, data: bytes) -> None:
        if not self.connected:
            raise nxrpc.DiscordIpcError("not connected")
        self.sent.append(data)

    def read_exact(self, length: int, timeout_sec: float) -> bytes:
        if not self.connected or len(self._rx) < length:
            raise nxrpc.DiscordIpcError("eof")
        out = bytes(self._rx[:length])
        del self._rx[:length]
        return out

    def close(self) -> None:
        self.connected = False


class PacketCodecTests(unittest.TestCase):
    def test_roundtrip_playing_packet(self) -> None:
        raw = nxrpc.encode_packet(nxrpc.STATE_PLAYING, 0x0100F2C0115B6000, "The Legend of Zelda: Tears of the Kingdom")
        self.assertEqual(len(raw), nxrpc.NXRPC_PACKET_SIZE)
        pkt = nxrpc.decode_packet(raw)
        self.assertEqual(pkt.state, nxrpc.STATE_PLAYING)
        self.assertEqual(pkt.title_id, 0x0100F2C0115B6000)
        self.assertEqual(pkt.title_name, "The Legend of Zelda: Tears of the Kingdom")

    def test_idle_and_sleeping_clear_title_fields(self) -> None:
        for state in (nxrpc.STATE_IDLE, nxrpc.STATE_SLEEPING):
            raw = nxrpc.encode_packet(state, 0x0100000000010000, "Should Not Appear")
            pkt = nxrpc.decode_packet(raw)
            self.assertEqual(pkt.state, state)
            self.assertEqual(pkt.title_id, 0)
            self.assertEqual(pkt.title_name, "")

    def test_utf8_truncation_preserves_valid_boundaries(self) -> None:
        # 3-byte Japanese characters repeated past 256 bytes
        long_title = "\u30bc" * 100
        raw = nxrpc.encode_packet(nxrpc.STATE_PLAYING, 0x0100ABCDEF000000, long_title)
        pkt = nxrpc.decode_packet(raw)
        self.assertNotIn("\ufffd", pkt.title_name)
        self.assertEqual(pkt.title_name, "\u30bc" * 85)

    def test_control_chars_stripped_from_title(self) -> None:
        raw = nxrpc.encode_packet(nxrpc.STATE_PLAYING, 0x0100000000010000, "Super\r\nMario\x00\x1b[31m Odyssey")
        pkt = nxrpc.decode_packet(raw)
        self.assertEqual(pkt.title_name, "SuperMario[31m Odyssey")

    def test_rejects_malformed_packets(self) -> None:
        with self.assertRaises(nxrpc.ProtocolError):
            nxrpc.decode_packet(b"short")
        bad_magic = b"BADMAG" + nxrpc.encode_packet(nxrpc.STATE_IDLE, 0)[6:]
        with self.assertRaises(nxrpc.ProtocolError):
            nxrpc.decode_packet(bad_magic)
        bad_ver = struct.pack(nxrpc.NXRPC_PACKET_FMT, nxrpc.NXRPC_MAGIC, 9, 0, 0, 0, b"" * 256)
        with self.assertRaises(nxrpc.ProtocolError):
            nxrpc.decode_packet(bad_ver)
        bad_len = struct.pack(nxrpc.NXRPC_PACKET_FMT, nxrpc.NXRPC_MAGIC, 1, 1, 1, 300, b"" * 256)
        with self.assertRaises(nxrpc.ProtocolError):
            nxrpc.decode_packet(bad_len)


class PresenceTrackerTests(unittest.TestCase):
    def test_game_transitions_and_sleep_clear(self) -> None:
        tracker = nxrpc.PresenceTracker(timeout_sec=20.0)
        p1 = nxrpc.SwitchPacket(nxrpc.STATE_PLAYING, 0x0100000000010000, "Super Mario Odyssey")
        self.assertEqual(tracker.on_packet(p1, 10.0, 1000.0), "update")
        self.assertEqual(tracker.started_epoch, 1000)
        self.assertEqual(tracker.on_packet(p1, 15.0, 1005.0), "noop")
        self.assertEqual(tracker.started_epoch, 1000)

        p2 = nxrpc.SwitchPacket(nxrpc.STATE_PLAYING, 0x0100F2C0115B6000, "Tears of the Kingdom")
        self.assertEqual(tracker.on_packet(p2, 20.0, 1010.0), "update")
        self.assertEqual(tracker.started_epoch, 1010)

        p_sleep = nxrpc.SwitchPacket(nxrpc.STATE_SLEEPING, 0, "")
        self.assertEqual(tracker.on_packet(p_sleep, 25.0, 1015.0), "clear")
        self.assertFalse(tracker.is_active)
        self.assertEqual(tracker.on_packet(p_sleep, 26.0, 1016.0), "noop")

    def test_heartbeat_timeout_clears_presence(self) -> None:
        tracker = nxrpc.PresenceTracker(timeout_sec=15.0)
        p1 = nxrpc.SwitchPacket(nxrpc.STATE_PLAYING, 0x0100000000010000, "Metroid Dread")
        tracker.on_packet(p1, 100.0, 5000.0)
        self.assertFalse(tracker.check_timeout(114.9))
        self.assertTrue(tracker.check_timeout(115.0))
        self.assertFalse(tracker.is_active)

    def test_icons_map_rejects_http_and_invalid_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            icons_file = Path(tmp) / "icons.json"
            icons_file.write_text(
                json.dumps({
                    "0100F2C0115B6000": "https://example.com/totk.png",
                    "0100000000010000": "mario_asset",
                    "0100111122223333": "http://insecure.example/x.png",
                    "0100444455556666": "javascript:alert(1)",
                    "not_a_tid": "https://example.com/bad.png",
                }),
                encoding="utf-8",
            )
            loaded = nxrpc.load_icons_map(icons_file)
            self.assertEqual(loaded, {
                "0100F2C0115B6000": "https://example.com/totk.png",
                "0100000000010000": "mario_asset",
            })


class DiscordIpcTests(unittest.TestCase):
    def test_handshake_ping_and_set_clear_activity(self) -> None:
        transport = FakeIpcTransport()
        transport.queue_frame(nxrpc.OP_PING, {"ping": 1})
        transport.queue_frame(nxrpc.OP_FRAME, {"cmd": "DISPATCH", "evt": "READY", "data": {}})

        client = nxrpc.DiscordIpcClient("1234567890", transport=transport)
        client.connect()
        self.assertTrue(client.is_connected)
        self.assertEqual(len(transport.sent), 2)  # handshake + pong

        # Intercept nonce for SET_ACTIVITY response
        orig_write = transport.write_all

        def auto_reply_write(data: bytes) -> None:
            orig_write(data)
            op, length = struct.unpack(nxrpc.IPC_HEADER_FMT, data[:8])
            if op == nxrpc.OP_FRAME:
                msg = json.loads(data[8 : 8 + length].decode("utf-8"))
                transport.queue_frame(nxrpc.OP_FRAME, {"cmd": msg["cmd"], "nonce": msg["nonce"], "data": {}})

        transport.write_all = auto_reply_write
        payload = nxrpc.build_activity_payload("Hollow Knight", 1700000000)
        self.assertEqual(payload["type"], 0)
        self.assertEqual(payload["status_display_type"], 2)
        self.assertEqual(payload["details"], "Hollow Knight")
        client.set_activity(payload)
        client.clear_activity()

        last_frame = transport.sent[-1]
        body = json.loads(last_frame[8:].decode("utf-8"))
        self.assertEqual(body["cmd"], "SET_ACTIVITY")
        self.assertNotIn("activity", body["args"])
        client.close()
        self.assertFalse(client.is_connected)

    def test_oversized_incoming_frame_rejected(self) -> None:
        oversized_header = struct.pack(nxrpc.IPC_HEADER_FMT, nxrpc.OP_FRAME, nxrpc.IPC_MAX_FRAME_BYTES + 1)
        transport = FakeIpcTransport([oversized_header])
        client = nxrpc.DiscordIpcClient("1234567890", transport=transport)
        with self.assertRaises(nxrpc.DiscordIpcError):
            client.connect()
        self.assertFalse(client.is_connected)


class PlatformSecurityTests(unittest.TestCase):
    def test_macos_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            nxrpc.ensure_supported_platform("darwin")
        nxrpc.ensure_supported_platform("win32")
        nxrpc.ensure_supported_platform("linux")

    def test_cli_parses_test_discord_flag(self) -> None:
        args = nxrpc.parse_args(["--test-discord", "--switch-ip", ""])
        self.assertTrue(args.test_discord)
        self.assertEqual(args.switch_ip, "")


if __name__ == "__main__":
    unittest.main()
