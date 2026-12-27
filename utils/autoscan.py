"""Automatic band scanner: sweep bands with rtl_power and keep every signal found.

Modelled on the Autoscan of https://github.com/SannyGrooves/sdr-radio-dashboard:
it searches for as long as you like and remembers what it hears.
"""

from __future__ import annotations

import json
import logging
import statistics
import subprocess
import threading
import time
from pathlib import Path

from utils.process import register_process, safe_terminate, unregister_process

logger = logging.getLogger("intercept.autoscan")

TUNER_MIN_MHZ = 24.0
TUNER_MAX_MHZ = 1766.0
CHUNK_MHZ = 50.0  # wide ranges are swept in pieces, so progress shows and stop is quick
MAX_SIGNALS = 2000
STORE = Path(__file__).resolve().parent.parent / "instance" / "autoscan.json"


def _band(band_id, name, start, end, step_khz, modes):
    return {"id": band_id, "name": name, "start": start, "end": end, "step_khz": step_khz, "modes": modes}


# "modes" are the intercept tools that preselect the band
BANDS = [
    _band("fm", "FM broadcast", 87.5, 108.0, 50, []),
    _band("air", "Airband VHF", 118.0, 137.0, 12.5, ["waterfall", "adsb"]),
    _band("wxsat", "Weather satellites", 137.0, 138.0, 5, ["weathersat", "satellite"]),
    _band("meteor", "Meteor scatter (GRAVES)", 143.0, 143.1, 1, ["meteor"]),
    _band("2m", "2 m amateur / ISS", 144.0, 146.0, 5, ["aprs", "sstv", "sstv_general", "morse"]),
    _band("marine", "Marine VHF / AIS", 156.0, 162.05, 12.5, ["ais"]),
    _band("pager_vhf", "Pagers VHF / P2000", 169.4, 169.825, 6.25, ["pager"]),
    _band("milair", "Military airband UHF", 225.0, 400.0, 50, []),
    _band("sonde", "Radiosondes", 400.0, 406.0, 10, ["radiosonde"]),
    _band("70cm", "70 cm amateur", 430.0, 440.0, 12.5, ["morse", "sstv_general"]),
    _band("ism433", "433 MHz ISM", 433.05, 434.79, 10, ["sensor", "ook", "drone", "tscm"]),
    _band("pmr", "PMR446", 446.0, 446.2, 6.25, ["waterfall"]),
    _band("pager_uhf", "Pagers UHF", 465.9, 466.25, 6.25, ["pager"]),
    _band("ism868", "868 MHz ISM", 863.0, 870.0, 12.5, ["sensor", "ook", "drone", "tscm"]),
    _band("ism915", "915 MHz ISM / US meters", 902.0, 928.0, 50, ["rtlamr"]),
    _band("adsb", "ADS-B 1090", 1089.0, 1091.0, 50, ["adsb"]),
    _band("all", "Whole tuner range (slow)", TUNER_MIN_MHZ, TUNER_MAX_MHZ, 100, []),
]
BANDS_BY_ID = {b["id"]: b for b in BANDS}


def chunks(band: dict) -> list[tuple[float, float]]:
    """Split a band into pieces of at most CHUNK_MHZ."""
    start, out = band["start"], []
    while start < band["end"] - 1e-9:
        end = min(start + CHUNK_MHZ, band["end"])
        out.append((start, end))
        start = end
    return out


def parse_power_csv(text: str) -> dict[int, float]:
    """rtl_power CSV -> {frequency in Hz: strongest power in dB}."""
    bins: dict[int, float] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            continue
        try:
            low, step = float(parts[2]), float(parts[4])
            values = [float(v) for v in parts[6:]]
        except ValueError:
            continue
        for i, db in enumerate(values):
            if db != db or db in (float("inf"), float("-inf")):
                continue
            freq = int(round(low + i * step))
            if freq not in bins or db > bins[freq]:
                bins[freq] = db
    return bins


def find_signals(bins: dict[int, float], threshold_db: float, step_hz: float) -> list[dict]:
    """Peaks that stand threshold_db above the noise floor; neighbours are one signal."""
    if len(bins) < 8:
        return []
    floor = statistics.median(bins.values())
    signals: list[dict] = []
    run: list[tuple[int, float]] = []

    def close() -> None:
        if not run:
            return
        freq, db = max(run, key=lambda item: item[1])
        signals.append(
            {
                "freq_mhz": round(freq / 1e6, 4),
                "power_db": round(db, 1),
                "snr_db": round(db - floor, 1),
                "width_khz": round((run[-1][0] - run[0][0] + step_hz) / 1e3, 1),
            }
        )
        run.clear()

    for freq in sorted(bins):
        if bins[freq] - floor < threshold_db:
            continue
        if run and freq - run[-1][0] > step_hz * 2.5:
            close()
        run.append((freq, bins[freq]))
    close()
    return signals


