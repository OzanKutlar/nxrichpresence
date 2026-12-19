"""Unit tests for nxrichpresence.py packet codec, cover art, Discord IPC, tracker, and security."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import tempfile
import unittest

import nxrichpresence


class FakeIpcTransport(nxrichpresence._BaseIpcTransport):
    def __init__(self, responses: list[bytes] | None = None) -> None:
        self.connected = False
        self.sent: list[bytes] = []
        self._rx = bytearray()
        for chunk in responses or []:
            self._rx.extend(chunk)

    def queue_frame(self, opcode: int, payload: dict[str, object]) -> None:
        self._rx.extend(nxrichpresence.encode_ipc_frame(opcode, payload))

    def connect(self) -> None:
        self.connected = True

    def write_all(self, data: bytes) -> None:
        if not self.connected:
            raise nxrichpresence.DiscordIpcError("not connected")
        self.sent.append(data)

    def read_exact(self, length: int, timeout_sec: float) -> bytes:
        if not self.connected or len(self._rx) < length:
            raise nxrichpresence.DiscordIpcError("eof")
        out = bytes(self._rx[:length])
        del self._rx[:length]
        return out

    def close(self) -> None:
        self.connected = False


class PacketCodecTests(unittest.TestCase):
    def test_roundtrip_playing_packet(self) -> None:
        raw = nxrichpresence.encode_packet(
            nxrichpresence.STATE_PLAYING,
            0x0100F2C0115B6000,
            "The Legend of Zelda: Tears of the Kingdom",
        )
        self.assertEqual(len(raw), nxrichpresence.NXRP_PACKET_SIZE)
        pkt = nxrichpresence.decode_packet(raw)
        self.assertEqual(pkt.state, nxrichpresence.STATE_PLAYING)
        self.assertEqual(pkt.title_id, 0x0100F2C0115B6000)
        self.assertEqual(pkt.title_name, "The Legend of Zelda: Tears of the Kingdom")

    def test_idle_and_sleeping_clear_title_fields(self) -> None:
        for state in (nxrichpresence.STATE_IDLE, nxrichpresence.STATE_SLEEPING):
            raw = nxrichpresence.encode_packet(state, 0x0100000000010000, "Should Not Appear")
            pkt = nxrichpresence.decode_packet(raw)
            self.assertEqual(pkt.state, state)
            self.assertEqual(pkt.title_id, 0)
            self.assertEqual(pkt.title_name, "")

    def test_utf8_truncation_preserves_valid_boundaries(self) -> None:
        long_title = "\u30bc" * 100
        raw = nxrichpresence.encode_packet(nxrichpresence.STATE_PLAYING, 0x0100ABCDEF000000, long_title)
        pkt = nxrichpresence.decode_packet(raw)
        self.assertNotIn("\ufffd", pkt.title_name)
        self.assertEqual(pkt.title_name, "\u30bc" * 85)

    def test_control_chars_stripped_from_title(self) -> None:
        raw = nxrichpresence.encode_packet(
            nxrichpresence.STATE_PLAYING,
            0x0100000000010000,
            "Super\r\nMario\x00\x1b[31m Odyssey",
        )
        pkt = nxrichpresence.decode_packet(raw)
        self.assertEqual(pkt.title_name, "SuperMario[31m Odyssey")

    def test_rejects_malformed_packets(self) -> None:
        with self.assertRaises(nxrichpresence.ProtocolError):
            nxrichpresence.decode_packet(b"short")
        bad_magic = b"BADMAG" + nxrichpresence.encode_packet(nxrichpresence.STATE_IDLE, 0)[6:]
        with self.assertRaises(nxrichpresence.ProtocolError):
            nxrichpresence.decode_packet(bad_magic)
        bad_ver = struct.pack(nxrichpresence.NXRP_PACKET_FMT, nxrichpresence.NXRP_MAGIC, 9, 0, 0, 0, b"" * 256)
        with self.assertRaises(nxrichpresence.ProtocolError):
            nxrichpresence.decode_packet(bad_ver)
        bad_len = struct.pack(nxrichpresence.NXRP_PACKET_FMT, nxrichpresence.NXRP_MAGIC, 1, 1, 1, 300, b"" * 256)
        with self.assertRaises(nxrichpresence.ProtocolError):
            nxrichpresence.decode_packet(bad_len)


class CoverArtAndTrackerTests(unittest.TestCase):
    def test_resolve_large_image_uses_tinfoil_by_default_and_respects_overrides(self) -> None:
        tid = 0x0100F2C0115B6000
        self.assertEqual(
            nxrichpresence.resolve_large_image(tid, {}, nxrichpresence.ICON_SOURCE_TINFOIL),
            "https://tinfoil.media/ti/0100F2C0115B6000/512/512/",
        )
        self.assertEqual(
            nxrichpresence.resolve_large_image(
                tid,
                {"0100F2C0115B6000": "https://custom.example/totk.png"},
                nxrichpresence.ICON_SOURCE_TINFOIL,
            ),
            "https://custom.example/totk.png",
        )
        self.assertEqual(
            nxrichpresence.resolve_large_image(tid, {}, nxrichpresence.ICON_SOURCE_NONE),
            nxrichpresence.DEFAULT_LARGE_IMAGE,
        )
        self.assertEqual(
            nxrichpresence.resolve_large_image(0, {}, nxrichpresence.ICON_SOURCE_TINFOIL),
            nxrichpresence.DEFAULT_LARGE_IMAGE,
        )

    def test_game_transitions_and_sleep_clear(self) -> None:
        tracker = nxrichpresence.PresenceTracker(timeout_sec=20.0)
        p1 = nxrichpresence.SwitchPacket(nxrichpresence.STATE_PLAYING, 0x0100000000010000, "Super Mario Odyssey")
        self.assertEqual(tracker.on_packet(p1, 10.0, 1000.0), "update")
        self.assertEqual(tracker.started_epoch, 1000)
        self.assertEqual(tracker.on_packet(p1, 15.0, 1005.0), "noop")
        self.assertEqual(tracker.started_epoch, 1000)

        p2 = nxrichpresence.SwitchPacket(nxrichpresence.STATE_PLAYING, 0x0100F2C0115B6000, "Tears of the Kingdom")
        self.assertEqual(tracker.on_packet(p2, 20.0, 1010.0), "update")
        self.assertEqual(tracker.started_epoch, 1010)

        p_sleep = nxrichpresence.SwitchPacket(nxrichpresence.STATE_SLEEPING, 0, "")
        self.assertEqual(tracker.on_packet(p_sleep, 25.0, 1015.0), "clear")
        self.assertFalse(tracker.is_active)
        self.assertEqual(tracker.on_packet(p_sleep, 26.0, 1016.0), "noop")

    def test_heartbeat_timeout_clears_presence(self) -> None:
        tracker = nxrichpresence.PresenceTracker(timeout_sec=15.0)
        p1 = nxrichpresence.SwitchPacket(nxrichpresence.STATE_PLAYING, 0x0100000000010000, "Metroid Dread")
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
            loaded = nxrichpresence.load_icons_map(icons_file)
            self.assertEqual(loaded, {
                "0100F2C0115B6000": "https://example.com/totk.png",
                "0100000000010000": "mario_asset",
            })


class DiscordIpcTests(unittest.TestCase):
    def test_handshake_ping_and_set_clear_activity(self) -> None:
        transport = FakeIpcTransport()
        transport.queue_frame(nxrichpresence.OP_PING, {"ping": 1})
        transport.queue_frame(nxrichpresence.OP_FRAME, {"cmd": "DISPATCH", "evt": "READY", "data": {}})

        client = nxrichpresence.DiscordIpcClient("1234567890", transport=transport)
        client.connect()
        self.assertTrue(client.is_connected)
        self.assertEqual(len(transport.sent), 2)

        orig_write = transport.write_all

        def auto_reply_write(data: bytes) -> None:
            orig_write(data)
            op, length = struct.unpack(nxrichpresence.IPC_HEADER_FMT, data[:8])
            if op == nxrichpresence.OP_FRAME:
                msg = json.loads(data[8 : 8 + length].decode("utf-8"))
                transport.queue_frame(
                    nxrichpresence.OP_FRAME,
                    {"cmd": msg["cmd"], "nonce": msg["nonce"], "data": {}},
                )

        transport.write_all = auto_reply_write
        art_url = nxrichpresence.resolve_large_image(0x0100000000010000, {})
        payload = nxrichpresence.build_activity_payload("Super Mario Odyssey", 1700000000, large_image=art_url)
        self.assertEqual(payload["type"], 0)
        self.assertEqual(payload["status_display_type"], 2)
        self.assertEqual(payload["details"], "Super Mario Odyssey")
        self.assertEqual(payload["assets"]["large_image"], "https://tinfoil.media/ti/0100000000010000/512/512/")
        client.set_activity(payload)
        client.clear_activity()

        last_frame = transport.sent[-1]
        body = json.loads(last_frame[8:].decode("utf-8"))
        self.assertEqual(body["cmd"], "SET_ACTIVITY")
        self.assertNotIn("activity", body["args"])
        client.close()
        self.assertFalse(client.is_connected)

    def test_oversized_incoming_frame_rejected(self) -> None:
        oversized_header = struct.pack(
            nxrichpresence.IPC_HEADER_FMT,
            nxrichpresence.OP_FRAME,
            nxrichpresence.IPC_MAX_FRAME_BYTES + 1,
        )
        transport = FakeIpcTransport([oversized_header])
        client = nxrichpresence.DiscordIpcClient("1234567890", transport=transport)
        with self.assertRaises(nxrichpresence.DiscordIpcError):
            client.connect()
        self.assertFalse(client.is_connected)


class PlatformSecurityTests(unittest.TestCase):
    def test_macos_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            nxrichpresence.ensure_supported_platform("darwin")
        nxrichpresence.ensure_supported_platform("win32")
        nxrichpresence.ensure_supported_platform("linux")

    def test_cli_parses_flags(self) -> None:
        args = nxrichpresence.parse_args(["--test-discord", "--switch-ip", "", "--icon-source", "none"])
        self.assertTrue(args.test_discord)
        self.assertEqual(args.switch_ip, "")
        self.assertEqual(args.icon_source, "none")


if __name__ == "__main__":
    unittest.main()
