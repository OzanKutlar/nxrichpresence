#!/usr/bin/env python3
"""Test, build, package, and Switch FTP deploy runner for nxrichpresence."""

from __future__ import annotations

import argparse
import ftplib
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest
import zipfile

ROOT = Path(__file__).resolve().parent
TITLE_ID = "4200000000000093"
CONFIG_PATH = ROOT / ".nxrichpresence_switch.json"
LEGACY_CONFIG_PATH = ROOT / ".nxrpc_switch.json"
SWITCH_DIR = ROOT / "switch"
LOCAL_NSP = SWITCH_DIR / "nxrichpresence.nsp"
LOCAL_TOOLBOX = SWITCH_DIR / "toolbox.json"
PC_SCRIPT = ROOT / "nxrichpresence.py"
DIST_DIR = ROOT / "dist"
DIST_ZIP = DIST_DIR / "nxrichpresence.zip"
REMOTE_CONTENT_DIR = f"/atmosphere/contents/{TITLE_ID}"
DEFAULT_FTP_PORT = 5000
FTP_TIMEOUT = 10
MAX_IP_ATTEMPTS = 5


def ensure_supported_platform(platform: str | None = None) -> None:
    target = sys.platform if platform is None else platform
    if target == "darwin":
        raise RuntimeError("macOS is not supported.")


def msys_to_windows_path(raw: str) -> list[Path]:
    """Convert MSYS2 paths like /opt/devkitpro or /c/devkitPro to Windows paths."""
    text = raw.strip().replace("\\", "/")
    if not text:
        return []
    results: list[Path] = []
    if len(text) >= 3 and text[0] == "/" and text[1].isalpha() and text[2] == "/":
        results.append(Path(f"{text[1].upper()}:{text[2:]}"))
    if text.lower().startswith("/opt/devkitpro"):
        suffix = text[len("/opt/devkitpro"):].lstrip("/")
        for drive in "CDEFG":
            base = Path(f"{drive}:/devkitPro")
            results.append(base / suffix if suffix else base)
            msys_base = Path(f"{drive}:/msys64/opt/devkitpro")
            results.append(msys_base / suffix if suffix else msys_base)
    results.append(Path(raw))
    return results


def candidate_devkitpro_paths() -> list[Path]:
    env = os.environ.get("DEVKITPRO")
    candidates: list[Path] = []
    if env:
        if os.name == "nt":
            candidates.extend(msys_to_windows_path(env))
        else:
            candidates.append(Path(env))
    if os.name == "nt":
        for drive in "CDEFG":
            candidates.append(Path(f"{drive}:/devkitPro"))
            candidates.append(Path(f"{drive}:/msys64/opt/devkitpro"))
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "devkitPro")
    else:
        candidates.extend([Path("/opt/devkitpro"), Path("/mnt/c/devkitPro")])
    return candidates


def find_devkitpro() -> Path:
    for path in candidate_devkitpro_paths():
        try:
            if (path / "libnx/switch_rules").is_file():
                return path
        except OSError:
            continue
    return Path("C:/devkitPro") if os.name == "nt" else Path("/opt/devkitpro")


def to_msys_path(path: Path) -> str:
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    tail = resolved.as_posix().split(":", 1)[-1]
    return f"/{drive}{tail}"


def to_wsl_path(path: Path) -> str:
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    tail = resolved.as_posix().split(":", 1)[-1]
    return f"/mnt/{drive}{tail}"


