"""Verify C protocol.h encoding matches nxrpc.py byte-for-byte when a host C compiler is available."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import nxrpc

ROOT = Path(__file__).resolve().parent.parent
PROTOCOL_DIR = ROOT / "switch" / "source"

C_HARNESS = r"""
#include <stdio.h>
#include <stdint.h>
#include "protocol.h"

int main(void) {
    uint8_t pkt[NXRPC_PACKET_SIZE];

    nxrpc_encode_packet(pkt, NXRPC_STATE_PLAYING, 0x0100F2C0115B6000ULL, "Tears of the Kingdom");
    fwrite(pkt, 1, sizeof(pkt), stdout);

    nxrpc_encode_packet(pkt, NXRPC_STATE_IDLE, 0x0100F2C0115B6000ULL, "Ignored");
    fwrite(pkt, 1, sizeof(pkt), stdout);

    nxrpc_encode_packet(pkt, NXRPC_STATE_SLEEPING, 0x0100F2C0115B6000ULL, "Ignored");
    fwrite(pkt, 1, sizeof(pkt), stdout);

    /* 86 copies of 3-byte UTF-8 char (258 bytes) -> must clamp cleanly to 85 chars (255 bytes) */
    char long_jp[86 * 3 + 1];
    for (int i = 0; i < 86; i++) {
        long_jp[i * 3 + 0] = (char)0xE3;
        long_jp[i * 3 + 1] = (char)0x82;
        long_jp[i * 3 + 2] = (char)0xBC;
    }
    long_jp[86 * 3] = '\0';
    nxrpc_encode_packet(pkt, NXRPC_STATE_PLAYING, 0x0100000000010000ULL, long_jp);
    fwrite(pkt, 1, sizeof(pkt), stdout);

    return 0;
}
"""


class CProtocolParityTests(unittest.TestCase):
    def test_c_header_matches_python_codec(self) -> None:
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            self.skipTest("No host C compiler found (cc/gcc/clang); skipping C parity check")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "harness.c"
            exe = tmp_path / ("harness.exe" if Path(cc).suffix.lower() == ".exe" else "harness")
            src.write_text(C_HARNESS, encoding="utf-8")
            subprocess.run(
                [cc, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{PROTOCOL_DIR}", str(src), "-o", str(exe)],
                check=True,
            )
            out = subprocess.run([str(exe)], check=True, capture_output=True).stdout

        self.assertEqual(len(out), nxrpc.NXRPC_PACKET_SIZE * 4)
        p0 = nxrpc.decode_packet(out[0 : nxrpc.NXRPC_PACKET_SIZE])
        p1 = nxrpc.decode_packet(out[nxrpc.NXRPC_PACKET_SIZE : nxrpc.NXRPC_PACKET_SIZE * 2])
        p2 = nxrpc.decode_packet(out[nxrpc.NXRPC_PACKET_SIZE * 2 : nxrpc.NXRPC_PACKET_SIZE * 3])
        p3 = nxrpc.decode_packet(out[nxrpc.NXRPC_PACKET_SIZE * 3 : nxrpc.NXRPC_PACKET_SIZE * 4])

        self.assertEqual(p0, nxrpc.SwitchPacket(nxrpc.STATE_PLAYING, 0x0100F2C0115B6000, "Tears of the Kingdom"))
        self.assertEqual(p1, nxrpc.SwitchPacket(nxrpc.STATE_IDLE, 0, ""))
        self.assertEqual(p2, nxrpc.SwitchPacket(nxrpc.STATE_SLEEPING, 0, ""))
        self.assertEqual(p3.state, nxrpc.STATE_PLAYING)
        self.assertEqual(p3.title_name, "\u30bc" * 85)


if __name__ == "__main__":
    unittest.main()