class Autoscan:
    """One background scan at a time; results survive restarts."""

    def __init__(self, store: Path = STORE):
        self.store = store
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None
        self._signals: list[dict] | None = None
        self.state = {"running": False, "band": None, "rounds": 0, "new": 0, "error": None}

    # -- stored signals ------------------------------------------------------

    def signals(self) -> list[dict]:
        with self._lock:
            if self._signals is None:
                try:
                    self._signals = json.loads(self.store.read_text())
                except (OSError, ValueError):
                    self._signals = []
            return [dict(s) for s in self._signals]

    def clear(self) -> None:
        with self._lock:
            self._signals = []
            self._save()

    def _save(self) -> None:
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.store.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._signals))
            tmp.replace(self.store)
        except OSError as exc:
            logger.warning("Could not save scan results: %s", exc)
            self.state["error"] = f"Results could not be saved: {exc}"

    def record(self, found: list[dict], band: dict) -> int:
        """Merge one sweep into the stored list; return how many are new."""
        self.signals()
        tolerance = max(band["step_khz"] * 1.5, 5.0) / 1e3
        now, new = time.time(), 0
        with self._lock:
            for sig in found:
                known = next((s for s in self._signals if abs(s["freq_mhz"] - sig["freq_mhz"]) <= tolerance), None)
                if known:
                    known["seen"] += 1
                    known["last_seen"] = now
                    if sig["snr_db"] > known["snr_db"]:
                        known.update(sig)
                elif len(self._signals) < MAX_SIGNALS:
                    self._signals.append({**sig, "band": band["id"], "seen": 1, "first_seen": now, "last_seen": now})
                    new += 1
            self._save()
        return new

    # -- scanning ------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.state["running"]

    def start(self, rtl_power: str, bands: list[dict], device: int, gain: float, ppm: int, threshold: float, on_exit):
        with self._lock:
            if self.running:
                raise RuntimeError("A scan is already running")
            self._stop = threading.Event()
            self.state = {"running": True, "band": bands[0]["name"], "rounds": 0, "new": 0, "error": None}
            self._thread = threading.Thread(
                target=self._run,
                args=(self._stop, rtl_power, bands, device, gain, ppm, threshold, on_exit),
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            process, thread = self._process, self._thread
        # Only signal rtl_power here. The scan thread is reading its pipes, and
        # closing them from this thread can leave that read hanging.
        if process and process.poll() is None:
            process.terminate()
        if thread and thread is not threading.current_thread():
            thread.join(timeout=3)
            if thread.is_alive() and process:
                process.kill()
                thread.join(timeout=3)

    def _sweep(self, stop, rtl_power, band, start, end, device, gain, ppm) -> str | None:
        width = end - start
        seconds = max(2, int(width / 5))
        cmd = [
            rtl_power,
            "-f", f"{start:.4f}M:{end:.4f}M:{band['step_khz']}k",
            "-i", str(seconds), "-1",
            "-c", "25%",
            "-d", str(device),
            "-p", str(ppm),
        ]  # fmt: skip
        if gain:
            cmd += ["-g", str(gain)]
        cmd.append("-")
        with self._lock:
            if stop.is_set():
                return None
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
            self._process = process
        register_process(process)
        try:
            out, err = process.communicate(timeout=seconds + 30 + width)
        except subprocess.TimeoutExpired:
            safe_terminate(process)
            raise RuntimeError("rtl_power did not finish; unplug and replug the dongle") from None
        finally:
            unregister_process(process)
        if stop.is_set():
            return None
        if process.returncode != 0 or not out.strip():
            lines = [line for line in (err or "").splitlines() if line.strip()]
            raise RuntimeError(f"rtl_power failed: {lines[-1] if lines else 'no data from the dongle'}")
        return out

    def _run(self, stop, rtl_power, bands, device, gain, ppm, threshold, on_exit) -> None:
        try:
            while not stop.is_set():
                for band in bands:
                    for start, end in chunks(band):
                        self.state["band"] = f"{band['name']} ({start:g}-{end:g} MHz)"
                        out = self._sweep(stop, rtl_power, band, start, end, device, gain, ppm)
                        if out is None:
                            return
                        found = find_signals(parse_power_csv(out), threshold, band["step_khz"] * 1e3)
                        self.state["new"] += self.record(found, band)
                self.state["rounds"] += 1
                stop.wait(0.5)
        except Exception as exc:
            logger.warning("Autoscan stopped: %s", exc)
            self.state["error"] = str(exc)
        finally:
            self._process = None
            on_exit()
            self.state["running"] = False


scanner = Autoscan()
