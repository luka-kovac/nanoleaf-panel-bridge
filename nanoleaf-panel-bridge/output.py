"""Serialise hardware writes without holding the framebuffer lock during HTTP."""

import socket
import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    mode: str
    on: bool | None = None
    brightness: int | None = None
    scene: str | None = None
    overlay: str | None = None


class OutputWorker:
    """One replaceable request, one socket owner and one clock for all output."""

    def __init__(self, bridge, fps, refresh, rest_interval, destination):
        self.bridge = bridge
        self.condition = threading.Condition(bridge.lock)
        self.period = 1 / fps
        self.refresh = refresh
        self.rest_interval = rest_interval
        self.rest_ready = 0
        self.destination = destination
        self.thread = threading.Thread(target=self.run, name="nanoleaf-output", daemon=True)
        self.target = None
        self.generation = 0
        self.revision = 0
        self.deadline = None
        self.renew_at = 0
        self.retry = 0
        self.pending = False
        self.closed = False
        self.sock = None

    def request(self, target):
        with self.condition:
            if self.closed:
                return
            self.revision += 1
            # New colours must never postpone a frame or bypass network backoff.
            if target != self.target or target is None:
                if self.target and self.target.mode == "stream":
                    self.bridge.management.end_stream()
                self.generation += 1
                self.target = target
                self.deadline = None if target is None else time.monotonic()
                if target and target.mode == "rest":
                    self.deadline = max(self.deadline, self.rest_ready)
                self.renew_at = 0
                self.retry = 0
                self.pending = target is not None
                self.condition.notify()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        if self.thread.is_alive():
            self.thread.join(timeout=2)

    def run(self):
        try:
            while True:
                with self.condition:
                    if self.closed:
                        return
                    if self.deadline is None:
                        self.close_socket()
                        self.condition.wait()
                        continue
                    delay = self.deadline - time.monotonic()
                    if delay > 0:
                        self.condition.wait(delay)
                        continue
                self.step()
        finally:
            self.close_socket()

    def close_socket(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def current(self, generation):
        with self.condition:
            return not self.closed and generation == self.generation

    def step(self):
        """Process one due request. Only the output thread calls this in production."""
        with self.condition:
            now = time.monotonic()
            if self.closed or self.deadline is None or self.deadline > now:
                return
            target = self.target
            generation = self.generation
            revision = self.revision
            renew = now >= self.renew_at
            activating = self.pending
        try:
            if target.mode != "stream":
                self.close_socket()
            # Refreshing extControl must not replay an old power or brightness
            # command after a user changes the controller independently.
            if (target.mode != "stream" or activating) and (
                target.on is not None or target.brightness is not None
            ):
                self.bridge.set_global_nanoleaf_state(target.on, target.brightness)
            if not self.current(generation):
                return
            if target.mode == "stream":
                if renew:
                    self.bridge.enable_extcontrol()
                if not self.current(generation):
                    return
                if self.sock is None:
                    self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                packet = self.bridge.build_extcontrol_packet(self.bridge.render_snapshot())
                if self.current(generation):
                    self.sock.sendto(packet, self.destination)
                    self.bridge.management.frame()
            elif target.mode == "rest":
                snapshot = self.bridge.render_snapshot()
                if self.current(generation):
                    self.bridge.render_to_nanoleaf_rest(snapshot)
            elif target.scene:
                self.bridge.select_nanoleaf_effect(target.scene)
        except Exception as exc:
            # Requests exceptions also inherit OSError. Both HTTP and UDP errors
            # must leave the latest intent retryable, including a final OFF.
            self.close_socket()
            with self.condition:
                if self.current(generation):
                    self.bridge.management.record(
                        False, error=f"{target.mode}: {type(exc).__name__}"
                    )
                    self.retry = min(15, self.retry * 2 or 1)
                    self.renew_at = 0
                    self.pending = activating
                    self.deadline = time.monotonic() + self.retry
                    print(
                        f"Nanoleaf {target.mode} failed ({type(exc).__name__}), retry in {self.retry}s"
                    )
            return

        with self.condition:
            if not self.current(generation):
                return
            if self.retry or activating:
                self.bridge.management.record(True, self.bridge.management.latency)
            self.retry = 0
            self.pending = False
            if target.mode == "stream":
                if renew:
                    self.renew_at = time.monotonic() + self.refresh
                # Anchor to the scheduled time so OS wake-up jitter does not
                # accumulate. Skip missed frames after a slow request.
                self.deadline += self.period
                finished = time.monotonic()
                if self.deadline <= finished:
                    self.deadline = finished + self.period
                return
            if target.mode == "rest":
                self.rest_ready = now + self.rest_interval
                if revision != self.revision:
                    self.deadline = self.rest_ready
                    self.pending = True
                    return
            self.deadline = None
            self.target = None
