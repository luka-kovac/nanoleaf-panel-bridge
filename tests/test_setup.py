import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[1] / "nanoleaf-panel-bridge"
sys.path.insert(0, str(ROOT))
import onboarding as ui


class SetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.ui = ui.Setup({}, self.folder)

    def request(self, path, data=None, **changes):
        body = json.dumps(data).encode()
        env = {
            "REQUEST_METHOD": "POST" if data is not None else "GET",
            "REMOTE_ADDR": "172.30.32.2",
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": "application/json",
            "HTTP_X_BRIDGE": "1",
            "PATH_INFO": path,
            "wsgi.input": io.BytesIO(body),
            **changes,
        }
        start = Mock()
        result = b"".join(self.ui(env, start))
        return int(start.call_args.args[0].split()[0]), result

    def test_ingress_and_pair(self):
        for path in ["/", "/icon.png", "/style.css", "/app.js", "/status"]:
            self.assertEqual(self.request(path)[0], 200)
            self.assertEqual(self.request(path, REMOTE_ADDR="127.0.0.1")[0], 403)
        with patch.object(ui.requests, "post") as post:
            post.return_value.status_code = 201
            post.return_value.json.return_value = {"auth_token": "example12345"}
            data = {"ip": "192.168.0.4"}
            self.assertEqual(self.request("/pair", data, HTTP_X_BRIDGE="")[0], 403)
            self.assertEqual(self.request("/pair", {"ip": "127.0.0.1"})[0], 400)
            self.assertEqual(self.request("/pair", {"ip": "172.30.32.2"})[0], 400)
            self.assertEqual(self.request("/pair", {"ip": "8.8.8.8"})[0], 400)
            self.assertEqual(self.request("/pair", data)[0], 200)
            self.assertEqual(self.request("/pair", data)[0], 400)
            post.assert_called_once_with(
                "http://192.168.0.4:16021/api/v1/new", timeout=5, allow_redirects=False
            )
            self.assertNotIn(b"example12345", self.request("/status")[1])
            self.assertEqual(self.ui.path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(ui.Setup({}, self.folder).ready.is_set())
            self.assertFalse(ui.Setup({"nanoleaf_ip": "192.168.0.5"}, self.folder).ready.is_set())

    def test_discover_and_pair_failures(self):
        with patch.object(ui, "discovery", return_value=[{"name": "Shapes", "ip": "192.168.1.1"}]):
            self.assertIn(b"Shapes", self.request("/discover", {})[1])
        with patch.object(ui.requests, "post", side_effect=ui.requests.Timeout()):
            self.assertEqual(self.request("/pair", {"ip": "192.168.1.1"})[0], 400)
            self.assertFalse(self.ui.ready.is_set())
            self.assertFalse(self.ui.path.exists())

    def test_manual_config_priority_and_mqtt(self):
        settings = {
            "mqtt_host": "core-mosquitto",
            "mqtt_user": "configured",
            "nanoleaf_ip": "192.168.0.3",
            "nanoleaf_token": "testtoken",
        }
        setup = ui.Setup(settings, self.folder)
        self.assertTrue(setup.ready.is_set())
        self.assertNotIn("testtoken", json.dumps(setup.status()))
        with patch.object(ui.requests, "get") as get:
            self.assertEqual(ui.mqtt_service(settings, "test"), {})
            self.assertEqual(ui.mqtt_service({"mqtt_host": "lan"}, "test"), {})
            get.assert_not_called()
            get.return_value.status_code = 200
            get.return_value.json.return_value = {
                "data": {
                    "host": "broker",
                    "port": 8883,
                    "ssl": True,
                    "username": "addons",
                    "password": "dummy",
                }
            }
            result = ui.mqtt_service({"mqtt_host": "auto"}, "test")
            self.assertEqual(
                result,
                {
                    "mqtt_host": "broker",
                    "mqtt_port": 8883,
                    "mqtt_tls": True,
                    "mqtt_user": "addons",
                    "mqtt_password": "dummy",
                },
            )
            self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_packaged_config(self):
        config = yaml.safe_load((ROOT / "config.yaml").read_text())
        self.assertEqual(config["version"], ui.VERSION)
        self.assertEqual(set(config["options"]), set(config["schema"]))
        self.assertTrue(config["ingress"])
        self.assertNotIn("ports", config)
        self.assertIn("mqtt:want", config["services"])
        self.assertEqual(
            set(config["schema"]),
            set(yaml.safe_load((ROOT / "translations/en.yaml").read_text())["configuration"]),
        )
        for line in (ROOT / "Dockerfile").read_text().splitlines():
            if line.startswith("COPY "):
                for source in line.split()[1:-1]:
                    self.assertTrue((ROOT / source).is_file(), source)
