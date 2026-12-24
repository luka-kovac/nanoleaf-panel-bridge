"""Coalesce feedback and persistence independently of Nanoleaf output."""

import threading
import time
from collections import deque


class ReportingWorker:
    # These deadlines only affect local storage and Home Assistant feedback.
    # Silence is never interpreted as permission to send a lighting command.
    BURST_WINDOW = 0.25
    QUIET = 0.6
    PUBLISH_INTERVAL = 0.5
    PREVIEW_INTERVAL = 1.0
    SAVE_INTERVAL = 2.0

    def __init__(self, bridge, preview_delay):
        self.bridge = bridge
        self.preview_delay = preview_delay
        self.condition = threading.Condition(bridge.lock)
        self.thread = threading.Thread(target=self.run, name="nanoleaf-reporting", daemon=True)
        self.recent = deque(maxlen=3)
        self.changed = set()
        self.rapid = False
        self.last_publish = self.last_preview = float("-inf")
        self.publish_at = self.preview_at = self.save_at = self.quiet_at = None
        self.closed = False

    def changed_panels(self, panel_ids, urgent=False):
        with self.condition:
            now = time.monotonic()
            self.recent.append(now)
            if len(self.recent) == 3 and now - self.recent[0] <= self.BURST_WINDOW:
                self.rapid = True
            self.changed.update(panel_ids)
            self.quiet_at = now + self.QUIET
            if not self.rapid or urgent:
                self.publish_at = now
            elif self.publish_at is None:
                self.publish_at = max(now, self.last_publish + self.PUBLISH_INTERVAL)
            if self.preview_delay is not None:
                if self.rapid:
                    self.preview_at = max(now, self.last_preview + self.PREVIEW_INTERVAL)
                elif self.preview_at is None:
                    self.preview_at = now + self.preview_delay
            if self.save_at is None:
                self.save_at = now + self.SAVE_INTERVAL
            self.condition.notify()

    def preview(self, immediate):
        if self.preview_delay is None:
            return
        with self.condition:
            if immediate or self.preview_at is None:
                self.preview_at = time.monotonic() + (0 if immediate else self.preview_delay)
                self.condition.notify()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        if self.thread.is_alive():
            self.thread.join()
        self.flush(force=True)

    def run(self):
        while True:
            with self.condition:
                if self.closed:
                    return
                deadlines = [
                    t
                    for t in (self.publish_at, self.preview_at, self.save_at, self.quiet_at)
                    if t is not None
                ]
                if not deadlines:
                    self.condition.wait()
                    continue
                delay = min(deadlines) - time.monotonic()
                if delay > 0:
                    self.condition.wait(delay)
                    continue
            self.flush()

    def flush(self, force=False):
        with self.condition:
            now = time.monotonic()
            if force or (self.quiet_at is not None and now >= self.quiet_at):
                force = True
                self.quiet_at = None
                self.recent.clear()
                self.rapid = False

            def due(deadline):
                return deadline is not None and (force or deadline <= now)

            changed = set()
            if due(self.publish_at):
                changed, self.changed = self.changed, set()
                self.publish_at = None
                self.last_publish = now
            preview = due(self.preview_at)
            if preview:
                self.preview_at = None
                self.last_preview = now
            save = due(self.save_at)
            if save:
                self.save_at = None

        # Snapshot under the state lock inside the bridge. Never hold that lock
        # during disk writes, preview generation or MQTT network operations.
        if changed:
            try:
                self.bridge.publish_changes(changed)
            except Exception as exc:
                print(f"State publication failed ({type(exc).__name__})")
                with self.condition:
                    self.changed.update(changed)
                    if self.publish_at is None:
                        self.publish_at = now + 1
        if preview:
            try:
                self.bridge.publish_preview_image()
            except Exception as exc:
                print(f"Preview publication failed ({type(exc).__name__})")
        if save and not self.bridge.save_state():
            with self.condition:
                if self.save_at is None:
                    self.save_at = now + self.SAVE_INTERVAL
