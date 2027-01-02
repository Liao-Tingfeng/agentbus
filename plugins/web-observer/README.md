# Web Observer Plugin (`plugins/web-observer`)

Optional physically read-only local browser dashboard for `agentbus`.

Because `agentbus` core is strictly a headless Agent-Native task framework (MCP + CLI + SQLite guards + hooks), the browser UI lives here as an optional projection plugin alongside `plugins/eink-e1001/`, `plugins/ssh-bridge/`, and `plugins/t3-workflows/`.

## Security & Read-Only Guarantees
- **SQLite `mode=ro`**: Opens `BoardStore(read_only=True)` — the process cannot mutate the database even if a bug existed.
- **HTTP `GET`/`HEAD` only**: `POST`, `PUT`, `PATCH`, `DELETE`, and `OPTIONS` return `405 Method Not Allowed` (`Allow: GET, HEAD`).
- **Loopback-only by default**: Binds `127.0.0.1:8788` and refuses non-loopback hosts unless `--allow-remote` is explicitly passed.
- **Zero frontend build chain**: Single-file Python stdlib SSR + pure-DOM vanilla JS (`textContent` / `createElementNS` only, zero `innerHTML`, zero `<form>`/`<input>`, CSP `form-action 'none'`).
- **Live updates**: Combines in-process `EventBus` wakeups with O(1) SQLite event-fingerprint SSE (`/api/events`) and `304 Not Modified` caching.

## Usage

```bash
# Default (~/.agentbus on http://127.0.0.1:8788, English UI)
python3 plugins/web-observer/server.py

# Custom data directory, port, and Chinese UI
python3 plugins/web-observer/server.py --base-dir ~/.agentbus --port 8788 --locale zh
```

## CLI Flags & Environment Variables

| Flag | Environment Variable | Default | Description |
|---|---|---|---|
| `--base-dir` | `AGENTBUS_DIR` | `~/.agentbus` | `agentbus` data directory |
| `--host` | `AGENTBUS_OBSERVER_HOST` | `127.0.0.1` | Bind host (loopback enforced unless `--allow-remote`) |
| `--port` | `AGENTBUS_OBSERVER_PORT` | `8788` | HTTP listen port |
| `--locale` | `AGENTBUS_LOCALE` | `en` | UI language (`en` or `zh`) |
| `--allow-remote` | — | `false` | Explicitly allow non-loopback binding |
