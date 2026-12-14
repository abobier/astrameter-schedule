"""Unit and integration tests for astrameter-schedule."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.client import AstraMeterClient
from app.entrypoint import parse_id
from app.main import DEFAULT_LISTEN_PORT, DEFAULT_STARTUP_DELAY_S
from app.models import (
    DEFAULT_CONFIG,
    compute_next_transition,
    load_config,
    resolve_active_slot,
    save_config,
    validate_config,
)
from app.scheduler import SchedulerService
from app.server import create_server

TZ = ZoneInfo("Europe/Brussels")


class MockAstraMeterState:
    def __init__(self, *, with_consumer: bool = True) -> None:
        self.lock = threading.Lock()
        self.with_consumer = with_consumer
        self.auto_target = True
        self.manual_target_w = 0.0
        self.calls: list[dict[str, Any]] = []
        self.rev = 1

    def status_payload(self) -> dict[str, Any]:
        with self.lock:
            consumers = []
            if self.with_consumer:
                consumers.append(
                    {
                        "consumer_id": "aabbccddeeff",
                        "device_type": "VNSE3-0",
                        "last_ip": "192.0.2.21",
                        "phase": "C",
                        "mode": "auto" if self.auto_target else "manual",
                        "active": True,
                        "manual_enabled": not self.auto_target,
                        "manual_target_w": self.manual_target_w,
                        "reported_power_w": 0.0,
                        "last_instructed_power_w": (
                            self.manual_target_w if not self.auto_target else 30.0
                        ),
                        "expired": False,
                    }
                )
            return {
                "schema_version": 1,
                "rev": self.rev,
                "service": {"version": "2.5.0"},
                "devices": [
                    {
                        "kind": "ct002",
                        "device_id": "device-1",
                        "grid": {"grid_total_w": 500.0},
                        "consumers": consumers,
                    }
                ],
            }

    def apply_control(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.calls.append(body)
            self.rev += 1
            field = body["field"]
            value = body["value"]
            if field == "auto_target":
                self.auto_target = bool(value)
            elif field == "manual_target":
                self.manual_target_w = float(value)
            return {"applied": True, "rev": self.rev}


class MockAstraMeterHandler(BaseHTTPRequestHandler):
    def __init__(self, *args: Any, state: MockAstraMeterState, **kwargs: Any) -> None:
        self.state = state
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/":
            html = b"<!doctype html><html><body><h1>AstraMeter</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/api/status":
            body = json.dumps(self.state.status_payload()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        if self.path == "/api/control/consumer":
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            res = self.state.apply_control(body)
            raw = json.dumps(res).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()


class ModelsTests(unittest.TestCase):
    def test_validate_default_config_and_atomic_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "sub" / "schedule.json"
            loaded = load_config(cfg_path)
            self.assertTrue(cfg_path.exists())
            self.assertEqual(loaded["active_months"], [11, 12, 1, 2, 3])
            self.assertEqual(len(loaded["rules"]), 5)

            modified = copy.deepcopy(loaded)
            modified["rules"][0]["power_w"] = 2500
            save_config(cfg_path, modified)
            reloaded = load_config(cfg_path)
            self.assertEqual(reloaded["rules"][0]["power_w"], 2500)

    def test_validation_rejects_bad_inputs(self) -> None:
        bad_cases = [
            {**DEFAULT_CONFIG, "enabled": "yes"},
            {**DEFAULT_CONFIG, "active_months": [0]},
            {**DEFAULT_CONFIG, "active_months": [True]},
            {
                **DEFAULT_CONFIG,
                "rules": [
                    {
                        "id": "x",
                        "enabled": True,
                        "time": "25:00",
                        "days": [0],
                        "action": "charge",
                        "power_w": 800,
                    }
                ],
            },
            {
                **DEFAULT_CONFIG,
                "rules": [
                    {
                        "id": "x",
                        "enabled": True,
                        "time": "00:00",
                        "days": [0],
                        "action": "charge",
                        "power_w": True,
                    }
                ],
            },
            {
                **DEFAULT_CONFIG,
                "rules": [
                    {
                        "id": "x",
                        "enabled": True,
                        "time": "00:00",
                        "days": [0],
                        "action": "charge",
                        "power_w": 99999,
                    }
                ],
            },
            {
                **DEFAULT_CONFIG,
                "rules": [
                    {
                        "id": "x",
                        "enabled": True,
                        "time": "00:00",
                        "days": [0],
                        "action": "charge",
                        "power_w": 1200,
                    }
                ],
            },
            {
                **DEFAULT_CONFIG,
                "off_season_action": {"action": "charge", "power_w": 500},
            },
            {
                **DEFAULT_CONFIG,
                "rules": [
                    {
                        "id": "x",
                        "enabled": True,
                        "time": "00:00",
                        "days": [0],
                        "action": "discharge",
                        "power_w": 1200,
                    }
                ],
            },
            {
                **DEFAULT_CONFIG,
                "off_season_action": {"action": "discharge", "power_w": 500},
            },
        ]
        for case in bad_cases:
            with self.assertRaises(ValueError):
                validate_config(case)

        # Valid 800/2500 W discharge rules pass validation
        for valid_w in (800, 2500):
            valid_cfg = validate_config(
                {
                    **DEFAULT_CONFIG,
                    "rules": [
                        {
                            "id": "d",
                            "enabled": True,
                            "time": "18:00",
                            "days": [0],
                            "action": "discharge",
                            "power_w": valid_w,
                        }
                    ],
                }
            )
            self.assertEqual(valid_cfg["rules"][0]["power_w"], valid_w)

    def test_winter_dual_tariff_slots_and_seasons(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)

        checks = [
            (datetime(2026, 12, 13, 0, 0, tzinfo=TZ), "charge", 800, "rule"),
            (datetime(2026, 12, 13, 6, 59, tzinfo=TZ), "charge", 800, "rule"),
            (datetime(2026, 12, 13, 7, 0, tzinfo=TZ), "auto", 0, "rule"),
            (datetime(2026, 12, 13, 10, 59, tzinfo=TZ), "auto", 0, "rule"),
            (datetime(2026, 12, 13, 11, 0, tzinfo=TZ), "charge", 800, "rule"),
            (datetime(2026, 12, 13, 16, 59, tzinfo=TZ), "charge", 800, "rule"),
            (datetime(2026, 12, 13, 17, 0, tzinfo=TZ), "auto", 0, "rule"),
            (datetime(2026, 12, 13, 21, 59, tzinfo=TZ), "auto", 0, "rule"),
            (datetime(2026, 12, 13, 22, 0, tzinfo=TZ), "idle", 0, "rule"),
            (datetime(2026, 12, 13, 23, 45, tzinfo=TZ), "idle", 0, "rule"),
            # Transition to summer (April 1st 00:00 -> off-season auto)
            (datetime(2026, 3, 31, 22, 30, tzinfo=TZ), "idle", 0, "rule"),
            (datetime(2026, 4, 1, 0, 0, tzinfo=TZ), "auto", 0, "offseason"),
            (datetime(2026, 7, 15, 12, 0, tzinfo=TZ), "auto", 0, "offseason"),
            # Return to winter (November 1st 00:00 -> charge 800 W)
            (datetime(2026, 11, 1, 0, 0, tzinfo=TZ), "charge", 800, "rule"),
        ]
        for dt, expected_action, expected_power, expected_source in checks:
            slot = resolve_active_slot(cfg, dt)
            self.assertIsNotNone(slot, f"Missing slot for {dt}")
            assert slot is not None
            self.assertEqual(slot.action, expected_action, f"Wrong action at {dt}")
            self.assertEqual(slot.power_w, expected_power, f"Wrong power at {dt}")
            self.assertEqual(slot.source, expected_source, f"Wrong source at {dt}")

    def test_weekday_filtering_and_wraparound(self) -> None:
        cfg = validate_config(
            {
                "enabled": True,
                "sync_on_startup": True,
                "active_months": [12],
                "off_season_action": {"action": "auto", "power_w": 0},
                "target": {"device_id": "all", "consumer_id": "all"},
                "rules": [
                    {
                        "id": "fri-night",
                        "enabled": True,
                        "time": "23:00",
                        "days": [4],  # Friday
                        "action": "charge",
                        "power_w": 2500,
                        "label": "Friday night",
                    },
                    {
                        "id": "mon-morning",
                        "enabled": True,
                        "time": "07:00",
                        "days": [0],  # Monday
                        "action": "auto",
                        "power_w": 0,
                        "label": "Monday morning",
                    },
                ],
            }
        )
        # Saturday 02:00 should still resolve Friday 23:00 rule
        sat = datetime(2026, 12, 12, 2, 0, tzinfo=TZ)
        slot = resolve_active_slot(cfg, sat)
        self.assertIsNotNone(slot)
        assert slot is not None
        self.assertEqual(slot.action, "charge")
        self.assertEqual(slot.power_w, 2500)

    def test_next_transition_across_season_boundary(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        # March 31st 22:30 -> next transition is April 1st 00:00 off-season auto
        nxt = compute_next_transition(cfg, datetime(2026, 3, 31, 22, 30, tzinfo=TZ))
        self.assertIsNotNone(nxt)
        assert nxt is not None
        self.assertEqual(nxt["display"], "01/04 00:00")
        self.assertEqual(nxt["action"], "auto")

        # Summer July 15 -> next transition is November 1st 00:00 charge
        nxt_summer = compute_next_transition(
            cfg, datetime(2026, 7, 15, 14, 0, tzinfo=TZ)
        )
        self.assertIsNotNone(nxt_summer)
        assert nxt_summer is not None
        self.assertEqual(nxt_summer["display"], "01/11 00:00")
        self.assertEqual(nxt_summer["action"], "charge")


class SchedulerAndHttpIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp_dir.name) / "schedule.json"

        self.mock_state = MockAstraMeterState(with_consumer=True)
        mock_handler = partial(MockAstraMeterHandler, state=self.mock_state)
        self.mock_server = ThreadingHTTPServer(("127.0.0.1", 0), mock_handler)
        self.mock_port = self.mock_server.server_address[1]
        self.mock_thread = threading.Thread(
            target=self.mock_server.serve_forever, daemon=True
        )
        self.mock_thread.start()

        self.current_now = datetime(2026, 12, 13, 22, 30, tzinfo=TZ)
        self.client = AstraMeterClient(
            f"http://127.0.0.1:{self.mock_port}",
            host_header=f"127.0.0.1:{self.mock_port}",
        )
        self.scheduler = SchedulerService(
            config_path=self.cfg_path,
            client=self.client,
            poll_interval_s=60.0,
            tz_name="Europe/Brussels",
            now_fn=lambda: self.current_now,
        )
        self.app_server = create_server(
            "127.0.0.1",
            0,
            scheduler=self.scheduler,
            upstream_url=f"http://127.0.0.1:{self.mock_port}",
            proxy_enabled=True,
        )
        self.app_port = self.app_server.server_address[1]
        self.app_thread = threading.Thread(
            target=self.app_server.serve_forever, daemon=True
        )
        self.app_thread.start()

    def tearDown(self) -> None:
        self.scheduler.stop()
        self.app_server.shutdown()
        self.app_server.server_close()
        self.mock_server.shutdown()
        self.mock_server.server_close()
        self.tmp_dir.cleanup()

    def _req(
        self, path: str, method: str = "GET", body: dict[str, Any] | None = None
    ) -> tuple[int, str, bytes]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.app_port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as err:
            try:
                return err.code, err.headers.get("Content-Type", ""), err.read()
            finally:
                err.close()

    def test_transition_only_and_startup_retry(self) -> None:
        # Initially no consumer online: consecutive startup sync failures are deduplicated
        with self.mock_state.lock:
            self.mock_state.with_consumer = False
        first = self.scheduler.tick()
        self.assertIsNotNone(first)
        assert first is not None
        self.assertFalse(first["result"]["ok"])
        self.assertFalse(self.scheduler._startup_done)

        second_fail = self.scheduler.tick()
        self.assertIsNotNone(second_fail)
        assert second_fail is not None
        self.assertFalse(second_fail["result"]["ok"])
        self.assertFalse(self.scheduler._startup_done)

        snap_err = self.scheduler.get_snapshot()
        self.assertEqual(len(snap_err["runtime"]["history"]), 1)
        self.assertEqual(snap_err["runtime"]["history"][0]["attempts"], 2)
        self.assertFalse(snap_err["runtime"]["history"][0]["ok"])

        # Battery connects: next tick retries startup sync, succeeds, and replaces transient error
        with self.mock_state.lock:
            self.mock_state.with_consumer = True
        second = self.scheduler.tick()
        self.assertIsNotNone(second)
        assert second is not None
        self.assertTrue(second["result"]["ok"])
        self.assertTrue(self.scheduler._startup_done)
        self.assertFalse(self.mock_state.auto_target)
        self.assertEqual(self.mock_state.manual_target_w, 0.0)

        snap_ok = self.scheduler.get_snapshot()
        self.assertEqual(len(snap_ok["runtime"]["history"]), 1)
        self.assertTrue(snap_ok["runtime"]["history"][0]["ok"])
        self.assertEqual(snap_ok["runtime"]["history"][0]["trigger"], "startup_sync")
        self.assertEqual(snap_ok["runtime"]["history"][0]["attempts"], 1)

        # Repeated tick in same slot does NOT re-trigger (preserves manual edits)
        calls_before = len(self.mock_state.calls)
        self.assertIsNone(self.scheduler.tick())
        self.assertEqual(len(self.mock_state.calls), calls_before)

        # Advance to 00:00 -> triggers charge 800 W (-800.0)
        self.current_now = datetime(2026, 12, 14, 0, 0, tzinfo=TZ)
        midnight = self.scheduler.tick()
        self.assertIsNotNone(midnight)
        assert midnight is not None
        self.assertTrue(midnight["result"]["ok"])
        self.assertFalse(self.mock_state.auto_target)
        self.assertEqual(self.mock_state.manual_target_w, -800.0)

        # Advance to 07:00 -> triggers auto_target = True
        self.current_now = datetime(2026, 12, 14, 7, 0, tzinfo=TZ)
        morning = self.scheduler.tick()
        self.assertIsNotNone(morning)
        assert morning is not None
        self.assertTrue(morning["result"]["ok"])
        self.assertTrue(self.mock_state.auto_target)

    def test_http_ui_api_and_transparent_proxy(self) -> None:
        # 1) Schedule web UI uses AstraMeter chrome, theme, tabs, and 800/2500 W controls
        code, ctype, raw = self._req("/schedule")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        schedule_html = raw.decode("utf-8")
        self.assertIn("<h1>AstraMeter</h1>", schedule_html)
        self.assertIn('class="bar"', schedule_html)
        self.assertIn('<nav class="tabs">', schedule_html)
        for tab_href in (
            "/#/overview",
            "/#/batteries",
            "/#/sources",
            "/#/config",
            "/#/diagnostics",
        ):
            self.assertIn(tab_href, schedule_html)
        self.assertIn('href="/schedule" aria-current="page">Schedule</a>', schedule_html)
        self.assertIn("astrameter.theme", schedule_html)
        self.assertIn("quickOverride('charge', 800)", schedule_html)
        self.assertIn("quickOverride('charge', 2500)", schedule_html)
        self.assertIn('<option value="800"', schedule_html)
        self.assertIn('<option value="2500"', schedule_html)
        self.assertIn("Winter Dual-Tariff Example Preset", schedule_html)
        self.assertIn("Error (×", schedule_html)
        self.assertIn("stat-sub", schedule_html)
        self.assertIn("grid-template-columns: minmax(0, 1fr)", schedule_html)
        self.assertIn("@media (max-width: 768px)", schedule_html)
        self.assertIn("@media (max-width: 640px)", schedule_html)
        self.assertIn("rules-table", schedule_html)
        self.assertIn("history-table", schedule_html)
        self.assertNotIn("Wallonia", schedule_html)

        # 2) Proxied AstraMeter root injects native Schedule tab into nav.tabs
        code, ctype, raw = self._req("/")
        self.assertEqual(code, 200)
        html = raw.decode("utf-8")
        self.assertIn("<h1>AstraMeter</h1>", html)
        self.assertIn("data-astrameter-schedule-nav", html)
        self.assertIn("data-astrameter-schedule-style", html)
        self.assertIn("flex-wrap:wrap", html)
        self.assertIn("data-astrameter-schedule-tab", html)
        self.assertIn("nav.tabs", html)
        self.assertIn("/schedule", html)
        self.assertIn('"Schedule"', html)
        self.assertNotIn("position:fixed", html)

        # 3) Proxied /api/status works transparently
        code, _, raw = self._req("/api/status")
        self.assertEqual(code, 200)
        status_json = json.loads(raw.decode("utf-8"))
        self.assertEqual(status_json["devices"][0]["device_id"], "device-1")

        # 4) GET /api/schedule returns snapshot including service version
        code, _, raw = self._req("/api/schedule")
        self.assertEqual(code, 200)
        snap = json.loads(raw.decode("utf-8"))
        self.assertTrue(snap["astrameter"]["online"])
        self.assertEqual(snap["astrameter"]["version"], "2.5.0")
        self.assertEqual(len(snap["astrameter"]["consumers"]), 1)

        # 5) PUT /api/schedule updates config and rejects invalid payloads
        bad_code, _, _ = self._req("/api/schedule", method="PUT", body={"enabled": "no"})
        self.assertEqual(bad_code, 400)

        bad_power_cfg = copy.deepcopy(snap["config"])
        bad_power_cfg["rules"][0]["power_w"] = 1000
        bad_power_code, _, _ = self._req("/api/schedule", method="PUT", body=bad_power_cfg)
        self.assertEqual(bad_power_code, 400)

        bad_discharge_cfg = copy.deepcopy(snap["config"])
        bad_discharge_cfg["rules"][0]["action"] = "discharge"
        bad_discharge_cfg["rules"][0]["power_w"] = 1000
        bad_discharge_code, _, _ = self._req("/api/schedule", method="PUT", body=bad_discharge_cfg)
        self.assertEqual(bad_discharge_code, 400)

        new_cfg = copy.deepcopy(snap["config"])
        new_cfg["rules"][0]["power_w"] = 2500
        code, _, raw = self._req("/api/schedule", method="PUT", body=new_cfg)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["config"]["rules"][0]["power_w"], 2500)

        # 6) POST /api/schedule/override rejects non-800/2500 charge & discharge and applies valid ones
        bad_ovr_code, _, _ = self._req(
            "/api/schedule/override",
            method="POST",
            body={"action": "charge", "power_w": 950},
        )
        self.assertEqual(bad_ovr_code, 400)

        bad_dis_ovr_code, _, _ = self._req(
            "/api/schedule/override",
            method="POST",
            body={"action": "discharge", "power_w": 950},
        )
        self.assertEqual(bad_dis_ovr_code, 400)

        code, _, raw = self._req(
            "/api/schedule/override",
            method="POST",
            body={"action": "charge", "power_w": 2500},
        )
        self.assertEqual(code, 200)
        self.assertFalse(self.mock_state.auto_target)
        self.assertEqual(self.mock_state.manual_target_w, -2500.0)

        for dis_w in (800, 2500):
            code, _, raw = self._req(
                "/api/schedule/override",
                method="POST",
                body={"action": "discharge", "power_w": dis_w},
            )
            self.assertEqual(code, 200)
            self.assertFalse(self.mock_state.auto_target)
            self.assertEqual(self.mock_state.manual_target_w, float(dis_w))

        # 7) POST /api/schedule/sync re-applies current slot (22:30 -> idle 0 W)
        code, _, raw = self._req("/api/schedule/sync", method="POST", body={})
        self.assertEqual(code, 200)
        self.assertFalse(self.mock_state.auto_target)
        self.assertEqual(self.mock_state.manual_target_w, 0.0)


    def test_startup_delay_honors_early_stop(self) -> None:
        delayed = SchedulerService(
            config_path=self.cfg_path,
            client=self.client,
            poll_interval_s=60.0,
            startup_delay_s=30.0,
            tz_name="Europe/Brussels",
            now_fn=lambda: self.current_now,
        )
        delayed.start()
        self.assertIsNotNone(delayed._thread)
        assert delayed._thread is not None
        self.assertTrue(delayed._thread.is_alive())
        delayed.stop()
        self.assertIsNone(delayed._thread)
        self.assertFalse(delayed._startup_done)
        self.assertEqual(len(delayed.get_snapshot()["runtime"]["history"]), 0)


class EntrypointAndDefaultsTests(unittest.TestCase):
    def test_default_listen_port_is_52501(self) -> None:
        self.assertEqual(DEFAULT_LISTEN_PORT, 52501)

    def test_default_startup_delay_is_5s(self) -> None:
        self.assertEqual(DEFAULT_STARTUP_DELAY_S, 5.0)

    def test_parse_id_valid_defaults_and_invalid(self) -> None:
        key = "ASTRAMETER_TEST_UID"
        prev = os.environ.pop(key, None)
        try:
            self.assertEqual(parse_id(key, 10001), 10001)
            os.environ[key] = "  "
            self.assertEqual(parse_id(key, 10001), 10001)
            os.environ[key] = "1000"
            self.assertEqual(parse_id(key, 10001), 1000)
            os.environ[key] = "0"
            self.assertEqual(parse_id(key, 10001), 0)
            for bad in ("-1", "abc", "1000.5"):
                os.environ[key] = bad
                with self.assertRaises(ValueError):
                    parse_id(key, 10001)
        finally:
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


if __name__ == "__main__":
    unittest.main()
