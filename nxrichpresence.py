#!/usr/bin/env python3
"""Minimal zero-dependency PC CLI for Nintendo Switch LAN Discord Rich Presence."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import struct
import sys
import time
import urllib.parse
import uuid

NXRP_PORT = 5489
NXRP_MAGIC = b"NXRP01"
NXRP_PROBE = b"NXRP0?"
NXRP_VERSION = 1
NXRP_MAX_NAME_LEN = 256
NXRP_PACKET_FMT = "<6sBBQH256s"
NXRP_PACKET_SIZE = struct.calcsize(NXRP_PACKET_FMT)

STATE_IDLE = 0
STATE_PLAYING = 1
STATE_SLEEPING = 2
VALID_STATES = frozenset((STATE_IDLE, STATE_PLAYING, STATE_SLEEPING))

ICON_SOURCE_TINFOIL = "tinfoil"
ICON_SOURCE_NONE = "none"
TINFOIL_ICON_URL_FMT = "https://tinfoil.media/ti/{tid}/512/512/"

DEFAULT_DISCORD_CLIENT_ID = "1576684866018222313"
DEFAULT_STATE_TEXT = "Nintendo Switch"
DEFAULT_LARGE_IMAGE = "switch_default"
DEFAULT_TIMEOUT_SEC = 20.0
PROBE_INTERVAL_SEC = 5.0
DISCORD_RECONNECT_SEC = 10.0
CONFIG_PATH = Path(__file__).resolve().parent / ".nxrichpresence_switch.json"
LEGACY_CONFIG_PATH = Path(__file__).resolve().parent / ".nxrpc_switch.json"

OP_HANDSHAKE = 0
OP_FRAME = 1
OP_CLOSE = 2
OP_PING = 3
OP_PONG = 4
IPC_HEADER_FMT = "<II"
IPC_HEADER_SIZE = 8
IPC_MAX_FRAME_BYTES = 65536
IPC_MAX_READ_STEPS = 8
IPC_IO_TIMEOUT_SEC = 3.0


class ProtocolError(ValueError):
    """Raised when a LAN UDP packet is malformed or unsupported."""


class DiscordIpcError(RuntimeError):
    """Raised when local Discord IPC communication fails."""


@dataclass(frozen=True)
class SwitchPacket:
    state: int
    title_id: int
    title_name: str


def ensure_supported_platform(platform: str | None = None) -> None:
    target = sys.platform if platform is None else platform
    if target == "darwin":
        raise RuntimeError("macOS is not supported by nxrichpresence.")


def sanitize_title(raw: str, max_len: int = 128) -> str:
    cleaned = "".join(ch for ch in raw if ch >= " " and ch != "\x7f").strip()
    return cleaned[:max_len]


def _utf8_clamped(text: str, max_bytes: int) -> bytes:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return encoded
    cut = max_bytes
    for _ in range(4):
        if cut == 0 or (encoded[cut] & 0xC0) != 0x80:
            break
        cut -= 1
    return encoded[:cut]


def encode_packet(state: int, title_id: int, title_name: str = "") -> bytes:
    if state not in VALID_STATES:
        raise ProtocolError(f"Invalid state: {state!r}")
    if not isinstance(title_id, int) or isinstance(title_id, bool) or not 0 <= title_id <= 0xFFFFFFFFFFFFFFFF:
        raise ProtocolError(f"Invalid title_id: {title_id!r}")
    tid = title_id if state == STATE_PLAYING else 0
    name_bytes = _utf8_clamped(title_name, NXRP_MAX_NAME_LEN) if state == STATE_PLAYING else b""
    padded = name_bytes.ljust(NXRP_MAX_NAME_LEN, b"\x00")
    return struct.pack(NXRP_PACKET_FMT, NXRP_MAGIC, NXRP_VERSION, state, tid, len(name_bytes), padded)


def decode_packet(data: bytes) -> SwitchPacket:
    if not isinstance(data, (bytes, bytearray)) or len(data) != NXRP_PACKET_SIZE:
        raise ProtocolError(f"Invalid packet size: {len(data) if isinstance(data, (bytes, bytearray)) else 'non-bytes'}")
    magic, version, state, title_id, name_len, raw_name = struct.unpack(NXRP_PACKET_FMT, data)
    if magic != NXRP_MAGIC:
        raise ProtocolError("Invalid packet magic")
    if version != NXRP_VERSION:
        raise ProtocolError(f"Unsupported protocol version: {version}")
    if state not in VALID_STATES:
        raise ProtocolError(f"Unsupported state value: {state}")
    if name_len > NXRP_MAX_NAME_LEN:
        raise ProtocolError(f"Invalid title byte length: {name_len}")
    if state != STATE_PLAYING:
        return SwitchPacket(state=state, title_id=0, title_name="")
    decoded = raw_name[:name_len].decode("utf-8", errors="replace")
    title = sanitize_title(decoded)
    if not title and title_id != 0:
        title = f"Switch Title ({title_id:016X})"
    return SwitchPacket(state=state, title_id=title_id, title_name=title)


def validate_ipv4(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Switch IP must be a non-empty IPv4 address")
    try:
        return str(ipaddress.IPv4Address(text.strip()))
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Invalid Switch IPv4 address: {text!r}") from exc


def validate_icon_value(value: str) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed or len(trimmed) > 256:
        return None
    if "://" in trimmed:
        parsed = urllib.parse.urlparse(trimmed)
        if parsed.scheme != "https" or not parsed.netloc:
            return None
        return trimmed
    if all(ch.isalnum() or ch in "_-." for ch in trimmed):
        return trimmed
    return None


def load_icons_map(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Icons JSON file must contain an object mapping Title ID -> asset/URL")
    result: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            continue
        tid_key = key.strip().upper().removeprefix("0X")
        if len(tid_key) != 16 or any(ch not in "0123456789ABCDEF" for ch in tid_key):
            continue
        valid = validate_icon_value(val)
        if valid is not None:
            result[tid_key] = valid
    return result


def resolve_large_image(
    title_id: int,
    icons_map: dict[str, str],
    icon_source: str = ICON_SOURCE_TINFOIL,
) -> str:
    if title_id <= 0:
        return DEFAULT_LARGE_IMAGE
    tid_hex = f"{title_id:016X}"
    override = icons_map.get(tid_hex)
    if override is not None:
        return override
    if icon_source == ICON_SOURCE_TINFOIL:
        return TINFOIL_ICON_URL_FMT.format(tid=tid_hex)
    return DEFAULT_LARGE_IMAGE


def load_saved_switch_ip(path: Path | None = None) -> str | None:
    candidates = [path] if path is not None else [CONFIG_PATH, LEGACY_CONFIG_PATH]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            return validate_ipv4(data["ip"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def build_activity_payload(
    title_name: str,
    start_epoch: int,
    state_text: str | None = DEFAULT_STATE_TEXT,
    large_image: str = DEFAULT_LARGE_IMAGE,
) -> dict[str, object]:
    clean_title = sanitize_title(title_name) or "Nintendo Switch"
    activity: dict[str, object] = {
        "type": 0,
        "status_display_type": 2,
        "details": clean_title,
        "timestamps": {"start": int(start_epoch)},
        "assets": {
            "large_image": large_image,
            "large_text": clean_title,
        },
    }
    if state_text and state_text.strip():
        activity["state"] = sanitize_title(state_text)
    return activity


def encode_ipc_frame(opcode: int, payload: dict[str, object]) -> bytes:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(body) > IPC_MAX_FRAME_BYTES:
        raise DiscordIpcError("Outgoing Discord IPC payload exceeds maximum frame size")
    return struct.pack(IPC_HEADER_FMT, opcode, len(body)) + body


class _BaseIpcTransport:
    def connect(self) -> None:
        raise NotImplementedError

    def write_all(self, data: bytes) -> None:
        raise NotImplementedError

    def read_exact(self, length: int, timeout_sec: float) -> bytes:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class WindowsPipeTransport(_BaseIpcTransport):
    """Zero-dependency Windows Named Pipe transport for Discord IPC via kernel32."""

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    def __init__(self) -> None:
        self._handle: int | None = None
        self._kernel32 = self._init_kernel32()

    @staticmethod
    def _init_kernel32():
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.PeekNamedPipe.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.PeekNamedPipe.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        k32.ReadFile.restype = wintypes.BOOL
        k32.WriteFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        k32.WriteFile.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        return k32

    def connect(self) -> None:
        self.close()
        for idx in range(10):
            pipe_name = f"\\\\.\\pipe\\discord-ipc-{idx}"
            handle = self._kernel32.CreateFileW(
                pipe_name,
                self._GENERIC_READ | self._GENERIC_WRITE,
                0,
                None,
                self._OPEN_EXISTING,
                0,
                None,
            )
            if handle != self._INVALID_HANDLE and handle is not None:
                self._handle = int(handle)
                return
        raise DiscordIpcError("Discord IPC pipe not found (is Discord running?)")

    def write_all(self, data: bytes) -> None:
        if self._handle is None:
            raise DiscordIpcError("Discord IPC pipe is not connected")
        offset = 0
        total = len(data)
        for _ in range(max(1, total)):
            if offset >= total:
                return
            written = wintypes.DWORD(0)
            chunk = data[offset:]
            ok = self._kernel32.WriteFile(self._handle, chunk, len(chunk), ctypes.byref(written), None)
            if not ok or written.value == 0:
                err = ctypes.get_last_error()
                self.close()
                raise DiscordIpcError(f"WriteFile failed (WinError {err})")
            offset += written.value
        raise DiscordIpcError("WriteFile did not finish within bounded steps")

    def read_exact(self, length: int, timeout_sec: float) -> bytes:
        if self._handle is None:
            raise DiscordIpcError("Discord IPC pipe is not connected")
        if length == 0:
            return b""
        deadline = time.monotonic() + max(0.1, timeout_sec)
        buf = bytearray()
        max_polls = max(20, int(timeout_sec / 0.02) + 20)
        for _ in range(max_polls):
            if len(buf) >= length:
                return bytes(buf)
            avail = wintypes.DWORD(0)
            ok = self._kernel32.PeekNamedPipe(self._handle, None, 0, None, ctypes.byref(avail), None)
            if not ok:
                err = ctypes.get_last_error()
                self.close()
                raise DiscordIpcError(f"PeekNamedPipe failed (WinError {err})")
            if avail.value > 0:
                want = min(length - len(buf), avail.value)
                chunk = ctypes.create_string_buffer(want)
                read_cnt = wintypes.DWORD(0)
                ok = self._kernel32.ReadFile(self._handle, chunk, want, ctypes.byref(read_cnt), None)
                if not ok or read_cnt.value == 0:
                    err = ctypes.get_last_error()
                    self.close()
                    raise DiscordIpcError(f"ReadFile failed (WinError {err})")
                buf.extend(chunk.raw[:read_cnt.value])
                continue
            if time.monotonic() >= deadline:
                raise DiscordIpcError("Timed out waiting for Discord IPC response")
            time.sleep(0.02)
        raise DiscordIpcError("Timed out waiting for Discord IPC response")

    def close(self) -> None:
        if self._handle is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


class UnixSocketTransport(_BaseIpcTransport):
    """Linux Unix domain socket transport for Discord IPC."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None

    @staticmethod
    def _candidate_dirs() -> list[Path]:
        dirs: list[Path] = []
        for env_key in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP"):
            val = os.environ.get(env_key)
            if val:
                dirs.append(Path(val))
        dirs.append(Path("/tmp"))
        expanded: list[Path] = []
        for base in dirs:
            expanded.append(base)
            expanded.append(base / "app" / "com.discordapp.Discord")
            expanded.append(base / "snap.discord")
        return expanded

    def connect(self) -> None:
        self.close()
        for base in self._candidate_dirs():
            for idx in range(10):
                candidate = base / f"discord-ipc-{idx}"
                if not candidate.exists():
                    continue
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(IPC_IO_TIMEOUT_SEC)
                try:
                    sock.connect(str(candidate))
                    self._sock = sock
                    return
                except OSError:
                    sock.close()
        raise DiscordIpcError("Discord IPC socket not found (is Discord running?)")

    def write_all(self, data: bytes) -> None:
        if self._sock is None:
            raise DiscordIpcError("Discord IPC socket is not connected")
        try:
            self._sock.sendall(data)
        except OSError as exc:
            self.close()
            raise DiscordIpcError(f"Discord socket write failed: {exc}") from exc

    def read_exact(self, length: int, timeout_sec: float) -> bytes:
        if self._sock is None:
            raise DiscordIpcError("Discord IPC socket is not connected")
        self._sock.settimeout(max(0.1, timeout_sec))
        buf = bytearray()
        for _ in range(max(1, length)):
            if len(buf) >= length:
                return bytes(buf)
            try:
                chunk = self._sock.recv(length - len(buf))
            except OSError as exc:
                self.close()
                raise DiscordIpcError(f"Discord socket read failed: {exc}") from exc
            if not chunk:
                self.close()
                raise DiscordIpcError("Discord closed the IPC connection")
            buf.extend(chunk)
        raise DiscordIpcError("Discord socket read exceeded bounded steps")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def create_default_ipc_transport() -> _BaseIpcTransport:
    ensure_supported_platform()
    if os.name == "nt":
        return WindowsPipeTransport()
    return UnixSocketTransport()


