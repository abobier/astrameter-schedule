"""Configuration schema, persistence, and schedule slot resolution."""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

VALID_ACTIONS = frozenset({"charge", "discharge", "idle", "auto"})
VALID_OFF_SEASON_ACTIONS = frozenset({"auto", "idle", "charge", "discharge", "none"})
ALLOWED_FORCED_POWERS = (800, 2500)
ALLOWED_CHARGE_POWERS = ALLOWED_FORCED_POWERS
MAX_POWER_W = 10000.0
MAX_RULES = 100

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "sync_on_startup": True,
    "active_months": [11, 12, 1, 2, 3],
    "off_season_action": {
        "action": "auto",
        "power_w": 0,
    },
    "target": {
        "device_id": "all",
        "consumer_id": "all",
    },
    "rules": [
        {
            "id": "hc-nuit",
            "enabled": True,
            "time": "00:00",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "action": "charge",
            "power_w": 800,
            "label": "Off-peak night (charge)",
        },
        {
            "id": "hp-matin",
            "enabled": True,
            "time": "07:00",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "action": "auto",
            "power_w": 0,
            "label": "Peak morning (auto)",
        },
        {
            "id": "hc-jour",
            "enabled": True,
            "time": "11:00",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "action": "charge",
            "power_w": 800,
            "label": "Off-peak day (charge)",
        },
        {
            "id": "hp-soir",
            "enabled": True,
            "time": "17:00",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "action": "auto",
            "power_w": 0,
            "label": "Peak evening (auto)",
        },
        {
            "id": "hc-veille",
            "enabled": True,
            "time": "22:00",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "action": "idle",
            "power_w": 0,
            "label": "Off-peak evening (idle 0 W)",
        },
    ],
}


@dataclass(frozen=True)
class ResolvedSlot:
    """Represents the active control action resolved for a timestamp."""

    slot_key: str
    action: str
    power_w: int
    label: str
    source: str  # "rule" or "offseason"


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return value


