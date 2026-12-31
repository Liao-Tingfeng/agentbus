# E-Ink Display Plugin (`plugins/eink-e1001`)

Optional physically read-only hardware projection for the **Seeed Studio reTerminal E1001** (7.5" 800×480 4-level grayscale e-paper).

## Architecture
- **Strict Read-Only**: opens `BoardStore(read_only=True)` (`mode=ro`) and filters exclusively to `scope="work"` (never leaks `personal` or `research` data onto an office desk display).
- **Single-Source 3-View Layout (`render_e1001.py`)**:
  - Left zone: top 4 `work` projects in fixed spatial `(priority, id)` order with derived status & 24h recent completions;
  - Top-right: upcoming deadlines/wakes across all `work` projects;
  - Bottom-right: pinned `waiting_human` actions (`p0` inverted badge) + open human inbox.
- **Transport Options**:
  1. Wi-Fi TRMNL BYOS HTTP server (`byos_server.py`, MAC-allowlisted, token-protected `/screen.png`);
  2. USB-C serial push (`usb_sync.py` + `firmware/e1001_usb_receiver.ino`) — no Wi-Fi required on the E1001.

## Install Optional Dependencies
```bash
pip install -e ".[eink]"
playwright install chromium
```

## Environment Variables
- `AGENTBUS_DIR`: data directory (default `~/.agentbus`)
- `E1001_HOST`: BYOS bind host (default `127.0.0.1`)
- `E1001_PORT`: BYOS port (default `8765`)
- `E1001_PUBLIC_BASE`: reachable base URL for E1001 `/screen.png` fetch (default `http://127.0.0.1:8765`)
- `E1001_ALLOWED_MACS`: comma-separated allowed device MAC addresses (required for `/api/setup`, e.g. `AA:BB:CC:DD:EE:FF`)
- `AGENTBUS_LOCALE`: `en` (default) or `zh`
