import threading
import time
from unittest.mock import patch

import pytest

import app as app_module
from utils import autoscan


def _csv(peak_at=3):
    values = ["-40"] * 20
    values[peak_at] = values[peak_at + 1] = "-10"
    values[peak_at + 1] = "-12"
    return "2026-12-27, 10:00:00, 433000000, 433200000, 10000.00, 100, " + ", ".join(values) + "\n"


class FakeProcess:
    pid = 4242

    def __init__(self, cmd, **kwargs):
        self.returncode = 0
        self.stdin = self.stdout = self.stderr = None

    def communicate(self, timeout=None):
        time.sleep(0.02)
        return _csv(), ""

    def poll(self):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


def test_find_signals_merges_neighbouring_bins():
    found = autoscan.find_signals(autoscan.parse_power_csv(_csv()), 10, 10000)
    assert [(s["freq_mhz"], s["snr_db"]) for s in found] == [(433.03, 30.0)]


def test_noise_and_broken_lines_give_nothing():
    flat = "d, t, 1, 2, 10, 1, " + ", ".join(["-40"] * 20)
    assert autoscan.find_signals(autoscan.parse_power_csv(flat + "\nrubbish\n"), 10, 10) == []


def test_wide_bands_are_swept_in_pieces():
    pieces = autoscan.chunks(autoscan.BANDS_BY_ID["all"])
    assert pieces[0][0] == 24.0 and pieces[-1][1] == 1766.0
    assert all(end - start <= autoscan.CHUNK_MHZ for start, end in pieces)


def test_results_are_merged_and_survive_a_restart(tmp_path):
    store = tmp_path / "scan.json"
    band = autoscan.BANDS_BY_ID["ism433"]
    found = autoscan.find_signals(autoscan.parse_power_csv(_csv()), 10, 10000)
    first = autoscan.Autoscan(store)
    assert first.record(found, band) == 1
    assert first.record(found, band) == 0
    assert autoscan.Autoscan(store).signals()[0]["seen"] == 2


@pytest.fixture
def scanning(tmp_path, monkeypatch):
    monkeypatch.setattr(autoscan.scanner, "store", tmp_path / "scan.json")
    monkeypatch.setattr(autoscan.scanner, "_signals", None)
    app_module.sdr_device_registry.clear()
    with (
        patch("routes.autoscan.shutil.which", return_value="/usr/bin/rtl_power"),
        patch("utils.autoscan.subprocess.Popen", FakeProcess),
        patch.object(app_module, "claim_sdr_device", side_effect=_claim),
    ):
        yield
    autoscan.scanner.stop()
    app_module.sdr_device_registry.clear()


def _claim(device, mode, sdr_type="rtlsdr"):
    key = f"{sdr_type}:{device}"
    if key in app_module.sdr_device_registry:
        return f"in use by {app_module.sdr_device_registry[key]}"
    app_module.sdr_device_registry[key] = mode
    return None


def _wait(predicate):
    deadline = time.time() + 5
    while not predicate():
        assert time.time() < deadline
        time.sleep(0.02)


def test_scan_finds_signals_and_frees_the_dongle(client, scanning):
    assert client.post("/autoscan/start", json={"bands": ["ism433"]}).status_code == 200
    _wait(lambda: client.get("/autoscan/status").get_json()["signals"])
    assert app_module.sdr_device_registry == {"rtlsdr:0": "autoscan"}
    assert client.post("/autoscan/start", json={"bands": ["ism433"]}).status_code == 409
    client.post("/autoscan/stop")
    assert app_module.sdr_device_registry == {}
    assert client.get("/autoscan/status").get_json()["running"] is False


def test_busy_dongle_and_bad_input_are_refused(client, scanning):
    assert client.post("/autoscan/start", json={"bands": ["nope"]}).status_code == 400
    app_module.sdr_device_registry["rtlsdr:0"] = "pager"
    response = client.post("/autoscan/start", json={"bands": ["ism433"]})
    assert response.status_code == 409 and "pager" in response.get_json()["message"]


def test_stop_all_stops_the_scan(client, scanning):
    client.post("/autoscan/start", json={"bands": ["ism433"]})
    with patch("app.subprocess.run"):
        client.post("/killall")
    assert autoscan.scanner.running is False
    assert not [t for t in threading.enumerate() if t is autoscan.scanner._thread and t.is_alive()]


def test_stop_interrupts_a_running_sweep(tmp_path):
    """A real child process: stop must end the sweep that is being read."""
    tool = tmp_path / "rtl_power"
    tool.write_text("#!/bin/sh\nexec sleep 30\n")
    tool.chmod(0o755)
    scan = autoscan.Autoscan(tmp_path / "scan.json")
    released = threading.Event()
    scan.start(str(tool), [autoscan.BANDS_BY_ID["ism433"]], 0, 0, 0, 10, released.set)
    _wait(lambda: scan._process is not None)
    started = time.time()
    scan.stop()
    assert time.time() - started < 3
    assert released.is_set() and scan.running is False and scan.state["error"] is None
