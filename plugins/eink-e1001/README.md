# E-Ink Display Plugin (`plugins/eink-e1001`)

Optional physically read-only hardware projection for the **Seeed Studio reTerminal E1001** (7.5" 800×480 4-level grayscale e-paper).

## Architecture
- **Strict Read-Only**: opens `BoardStore(read_only=True)` (`mode=ro`) and filters exclusively to `scope="work"` (never leaks `personal` or `research` data onto an office desk display).
- **Single-Source 3-View Layout (`render_e1001.py`)**:
  - Left zone: top 4 `work` projects in fixed spatial `(priority, id)` order with derived status & 24h recent completions;
  - Top-right: upcoming deadlines/wakes across all `work` projects;
  - Bottom-right: pinned `waiting_human` actions (`p0` inverted badge) + open human inbox.
- **Zero-Playwright Local Rendering**: `render_e1001.py` automatically uses system Chrome / Chromium / Edge in headless mode (`--headless=new`), and falls back to Playwright only on headless servers without a browser installed.
- **Transport Options**:
  1. **USB-C serial push** (`usb_sync.py` + `firmware/e1001_usb_receiver.ino` + zero-install Chrome WebSerial page `web-studio/index.html`) — no Wi-Fi required on the E1001, 460800 baud CRC32-verified 4-gray frames, renders a 100% synthetic welcome board on very first boot after fresh flash and stays boot-safe (no flicker) on all subsequent USB reconnects;
  2. **Wi-Fi TRMNL BYOS HTTP server** (`byos_server.py`) — MAC-allowlisted, token-protected `/screen.png`, compatible with stock TRMNL firmware.

## Quick Start (60-Second Synthetic Demo)

Install the lightweight E-Ink extra (`Pillow` + `pyserial`; no Playwright needed if Chrome/Chromium is installed):

```bash
pip install -e ".[eink]"
# On headless Linux servers without Chrome/Chromium:
# pip install -e ".[eink-playwright]" && playwright install chromium
```

Run the 100% synthetic fake-data showcase (isolated in `/tmp/agentbus-e1001-demo`, never touches `~/.agentbus`):

```bash
# 1. Seed synthetic tasks & render 800x480 4-gray PNG (add --usb to push directly to E1001)
python3 plugins/eink-e1001/demo_showcase.py --scene 1 --locale zh

# 2. Launch the optional read-only browser observer plugin on the exact same synthetic DB
python3 plugins/web-observer/server.py --base-dir /tmp/agentbus-e1001-demo --port 8799 --locale zh

# 3. Advance scenes live (triggers anti-preemption + L2 self-approval guard + DAG unlock)
python3 plugins/eink-e1001/demo_showcase.py --scene 2 --locale zh   # add --usb for E1001
python3 plugins/eink-e1001/demo_showcase.py --scene 3 --locale zh   # add --usb for E1001
```

## Flashing USB-C Receiver Firmware (Optional)

1. Open `plugins/eink-e1001/firmware/e1001_usb_receiver.ino` in Arduino IDE (board: **XIAO_ESP32S3**, library: **Seeed_GFX**).
2. Flash over USB-C — boot safety ensures the panel never flickers on USB reconnect.
3. Push any rendered 800×480 PNG:
   ```bash
   python3 plugins/eink-e1001/usb_sync.py --png /tmp/agentbus-e1001-demo/state/screen.png
   ```

## Environment Variables
- `AGENTBUS_DIR`: data directory (default `~/.agentbus`)
- `E1001_CHROME_BIN`: optional explicit path to Chrome/Chromium binary
- `E1001_HOST`: BYOS bind host (default `127.0.0.1`)
- `E1001_PORT`: BYOS port (default `8765`)
- `E1001_PUBLIC_BASE`: reachable base URL for E1001 `/screen.png` fetch (default `http://127.0.0.1:8765`)
- `E1001_ALLOWED_MACS`: comma-separated allowed device MAC addresses (required for `/api/setup`, e.g. `AA:BB:CC:DD:EE:FF`)
- `AGENTBUS_LOCALE`: `en` (default) or `zh`
