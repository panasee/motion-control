"""SDK-neutral camera contract and serialized, bounded acquisition session.

No DLL or hardware is opened until connect(). Backends own SDK buffer conversion;
consumers receive an owned, contiguous RGB8 image, milliseconds and gain ratio.
There are deliberately no motion-controller imports in this module.
"""
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import logging
import os
from queue import Queue, Empty
from threading import Thread, Lock, Event
import time
from typing import Protocol

import numpy as np

logger = logging.getLogger(__name__)


@contextmanager
def _high_resolution_timer():
    """Request 1 ms timer granularity on Windows so short poll waits don't sleep 15.6 ms."""
    if os.name != "nt":
        yield
        return
    enabled = False
    winmm = None
    try:
        winmm = ctypes.windll.winmm
        enabled = winmm.timeBeginPeriod(1) == 0
    except Exception:
        enabled = False
    try:
        yield
    finally:
        if enabled and winmm is not None:
            try:
                winmm.timeEndPeriod(1)
            except Exception:
                pass


@dataclass(frozen=True)
class CameraFrame:
    rgb: np.ndarray
    metadata: dict


class CameraBackend(Protocol):
    def open(self) -> dict: ...
    def configure(self, exposure_ms: float, gain: float, mode: int) -> dict: ...
    def start(self) -> None: ...
    def poll(self) -> CameraFrame | None: ...
    def stop(self) -> None: ...
    def close(self) -> None: ...


class CameraSession:
    """One worker owns all SDK calls. UI drains events and a latest-frame mailbox.

    Stop/disconnect use out-of-band flags, so neither waits behind a long exposure
    or a queue of controls. The worker polls nonblocking, with an exposure-aware
    timeout. A backend error terminates the session and always attempts cleanup.
    """
    def __init__(self, factory, *, on_update=None):
        self.factory = factory
        self._on_update = on_update
        self.events = Queue()
        self.commands = Queue(maxsize=8)
        self._lock = Lock()
        self._latest = None
        self._disconnect = Event()
        self._stop = Event()
        self.thread = None
        self.display_skipped = 0

    def _notify(self):
        callback = self._on_update
        if callback is not None:
            try:
                callback()
            except Exception:
                logger.exception("Camera update callback failed")

    def _emit(self, event, data):
        self.events.put((event, data))
        self._notify()

    @property
    def alive(self):
        return self.thread is not None and self.thread.is_alive()

    def connect(self):
        if self.alive:
            return
        self._disconnect.clear()
        self._stop.clear()
        self.commands = Queue(maxsize=8)
        self.events = Queue()
        self.clear_frame()
        self.display_skipped = 0
        self.thread = Thread(target=self._run, name="microscope-camera", daemon=False)
        self.thread.start()

    def request(self, command, **values):
        if command == "disconnect":
            self._disconnect.set()
        elif command == "stop":
            self._stop.set()
        elif self.alive:
            self.commands.put_nowait((command, values))

    def clear_frame(self):
        with self._lock:
            self._latest = None

    def take_frame(self):
        with self._lock:
            frame, self._latest = self._latest, None
            return frame

    def _publish(self, frame):
        with self._lock:
            if self._latest is not None:
                self.display_skipped += 1
            self._latest = frame
        self._notify()

    def _run(self):
        backend = None
        streaming = single = False
        with _high_resolution_timer():
            try:
                backend = self.factory()
                settings = backend.open()
                self._emit("ready", settings)
                while not self._disconnect.is_set():
                    if self._stop.is_set():
                        self._stop.clear()
                        backend.stop()
                        streaming = single = False
                        self._emit("idle", None)
                    try:
                        command, values = self.commands.get(timeout=0 if streaming else .02)
                    except Empty:
                        command = None
                    if command == "configure":
                        resume = bool(values.pop("resume", False))
                        backend.stop()
                        streaming = single = False
                        self.clear_frame()
                        settings = backend.configure(**values)
                        if resume and not self._stop.is_set() and not self._disconnect.is_set():
                            self._emit("settings", settings)
                            backend.start()
                            if not self._stop.is_set() and not self._disconnect.is_set():
                                streaming, single = True, False
                                deadline = time.monotonic() + max(5, settings["exposure_ms"] / 1000 + 3)
                                self._emit("streaming", None)
                            else:
                                backend.stop()
                        elif not self._stop.is_set() and not self._disconnect.is_set():
                            self._emit("ready", settings)
                        else:
                            self._emit("settings", settings)
                    elif command in ("preview", "capture"):
                        target_mode = values.get("mode")
                        backend.stop()
                        streaming = single = False
                        self.clear_frame()
                        if target_mode is not None and settings["mode"] != target_mode:
                            settings = backend.configure(
                                exposure_ms=settings["exposure_ms"],
                                gain=settings["gain"],
                                mode=target_mode,
                            )
                            self._emit("settings", settings)
                        if not self._stop.is_set() and not self._disconnect.is_set():
                            backend.start()
                            if not self._stop.is_set() and not self._disconnect.is_set():
                                streaming, single = True, command == "capture"
                                deadline = time.monotonic() + max(5, settings["exposure_ms"] / 1000 + 3)
                                self._emit("capturing" if single else "streaming", None)
                            else:
                                backend.stop()
                    if streaming:
                        poller = getattr(backend, "poll_latest", None) if not single else None
                        frame = poller() if poller is not None else backend.poll()
                        if frame is not None:
                            self._publish(frame)
                            deadline = time.monotonic() + max(5, settings["exposure_ms"] / 1000 + 3)
                            if single:
                                backend.stop()
                                streaming = single = False
                                self._emit("captured", frame.metadata)
                        elif time.monotonic() > deadline:
                            raise TimeoutError("相机取帧超时；请检查 USB 连接及设备占用。")
                        else:
                            self._disconnect.wait(.002)
            except Exception as exc:
                self._emit("error", str(exc))
            finally:
                if backend is not None:
                    try:
                        backend.close()
                    except Exception as exc:
                        self._emit("error", f"相机清理失败：{exc}")
                self._emit("disconnected", None)
