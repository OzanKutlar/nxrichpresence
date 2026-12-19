# nxrichpresence

Ultra-lightweight Nintendo Switch to Discord Rich Presence tool:

- **Zero Nintendo servers** — reads the running game locally on the Switch via `pm:dmnt` and `ns`.
- **Zero Discord auth on Switch** — no OAuth shims, no tokens on SD, no `curl`, no `json-c`, no Swift, no outbound internet calls from the Switch.
- **Game cover art** — automatically shows the running game's 512×512 artwork via `tinfoil.media` (fetched by Discord's proxy; zero HTTP calls from Switch or PC) with local `--icons icons.json` override support.
- **Zero pip dependencies / zero UI / zero macOS** — one pure-Python 3.10+ CLI script (`nxrichpresence.py`) talking directly to local Discord IPC on Windows (Named Pipes) or Linux (Unix sockets).

## How It Works

1. **`switch/` (Atmosphere Sysmodule, TID `4200000000000093`)**
   - Pure C, links only `-lnx`, least-privilege NPDM (no SD card permissions, minimal syscalls & services).
   - Broadcasts a fixed 274-byte UDP packet (`NXRP01`) on LAN port `5489` whenever your running game changes, when the Switch enters sleep (`psc:m`), and every 5 seconds as a heartbeat.
   - Automatically ignores Homebrew App-Mode (Atmosphere HBL title override) launches via `pm:dmnt` so running Homebrew Menu or `.nro` apps over a donor game reports Idle instead of that game.
   - Also answers direct unicast `NXRP0?` UDP probes if your router blocks LAN broadcasts.
2. **`nxrichpresence.py` (Single-File PC CLI)**
   - Listens on UDP port `5489` (or pins & probes `--switch-ip`), updates local Discord Rich Presence (`Playing <Game Name>` + game cover art + elapsed timer), and clears presence automatically on Home Menu, sleep, heartbeat timeout, or `Ctrl+C`.

## Build & Deploy to Switch

Requires Python 3.10+ and [devkitPro](https://devkitpro.org/) (`switch-dev`: `devkitA64`, `libnx`, `switch-tools` — no portlibs required).

```bash
# Run unit tests only (works without devkitPro)
python build.py --tests-only

# Clean, test, build switch/nxrichpresence.nsp, package dist/nxrichpresence.zip, and FTP-deploy
python build.py --clean --switch-ip 192.168.1.102
```

`build.py` remembers your Switch IP in `.nxrichpresence_switch.json` and uploads:
- `/atmosphere/contents/4200000000000093/exefs.nsp`
- `/atmosphere/contents/4200000000000093/toolbox.json`
- `/atmosphere/contents/4200000000000093/flags/boot2.flag`

Reboot your Switch (or toggle `nxrichpresence` in Ultrahand / sysmodules toolbox) after deploying.

## Run on PC

Open Discord on your PC, then run:

```bash
# Uses saved Switch IP from .nxrichpresence_switch.json if present, otherwise listens for LAN broadcasts
python nxrichpresence.py

# Explicitly pin & probe a Switch IP (recommended on shared networks or if broadcasts are blocked)
python nxrichpresence.py --switch-ip 192.168.1.102

# Force broadcast-only mode (ignore saved Switch IP)
python nxrichpresence.py --switch-ip ""

# Quick 5-second Discord Rich Presence + game cover art self-test
python nxrichpresence.py --test-discord

# Optional: use your own Discord Application ID (to customize the app header name on your profile card)
python nxrichpresence.py --client-id YOUR_APP_ID

# Optional: disable external tinfoil.media cover art URLs (use generic Switch icon only)
python nxrichpresence.py --icon-source none
```

### Optional `icons.json` Override (Local Only)

```json
{
  "0100F2C0115B6000": "https://example.com/totk.png",
  "0100000000010000": "my_discord_asset_key"
}
```
