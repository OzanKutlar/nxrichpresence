"""Verify C protocol.h encoding matches nxrichpresence.py byte-for-byte when a host C compiler is available."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import nxrichpresence

ROOT = Path(__file__).resolve().parent.parent
PROTOCOL_DIR = ROOT / "switch" / "source"

C_HARNESS = r"""
#include <stdio.h>
#include <stdint.h>
#include "protocol.h"

int main(void) {
    uint8_t pkt[NXRP_PACKET_SIZE];

    nxrp_encode_packet(pkt, NXRP_STATE_PLAYING, 0x0100F2C0115B6000ULL, "Tears of the Kingdom");
    fwrite(pkt, 1, sizeof(pkt), stdout);

    nxrp_encode_packet(pkt, NXRP_STATE_IDLE, 0x0100F2C0115B6000ULL, "Ignored");
    fwrite(pkt, 1, sizeof(pkt), stdout);

    nxrp_encode_packet(pkt, NXRP_STATE_SLEEPING, 0x0100F2C0115B6000ULL, "Ignored");
    fwrite(pkt, 1, sizeof(pkt), stdout);

    /* 86 copies of 3-byte UTF-8 char (258 bytes) -> must clamp cleanly to 85 chars (255 bytes) */
    char long_jp[86 * 3 + 1];
    for (int i = 0; i < 86; i++) {
        long_jp[i * 3 + 0] = (char)0xE3;
        long_jp[i * 3 + 1] = (char)0x82;
        long_jp[i * 3 + 2] = (char)0xBC;
    }
    long_jp[86 * 3] = '\0';
    nxrp_encode_packet(pkt, NXRP_STATE_PLAYING, 0x0100000000010000ULL, long_jp);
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

        size = nxrichpresence.NXRP_PACKET_SIZE
        self.assertEqual(len(out), size * 4)
        p0 = nxrichpresence.decode_packet(out[0:size])
        p1 = nxrichpresence.decode_packet(out[size : size * 2])
        p2 = nxrichpresence.decode_packet(out[size * 2 : size * 3])
        p3 = nxrichpresence.decode_packet(out[size * 3 : size * 4])

        self.assertEqual(p0, nxrichpresence.SwitchPacket(nxrichpresence.STATE_PLAYING, 0x0100F2C0115B6000, "Tears of the Kingdom"))
        self.assertEqual(p1, nxrichpresence.SwitchPacket(nxrichpresence.STATE_IDLE, 0, ""))
        self.assertEqual(p2, nxrichpresence.SwitchPacket(nxrichpresence.STATE_SLEEPING, 0, ""))
        self.assertEqual(p3.state, nxrichpresence.STATE_PLAYING)
        self.assertEqual(p3.title_name, "\u30bc" * 85)

    def test_c_hbl_override_flag_helper(self) -> None:
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            self.skipTest("No host C compiler found (cc/gcc/clang); skipping C flag check")

        harness = r"""
#include <stdio.h>
#include <stdint.h>
#include "protocol.h"

int main(void) {
    uint64_t cases[4] = {
        0ULL,
        NXRP_ATMOSPHERE_OVERRIDE_FLAG_HBL,
        (1ULL << 1),
        NXRP_ATMOSPHERE_OVERRIDE_FLAG_HBL | (1ULL << 1)
    };
    for (int i = 0; i < 4; i++) {
        putchar(nxrp_is_hbl_override_flags(cases[i]) ? '1' : '0');
    }
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "hbl_flags.c"
            exe = tmp_path / ("hbl_flags.exe" if Path(cc).suffix.lower() == ".exe" else "hbl_flags")
            src.write_text(harness, encoding="utf-8")
            subprocess.run(
                [cc, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{PROTOCOL_DIR}", str(src), "-o", str(exe)],
                check=True,
            )
            out = subprocess.run([str(exe)], check=True, capture_output=True).stdout

        self.assertEqual(out, b"0101")


if __name__ == "__main__":
    unittest.main()