def has_wsl() -> bool:
    if os.name != "nt" or not shutil.which("wsl"):
        return False
    try:
        res = subprocess.run(
            ["wsl", "sh", "-c", "command -v python3 >/dev/null 2>&1"],
            capture_output=True,
            timeout=5,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def wsl_has_devkitpro() -> bool:
    if not has_wsl():
        return False
    try:
        res = subprocess.run(
            [
                "wsl",
                "sh",
                "-c",
                "test -f /opt/devkitpro/libnx/switch_rules || test -f /mnt/c/devkitPro/libnx/switch_rules",
            ],
            capture_output=True,
            timeout=5,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_make(targets: list[str], devkitpro: Path, jobs: int) -> None:
    extra = [f"-j{jobs}"] + list(targets)
    quoted_extra = " ".join(shlex.quote(arg) for arg in extra)
    if os.name == "nt":
        bash = devkitpro / "msys2/usr/bin/bash.exe"
        if bash.is_file():
            dkp_posix = shlex.quote(to_msys_path(devkitpro))
            root_posix = shlex.quote(to_msys_path(ROOT))
            path_prefix = shlex.quote(f"{to_msys_path(devkitpro)}/tools/bin:{to_msys_path(devkitpro)}/devkitA64/bin:/usr/bin")
            cmd = (
                f"cd {root_posix} && "
                f"export DEVKITPRO={dkp_posix} "
                f"DEVKITARM={shlex.quote(to_msys_path(devkitpro) + '/devkitARM')} "
                f"DEVKITPPC={shlex.quote(to_msys_path(devkitpro) + '/devkitPPC')} "
                f"PATH={path_prefix}:\"$PATH\" && "
                f"make {quoted_extra}"
            )
            subprocess.run([str(bash), "-lc", cmd], cwd=ROOT, check=True)
            return
        if wsl_has_devkitpro():
            wsl_root = shlex.quote(to_wsl_path(ROOT))
            cmd = (
                f"cd {wsl_root} && "
                "if [ -f /opt/devkitpro/libnx/switch_rules ]; then export DEVKITPRO=/opt/devkitpro; "
                "elif [ -f /mnt/c/devkitPro/libnx/switch_rules ]; then export DEVKITPRO=/mnt/c/devkitPro; fi && "
                f"make {quoted_extra}"
            )
            subprocess.run(["wsl", "sh", "-c", cmd], cwd=ROOT, check=True)
            return
    env = os.environ.copy()
    env["DEVKITPRO"] = str(devkitpro)
    env.setdefault("PYTHON", sys.executable)
    subprocess.run(["make"] + extra, cwd=ROOT, env=env, check=True)


def run_host_tests() -> None:
    if os.name == "nt" and has_wsl():
        wsl_root = shlex.quote(to_wsl_path(ROOT))
        res = subprocess.run(
            [
                "wsl",
                "sh",
                "-c",
                f"cd {wsl_root} && command -v cc >/dev/null 2>&1 && python3 -B -m unittest discover -s tests -v",
            ],
            cwd=ROOT,
        )
        if res.returncode == 0:
            return
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise RuntimeError("Unit test suite failed")


def build_package(
    nsp_path: Path = LOCAL_NSP,
    toolbox_path: Path = LOCAL_TOOLBOX,
    pc_script: Path = PC_SCRIPT,
    output_zip: Path = DIST_ZIP,
) -> Path:
    if not nsp_path.is_file():
        raise RuntimeError(f"{nsp_path} not found; build the sysmodule first")
    if not toolbox_path.is_file():
        raise RuntimeError(f"{toolbox_path} not found")
    if not pc_script.is_file():
        raise RuntimeError(f"{pc_script} not found")

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    temp_zip = output_zip.with_suffix(".zip.tmp")
    prefix = f"atmosphere/contents/{TITLE_ID}"
    try:
        with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(nsp_path, f"{prefix}/exefs.nsp")
            zf.write(toolbox_path, f"{prefix}/toolbox.json")
            zf.writestr(f"{prefix}/flags/boot2.flag", b"")
            zf.write(pc_script, pc_script.name)
            readme = ROOT / "README.md"
            if readme.is_file():
                zf.write(readme, "README.md")
        os.replace(temp_zip, output_zip)
    except Exception:
        if temp_zip.exists():
            temp_zip.unlink()
        raise
    return output_zip


class SwitchUnreachable(RuntimeError):
    """No FTP server answered at the given address."""


def validate_ip(text: str, allow_public: bool = False) -> str:
    if not isinstance(text, str):
        raise ValueError("Switch IP must be text")
    try:
        addr = ipaddress.IPv4Address(text.strip())
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Invalid Switch IPv4 address: {text!r}") from exc
    if not allow_public and not (addr.is_private or addr.is_link_local or addr.is_loopback):
        raise ValueError(
            f"Refusing anonymous FTP upload to non-LAN IP {addr}. "
            "Pass --allow-public-ip if this is intentional."
        )
    return str(addr)


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"Invalid FTP port: {port!r}")
    return port


def load_switch_config(path: Path = CONFIG_PATH, allow_public: bool = False) -> dict[str, object]:
    """Return the remembered {'ip', 'port'}, or {} when missing or unreadable."""
    candidates = [path, LEGACY_CONFIG_PATH] if path == CONFIG_PATH else [path]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            return {
                "ip": validate_ip(data["ip"], allow_public=allow_public),
                "port": validate_port(data.get("port", DEFAULT_FTP_PORT)),
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"build.py: ignoring unreadable {candidate.name} ({exc})", file=sys.stderr)
    return {}


def save_switch_config(ip: str, port: int, path: Path = CONFIG_PATH, allow_public: bool = False) -> None:
    payload = json.dumps(
        {"ip": validate_ip(ip, allow_public=allow_public), "port": validate_port(port)},
        indent=2,
    ) + "\n"
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(payload, encoding="utf-8")
    os.replace(temp, path)


def forget_switch_config(path: Path = CONFIG_PATH) -> None:
    targets = [path, LEGACY_CONFIG_PATH] if path == CONFIG_PATH else [path]
    for target in targets:
        try:
            target.unlink()
        except FileNotFoundError:
            pass


def remember_switch(ip: str, port: int, path: Path = CONFIG_PATH, allow_public: bool = False) -> None:
    try:
        save_switch_config(ip, port, path, allow_public=allow_public)
    except OSError as exc:
        print(f"build.py: deployed, but could not remember the Switch IP: {exc}", file=sys.stderr)


def prompt_ip(message: str, input_fn=input) -> str:
    """Ask for an IP; a blank answer or EOF means skip deployment."""
    try:
        return input_fn(message).strip()
    except EOFError:
        return ""


def ftp_connect(ip: str, port: int, factory=ftplib.FTP):
    ftp = factory()
    try:
        ftp.connect(ip, port, timeout=FTP_TIMEOUT)
        ftp.login()
    except ftplib.all_errors as exc:
        ftp.close()
        raise SwitchUnreachable(
            f"No FTP server answered at {ip}:{port} ({exc}). "
            "Is the FTP server running on the Switch?"
        ) from exc
    ftp.set_pasv(True)
    return ftp


def ftp_ensure_dir(ftp, path: str) -> None:
    current = ""
    for part in [p for p in path.split("/") if p]:
        current += "/" + part
        try:
            ftp.mkd(current)
        except ftplib.error_perm:
            pass
    ftp.cwd(path)


def remote_size(ftp, name: str) -> int | None:
    try:
        ftp.voidcmd("TYPE I")
        return ftp.size(name)
    except ftplib.error_perm:
        return None


def remote_matches(ftp, name: str, data: bytes) -> bool:
    if remote_size(ftp, name) != len(data):
        return False
    digest = hashlib.sha256()
    ftp.retrbinary(f"RETR {name}", digest.update)
    return digest.digest() == hashlib.sha256(data).digest()


def ftp_upload(ftp, name: str, data: bytes) -> None:
    """Upload beside the target first so an interrupted transfer never truncates it."""
    part = name + ".part"
    ftp.storbinary(f"STOR {part}", io.BytesIO(data))
    try:
        ftp.delete(name)
    except ftplib.error_perm:
        pass
    ftp.rename(part, name)


def ftp_close(ftp) -> None:
    try:
        ftp.quit()
    except ftplib.all_errors:
        ftp.close()


def deploy_sysmodule(nsp_data: bytes, toolbox_data: bytes, ip: str, port: int, factory=ftplib.FTP) -> list[tuple[str, str]]:
    """Upload Atmosphere sysmodule files (exefs.nsp, toolbox.json, flags/boot2.flag)."""
    uploads = [
        (REMOTE_CONTENT_DIR, "exefs.nsp", nsp_data),
        (REMOTE_CONTENT_DIR, "toolbox.json", toolbox_data),
        (f"{REMOTE_CONTENT_DIR}/flags", "boot2.flag", b""),
    ]
    ftp = ftp_connect(ip, port, factory)
    statuses: list[tuple[str, str]] = []
    try:
        for remote_dir, filename, payload in uploads:
            ftp_ensure_dir(ftp, remote_dir)
            existed = remote_size(ftp, filename) is not None
            if existed and remote_matches(ftp, filename, payload):
                statuses.append((f"{remote_dir}/{filename}", "Already up to date"))
                continue
            ftp_upload(ftp, filename, payload)
            statuses.append((f"{remote_dir}/{filename}", "Updated" if existed else "Uploaded (new)"))
        return statuses
    except ftplib.all_errors as exc:
        raise RuntimeError(f"FTP deploy to {ip}:{port} failed: {exc}") from exc
    finally:
        ftp_close(ftp)


def initial_switch_ip(switch_ip: str | None, saved: dict[str, object], interactive: bool, input_fn) -> str | None:
    if switch_ip is not None:
        return switch_ip.strip()
    if "ip" in saved:
        return str(saved["ip"])
    if interactive:
        return prompt_ip("Switch IP for FTP deploy (blank to skip): ", input_fn)
    return None


def run_deploy(
    switch_ip: str | None,
    ftp_port: int | None,
    nsp_path: Path = LOCAL_NSP,
    toolbox_path: Path = LOCAL_TOOLBOX,
    config_path: Path = CONFIG_PATH,
    factory=ftplib.FTP,
    input_fn=input,
    interactive: bool | None = None,
    allow_public: bool = False,
) -> list[tuple[str, str]] | None:
    """Push the Atmosphere sysmodule to the Switch over anonymous FTP, remembering a working IP."""
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not nsp_path.is_file():
        raise RuntimeError(f"{nsp_path.name} not found; build it before deploying")
    if not toolbox_path.is_file():
        raise RuntimeError(f"{toolbox_path.name} not found")

    nsp_data = nsp_path.read_bytes()
    toolbox_data = toolbox_path.read_bytes()
    saved = load_switch_config(config_path, allow_public=allow_public)
    port = validate_port(ftp_port if ftp_port is not None else int(saved.get("port", DEFAULT_FTP_PORT)))
    candidate = initial_switch_ip(switch_ip, saved, interactive, input_fn)
    if candidate is None:
        print("build.py: no Switch IP remembered; skipping deploy (pass --switch-ip IP).")
        return None

    for _ in range(MAX_IP_ATTEMPTS):
        if not candidate:
            print("build.py: no Switch IP given; skipping deploy.")
            return None
        try:
            ip = validate_ip(candidate, allow_public=allow_public)
            statuses = deploy_sysmodule(nsp_data, toolbox_data, ip, port, factory)
        except (ValueError, SwitchUnreachable) as exc:
            if not interactive:
                raise RuntimeError(str(exc)) from exc
            print(f"build.py: {exc}", file=sys.stderr)
            candidate = prompt_ip("Switch IP (blank to skip deploy): ", input_fn)
            continue
        remember_switch(ip, port, config_path, allow_public=allow_public)
        for remote_path, status in statuses:
            print(f"build.py: {status}: ftp://{ip}:{port}{remote_path}")
        print("build.py: reboot your Switch (or toggle nxrichpresence in Ultrahand/toolbox) to activate.")
        return statuses
    raise RuntimeError(f"No Switch answered after {MAX_IP_ATTEMPTS} attempts; deploy aborted")


def clean_artifacts(devkitpro: Path, jobs: int) -> None:
    if (devkitpro / "libnx/switch_rules").is_file() or wsl_has_devkitpro():
        run_make(["clean"], devkitpro, jobs)
    for item in (
        ROOT / "build",
        DIST_DIR,
        SWITCH_DIR / "build",
        LOCAL_NSP,
        SWITCH_DIR / "nxrichpresence.elf",
        SWITCH_DIR / "nxrichpresence.nso",
        SWITCH_DIR / "nxrichpresence.npdm",
        SWITCH_DIR / "nxrichpresence.map",
        SWITCH_DIR / "nxrpc.nsp",
        SWITCH_DIR / "nxrpc.elf",
        SWITCH_DIR / "nxrpc.nso",
        SWITCH_DIR / "nxrpc.npdm",
        SWITCH_DIR / "nxrpc.map",
    ):
        if item.is_dir():
            shutil.rmtree(item)
        elif item.exists():
            item.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clean", action="store_true", help="Clean build artifacts before building")
    parser.add_argument("--tests-only", action="store_true", help="Run host unit tests without building the sysmodule")
    parser.add_argument("--skip-tests", action="store_true", help="Skip host unit tests")
    parser.add_argument("--no-package", action="store_true", help="Build switch/nxrichpresence.nsp without creating dist/nxrichpresence.zip")
    parser.add_argument("-j", "--jobs", type=int, default=max(1, os.cpu_count() or 1), help="Parallel make jobs")
    parser.add_argument(
        "--switch-ip",
        help="Switch IP for FTP deploy, remembered after a successful upload; pass '' to skip deploy",
    )
    parser.add_argument(
        "--ftp-port",
        type=int,
        default=None,
        help=f"Switch FTP port (default: remembered port or {DEFAULT_FTP_PORT})",
    )
    parser.add_argument("--deploy-only", action="store_true", help="Upload existing sysmodule without testing or building")
    parser.add_argument("--forget-switch", action="store_true", help="Delete the remembered Switch IP")
    parser.add_argument(
        "--allow-public-ip",
        action="store_true",
        help="Allow anonymous FTP deploy to non-LAN IPv4 addresses",
    )
    args = parser.parse_args(argv)
    if args.ftp_port is not None and not 1 <= args.ftp_port <= 65535:
        parser.error("--ftp-port must be between 1 and 65535")
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")

    try:
        ensure_supported_platform()
        devkitpro = find_devkitpro()
        if args.forget_switch:
            forget_switch_config()
            print("build.py: forgot the remembered Switch IP.")
        if args.deploy_only:
            run_deploy(args.switch_ip, args.ftp_port, allow_public=args.allow_public_ip)
            return 0
        if args.clean:
            clean_artifacts(devkitpro, args.jobs)
        if not args.skip_tests:
            run_host_tests()
        if args.tests_only:
            return 0
        if not (devkitpro / "libnx/switch_rules").is_file() and not wsl_has_devkitpro():
            raise RuntimeError(
                f"Switch SDK (libnx) not found at {devkitpro} (checked C:/devkitPro and DEVKITPRO). "
                "Install devkitPro with switch-dev (devkitA64, libnx, switch-tools) or run with --tests-only."
            )
        run_make(["all"], devkitpro, args.jobs)
        if not args.no_package:
            zip_path = build_package()
            print(f"build.py: packaged {zip_path.relative_to(ROOT)}")
        run_deploy(args.switch_ip, args.ftp_port, allow_public=args.allow_public_ip)
        return 0
    except (subprocess.CalledProcessError, RuntimeError, ValueError, OSError) as exc:
        print(f"build.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