class DiscordIpcClient:
    """Minimal local Discord Rich Presence IPC client."""

    def __init__(self, client_id: str, transport: _BaseIpcTransport | None = None) -> None:
        cid = client_id.strip()
        if not cid or any(ch.isspace() for ch in cid):
            raise ValueError("Discord Client ID must be a non-empty token without whitespace")
        self._client_id = cid
        self._transport = transport if transport is not None else create_default_ipc_transport()
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        self.close()
        self._transport.connect()
        try:
            self._send_frame(OP_HANDSHAKE, {"v": 1, "client_id": self._client_id})
            for _ in range(IPC_MAX_READ_STEPS):
                op, body = self._read_frame()
                if op == OP_PING:
                    self._send_frame(OP_PONG, body)
                    continue
                if op == OP_CLOSE:
                    raise DiscordIpcError(f"Discord rejected handshake: {body.get('message', 'closed')}")
                if op == OP_FRAME and body.get("evt") == "READY":
                    self._connected = True
                    return
            raise DiscordIpcError("Discord did not send READY during handshake")
        except Exception:
            self.close()
            raise

    def set_activity(self, activity: dict[str, object]) -> None:
        if not self._connected:
            raise DiscordIpcError("Not connected to Discord IPC")
        self._send_command("SET_ACTIVITY", {"pid": os.getpid(), "activity": activity})

    def clear_activity(self) -> None:
        if not self._connected:
            return
        self._send_command("SET_ACTIVITY", {"pid": os.getpid()})

    def close(self) -> None:
        self._connected = False
        self._transport.close()

    def _send_command(self, cmd: str, args: dict[str, object]) -> None:
        nonce = uuid.uuid4().hex
        self._send_frame(OP_FRAME, {"cmd": cmd, "args": args, "nonce": nonce})
        for _ in range(IPC_MAX_READ_STEPS):
            op, body = self._read_frame()
            if op == OP_PING:
                self._send_frame(OP_PONG, body)
                continue
            if op == OP_CLOSE:
                self.close()
                raise DiscordIpcError("Discord closed the IPC connection")
            if op == OP_FRAME and body.get("nonce") == nonce:
                if body.get("evt") == "ERROR":
                    msg = body.get("data", {}).get("message", "unknown error") if isinstance(body.get("data"), dict) else "unknown error"
                    raise DiscordIpcError(f"Discord IPC error: {msg}")
                return
        raise DiscordIpcError("Discord IPC command did not receive matching nonce response")

    def _send_frame(self, opcode: int, payload: dict[str, object]) -> None:
        self._transport.write_all(encode_ipc_frame(opcode, payload))

    def _read_frame(self) -> tuple[int, dict[str, object]]:
        header = self._transport.read_exact(IPC_HEADER_SIZE, IPC_IO_TIMEOUT_SEC)
        opcode, length = struct.unpack(IPC_HEADER_FMT, header)
        if length > IPC_MAX_FRAME_BYTES:
            self.close()
            raise DiscordIpcError(f"Incoming Discord IPC frame too large ({length} bytes)")
        raw = self._transport.read_exact(length, IPC_IO_TIMEOUT_SEC) if length > 0 else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            self.close()
            raise DiscordIpcError("Discord returned invalid JSON frame") from exc
        if not isinstance(parsed, dict):
            parsed = {}
        return opcode, parsed


