"""Background scheduler service coordinating seasonal and daily transitions."""

from __future__ import annotations

import copy
import logging
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.client import AstraMeterClient
from app.models import (
    ALLOWED_FORCED_POWERS,
    VALID_ACTIONS,
    compute_next_transition,
    load_config,
    resolve_active_slot,
    save_config,
    validate_config,
)

LOGGER = logging.getLogger("astrameter-schedule")
MAX_HISTORY = 50


class SchedulerService:
    """Thread-safe scheduler evaluating slots periodically and triggering on transitions."""

    def __init__(
        self,
        config_path: Path,
        client: AstraMeterClient,
        poll_interval_s: float = 15.0,
        startup_delay_s: float = 5.0,
        tz_name: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.config_path = config_path
        self.client = client
        self.poll_interval_s = max(1.0, float(poll_interval_s))
        self.startup_delay_s = max(0.0, float(startup_delay_s))
        self.tz_name = tz_name
        self._now_fn = now_fn

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._config: dict[str, Any] = load_config(self.config_path)
        self._startup_done = False
        self._last_applied_key: str | None = None
        self._last_applied_at: str | None = None
        self._last_error: str | None = None
        self._history: deque[dict[str, Any]] = deque(maxlen=MAX_HISTORY)

    def now(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        if self.tz_name:
            try:
                return datetime.now(ZoneInfo(self.tz_name))
            except Exception:
                LOGGER.warning("Invalid timezone %r, falling back to system timezone", self.tz_name)
        return datetime.now().astimezone()

    def _record_history(
        self,
        *,
        trigger: str,
        action: str,
        power_w: int,
        label: str,
        result: dict[str, Any],
        when: datetime,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": when.isoformat(),
            "display_time": when.strftime("%d/%m %H:%M:%S"),
            "trigger": trigger,
            "action": action,
            "power_w": power_w,
            "label": label,
            "ok": bool(result.get("ok", False)),
            "applied_count": int(result.get("applied_count", 0)),
            "errors": list(result.get("errors", [])),
            "attempts": 1,
        }
        if not entry["ok"] and self._history:
            prev = self._history[0]
            if (
                not prev["ok"]
                and prev["trigger"] == trigger
                and prev["action"] == action
                and prev["power_w"] == power_w
                and prev["label"] == label
                and prev["errors"] == entry["errors"]
            ):
                prev["timestamp"] = entry["timestamp"]
                prev["display_time"] = entry["display_time"]
                prev["attempts"] = int(prev.get("attempts", 1)) + 1
                return prev
        if (
            entry["ok"]
            and trigger == "startup_sync"
            and self._history
            and self._history[0]["trigger"] == "startup_sync"
            and not self._history[0]["ok"]
        ):
            self._history.popleft()
        self._history.appendleft(entry)
        return entry

    def _apply_and_log(
        self,
        *,
        target: dict[str, str],
        action: str,
        power_w: int,
        label: str,
        trigger: str,
        when: datetime,
        slot_key: str | None = None,
    ) -> dict[str, Any]:
        try:
            result = self.client.apply_action(target, action, power_w)
        except Exception as exc:
            result = {
                "ok": False,
                "applied_count": 0,
                "targets": [],
                "errors": [str(exc)],
            }

        with self._lock:
            if result.get("ok"):
                self._last_error = None
                self._last_applied_at = when.isoformat()
                if slot_key is not None:
                    self._last_applied_key = slot_key
            else:
                self._last_error = "; ".join(result.get("errors", [])) or "Unknown error"
            entry = self._record_history(
                trigger=trigger,
                action=action,
                power_w=power_w,
                label=label,
                result=result,
                when=when,
            )
        return {"result": result, "history_entry": entry}

    def tick(self) -> dict[str, Any] | None:
        """Evaluate current slot and apply only on transition (or pending startup sync)."""
        when = self.now()
        with self._lock:
            config = copy.deepcopy(self._config)
            startup_done = self._startup_done
            last_key = self._last_applied_key
            last_error = self._last_error

        if not config.get("enabled", True):
            return None

        slot = resolve_active_slot(config, when)
        if slot is None:
            with self._lock:
                self._startup_done = True
            return None

        if not startup_done:
            if not config.get("sync_on_startup", True):
                with self._lock:
                    self._last_applied_key = slot.slot_key
                    self._startup_done = True
                LOGGER.info(
                    "Startup without forced sync: active slot %s (%s)",
                    slot.slot_key,
                    slot.action,
                )
                return None
            trigger = "startup_sync"
        else:
            if slot.slot_key == last_key:
                return None
            trigger = "schedule"

        log_fn = (
            LOGGER.debug
            if trigger == "startup_sync" and last_error is not None
            else LOGGER.info
        )
        log_fn(
            "Transition [%s] -> %s (%s W) [%s]",
            trigger,
            slot.action,
            slot.power_w,
            slot.label,
        )
        outcome = self._apply_and_log(
            target=config["target"],
            action=slot.action,
            power_w=slot.power_w,
            label=slot.label,
            trigger=trigger,
            when=when,
            slot_key=slot.slot_key,
        )
        with self._lock:
            if outcome["result"].get("ok"):
                self._startup_done = True
        return outcome

    def update_config(self, new_data: dict[str, Any]) -> dict[str, Any]:
        """Validate, save, and reload schedule configuration."""
        validated = validate_config(new_data)
        save_config(self.config_path, validated)
        with self._lock:
            was_enabled = self._config.get("enabled", True)
            self._config = validated
            # If re-enabled, allow next tick or user sync to re-evaluate cleanly
            if not was_enabled and validated.get("enabled", True):
                self._last_applied_key = None
        return copy.deepcopy(validated)

    def sync_now(self, trigger: str = "manual_sync") -> dict[str, Any]:
        """Immediately apply the currently active scheduled slot."""
        when = self.now()
        with self._lock:
            config = copy.deepcopy(self._config)
        slot = resolve_active_slot(config, when)
        if slot is None:
            return {
                "ok": False,
                "errors": ["No active slot to sync for this period"],
            }
        outcome = self._apply_and_log(
            target=config["target"],
            action=slot.action,
            power_w=slot.power_w,
            label=slot.label,
            trigger=trigger,
            when=when,
            slot_key=slot.slot_key,
        )
        with self._lock:
            if outcome["result"].get("ok"):
                self._startup_done = True
        return outcome["result"]

    def manual_override(self, action: str, power_w: float = 0) -> dict[str, Any]:
        """Apply an immediate manual override without overwriting last_applied_key."""
        norm_action = str(action).strip().lower()
        if norm_action not in VALID_ACTIONS:
            raise ValueError(f"Invalid action: {action}")
        if isinstance(power_w, bool) or not isinstance(power_w, (int, float)):
            raise ValueError("power_w must be a number")
        power_int = int(round(float(power_w)))
        if power_int < 0 or power_int > 10000:
            raise ValueError("power_w must be between 0 and 10000")
        if norm_action in ("auto", "idle"):
            power_int = 0
        elif (
            norm_action in ("charge", "discharge")
            and power_int not in ALLOWED_FORCED_POWERS
        ):
            raise ValueError(
                f"For forced {norm_action}, power must be 800 W or 2500 W"
            )

        when = self.now()
        with self._lock:
            target = copy.deepcopy(self._config["target"])

        outcome = self._apply_and_log(
            target=target,
            action=norm_action,
            power_w=power_int,
            label=f"Manual override ({norm_action})",
            trigger="manual_override",
            when=when,
            slot_key=None,
        )
        return outcome["result"]

    def get_snapshot(self) -> dict[str, Any]:
        """Return full schedule state, runtime metadata, and live AstraMeter status."""
        when = self.now()
        with self._lock:
            config = copy.deepcopy(self._config)
            runtime = {
                "now": when.isoformat(),
                "now_display": when.strftime("%d/%m/%Y %H:%M:%S"),
                "timezone": str(when.tzinfo or "local"),
                "in_active_season": when.month in config.get("active_months", []),
                "startup_done": self._startup_done,
                "last_applied_key": self._last_applied_key,
                "last_applied_at": self._last_applied_at,
                "last_error": self._last_error,
                "history": list(self._history),
            }

        slot = resolve_active_slot(config, when)
        runtime["active_slot"] = (
            {
                "slot_key": slot.slot_key,
                "action": slot.action,
                "power_w": slot.power_w,
                "label": slot.label,
                "source": slot.source,
            }
            if slot is not None
            else None
        )
        runtime["next_transition"] = compute_next_transition(config, when)

        astrameter_info: dict[str, Any] = {
            "online": False,
            "error": None,
            "version": None,
            "consumers": [],
            "grid_total_w": None,
        }
        try:
            status = self.client.get_status()
            consumers = self.client.list_consumers(status)
            grid_total = None
            devices = status.get("devices", [])
            if devices:
                grid_total = devices[0].get("grid", {}).get("grid_total_w")
            version = status.get("service", {}).get("version")
            astrameter_info = {
                "online": True,
                "error": None,
                "version": version,
                "consumers": consumers,
                "grid_total_w": grid_total,
            }
        except Exception as exc:
            astrameter_info["error"] = str(exc)

        return {
            "config": config,
            "runtime": runtime,
            "astrameter": astrameter_info,
        }

    def _run_loop(self) -> None:
        LOGGER.info(
            "Scheduler started (interval %.1fs, startup_delay %.1fs, file %s)",
            self.poll_interval_s,
            self.startup_delay_s,
            self.config_path,
        )
        if self.startup_delay_s > 0:
            LOGGER.info(
                "Waiting %.1fs before initial startup sync...", self.startup_delay_s
            )
            if self._stop_event.wait(self.startup_delay_s):
                return
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                LOGGER.exception("Error in scheduler loop: %s", exc)
            self._stop_event.wait(self.poll_interval_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="astrameter-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
