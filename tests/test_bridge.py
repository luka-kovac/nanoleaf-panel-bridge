"""Offline regression tests. No broker, physical panels or HA data required."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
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
        self.zones = [b.Zone("top", "Top", [1, 2, 3, 4, 5], 0.7),
                      b.Zone("bottom", "Bottom", [6, 7, 8, 9], 0.7)]
        self.panels = [b.Panel(i, i * 10, 0) for i in range(1, 10)]
        self.bridge = self.make_bridge()
        self.out = self.bridge.output

    def make_bridge(self):
        bridge = b.NanoleafBridge(self.panels, self.zones)
        bridge.client = Mock()
        bridge.effects = ["Aurora"]
        bridge.schedule_preview_publish = Mock()
        return bridge

    def last(self, suffix):
        topic = f"{b.BASE_TOPIC}/{suffix}"
        return next(json.loads(c.args[1]) for c in reversed(self.bridge.client.publish.call_args_list)
                    if c.args[0] == topic)

    def test_pause_holds_last_frame_and_off_wins(self):
        self.bridge.handle_panel_command(1, {"state": "ON", "brightness": 188})
        self.out.step()
        frame = self.socket.sendto.call_args
        self.clock.return_value = 8
        self.out.step()
        self.assertEqual(self.socket.sendto.call_args, frame)
        self.bridge.handle_zone_command("top", {"state": "OFF", "brightness": 200,
                                                "color": {"x": 0.4, "y": 0.4}})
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
        self.bridge.handle_whole_light_command({"state": "ON", "brightness": 143,
                                               "color": {"x": 0.5019, "y": 0.4152},
                                               "effect": "none"})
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
        self.assertEqual(self.socket.sendto.call_args.args[0][4:7], bytes([120]*3))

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
        with patch.object(b, "get_panel_layout", side_effect=[b.requests.Timeout(), self.panels]), \
                patch.object(b.time, "sleep") as sleep, patch.object(b.signal, "signal"), \
                patch.object(b.NanoleafBridge, "start") as start:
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
        self.bridge.client.publish.assert_called_once_with(
            f"{b.DISCOVERY_PREFIX}/light/{b.DEVICE_ID}_zone_bottom/config", "", qos=1, retain=True)
