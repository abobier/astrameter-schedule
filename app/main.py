"""Entrypoint for AstraMeter Schedule."""

from __future__ import annotations

import logging
import os
import signal
import sys
from pathlib import Path

from app.client import AstraMeterClient
from app.scheduler import SchedulerService
from app.server import create_server

DEFAULT_LISTEN_PORT = 52501
DEFAULT_STARTUP_DELAY_S = 5.0


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def main() -> int:
    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    logger = logging.getLogger("astrameter-schedule")

    upstream_url = os.environ.get("ASTRAMETER_URL", "http://astrameter:52500")
    host_header = os.environ.get("ASTRAMETER_HOST_HEADER", "localhost:52500")
    schedule_file = Path(os.environ.get("SCHEDULE_FILE", "/data/schedule.json"))
    listen_host = os.environ.get("LISTEN_HOST", "0.0.0.0")
    listen_port = int(os.environ.get("LISTEN_PORT", str(DEFAULT_LISTEN_PORT)))
    poll_interval_s = float(os.environ.get("POLL_INTERVAL_S", "15"))
    startup_delay_s = max(
        0.0, float(os.environ.get("STARTUP_DELAY_S", str(DEFAULT_STARTUP_DELAY_S)))
    )
    proxy_enabled = _env_bool("PROXY_ENABLED", True)
    tz_name = os.environ.get("TZ", "Europe/Brussels")

    client = AstraMeterClient(base_url=upstream_url, host_header=host_header)
    scheduler = SchedulerService(
        config_path=schedule_file,
        client=client,
        poll_interval_s=poll_interval_s,
        startup_delay_s=startup_delay_s,
        tz_name=tz_name,
    )
    server = create_server(
        listen_host,
        listen_port,
        scheduler=scheduler,
        upstream_url=upstream_url,
        proxy_enabled=proxy_enabled,
    )

    def _shutdown(signum: int, _frame: object) -> None:
        logger.info("Received signal %s, shutting down...", signum)
        scheduler.stop()
        server.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    scheduler.start()
    logger.info(
        "Web UI ready at http://%s:%s/schedule (proxy=%s -> %s)",
        listen_host,
        listen_port,
        proxy_enabled,
        upstream_url,
    )
    try:
        server.serve_forever()
    finally:
        scheduler.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
