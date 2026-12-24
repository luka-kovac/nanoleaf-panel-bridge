"""Optional Python 3.12 smoke test with a local MQTT 5 broker and fake Shapes."""

import asyncio
import json
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import mqttools

HOST = "127.0.0.1"
APP = Path(__file__).resolve().parents[1] / "nanoleaf-panel-bridge"
TOPIC = "nanoleaf_bridge/shapes"


class Controller(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        self.reply(
            {
                "layout": {"positionData": [{"panelId": i, "x": i * 10} for i in range(1, 10)]},
                "state": {"on": {"value": self.server.power}, "brightness": {"value": 100}},
                "effectsList": ["Aurora"],
                "select": self.server.effect,
            }[self.path.split("/")[-1]]
        )

    def do_PUT(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "on" in data:
            self.server.power = data["on"]["value"]
        if "select" in data:
            self.server.effect = data["select"]
        if "write" in data:
            self.server.effect = data["write"]["animType"]
        self.reply({})


class Receiver(asyncio.DatagramProtocol):
    def __init__(self):
        self.frames = []

    def datagram_received(self, data, addr):
        self.frames.append((time.monotonic(), data))


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


async def exercise(directory, controller, port, receiver, udp_port):
    options = directory / "options.json"
    state = directory / "saved.json"
    options.write_text(
        json.dumps(
            {
                "nanoleaf_ip": HOST,
                "nanoleaf_token": "test",
                "mqtt_host": HOST,
                "mqtt_port": port,
                "extcontrol_port": udp_port,
                "state_file": str(state),
                "global_sync_interval_seconds": 1,
                "zones": [
                    {
                        "name": "Top",
                        "id": "top",
                        "panels": [1, 2, 3, 4, 5],
                        "brightness_multiplier": 0.7,
                    }
                ],
            }
        )
    )
    client = mqttools.Client(HOST, port)
    await client.start()
    await client.subscribe(f"{TOPIC}/#")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-Bu",
        "-c",
        f'import bridge; bridge.NANOLEAF_BASE_URL="http://{HOST}:{controller.server_port}"; bridge.main()',
        cwd=APP,
        env={"ADDON_OPTIONS_FILE": str(options)},
    )
    try:
        async with asyncio.timeout(6):
            while (await client.messages.get()).topic != f"{TOPIC}/zone/top/state":
                pass

        def send(topic, **data):
            client.publish(mqttools.Message(f"{TOPIC}/{topic}", json.dumps(data).encode()))

        start = time.monotonic()
        for i in range(250):
            send("zone/top/set", brightness=255, color={"r": i, "g": 0, "b": 150})
            await asyncio.sleep(max(0, start + (i + 1) / 25 - time.monotonic()))
        frames = receiver.frames
        assert len(frames) >= 200, len(frames)
        latency = frames[0][0] - start
        assert latency < 1
        print(f"First UDP frame in {latency * 1000:.1f} ms, {len(frames)} frames over 10 s")
        await asyncio.sleep(0.85)
        assert frames[-1][1][4:7] == bytes([174, 0, 105])
        assert json.loads(state.read_text())["1"]["color"]["r"] == 249
        send("zone/top/set", state="ON", brightness=200, color={"r": 255, "g": 255, "b": 255})
        await until(lambda: frames[-1][1][4:7] == bytes([140] * 3))
        diagnostics = []
        async with asyncio.timeout(3):
            while True:
                message = await client.messages.get()
                if message.topic == f"{TOPIC}/diagnostics":
                    sample = json.loads(message.message)
                    diagnostics.append(sample)
                    if sample["mode"] == "Entertainment" and sample["fps"] >= 18:
                        break
        print(
            f"Stream diagnostics: {diagnostics[-1]['fps']} fps, {diagnostics[-1]['commands']} commands/s"
        )
        client.publish(mqttools.Message(f"{TOPIC}/control/scale_top/set", b"40"))
        await until(lambda: frames[-1][1][4:7] == bytes([80] * 3))
        client.publish(mqttools.Message(f"{TOPIC}/control/stream_fps/set", b"12"))
        await asyncio.sleep(0.2)
        count = len(frames)
        await asyncio.sleep(1)
        assert 9 <= len(frames) - count <= 15
        send("zone/top/set", state="OFF", brightness=150)
        await until(lambda: not controller.power)
        send("set", state="ON", effect="Aurora")
        await until(lambda: controller.effect == "Aurora")
        count = len(frames)
        await asyncio.sleep(0.8)
        assert controller.power and controller.effect == "Aurora" and count == len(frames)
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 6)
        await client.stop()
    assert process.returncode == 0
    assert json.loads(state.read_text())["1"]["state"] == "OFF"


async def main():
    broker = mqttools.Broker((HOST, 0))

    # Explicitly close each writer before waiting for the listening socket.
    async def serve(reader, writer):
        try:
            await broker.serve_client(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    listener = await asyncio.start_server(serve, HOST, 0)
    _, port = listener.sockets[0].getsockname()
    transport, receiver = await asyncio.get_running_loop().create_datagram_endpoint(
        Receiver, local_addr=(HOST, 0)
    )
    try:
        with (
            tempfile.TemporaryDirectory() as directory,
            ThreadingHTTPServer((HOST, 0), Controller) as server,
        ):
            server.power = False
            server.effect = "extControl"
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                await exercise(
                    Path(directory), server, port, receiver, transport.get_extra_info("sockname")[1]
                )
            finally:
                server.shutdown()
    finally:
        transport.close()
        listener.close()
        await asyncio.wait_for(listener.wait_closed(), 3)


if __name__ == "__main__":
    asyncio.run(main())
