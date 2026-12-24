"""Offline regression tests. No broker, physical panels or HA data required."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nanoleaf-panel-bridge"))
with patch.dict(os.environ, {"NANOLEAF_IP": "192.0.2.1", "NANOLEAF_TOKEN": "test"}, clear=True):
    with patch.object(Path, "exists", return_value=False):
        import bridge as b


class BridgeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(b, "STATE_FILE", Path(directory.name) / "panels.json"))
        self.enterContext(patch.object(b, "USE_STREAMING", True))
        self.clock = self.enterContext(patch("output.time.monotonic", return_value=0.0))
        self.socket = self.enterContext(patch("output.socket.socket")).return_value
        self.put = self.enterContext(patch("bridge.requests.put"))
        self.get = self.enterContext(patch("bridge.requests.get"))
        self.zones = [
            b.Zone("top", "Top", [1, 2, 3, 4, 5], 0.7),
            b.Zone("bottom", "Bottom", [6, 7, 8, 9], 0.7),
        ]
        self.panels = [b.Panel(i, i * 10, 0) for i in range(1, 10)]
        self.bridge = self.make_bridge()
        self.out = self.bridge.output

    def make_bridge(self):
        bridge = b.NanoleafBridge(self.panels, self.zones)
        bridge.client = Mock()
        bridge.effects = ["Aurora"]
        return bridge

    def last(self, suffix):
        self.bridge.reporting.flush(force=True)
        topic = f"{b.BASE_TOPIC}/{suffix}"
        return next(
            json.loads(c.args[1])
            for c in reversed(self.bridge.client.publish.call_args_list)
            if c.args[0] == topic
        )

    def test_pause_holds_last_frame_and_off_wins(self):
        self.bridge.handle_panel_command(1, {"state": "ON", "brightness": 188})
        self.out.step()
        frame = self.socket.sendto.call_args
        self.clock.return_value = 8
        self.out.step()
        self.assertEqual(self.socket.sendto.call_args, frame)
        self.bridge.handle_zone_command(
            "top", {"state": "OFF", "brightness": 200, "color": {"x": 0.4, "y": 0.4}}
        )
        self.out.step()
        self.assertEqual(self.put.call_args.kwargs["json"], {"on": {"value": False}})
        self.assertIsNone(self.out.deadline)
        self.assertEqual(self.bridge.state[1]["state"], "OFF")
        self.bridge.handle_panel_command(1, {"on": False, "bri": 200})
        self.assertEqual(self.bridge.state[1]["state"], "OFF")

    def test_zone_restore_round_trip_and_restart(self):
        for cap in (255, 90):
            self.zones[0].max_brightness = cap
            self.bridge.handle_zone_command("top", {"brightness": 203})
            expected = min(cap, 142)
            self.assertEqual(self.last("panel/1/state")["brightness"], expected)
            for _ in range(4):
                saved = self.last("zone/top/state")
                self.assertEqual(saved["brightness"], 203)
                self.bridge.handle_zone_command("top", {"brightness": 10})
                self.bridge.handle_zone_command("top", saved)
                self.assertEqual(self.bridge.state[1]["brightness"], expected)
            other = self.make_bridge()
            self.assertEqual(other.zone_requests["top"], 203)
            self.assertEqual(other.state[1]["brightness"], expected)

    def test_legacy_state_and_overlapping_zone(self):
        b.STATE_FILE.write_text(json.dumps({"1": {"brightness": 140, "state": "ON"}}))
        self.zones.append(b.Zone("mixed", "Mixed", [1, 6]))
        self.bridge = self.make_bridge()
        self.bridge.publish_all_states()
        self.assertEqual(self.last("zone/top/state")["brightness"], 200)
        self.bridge.handle_zone_command("top", {"brightness": 100})
        self.assertEqual(self.last("zone/mixed/state")["brightness"], 70)
        self.bridge.handle_panel_command(1, {"brightness": 20})
        self.assertEqual(self.last("zone/mixed/state")["brightness"], 20)
        self.assertNotIn("top", self.bridge.zone_requests)

    def test_hue_recipe_is_not_a_native_scene(self):
        self.bridge.handle_whole_light_command(
            {
                "state": "ON",
                "brightness": 143,
                "color": {"x": 0.5019, "y": 0.4152},
                "effect": "none",
            }
        )
        self.out.step()
        self.assertIsNone(self.bridge.active_effect)
        self.assertEqual(self.bridge.state[1]["brightness"], 143)
        self.socket.sendto.assert_called_once()

    def test_scene_supersedes_pending_frame_and_keeps_new_brightness(self):
        self.bridge.handle_panel_command(1, {"state": "ON"})
        self.bridge.handle_whole_light_command({"effect": "Aurora"})
        self.bridge.handle_whole_light_command({"brightness": 102})
        self.out.step()
        self.assertEqual(self.put.call_args_list[0].kwargs["json"]["brightness"]["value"], 40)
        self.assertEqual(self.put.call_args.kwargs["json"], {"select": "Aurora"})
        self.assertEqual(self.bridge.active_effect, "Aurora")
        self.socket.sendto.assert_not_called()

    def test_scene_during_slow_activation(self):
        def select_scene(*args, **kwargs):
            self.bridge.handle_whole_light_command({"effect": "Aurora"})
            self.put.side_effect = None
            return Mock()

        self.put.side_effect = select_scene
        self.bridge.handle_panel_command(1, {"state": "ON"})
        self.out.step()
        self.out.step()
        self.assertEqual(self.put.call_args.kwargs["json"], {"select": "Aurora"})
        self.socket.sendto.assert_not_called()

    def test_retry_http_then_udp_and_use_latest_frame(self):
        self.put.side_effect = [b.requests.Timeout(), Mock(), Mock(), Mock(), Mock()]
        self.socket.sendto.side_effect = [OSError(), None]
        self.bridge.handle_panel_command(1, {"brightness": 100})
        self.out.step()
        self.assertEqual(self.out.deadline, 1)
        self.bridge.handle_panel_command(1, {"brightness": 120})
        self.assertEqual(self.out.deadline, 1)
        self.clock.return_value = 1
        self.out.step()
        self.assertEqual(self.out.deadline, 3)
        self.clock.return_value = 3
        self.out.step()
        self.assertEqual(self.out.retry, 0)
        self.assertEqual(self.socket.sendto.call_args.args[0][4:7], bytes([120] * 3))

    def test_off_cancels_retry(self):
        self.put.side_effect = [b.requests.ConnectionError(), Mock()]
        self.bridge.handle_panel_command(1, {"state": "ON"})
        self.out.step()
        self.bridge.handle_panel_command(1, {"state": "OFF"})
        self.out.step()
        self.clock.return_value = 50
        self.out.step()
        self.socket.sendto.assert_not_called()
        self.assertIsNone(self.out.target)

    def test_discovery_retry(self):
        with (
            patch.object(b, "get_panel_layout", side_effect=[b.requests.Timeout(), self.panels]),
            patch.object(b.time, "sleep") as sleep,
            patch.object(b.signal, "signal"),
            patch.object(b.NanoleafBridge, "start") as start,
        ):
            b.main()
            sleep.assert_called_once_with(1)
            start.assert_called_once()

    def test_mqtt_retry_and_shutdown(self):
        self.bridge.start()
        self.bridge.client.connect_async.assert_called_once()
        self.bridge.client.loop_forever.assert_called_once_with(retry_first_connection=True)
        self.assertFalse(self.out.thread.is_alive())

    def test_remove_only_known_zone_discovery(self):
        self.bridge.cleanup_removed_zones()
        self.bridge.zones = self.zones[:1]
        self.bridge.client.publish.return_value.rc = 0
        self.bridge.cleanup_removed_zones()
        self.assertEqual(self.bridge.client.publish.call_count, 2)
        self.bridge.client.publish.assert_any_call(
            f"{b.DISCOVERY_PREFIX}/number/{b.DEVICE_ID}_bridge_scale_bottom/config", "", retain=True
        )
        self.bridge.client.publish.assert_any_call(
            f"{b.DISCOVERY_PREFIX}/light/{b.DEVICE_ID}_zone_bottom/config", "", qos=1, retain=True
        )

    def test_ten_second_entertainment_burst(self):
        bridge = self.bridge
        bridge.save_state = Mock(wraps=bridge.save_state)
        with patch("bridge.threading.Timer", side_effect=AssertionError("unexpected timer")):
            for tick in range(1061):
                self.clock.return_value = tick / 100
                if tick < 1000 and tick % 4 == 0:
                    bridge.handle_zone_command(
                        "top",
                        {
                            "brightness": 255,
                            "color": {"r": tick // 4, "g": 0, "b": 150},
                        },
                    )
                self.out.step()
                bridge.reporting.flush()
                if tick == 0:
                    self.socket.sendto.assert_called_once()
                if tick == 100:
                    self.assertTrue(bridge.reporting.rapid)
        self.assertFalse(bridge.reporting.rapid)
        self.assertEqual(self.last("panel/1/state")["color"]["r"], 249)
        self.assertEqual(json.loads(b.STATE_FILE.read_text())["1"]["color"]["r"], 249)
        calls = bridge.client.publish.call_args_list
        previews = sum(c.args[0].endswith("/preview/image") for c in calls)
        attrs = sum(c.args[0] == f"{b.BASE_TOPIC}/attributes" for c in calls)
        print(
            f"250 updates: {len(calls)} MQTT publishes, {bridge.save_state.call_count} saves, "
            f"{previews} previews, {attrs} global attributes"
        )
        self.assertLess(len(calls), 300)
        self.assertLessEqual(bridge.save_state.call_count, 6)
        self.assertGreaterEqual(bridge.save_state.call_count, 5)
        self.assertTrue(8 <= previews <= 12)
        self.assertEqual(attrs, 1)
        self.assertEqual(self.put.call_count, 2)
        self.assertEqual(self.socket.sendto.call_args.args[0][4], round(249 * 178 / 255))

    def test_rapid_restore_and_no_silence_command(self):
        for i in range(30):
            self.clock.return_value = i * 0.04
            self.bridge.handle_zone_command("top", {"brightness": i + 10})
            self.out.step()
            self.bridge.reporting.flush()
        self.bridge.handle_zone_command("top", {"state": "ON", "brightness": 200})
        self.clock.return_value = 1.3
        self.out.step()
        self.assertTrue(self.bridge.reporting.rapid)
        sent = self.socket.sendto.call_args
        self.clock.return_value = 2
        self.bridge.reporting.flush()
        self.out.step()
        self.assertFalse(self.bridge.reporting.rapid)
        self.assertEqual(self.socket.sendto.call_args, sent)
        self.assertEqual(sent.args[0][4:7], bytes([140] * 3))
        self.assertEqual(self.last("zone/top/state")["brightness"], 200)

    def test_rest_rate_limit_and_final_frame(self):
        with patch.object(b, "USE_STREAMING", False):
            for tick in range(4):
                self.clock.return_value = tick * 0.04
                self.bridge.handle_panel_command(1, {"brightness": tick + 50})
                self.out.step()
            self.assertEqual(self.put.call_count, 2)
            self.clock.return_value = 0.16
            self.out.step()
            self.assertEqual(self.put.call_count, 4)
            data = self.put.call_args.kwargs["json"]["write"]["animData"]
            self.assertEqual(data.split()[3:6], ["53"] * 3)
            self.socket.sendto.assert_not_called()

    def test_pending_save_on_shutdown(self):
        self.bridge.handle_panel_command(3, {"brightness": 87})
        self.assertFalse(b.STATE_FILE.exists())
        self.bridge.shutdown()
        self.assertEqual(json.loads(b.STATE_FILE.read_text())["3"]["brightness"], 87)

    def test_reconnect_does_not_recall_saved_frame(self):
        with (
            patch.object(b, "SYNC_GLOBAL_STATE", False),
            patch.object(b, "RENDER_ON_STARTUP", True),
            patch.object(b, "ENABLE_NANOLEAF_EFFECTS", False),
        ):
            self.bridge.device_power_on = True
            self.bridge.on_connect(self.bridge.client, None, None, 0, None)
            self.bridge.handle_effect_command("Aurora", {})
            self.out.step()
            self.bridge.on_connect(self.bridge.client, None, None, 0, None)
            self.assertIsNone(self.out.target)
            self.assertEqual(self.bridge.active_effect, "Aurora")
            attrs = [
                call
                for call in self.bridge.client.publish.call_args_list
                if call.args[0] == f"{b.BASE_TOPIC}/attributes"
            ]
            self.assertGreaterEqual(len(attrs), 3)

    def test_stale_poll_during_new_command(self):
        def poll():
            self.bridge.handle_panel_command(1, {"brightness": 60})
            return {"on": False, "brightness": 22}

        self.bridge.get_global_nanoleaf_state = poll
        self.bridge.refresh_global_state()
        self.assertTrue(self.bridge.device_power_on)
        self.assertEqual(self.out.target.mode, "stream")

    def test_renewal_does_not_reassert_power_or_brightness(self):
        self.bridge.handle_zone_command("top", {"brightness": 255})
        self.out.step()
        self.put.reset_mock()
        self.clock.return_value = b.EXTCONTROL_REENABLE_INTERVAL_SECONDS + 1
        self.out.step()
        self.put.assert_called_once()
        self.assertEqual(self.put.call_args.kwargs["json"]["write"]["animType"], "extControl")

    def test_native_brightness_and_interrupted_scene_switch(self):
        self.bridge.device_brightness = 38
        self.bridge.handle_whole_light_command({"effect": "Aurora"})
        self.out.step()
        self.assertEqual(self.put.call_args_list[0].kwargs["json"]["brightness"]["value"], 38)
        self.bridge.handle_whole_light_command({"brightness": 127})
        self.out.step()
        self.assertEqual(self.put.call_args.kwargs["json"]["brightness"]["value"], 50)
        self.socket.sendto.assert_not_called()
        self.bridge.handle_zone_command("bottom", {"brightness": 255})
        self.out.step()
        self.assertIsNone(self.bridge.active_effect)
        self.socket.sendto.assert_called_once()

    def test_two_zones_and_final_off(self):
        self.bridge.handle_zone_command("top", {"bri": 254})
        self.bridge.handle_zone_command("bottom", {"brightness": 100})
        self.out.step()
        self.bridge.handle_zone_command("top", {"state": "OFF"})
        self.clock.return_value = 0.05
        self.out.step()
        frame = self.socket.sendto.call_args.args[0]
        self.assertEqual(frame[4:7], bytes(3))
        self.assertEqual(frame[44:47], bytes([70] * 3))
        self.bridge.handle_zone_command("bottom", {"state": "OFF"})
        self.out.step()
        self.assertIsNone(self.out.target)
        self.assertEqual(self.put.call_args.kwargs["json"], {"on": {"value": False}})

    def test_sparkle_does_not_modify_saved_colours(self):
        self.bridge.handle_whole_light_command(
            {"effect": b.SPARKLE_EFFECT_NAME, "state": "ON", "brightness": 169}
        )
        self.out.step()
        self.assertEqual(self.bridge.state[1]["brightness"], 169)
        self.assertEqual(self.bridge.bridge_effect, b.SPARKLE_EFFECT_NAME)
        self.assertTrue(self.bridge.sparkle_multipliers)

    def test_extended_stream_and_repeated_restore(self):
        # Simulate an hour of active sessions with controller renewals and idle gaps.
        self.socket.sendto = lambda *args: None
        for i in range(120):
            self.clock.return_value = 30 * i
            self.bridge.handle_zone_command("top", {"brightness": 200})
            self.out.step()
            for level in (80, 220, 100, 200):
                self.clock.return_value += 0.05
                self.bridge.handle_zone_command("top", {"brightness": level})
                self.out.step()
            self.clock.return_value += 1
            self.bridge.reporting.flush()
            self.assertEqual(self.bridge.state[1]["brightness"], 140)
            self.assertEqual(self.bridge.zone_requests["top"], 200)
            self.assertIsNone(self.bridge.reporting.save_at)
        self.assertEqual(self.out.generation, 1)
        self.assertGreaterEqual(self.put.call_count, 120)

    def test_recovery_preserves_failed_effect_refresh(self):
        self.bridge.get_nanoleaf_effects = Mock(side_effect=b.requests.Timeout())
        self.bridge.refresh_effects(publish=False)
        self.assertEqual(self.bridge.effects, ["Aurora"])

    def test_diagnostics_disabled_but_controls_enabled(self):
        self.bridge.publish_discovery()
        configs = [
            json.loads(c.args[1])
            for c in self.bridge.client.publish.call_args_list
            if c.args[0].endswith("/config")
        ]
        diagnostics = [c for c in configs if c.get("entity_category") == "diagnostic"]
        controls = [c for c in configs if c.get("entity_category") == "config"]
        self.assertEqual(len(diagnostics), 9)
        self.assertTrue(all(c["enabled_by_default"] is False for c in diagnostics))
        self.assertGreaterEqual(len(controls), 6)
        self.assertTrue(all(c.get("enabled_by_default", True) for c in controls))
        self.assertTrue(all(c["command_topic"].endswith("/set") for c in controls))
        self.assertEqual(len(configs), len({c["unique_id"] for c in configs}))

    def test_diagnostic_rates_and_recovery(self):
        manager = self.bridge.management
        for i in range(125):
            self.clock.return_value = i / 25
            self.bridge.on_message(
                None, None, Mock(topic=f"{b.BASE_TOPIC}/panel/1/set", payload=b'{"brightness":42}')
            )
            manager.frame()
        self.clock.return_value = 4.999
        stats = manager.snapshot()
        self.assertEqual(stats["mode"], "Entertainment")
        self.assertAlmostEqual(stats["fps"], 25, places=1)
        self.assertAlmostEqual(stats["commands"], 25, places=1)
        self.get.side_effect = b.requests.Timeout("URL contains private details")
        self.bridge.refresh_global_state = Mock()
        with self.assertRaises(b.requests.Timeout):
            self.bridge.get_global_nanoleaf_state()
        self.assertEqual(manager.snapshot()["controller"], "OFF")
        self.assertNotIn("private", manager.snapshot()["error"])
        manager.record(True, 17)
        manager.record(True, 11)
        self.assertEqual(manager.snapshot()["recoveries"], 1)
        self.assertEqual(manager.snapshot()["latency"], 11)
        self.clock.return_value = 12
        self.assertEqual(manager.snapshot()["fps"], 0)

    def test_safe_controls_persistence_and_limits(self):
        m = self.bridge.management
        self.assertFalse(m.submit("stream_fps", "100"))
        self.assertFalse(m.submit("brightness_limit", "nan"))
        self.bridge.on_message(
            None,
            None,
            Mock(topic=f"{b.BASE_TOPIC}/control/restart/set", payload=b"PRESS", retain=True),
        )
        self.assertTrue(m.tasks.empty())
        m.apply("restart", "PRESS")
        m.apply("stream_fps", "40")
        m.apply("brightness_limit", "53")
        m.apply("debug_logging", "ON")
        self.assertIsNone(self.out.target)
        other = self.make_bridge()
        self.assertEqual(other.output.period, 1 / 40)
        self.assertEqual(other.management.values["debug_logging"], "ON")
        self.bridge.handle_panel_command(1, {"brightness": 255})
        self.out.step()
        self.assertEqual(self.put.call_args_list[0].kwargs["json"]["brightness"]["value"], 53)
        self.bridge.handle_whole_light_command({"effect": "Aurora", "brightness": 255})
        self.out.step()
        m.apply("restart", "PRESS")
        self.assertIsNone(self.out.target)
        self.assertEqual(self.bridge.device_brightness, 53)
        with patch.object(b, "STREAM_FPS", 20):
            self.assertEqual(self.make_bridge().output.period, 1 / 20)

    def test_layout_rediscovery_reconciles_panel_entities(self):
        self.bridge.handle_panel_command(1, {"brightness": 42})
        with (
            patch.object(b, "get_panel_layout", return_value=[b.Panel(1), b.Panel(77, 100)]),
            patch.object(b, "load_zones_from_options", return_value=[]),
        ):
            self.bridge.maintenance("rediscover")
        self.out.step()
        self.assertEqual(self.bridge.panel_ids, [1, 77])
        self.assertEqual(self.bridge.state[1]["brightness"], 42)
        self.assertEqual(self.bridge.state[77]["state"], "OFF")
        self.assertEqual(self.socket.sendto.call_args.args[0][:2], bytes([0, 2]))
        self.bridge.client.publish.assert_any_call(
            f"{b.DISCOVERY_PREFIX}/light/{b.DEVICE_ID}_panel_9/config", "", retain=True
        )

    def test_explicit_percent_and_legacy_yaml(self):
        zones = [
            {"name": "One", "panels": [1], "brightness_multiplier": 0.7, "max_brightness": 1},
            {
                "name": "Two",
                "panels": [2],
                "brightness_multiplier_percent": 1,
                "max_brightness_percent": 1,
                "max_brightness": 1,
            },
        ]
        with patch.dict(b.ADDON_OPTIONS, zones=zones):
            one, two = b.load_zones_from_options({1, 2})
            self.assertEqual((one.brightness_multiplier, one.max_brightness), (0.7, 255))
            self.assertEqual((two.brightness_multiplier, two.max_brightness), (0.01, 3))
        for invalid in [float("inf"), -1, 101, float("nan")]:
            with self.assertRaises(ValueError):
                b.percent(invalid)

    def test_live_zone_control_and_restart(self):
        self.bridge.handle_zone_command("top", {"brightness": 200})
        self.out.step()
        self.bridge.management.apply("scale_top", "30")
        self.assertEqual(self.last("zone/top/state")["brightness"], 200)
        self.assertEqual(self.last("panel/1/state")["brightness"], 60)
        self.zones[0] = b.Zone("top", "Top", [1, 2, 3, 4, 5], 0.7)
        other = self.make_bridge()
        self.assertEqual(other.zones[0].brightness_multiplier, 0.3)
        self.assertEqual(other.zone_requests["top"], 200)
        other.handle_zone_command("top", {"brightness": 200})
        self.assertEqual(other.state[1]["brightness"], 60)
        other.handle_whole_light_command({"effect": "Aurora"})
        other.management.apply("scale_top", 40)
        self.assertEqual(other.output.target.scene, "Aurora")

    def test_zero_multiplier_and_off_stay_off(self):
        self.bridge.handle_zone_command("top", {"brightness": 200})
        self.bridge.management.apply("scale_top", 0)
        self.assertEqual(self.bridge.state[1]["brightness"], 0)
        self.bridge.handle_zone_command("top", {"state": "OFF"})
        self.bridge.management.apply("scale_top", 50)
        self.assertEqual(self.bridge.state[1]["brightness"], 100)
        self.assertFalse(self.bridge.device_power_on)
        self.assertEqual(self.out.target.mode, "power")
