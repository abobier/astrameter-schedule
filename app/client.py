"""HTTP client for talking to upstream AstraMeter."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class AstraMeterClient:
    """Thin stdlib HTTP client for AstraMeter's status and consumer control API."""

    def __init__(
        self,
        base_url: str,
        host_header: str = "localhost:52500",
        timeout_s: float = 5.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.host_header = host_header
        self.timeout_s = timeout_s

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.host_header:
            headers["Host"] = self.host_header
        if extra:
            headers.update(extra)
        return headers

    def get_status(self) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base_url}/api/status",
            headers=self._headers(),
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def post_consumer_control(
        self, device_id: str, consumer_id: str, field: str, value: Any
    ) -> dict[str, Any]:
        payload = json.dumps(
            {
                "device_id": device_id,
                "consumer_id": consumer_id,
                "field": field,
                "value": value,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/control/consumer",
            data=payload,
            headers=self._headers({"Content-Type": "application/json"}),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code}: {body}") from exc

    @staticmethod
    def list_consumers(status: dict[str, Any]) -> list[dict[str, Any]]:
        consumers: list[dict[str, Any]] = []
        for device in status.get("devices", []):
            device_id = str(device.get("device_id", ""))
            kind = str(device.get("kind", ""))
            for consumer in device.get("consumers", []):
                consumers.append(
                    {
                        "device_id": device_id,
                        "device_kind": kind,
                        "consumer_id": str(consumer.get("consumer_id", "")),
                        "device_type": str(consumer.get("device_type", "")),
                        "last_ip": str(consumer.get("last_ip", "")),
                        "phase": str(consumer.get("phase", "")),
                        "mode": str(consumer.get("mode", "")),
                        "active": bool(consumer.get("active", True)),
                        "manual_enabled": bool(consumer.get("manual_enabled", False)),
                        "manual_target_w": float(consumer.get("manual_target_w", 0.0)),
                        "reported_power_w": float(consumer.get("reported_power_w", 0.0)),
                        "last_instructed_power_w": float(
                            consumer.get("last_instructed_power_w", 0.0)
                        ),
                        "expired": bool(consumer.get("expired", False)),
                    }
                )
        return consumers

    def apply_action(
        self, target: dict[str, str], action: str, power_w: float
    ) -> dict[str, Any]:
        """Discover matching consumers and apply the requested mode/power."""
        status = self.get_status()
        all_consumers = self.list_consumers(status)

        want_device = target.get("device_id", "all") or "all"
        want_consumer = target.get("consumer_id", "all") or "all"

        matched = [
            c
            for c in all_consumers
            if (want_device == "all" or c["device_id"] == want_device)
            and (want_consumer == "all" or c["consumer_id"] == want_consumer)
        ]

        # Prefer online (non-expired) consumers if available, otherwise fall back to matched
        active_matched = [c for c in matched if not c.get("expired", False)]
        selected = active_matched or matched

        if not selected:
            return {
                "ok": False,
                "applied_count": 0,
                "targets": [],
                "errors": ["Aucune batterie détectée dans AstraMeter pour cette cible"],
            }

        targets_applied: list[dict[str, str]] = []
        errors: list[str] = []

        for consumer in selected:
            did = consumer["device_id"]
            cid = consumer["consumer_id"]
            try:
                if action == "auto":
                    self.post_consumer_control(did, cid, "auto_target", True)
                elif action == "idle":
                    self.post_consumer_control(did, cid, "auto_target", False)
                    self.post_consumer_control(did, cid, "manual_target", 0)
                elif action == "charge":
                    self.post_consumer_control(did, cid, "auto_target", False)
                    self.post_consumer_control(
                        did, cid, "manual_target", -abs(float(power_w))
                    )
                elif action == "discharge":
                    self.post_consumer_control(did, cid, "auto_target", False)
                    self.post_consumer_control(
                        did, cid, "manual_target", abs(float(power_w))
                    )
                else:
                    raise ValueError(f"Action inconnue: {action}")
                targets_applied.append({"device_id": did, "consumer_id": cid})
            except Exception as exc:
                errors.append(f"{did}/{cid}: {exc}")

        return {
            "ok": len(errors) == 0 and len(targets_applied) > 0,
            "applied_count": len(targets_applied),
            "targets": targets_applied,
            "errors": errors,
        }
