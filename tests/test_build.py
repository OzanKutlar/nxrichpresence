"""Unit tests for build.py path helpers, IP validation, packaging, and FTP deploy."""

from __future__ import annotations

import ftplib
from pathlib import Path
import tempfile
import unittest
import zipfile

import build


class FakeFtp:
    def __init__(self, files: dict[str, bytes] | None = None, fail_connect: bool = False) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.fail_connect = fail_connect
        self.cwd_path = ""
        self.dirs: set[str] = {""}
        self.closed = False
        self.uploads: list[str] = []

    def connect(self, ip: str, port: int, timeout: int = 10) -> None:
        if self.fail_connect:
            raise OSError("connection refused")

    def login(self) -> None:
        pass

    def set_pasv(self, val: bool) -> None:
        pass

    def mkd(self, path: str) -> None:
        if path in self.dirs:
            raise ftplib.error_perm("550 exists")
        self.dirs.add(path)

    def cwd(self, path: str) -> None:
        if path not in self.dirs:
            raise ftplib.error_perm("550 missing")
        self.cwd_path = path

    def voidcmd(self, cmd: str) -> str:
        return "200 OK"

    def _full(self, name: str) -> str:
        return f"{self.cwd_path}/{name}"

    def size(self, name: str) -> int:
        full = self._full(name)
        if full not in self.files:
            raise ftplib.error_perm("550 missing")
        return len(self.files[full])

    def retrbinary(self, cmd: str, callback) -> None:
        name = cmd.split(" ", 1)[1]
        callback(self.files[self._full(name)])

    def storbinary(self, cmd: str, fp) -> None:
        name = cmd.split(" ", 1)[1]
        self.files[self._full(name)] = fp.read()

    def delete(self, name: str) -> None:
        full = self._full(name)
        if full not in self.files:
            raise ftplib.error_perm("550 missing")
        del self.files[full]

    def rename(self, src: str, dst: str) -> None:
        self.files[self._full(dst)] = self.files.pop(self._full(src))
        self.uploads.append(self._full(dst))

    def quit(self) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True


class BuildHelpersTests(unittest.TestCase):
    def test_msys_path_conversion(self) -> None:
        paths = build.msys_to_windows_path("/c/devkitPro")
        self.assertIn(Path("C:/devkitPro"), paths)
        opt_paths = build.msys_to_windows_path("/opt/devkitpro")
        self.assertIn(Path("C:/devkitPro"), opt_paths)

    def test_validate_ip_blocks_public_by_default(self) -> None:
        self.assertEqual(build.validate_ip("192.168.1.42"), "192.168.1.42")
        with self.assertRaises(ValueError):
            build.validate_ip("8.8.8.8")
        self.assertEqual(build.validate_ip("8.8.8.8", allow_public=True), "8.8.8.8")
        with self.assertRaises(ValueError):
            build.validate_ip("not-an-ip")

    def test_config_save_load_forget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / ".nxrichpresence_switch.json"
            build.save_switch_config("192.168.1.77", 5001, cfg)
            self.assertEqual(build.load_switch_config(cfg), {"ip": "192.168.1.77", "port": 5001})
            build.forget_switch_config(cfg)
            self.assertEqual(build.load_switch_config(cfg), {})

    def test_macos_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            build.ensure_supported_platform("darwin")


class PackagingAndDeployTests(unittest.TestCase):
    def test_build_package_contains_atmosphere_layout_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            nsp = tmp_path / "nxrichpresence.nsp"
            toolbox = tmp_path / "toolbox.json"
            cli = tmp_path / "nxrichpresence.py"
            out_zip = tmp_path / "dist" / "nxrichpresence.zip"
            nsp.write_bytes(b"FAKE_NSP")
            toolbox.write_text('{"name":"nxrichpresence"}', encoding="utf-8")
            cli.write_text("print('ok')\n", encoding="utf-8")

            result = build.build_package(nsp, toolbox, cli, out_zip)
            self.assertTrue(result.is_file())
            with zipfile.ZipFile(result) as zf:
                names = set(zf.namelist())
                prefix = f"atmosphere/contents/{build.TITLE_ID}"
                self.assertIn(f"{prefix}/exefs.nsp", names)
                self.assertIn(f"{prefix}/toolbox.json", names)
                self.assertIn(f"{prefix}/flags/boot2.flag", names)
                self.assertIn("nxrichpresence.py", names)

    def test_ftp_deploy_uploads_and_skips_unchanged(self) -> None:
        server = FakeFtp()
        nsp_bytes = b"NSP_DATA_V1"
        tb_bytes = b'{"name":"nxrichpresence"}'
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            nsp = tmp_path / "nxrichpresence.nsp"
            tb = tmp_path / "toolbox.json"
            cfg = tmp_path / ".nxrichpresence_switch.json"
            nsp.write_bytes(nsp_bytes)
            tb.write_bytes(tb_bytes)

            first = build.run_deploy(
                "192.168.1.50", 5000, nsp, tb, cfg, factory=lambda: server, interactive=False
            )
            self.assertEqual([s for _, s in first], ["Uploaded (new)", "Uploaded (new)", "Uploaded (new)"])
            self.assertEqual(build.load_switch_config(cfg), {"ip": "192.168.1.50", "port": 5000})

            second = build.run_deploy(
                None, None, nsp, tb, cfg, factory=lambda: server, interactive=False
            )
            self.assertEqual([s for _, s in second], ["Already up to date", "Already up to date", "Already up to date"])


if __name__ == "__main__":
    unittest.main()
