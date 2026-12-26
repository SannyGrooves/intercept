"""RF control-link detector — rtl_433 on 433/868 MHz."""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import shutil
import subprocess
import threading
from datetime import datetime, timezone

from utils.process import register_process, safe_terminate

from .models import RFObservation
from .signatures import match_signature

logger = logging.getLogger("intercept.drone.rf_detector")

_DRONE_FREQ_RANGES_HZ = [
    (433_000_000, 435_000_000),
    (868_000_000, 869_000_000),
]


def _in_drone_band(freq_hz: int) -> bool:
    return any(lo <= freq_hz <= hi for lo, hi in _DRONE_FREQ_RANGES_HZ)


class RFDetector:
    def __init__(self, output_queue: queue.Queue) -> None:
        self._queue = output_queue
        self._stop_event = threading.Event()
        self._stop_event.set()  # starts in stopped state
        self._proc_lock = threading.Lock()
        self._rtl_proc: subprocess.Popen | None = None
        self._threads: list[threading.Thread] = []

    @property
    def running(self) -> bool:
        return not self._stop_event.is_set()

    def _handle_rtl433_line(self, line: str) -> None:
        try:
            data = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            return
        freq = data.get("freq")
        rssi = data.get("rssi")
        if freq is None or rssi is None:
            return
        freq_hz = int(float(freq))
        if not _in_drone_band(freq_hz):
            return
        protocol = match_signature(freq_hz)
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(
                RFObservation(
                    frequency_hz=freq_hz,
                    protocol=protocol,
                    rssi=float(rssi),
                    hardware="RTL433",
                    timestamp=datetime.now(timezone.utc),
                )
            )

    def _run_rtl433(self, device_index: int) -> None:
        rtl_bin = shutil.which("rtl_433")
        if not rtl_bin:
            logger.warning("rtl_433 not found — RTL-SDR RF detection disabled")
            return
        cmd = [rtl_bin, "-d", str(device_index), "-F", "json", "-f", "433920000", "-f", "868300000"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            register_process(proc)
            # stop() may have run while this thread was starting; it only
            # terminates processes already published under the lock.
            with self._proc_lock:
                stopped = self._stop_event.is_set()
                if not stopped:
                    self._rtl_proc = proc
            if stopped:
                safe_terminate(proc)
                return
            for raw_line in iter(proc.stdout.readline, b""):
                if self._stop_event.is_set():
                    break
                self._handle_rtl433_line(raw_line.decode("utf-8", errors="replace").strip())
            safe_terminate(proc)
        except Exception as exc:
            logger.warning("rtl_433 error: %s", exc)

    def start(self, rtl_sdr_index: int = 0) -> None:
        """Start rtl_433 on rtl_sdr_index."""
        if self.running:
            return
        self._stop_event.clear()
        thread = threading.Thread(target=self._run_rtl433, args=(rtl_sdr_index,), daemon=True)
        thread.start()
        self._threads.append(thread)

    def stop(self) -> None:
        self._stop_event.set()
        with self._proc_lock:
            rtl_proc = self._rtl_proc
            self._rtl_proc = None
        safe_terminate(rtl_proc)
        self._threads.clear()