class PresenceTracker:
    """Tracks Switch game state, elapsed play timer, and heartbeat expiration."""

    def __init__(self, timeout_sec: float = DEFAULT_TIMEOUT_SEC) -> None:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        self._timeout_sec = timeout_sec
        self.title_id: int = 0
        self.title_name: str = ""
        self.started_epoch: int = 0
        self.last_seen_mono: float = 0.0

    @property
    def is_active(self) -> bool:
        return self.title_id != 0

    def on_packet(self, packet: SwitchPacket, now_mono: float, now_epoch: float) -> str:
        if packet.state == STATE_PLAYING and packet.title_id != 0:
            self.last_seen_mono = now_mono
            if packet.title_id != self.title_id:
                self.title_id = packet.title_id
                self.title_name = packet.title_name
                self.started_epoch = int(now_epoch)
                return "update"
            if packet.title_name != self.title_name:
                self.title_name = packet.title_name
                return "update"
            return "noop"

        if self.is_active:
            self.reset()
            return "clear"
        return "noop"

    def check_timeout(self, now_mono: float) -> bool:
        if self.is_active and (now_mono - self.last_seen_mono) >= self._timeout_sec:
            self.reset()
            return True
        return False

    def reset(self) -> None:
        self.title_id = 0
        self.title_name = ""
        self.started_epoch = 0
        self.last_seen_mono = 0.0