def _require_int(value: Any, field: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{field} must be an integer")
    ival = int(value)
    if ival < low or ival > high:
        raise ValueError(f"{field} must be between {low} and {high}")
    return ival


def _require_power(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    num = float(value)
    if num < 0 or num > MAX_POWER_W:
        raise ValueError(f"{field} must be between 0 and {int(MAX_POWER_W)}")
    return int(round(num))


def _require_forced_power(value: Any, field: str, action: str) -> int:
    power = _require_power(value, field)
    if power not in ALLOWED_FORCED_POWERS:
        raise ValueError(f"{field} must be 800 or 2500 W for forced {action}")
    return power


def validate_config(data: Any) -> dict[str, Any]:
    """Validate and normalize a schedule configuration dictionary."""
    if not isinstance(data, dict):
        raise ValueError("Configuration must be a JSON object")

    enabled = _require_bool(data.get("enabled", True), "enabled")
    sync_on_startup = _require_bool(
        data.get("sync_on_startup", True), "sync_on_startup"
    )

    raw_months = data.get("active_months", DEFAULT_CONFIG["active_months"])
    if not isinstance(raw_months, list):
        raise ValueError("active_months must be a list of integers (1..12)")
    months_set: set[int] = set()
    for m in raw_months:
        months_set.add(_require_int(m, "active_months[]", 1, 12))
    active_months = sorted(months_set)

    raw_off = data.get("off_season_action", DEFAULT_CONFIG["off_season_action"])
    if not isinstance(raw_off, dict):
        raise ValueError("off_season_action must be an object")
    off_action = str(raw_off.get("action", "auto")).strip().lower()
    if off_action not in VALID_OFF_SEASON_ACTIONS:
        raise ValueError(
            f"off_season_action.action must be one of {sorted(VALID_OFF_SEASON_ACTIONS)}"
        )
    if off_action in ("charge", "discharge"):
        off_power = _require_forced_power(
            raw_off.get("power_w", 800), "off_season_action.power_w", off_action
        )
    else:
        off_power = _require_power(
            raw_off.get("power_w", 0), "off_season_action.power_w"
        )
        if off_action in ("auto", "idle", "none"):
            off_power = 0

    raw_target = data.get("target", DEFAULT_CONFIG["target"])
    if not isinstance(raw_target, dict):
        raise ValueError("target must be an object")
    device_id = str(raw_target.get("device_id", "all")).strip() or "all"
    consumer_id = str(raw_target.get("consumer_id", "all")).strip() or "all"

    raw_rules = data.get("rules", [])
    if not isinstance(raw_rules, list):
        raise ValueError("rules must be a list")
    if len(raw_rules) > MAX_RULES:
        raise ValueError(f"rules cannot exceed {MAX_RULES} entries")

    rules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise ValueError(f"rules[{idx}] must be an object")

        rule_id = str(item.get("id") or f"rule-{idx + 1}").strip()
        if not rule_id:
            rule_id = f"rule-{idx + 1}"
        base_id = rule_id
        suffix = 2
        while rule_id in seen_ids:
            rule_id = f"{base_id}-{suffix}"
            suffix += 1
        seen_ids.add(rule_id)

        rule_enabled = _require_bool(item.get("enabled", True), f"rules[{idx}].enabled")
        time_str = str(item.get("time", "")).strip()
        if not TIME_RE.match(time_str):
            raise ValueError(f"rules[{idx}].time must match HH:MM (00:00..23:59)")

        raw_days = item.get("days", [0, 1, 2, 3, 4, 5, 6])
        if not isinstance(raw_days, list) or not raw_days:
            raise ValueError(f"rules[{idx}].days must be a non-empty list (0..6)")
        days = sorted({_require_int(d, f"rules[{idx}].days[]", 0, 6) for d in raw_days})

        action = str(item.get("action", "")).strip().lower()
        if action not in VALID_ACTIONS:
            raise ValueError(
                f"rules[{idx}].action must be one of {sorted(VALID_ACTIONS)}"
            )

        if action in ("charge", "discharge"):
            power_w = _require_forced_power(
                item.get("power_w", 800), f"rules[{idx}].power_w", action
            )
        else:
            power_w = _require_power(item.get("power_w", 0), f"rules[{idx}].power_w")
            if action in ("auto", "idle"):
                power_w = 0

        label = str(item.get("label", "")).strip()[:80]
        rules.append(
            {
                "id": rule_id,
                "enabled": rule_enabled,
                "time": time_str,
                "days": days,
                "action": action,
                "power_w": power_w,
                "label": label,
            }
        )

    rules.sort(key=lambda r: (r["time"], r["id"]))

    return {
        "enabled": enabled,
        "sync_on_startup": sync_on_startup,
        "active_months": active_months,
        "off_season_action": {
            "action": off_action,
            "power_w": off_power,
        },
        "target": {
            "device_id": device_id,
            "consumer_id": consumer_id,
        },
        "rules": rules,
    }


def load_config(path: Path) -> dict[str, Any]:
    """Load configuration from JSON file, creating default file if missing."""
    if not path.exists():
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        save_config(path, cfg)
        return cfg

    raw = json.loads(path.read_text(encoding="utf-8"))
    return validate_config(raw)


def save_config(path: Path, config: dict[str, Any]) -> None:
    """Atomically write validated configuration to disk."""
    validated = validate_config(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(validated, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _parse_hhmm(time_str: str) -> time:
    hh, mm = time_str.split(":", 1)
    return time(hour=int(hh), minute=int(mm))


def _make_dt(day_dt: datetime, hhmm: time) -> datetime:
    naive = datetime.combine(day_dt.date(), hhmm)
    if day_dt.tzinfo is not None:
        return naive.replace(tzinfo=day_dt.tzinfo)
    return naive


def resolve_active_slot(config: dict[str, Any], now: datetime) -> ResolvedSlot | None:
    """Resolve the currently active slot at timestamp ``now``."""
    active_months: list[int] = config.get("active_months", [])
    if now.month not in active_months:
        off = config.get("off_season_action", {})
        action = off.get("action", "auto")
        if action == "none":
            return None
        return ResolvedSlot(
            slot_key="offseason",
            action=action,
            power_w=int(off.get("power_w", 0)),
            label="Off-season",
            source="offseason",
        )

    enabled_rules = [r for r in config.get("rules", []) if r.get("enabled", True)]
    if not enabled_rules:
        return None

    best_trigger: datetime | None = None
    best_rule: dict[str, Any] | None = None

    for day_offset in range(0, 8):
        candidate_day = now - timedelta(days=day_offset)
        weekday = candidate_day.weekday()
        for rule in enabled_rules:
            if weekday not in rule["days"]:
                continue
            trigger_dt = _make_dt(candidate_day, _parse_hhmm(rule["time"]))
            if trigger_dt <= now:
                if best_trigger is None or trigger_dt > best_trigger or (
                    trigger_dt == best_trigger
                    and rule["id"] > (best_rule["id"] if best_rule else "")
                ):
                    best_trigger = trigger_dt
                    best_rule = rule

    if best_trigger is None or best_rule is None:
        return None

    slot_key = f"{best_trigger.date().isoformat()}|{best_rule['id']}|{best_rule['time']}"
    label = best_rule.get("label") or f"{best_rule['action']} {best_rule['time']}"
    return ResolvedSlot(
        slot_key=slot_key,
        action=best_rule["action"],
        power_w=int(best_rule["power_w"]),
        label=label,
        source="rule",
    )


def _next_month_start(dt: datetime) -> datetime:
    year = dt.year
    month = dt.month + 1
    if month == 13:
        year += 1
        month = 1
    naive = datetime(year, month, 1, 0, 0, 0)
    return naive.replace(tzinfo=dt.tzinfo) if dt.tzinfo is not None else naive


def compute_next_transition(
    config: dict[str, Any], now: datetime
) -> dict[str, Any] | None:
    """Find the next scheduled transition after ``now`` (scanning up to 370 days)."""
    if not config.get("enabled", True):
        return None

    active_months = set(config.get("active_months", []))
    enabled_rules = [r for r in config.get("rules", []) if r.get("enabled", True)]
    off = config.get("off_season_action", {})
    off_action = off.get("action", "auto")

    candidates: list[tuple[datetime, str, int, str]] = []

    if now.month in active_months:
        # Next rule triggers within the next 8 days (only while still in an active month).
        for day_offset in range(0, 9):
            candidate_day = now + timedelta(days=day_offset)
            if candidate_day.month not in active_months:
                continue
            weekday = candidate_day.weekday()
            for rule in enabled_rules:
                if weekday not in rule["days"]:
                    continue
                trigger_dt = _make_dt(candidate_day, _parse_hhmm(rule["time"]))
                if trigger_dt > now:
                    label = rule.get("label") or rule["time"]
                    candidates.append(
                        (trigger_dt, rule["action"], int(rule["power_w"]), label)
                    )

        # Also consider entering off-season on the 1st of the next inactive month at 00:00.
        if off_action != "none" and len(active_months) < 12:
            probe = _next_month_start(now)
            for _ in range(12):
                if probe.month not in active_months:
                    candidates.append(
                        (probe, off_action, int(off.get("power_w", 0)), "Entering off-season")
                    )
                    break
                probe = _next_month_start(probe)
    else:
        # Currently off-season: find first active month's 1st day (and its earliest rule on or after 00:00).
        if active_months:
            probe = _next_month_start(now)
            for _ in range(12):
                if probe.month in active_months:
                    # Find earliest enabled rule within 7 days of season start
                    for day_offset in range(0, 8):
                        day = probe + timedelta(days=day_offset)
                        if day.month not in active_months:
                            break
                        weekday = day.weekday()
                        for rule in enabled_rules:
                            if weekday in rule["days"]:
                                t_dt = _make_dt(day, _parse_hhmm(rule["time"]))
                                label = rule.get("label") or rule["time"]
                                candidates.append(
                                    (t_dt, rule["action"], int(rule["power_w"]), label)
                                )
                    break
                probe = _next_month_start(probe)

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0])
    next_dt, action, power_w, label = candidates[0]
    return {
        "iso": next_dt.isoformat(),
        "display": next_dt.strftime("%d/%m %H:%M"),
        "action": action,
        "power_w": power_w,
        "label": label,
    }
