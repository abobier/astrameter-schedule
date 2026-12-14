# AstraMeter Schedule

Companion overlay for **[tomquist/AstraMeter](https://github.com/tomquist/AstraMeter)** adding a **programmable time-of-use and seasonal scheduler** with a dedicated web UI (`/schedule`), natively integrated into AstraMeter's dashboard tab bar (`Schedule`), and a transparent reverse proxy to AstraMeter (`/`).

## How It Works

- **Transparent overlay**: `astrameter-schedule` listens by default on port `52501` (configurable via `LISTEN_PORT`), proxies all AstraMeter routes to `astrameter:52500`, and injects a native **`Schedule`** tab into AstraMeter's navigation bar without modifying the upstream image.
- **Single entry point**:
  - `/` (and `/config`, `/api/status`, etc.) → AstraMeter dashboard with the `Schedule` tab integrated in the top menu;
  - `/schedule` → scheduler web UI styled with AstraMeter's native light/dark theme;
  - `/api/schedule*` → scheduler JSON API.
- **Transition-only execution**: the scheduler only sends control commands on slot transitions (or on startup when `sync_on_startup` is enabled). Manual overrides from the dashboard remain active until the next scheduled transition.
- **Forced power presets**: both forced charge and forced discharge power are restricted to **`800 W`** or **`2500 W`**.
- **Built-in default profile (Winter Dual-Tariff Example)**:
  - Active months: **November through March** (`11, 12, 1, 2, 3`)
  - Off-season (April through October): automatically switches to **Auto mode**
  - Daily slots (Mon–Sun) during active months:
    - `00:00` → Forced charge **800 W**
    - `07:00` → **Auto mode**
    - `11:00` → Forced charge **800 W**
    - `17:00` → **Auto mode**
    - `22:00` → Idle **0 W**

## Docker Compose Deployment

Multi-architecture images (`linux/amd64`, `linux/arm64`) are published automatically to GitHub Container Registry:

```text
ghcr.io/abobier/astrameter-schedule:latest
```

1. Place your AstraMeter `config.ini` next to [docker-compose.yml](docker-compose.yml).
2. Start the stack directly from GHCR (or uncomment `build: .` in [docker-compose.yml](docker-compose.yml) to build locally):
   ```bash
   docker compose up -d
   ```
   `PUID` and `PGID` automatically set ownership on the `/data` bind mount at startup.
3. If using a reverse proxy (e.g. Nginx Proxy Manager on `astrameter.example.lan`), point it to:
   - **Forward Hostname / IP**: `astrameter-schedule` *(or your Docker host IP)*
   - **Forward Port**: `52501` *(or your configured `LISTEN_PORT`)*
   - **Websockets Support**: enabled

You can then access AstraMeter at `http://astrameter.example.lan` and the scheduler directly from the **Schedule** tab (`/schedule`).

> **Networking note when `astrameter` uses `network_mode: host`**: make sure `ASTRAMETER_URL` points to an address reachable from `astrameter-schedule` (or attach both containers to a shared Docker bridge network if `astrameter` uses `macvlan` + a shared proxy network).

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `PUID` | `10001` | UID applied to `/data` and the app process |
| `PGID` | `10001` | GID applied to `/data` and the app process |
| `ASTRAMETER_URL` | `http://astrameter:52500` | Upstream AstraMeter URL |
| `ASTRAMETER_HOST_HEADER` | `localhost:52500` | `Host` header sent on internal scheduler API calls |
| `SCHEDULE_FILE` | `/data/schedule.json` | Path to the persisted JSON schedule file |
| `LISTEN_HOST` | `0.0.0.0` | HTTP bind address |
| `LISTEN_PORT` | `52501` | HTTP listen port |
| `POLL_INTERVAL_S` | `15` | Scheduler evaluation interval in seconds |
| `STARTUP_DELAY_S` | `5` | Seconds to wait before the initial startup sync |
| `PROXY_ENABLED` | `true` | Enable transparent reverse proxy to AstraMeter |
| `TZ` | `Europe/Brussels` | Timezone used to evaluate daily slots |

## HTTP API

- `GET /api/schedule`: full snapshot (`config`, `runtime`, `astrameter`)
- `PUT /api/schedule`: validate and save schedule configuration
- `POST /api/schedule/sync`: immediately apply the currently active slot
- `POST /api/schedule/override`: immediate manual override (`{"action": "charge"|"discharge"|"idle"|"auto", "power_w": 800}`)
- `GET /api/schedule/health`: healthcheck (`{"status": "ok"}`)

## Tests

```bash
python3 -m py_compile app/*.py tests/*.py
python3 -m unittest discover -s tests -v
```