def _open_udp_listener(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    sock.settimeout(0.5)
    return sock


def run_daemon(
    port: int,
    switch_ip: str | None,
    client_id: str,
    state_text: str,
    timeout_sec: float,
    icons_map: dict[str, str],
    icon_source: str,
    verbose: bool,
) -> int:
    ensure_supported_platform()
    pinned_ip = validate_ipv4(switch_ip) if switch_ip else None
    tracker = PresenceTracker(timeout_sec=timeout_sec)
    discord = DiscordIpcClient(client_id=client_id)

    running = True

    def _handle_stop(signum, frame) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop)

    def _log(msg: str) -> None:
        print(f"[nxrichpresence] {msg}", flush=True)

    def _sync_discord(force_clear: bool = False) -> None:
        if not discord.is_connected:
            return
        try:
            if tracker.is_active and not force_clear:
                payload = build_activity_payload(
                    title_name=tracker.title_name,
                    start_epoch=tracker.started_epoch,
                    state_text=state_text,
                    large_image=resolve_large_image(tracker.title_id, icons_map, icon_source),
                )
                discord.set_activity(payload)
            else:
                discord.clear_activity()
        except DiscordIpcError as exc:
            _log(f"Discord IPC disconnected ({exc}); will reconnect.")
            discord.close()

    sock = _open_udp_listener(port)
    mode_label = f"pinned Switch {pinned_ip}" if pinned_ip else "auto LAN broadcast"
    _log(f"Listening on UDP :{port} ({mode_label}). Press Ctrl+C to quit.")

    last_probe = -PROBE_INTERVAL_SEC
    last_discord_attempt = -DISCORD_RECONNECT_SEC
    last_discord_err = ""
    seen_switch_ip: str | None = None
    try:
        while running:
            now_mono = time.monotonic()

            if not discord.is_connected and (now_mono - last_discord_attempt) >= DISCORD_RECONNECT_SEC:
                last_discord_attempt = now_mono
                try:
                    discord.connect()
                    last_discord_err = ""
                    _log("Connected to local Discord IPC.")
                    if tracker.is_active:
                        _sync_discord()
                except DiscordIpcError as exc:
                    err_msg = str(exc)
                    if verbose or err_msg != last_discord_err:
                        last_discord_err = err_msg
                        _log(f"Waiting for Discord ({err_msg})")

            if pinned_ip and (now_mono - last_probe) >= PROBE_INTERVAL_SEC:
                last_probe = now_mono
                try:
                    sock.sendto(NXRP_PROBE, (pinned_ip, port))
                except OSError as exc:
                    if verbose:
                        _log(f"Probe send error to {pinned_ip}:{port}: {exc}")

            try:
                raw, sender = sock.recvfrom(512)
            except socket.timeout:
                raw = None
                sender = None
            except OSError as exc:
                if verbose:
                    _log(f"UDP receive error: {exc}")
                raw = None
                sender = None

            if raw is not None and sender is not None:
                sender_ip = sender[0]
                if pinned_ip and sender_ip != pinned_ip:
                    if verbose:
                        _log(f"Ignored packet from non-pinned host {sender_ip}")
                else:
                    try:
                        packet = decode_packet(raw)
                    except ProtocolError as exc:
                        if verbose:
                            _log(f"Ignored invalid packet from {sender_ip}: {exc}")
                    else:
                        if seen_switch_ip != sender_ip:
                            seen_switch_ip = sender_ip
                            state_name = {STATE_IDLE: "Home Menu", STATE_PLAYING: "Playing", STATE_SLEEPING: "Sleeping"}[packet.state]
                            _log(f"Switch reachable at {sender_ip} ({state_name}).")
                        action = tracker.on_packet(packet, time.monotonic(), time.time())
                        if action == "update":
                            _log(f"Playing: {tracker.title_name} ({tracker.title_id:016X}) [from {sender_ip}]")
                            _sync_discord()
                        elif action == "clear":
                            reason = "Switch sleeping" if packet.state == STATE_SLEEPING else "Home Menu"
                            _log(f"Cleared presence ({reason}).")
                            _sync_discord(force_clear=True)

            if tracker.check_timeout(time.monotonic()):
                _log(f"Cleared presence (no Switch heartbeat for {int(timeout_sec)}s).")
                _sync_discord(force_clear=True)
    finally:
        if discord.is_connected:
            try:
                discord.clear_activity()
            except DiscordIpcError:
                pass
        discord.close()
        sock.close()
        _log("Stopped.")
    return 0


