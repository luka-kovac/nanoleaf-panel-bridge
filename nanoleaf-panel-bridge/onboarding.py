"""Supervisor-only setup and management. No credentials are sent to the UI."""

import ipaddress
import json
import os
import threading
import time
from pathlib import Path

import requests

from management import VERSION

RUNTIME = {}
ROOT = Path(__file__).parent
PRIVATE = tuple(
    ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def local_ip(value):
    address = ipaddress.IPv4Address(str(value))
    if not any(address in network for network in PRIVATE) or address in ipaddress.ip_network(
        "172.30.32.0/23"
    ):
        raise ValueError("Use the controller's LAN address.")
    return str(address)


def discovery():
    from zeroconf import IPVersion, ServiceBrowser, ServiceListener, Zeroconf

    class Listener(ServiceListener):
        def __init__(self):
            self.results = {}

        def add_service(self, service, kind, name):
            info = service.get_service_info(kind, name, timeout=800)
            if info and info.port == 16021:
                for address in info.parsed_addresses(IPVersion.V4Only):
                    try:
                        self.results[local_ip(address)] = name.removesuffix("." + kind)
                    except ValueError:
                        continue

        update_service = add_service

        def remove_service(self, service, kind, name):
            pass

    listener = Listener()
    with Zeroconf(ip_version=IPVersion.V4Only) as mdns:
        browser = ServiceBrowser(mdns, "_nanoleafapi._tcp.local.", listener)
        time.sleep(3)
        browser.cancel()
    return [{"ip": ip, "name": name} for ip, name in sorted(listener.results.items())]


def mqtt_service(options, supervisor):
    host = options.get("mqtt_host", "")
    if (
        host not in ("auto", "", "core-mosquitto")
        or options.get("mqtt_user")
        or options.get("mqtt_password")
    ):
        if host in ("auto", ""):
            return {"mqtt_host": "core-mosquitto"}
        return {}
    if host == "core-mosquitto" and options.get("mqtt_port", 1883) != 1883:
        return {}
    response = requests.get(
        "http://supervisor/services/mqtt",
        headers={"Authorization": f"Bearer {supervisor}"},
        timeout=5,
        allow_redirects=False,
    )
    if response.status_code != 200:
        raise ValueError("MQTT service not ready")
    data = response.json()["data"]
    if not data["host"] or not 1 <= int(data["port"]) <= 65535:
        raise ValueError("Invalid broker")
    return {
        "mqtt_host": data["host"],
        "mqtt_port": int(data["port"]),
        "mqtt_user": data.get("username") or "",
        "mqtt_password": data.get("password") or "",
        "mqtt_tls": bool(data.get("ssl", False)),
    }


class Setup:
    def __init__(self, options, folder):
        self.path = folder / "pairing.json"
        self.manual = bool(options.get("nanoleaf_token"))
        self.ip = options.get("nanoleaf_ip", "").strip()
        if self.ip in ("auto", "192.168.xxx.xxx"):
            self.ip = ""
        self.token = options.get("nanoleaf_token", "")
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.bridge = None
        self.message = "Select your Shapes controller"
        if not self.manual:
            try:
                saved = json.loads(self.path.read_text())
                if (not self.ip or self.ip == saved["ip"]) and saved["token"]:
                    self.ip = local_ip(saved["ip"])
                    self.token = saved["token"]
            except (OSError, KeyError, ValueError, TypeError):
                pass
        if self.ip and self.token:
            self.ready.set()
            self.message = "Connecting to controller"

    def pair(self, address):
        address = local_ip(address)
        with self.lock:
            if self.ready.is_set() or self.manual or (self.ip and self.ip != address):
                raise ValueError("Controller is already configured or address is fixed.")
            response = requests.post(
                f"http://{address}:16021/api/v1/new", timeout=5, allow_redirects=False
            )
            if response.status_code not in (200, 201):
                raise ValueError("Pairing window closed")
            token = response.json()["auth_token"]
            if (
                not isinstance(token, str)
                or not token
                or len(token) > 256
                or not all(c.isascii() and (c.isalnum() or c in "_-") for c in token)
            ):
                raise ValueError("Invalid controller response")
            temp = self.path.with_suffix(".tmp")
            with os.fdopen(os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w") as f:
                json.dump({"ip": address, "token": token}, f)
            temp.replace(self.path)
            self.ip, self.token = address, token
            self.message = "Connecting to controller"
            self.ready.set()

    def status(self):
        data = {
            "version": VERSION,
            "ip": self.ip,
            "paired": self.ready.is_set(),
            "manual": self.manual,
            "message": self.message,
        }
        if self.bridge:
            manager = self.bridge.management
            data.update(
                {
                    "connected": self.bridge.client.is_connected(),
                    "metrics": manager.snapshot(),
                    "values": manager.values.copy(),
                    "controls": manager.controls(),
                    "panels": len(self.bridge.panel_ids),
                }
            )
        return data

    def __call__(self, env, start):
        def send(status, payload, mime="application/json"):
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode()
            start(
                status,
                [
                    ("Content-Type", mime),
                    ("Cache-Control", "no-store"),
                    ("X-Content-Type-Options", "nosniff"),
                    (
                        "Content-Security-Policy",
                        "default-src 'self'; object-src 'none'; base-uri 'none'",
                    ),
                ],
            )
            return [payload]

        if env["REMOTE_ADDR"] != "172.30.32.2":
            return send("403 Forbidden", {})
        path = env["PATH_INFO"]
        if env["REQUEST_METHOD"] == "GET":
            if path == "/status":
                return send("200 OK", self.status())
            static = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript"),
                "/style.css": ("style.css", "text/css"),
                "/icon.png": ("icon.png", "image/png"),
            }
            if path in static:
                name, mime = static[path]
                return send("200 OK", (ROOT / name).read_bytes(), mime)
            return send("404 Not Found", {})
        if (
            env["REQUEST_METHOD"] != "POST"
            or env.get("HTTP_X_BRIDGE") != "1"
            or env.get("CONTENT_TYPE") != "application/json"
        ):
            return send("403 Forbidden", {})
        try:
            size = int(env.get("CONTENT_LENGTH") or 0)
            if not 0 < size <= 1024:
                raise ValueError()
            data = json.loads(env["wsgi.input"].read(size))
            if not isinstance(data, dict):
                raise ValueError()
            if path == "/discover" and not self.ready.is_set():
                return send("200 OK", discovery())
            if path == "/pair":
                self.pair(data["ip"])
                return send("200 OK", {"paired": True})
            if path == "/control" and self.bridge:
                if self.bridge.management.submit(data["key"], data["value"]):
                    return send("202 Accepted", {"queued": True})
        except (OSError, ValueError, KeyError, TypeError, requests.RequestException):
            pass
        return send("400 Bad Request", {"error": "Request could not be completed"})


def prepare(options, supervisor, folder):
    from waitress import create_server

    setup = Setup(options, folder)
    server = create_server(setup, host="0.0.0.0", port=8099, max_request_body_size=2048)
    threading.Thread(target=server.run, daemon=True, name="ingress").start()
    if not setup.ready.is_set():
        print("Open the app web interface to pair your Nanoleaf controller.")
    setup.ready.wait()
    RUNTIME.update(nanoleaf_ip=setup.ip, nanoleaf_token=setup.token)
    while True:
        try:
            RUNTIME.update(mqtt_service(options, supervisor))
            setup.message = "Reading the panel layout"
            return setup
        except (ValueError, KeyError, TypeError, requests.RequestException):
            setup.message = "Waiting for the Supervisor MQTT service. Check Mosquitto or enter a broker in Configuration."
            print("Waiting for Supervisor MQTT service. Retrying in 10 seconds.")
            time.sleep(10)
