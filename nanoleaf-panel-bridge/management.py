"""Low-rate telemetry and administration, isolated from MQTT and rendering."""

import json
import math
import queue
import threading
import time
from collections import deque

VERSION = "0.4.0"

DIAGNOSTICS = {
    "controller": ("Controller connectivity", {"device_class": "connectivity"}),
    "mode": ("Active control mode", {"icon": "mdi:lightbulb-group"}),
    "fps": ("Actual streaming FPS", {"unit_of_measurement": "fps"}),
    "commands": ("Incoming command rate", {"unit_of_measurement": "commands/s"}),
    "latency": (
        "Controller response time",
        {"unit_of_measurement": "ms", "device_class": "duration"},
    ),
    "uptime": ("Stream uptime", {"unit_of_measurement": "s", "device_class": "duration"}),
    "recoveries": ("Connection recoveries", {"icon": "mdi:connection"}),
    "error": ("Last communication error", {"icon": "mdi:alert-circle-outline"}),
    "version": ("Bridge version", {"icon": "mdi:tag-outline"}),
}
ACTIONS = {
    "restart": "Restart stream",
    "rediscover": "Rediscover panels",
    "refresh": "Refresh native effects",
}


class Management:
    def __init__(self, bridge, state_file, topic, prefix, identifier, defaults):
        self.bridge = bridge
        self.topic = topic
        self.prefix = prefix
        self.identifier = identifier
        self.path = state_file.with_suffix(".controls.json")
        self.defaults = defaults.copy()
        self.values = defaults.copy()
        self.lock = threading.RLock()
        self.connected = None
        self.latency = None
        self.recoveries = 0
        self.error = "No errors"
        self.started = None
        self.frames = deque(maxlen=600)
        self.commands = deque(maxlen=10000)
        self.since = time.monotonic()
        self.tasks = queue.Queue(maxsize=16)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="nanoleaf-management", daemon=True)
        self.load()

    def load(self):
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for key, default in self.defaults.items():
            saved = data.get(key)
            if isinstance(saved, dict) and saved.get("base") == default:
                try:
                    self.values[key] = self.validate(key, saved["value"])
                except (ValueError, TypeError, KeyError):
                    pass

    def save(self, values):
        data = {
            key: {"base": self.defaults[key], "value": value}
            for key, value in values.items()
            if value != self.defaults[key]
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(data))
        temp.replace(self.path)

    def record(self, ok, latency=None, error=None):
        with self.lock:
            if ok and self.connected is False:
                self.recoveries += 1
            self.connected = ok
            self.latency = latency if ok else None
            if error:
                self.error = error

    def frame(self):
        with self.lock:
            now = time.monotonic()
            if self.started is None:
                self.started = now
            self.frames.append(now)

    def end_stream(self):
        with self.lock:
            self.started = None
            self.frames.clear()

    def command(self):
        with self.lock:
            self.commands.append(time.monotonic())

    def snapshot(self):
        with self.bridge.lock:
            target = self.bridge.output.target
            streaming = target is not None and target.mode == "stream"
            if self.bridge.device_power_on is False:
                mode = "Standby"
            elif self.bridge.active_effect:
                mode = "Native"
            elif self.bridge.bridge_effect:
                mode = "Bridge effect"
            elif self.bridge.reporting.rapid:
                mode = "Entertainment"
            elif streaming or self.bridge.any_desired_panel_on():
                mode = "Framebuffer"
            else:
                mode = "Standby"
        with self.lock:
            now = time.monotonic()
            window = max(1, min(5, now - self.since))

            def rate(events):
                while events and events[0] < now - window:
                    events.popleft()
                return round(len(events) / window, 2)

            return {
                "controller": None
                if self.connected is None
                else ("ON" if self.connected else "OFF"),
                "mode": mode,
                "fps": rate(self.frames) if streaming else 0,
                "commands": rate(self.commands),
                "latency": self.latency,
                "uptime": int(now - self.started) if streaming and self.started is not None else 0,
                "recoveries": self.recoveries,
                "error": self.error,
                "version": VERSION,
            }

    def configure_zones(self, zones):
        with self.lock:
            self.defaults = {k: v for k, v in self.defaults.items() if not k.startswith("scale_")}
            self.defaults.update(
                {"scale_" + z.zone_id: round(z.brightness_multiplier * 100, 6) for z in zones}
            )
            self.values = self.defaults.copy()
            self.load()
            for z in zones:
                z.brightness_multiplier = self.values["scale_" + z.zone_id] / 100

    def controls(self):
        result = {
            "debug_logging": ("switch", "Debug logging", {}),
            "stream_fps": (
                "number",
                "Streaming FPS",
                {"min": 1, "max": 60, "step": 1, "unit_of_measurement": "fps"},
            ),
            "brightness_limit": (
                "number",
                "Global brightness limit",
                {"min": 1, "max": 100, "step": 1, "unit_of_measurement": "%"},
            ),
        }
        result.update({key: ("button", name, {}) for key, name in ACTIONS.items()})
        for z in self.bridge.zones:
            result["scale_" + z.zone_id] = (
                "number",
                f"{z.name} brightness multiplier",
                {"min": 0, "max": 100, "step": 1, "unit_of_measurement": "%"},
            )
        return result

    def validate(self, key, value):
        if key == "debug_logging":
            if value not in ("ON", "OFF"):
                raise ValueError("expected ON or OFF")
            return value
        if key in ACTIONS:
            if value != "PRESS":
                raise ValueError("expected PRESS")
            return value
        if key not in self.values or isinstance(value, bool):
            raise ValueError("unknown control")
        limits = self.controls()[key][2]
        number = float(value)
        if (
            not math.isfinite(number)
            or not limits["min"] <= number <= limits["max"]
            or not number.is_integer()
        ):
            raise ValueError("outside control range")
        return int(number)

    def submit(self, key, value):
        try:
            self.tasks.put_nowait((key, self.validate(key, value)))
            return True
        except (ValueError, TypeError, KeyError, queue.Full):
            return False

    def apply(self, key, value):
        value = self.validate(key, value)
        if key in ACTIONS:
            self.bridge.maintenance(key)
        else:
            with self.lock:
                updated = {**self.values, key: value}
                self.save(updated)
                self.values = updated
            self.bridge.apply_setting(key, value)
            self.publish_settings()
            self.bridge.publish_global_attributes()

    def discovery(self, device):
        for key, (name, options) in DIAGNOSTICS.items():
            domain = "binary_sensor" if key == "controller" else "sensor"
            self.announce(
                domain,
                key,
                name,
                device,
                {
                    **options,
                    "entity_category": "diagnostic",
                    "enabled_by_default": False,
                    "state_topic": f"{self.topic}/diagnostics",
                    "value_template": "{{ value_json." + key + " }}",
                },
            )
        for key, (domain, name, options) in self.controls().items():
            config = {
                "entity_category": "config",
                **options,
                "command_topic": f"{self.topic}/control/{key}/set",
            }
            if domain != "button":
                config["state_topic"] = f"{self.topic}/control/{key}/state"
            self.announce(domain, key, name, device, config)
        self.publish_settings()
        self.publish_stats()

    def announce(self, domain, key, name, device, options):
        uid = f"{self.identifier}_bridge_{key}"
        payload = {
            "name": name,
            "unique_id": uid,
            "device": device,
            "availability_topic": f"{self.topic}/status",
            **options,
        }
        self.bridge.client.publish(
            f"{self.prefix}/{domain}/{uid}/config", json.dumps(payload), retain=True
        )

    def publish_settings(self):
        for key, value in self.values.items():
            self.bridge.client.publish(f"{self.topic}/control/{key}/state", str(value), retain=True)

    def publish_stats(self):
        self.bridge.client.publish(
            f"{self.topic}/diagnostics", json.dumps(self.snapshot()), retain=True
        )

    def close(self):
        self.stop.set()
        try:
            self.tasks.put_nowait(None)
        except queue.Full:
            pass
        if self.thread.is_alive():
            self.thread.join(timeout=2)

    def run(self):
        next_sample = time.monotonic() + 5
        while not self.stop.is_set():
            try:
                if time.monotonic() >= next_sample:
                    self.bridge.probe_if_needed()
                    self.publish_stats()
                    next_sample = time.monotonic() + 5
                task = self.tasks.get(timeout=max(0, next_sample - time.monotonic()))
                if task is None:
                    return
                self.apply(*task)
            except queue.Empty:
                continue
            except Exception as exc:
                print(f"Bridge management failed ({type(exc).__name__})")
                next_sample = time.monotonic() + 5