def run_discord_self_test(client_id: str, state_text: str, icons_map: dict[str, str], icon_source: str) -> int:
    ensure_supported_platform()
    test_tid = 0x0100000000010000
    discord = DiscordIpcClient(client_id=client_id)
    discord.connect()
    try:
        payload = build_activity_payload(
            "Super Mario Odyssey (Test)",
            int(time.time()),
            state_text=state_text,
            large_image=resolve_large_image(test_tid, icons_map, icon_source),
        )
        discord.set_activity(payload)
        print("[nxrichpresence] Published 5-second test activity with game cover art to Discord...", flush=True)
        time.sleep(5.0)
        discord.clear_activity()
        print("[nxrichpresence] Cleared test activity.", flush=True)
    finally:
        discord.close()
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lightweight PC CLI for Nintendo Switch LAN Discord Rich Presence (no Nintendo servers).",
    )
    parser.add_argument(
        "--switch-ip",
        default=None,
        help="Pin & probe a specific Switch IPv4 address (auto-loads .nxrichpresence_switch.json if present; pass '' for broadcast-only)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=NXRP_PORT,
        help=f"UDP port for Switch status packets (default: {NXRP_PORT})",
    )
    parser.add_argument(
        "--client-id",
        default=os.environ.get("NXRICHPRESENCE_DISCORD_CLIENT_ID", DEFAULT_DISCORD_CLIENT_ID),
        help="Discord Application Client ID (default: built-in or NXRICHPRESENCE_DISCORD_CLIENT_ID env var)",
    )
    parser.add_argument(
        "--state",
        default=DEFAULT_STATE_TEXT,
        help=f"Optional second line in Discord status (default: {DEFAULT_STATE_TEXT!r}; pass '' to hide)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"Seconds without Switch heartbeat before clearing Discord status (default: {int(DEFAULT_TIMEOUT_SEC)})",
    )
    parser.add_argument(
        "--icon-source",
        choices=(ICON_SOURCE_TINFOIL, ICON_SOURCE_NONE),
        default=ICON_SOURCE_TINFOIL,
        help="Cover art source for Title IDs not in --icons (default: tinfoil -> tinfoil.media 512x512 icons; none -> generic Switch icon)",
    )
    parser.add_argument(
        "--icons",
        type=Path,
        default=None,
        help="Optional local JSON file mapping 16-char hex Title ID -> https:// image URL or Discord asset key (overrides --icon-source)",
    )
    parser.add_argument(
        "--test-discord",
        action="store_true",
        help="Publish a 5-second test Rich Presence directly to local Discord IPC and exit",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Print verbose network/IPC diagnostics")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.timeout <= 0:
        parser.error("--timeout must be greater than 0")
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        ensure_supported_platform()
        args = parse_args(argv)
        icons_map = load_icons_map(args.icons)
        if args.test_discord:
            return run_discord_self_test(args.client_id, args.state, icons_map, args.icon_source)
        switch_ip = args.switch_ip
        if switch_ip is None:
            switch_ip = load_saved_switch_ip()
        elif switch_ip.strip() == "":
            switch_ip = None
        return run_daemon(
            port=args.port,
            switch_ip=switch_ip,
            client_id=args.client_id,
            state_text=args.state,
            timeout_sec=args.timeout,
            icons_map=icons_map,
            icon_source=args.icon_source,
            verbose=args.verbose,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"nxrichpresence.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
