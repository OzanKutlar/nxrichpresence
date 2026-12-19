# nxrpc (Minimal Switch Sysmodule + Python PC CLI)

Ultra-lightweight Nintendo Switch to Discord Rich Presence tool:

- **Zero Nintendo servers** — reads the running game locally on the Switch via `pm:dmnt` and `ns`.
- **Zero Discord auth on Switch** — no OAuth shims, no tokens on SD, no `curl`, no `json-c`, no Swift, no outbound internet calls from the Switch.
- **Zero pip dependencies / zero UI / zero macOS** — one pure-Python 3.10+ CLI script (`nxrpc.py`) talking directly to local Discord IPC on Windows (Named Pipes) or Linux (Unix sockets).

## How It Works

1. **`switch/` (Atmosphere Sysmodule, TID `4200000000000093`)**
   - Pure C, links only `-lnx`, least-privilege NPDM (no SD card permissions, minimal syscalls & services).
   - Broadcasts a fixed 274-byte UDP packet on LAN port `5489` whenever your running game changes, when the Switch enters sleep (`psc:m`), and every 5 seconds as a heartbeat.
   - Also answers direct unicast `NXRPC?` UDP probes if your router blocks LAN broadcasts.
2. **`nxrpc.py` (Single-File PC CLI)**
   - Listens on UDP port `5489` (or pins & probes `--switch-ip`), updates local Discord Rich Presence (`Playing <Game Name>` + elapsed timer), and clears presence automatically on Home Menu, sleep, heartbeat timeout, or `Ctrl+C`.

## Build & Deploy to Switch

Requires Python 3.10+ and [devkitPro](https://devkitpro.org/) (`switch-dev`: `devkitA64`, `libnx`, `switch-tools` — no portlibs required).

```bash
# Run unit tests only (works without devkitPro)
python build.py --tests-only

# Run tests, build switch/nxrpc.nsp, package dist/nxrpc.zip, and FTP-deploy to Switch
python build.py --switch-ip 192.168.1.50
```

`build.py` remembers your Switch IP in `.nxrpc_switch.json` and uploads:
- `/atmosphere/contents/4200000000000093/exefs.nsp`
- `/atmosphere/contents/4200000000000093/toolbox.json`
- `/atmosphere/contents/4200000000000093/flags/boot2.flag`

Reboot your Switch (or toggle `nxrpc` in Ultrahand / sysmodules toolbox) after deploying.

## Run on PC

Open Discord on your PC, then run:

```bash
# Uses saved Switch IP from .nxrpc_switch.json if present, otherwise listens for LAN broadcasts
python nxrpc.py

# Explicitly pin & probe a Switch IP (recommended on shared networks or if broadcasts are blocked)
python nxrpc.py --switch-ip 192.168.1.50

# Force broadcast-only mode (ignore saved Switch IP)
python nxrpc.py --switch-ip ""

# Optional: use your own Discord Application ID or local Title ID -> icon URL/asset JSON map
python nxrpc.py --client-id YOUR_APP_ID --icons icons.json
```

### Optional `icons.json` Format (Local Only, No External API Calls)

```json
{
  "0100F2C0115B6000": "https://example.com/totk.png",
  "0100000000010000": "my_discord_asset_key"
}
```
