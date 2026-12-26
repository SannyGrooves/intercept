"""Drone intelligence routes — 433/868 MHz control link detection with an RTL-SDR."""

from __future__ import annotations

import logging
import queue
import shutil
import threading

from flask import Blueprint, Response, jsonify, request

import app as app_module
from utils.constants import SSE_KEEPALIVE_INTERVAL, SSE_QUEUE_TIMEOUT
from utils.drone.correlator import DroneCorrelator
from utils.drone.rf_detector import RFDetector
from utils.responses import api_error
from utils.sse import sse_stream_fanout
from utils.validation import validate_device_index

logger = logging.getLogger("intercept.drone")

drone_bp = Blueprint("drone", __name__, url_prefix="/drone")

_correlator: DroneCorrelator | None = None
_rf_detector: RFDetector | None = None
_obs_queue: queue.Queue | None = None  # raw observations from scanners/detectors
_relay_thread: threading.Thread | None = None
_drone_running = False
_drone_vectors: list[str] = []  # the detection sources this run started
_claimed_device: int | None = None
_drone_lock = threading.Lock()

_SENTINEL = object()


def _relay_observations() -> None:
    """Read raw observations from _obs_queue and feed them into the correlator."""
    while True:
        obs = _obs_queue.get()
        if obs is _SENTINEL:
            break
        if _correlator is not None:
            _correlator.process(obs)


def _ensure_workers() -> None:
    global _correlator, _rf_detector, _obs_queue, _relay_thread
    if _obs_queue is None:
        _obs_queue = queue.Queue(maxsize=512)
    if _correlator is None:
        _correlator = DroneCorrelator(output_queue=app_module.drone_queue)
    if _rf_detector is None:
        _rf_detector = RFDetector(output_queue=_obs_queue)
    if _relay_thread is None or not _relay_thread.is_alive():
        _relay_thread = threading.Thread(target=_relay_observations, daemon=True)
        _relay_thread.start()


@drone_bp.route("/devices")
def devices():
    """Return available SDR devices for drone detection."""
    result: dict = {"sdr_devices": []}

    # SDR devices
    try:
        from utils.sdr import SDRFactory

        for sdr in SDRFactory.detect_devices():
            sdr_type = sdr.sdr_type.value if hasattr(sdr.sdr_type, "value") else str(sdr.sdr_type)
            display = sdr.name
            if sdr.serial and sdr.serial not in ("N/A", "Unknown"):
                display = f"{sdr.name} (SN: {sdr.serial[-8:]})"
            result["sdr_devices"].append(
                {"index": sdr.index, "name": sdr.name, "display_name": display, "type": sdr_type}
            )
    except Exception:
        pass

    return jsonify({"status": "ok", "devices": result})


@drone_bp.route("/status")
def status():
    return jsonify(
        {
            "running": _drone_running,
            "vectors": list(_drone_vectors),
            "contact_count": len(_correlator.get_all()) if _correlator else 0,
        }
    )


@drone_bp.route("/contacts")
def contacts():
    if not _correlator:
        return jsonify([])
    return jsonify(_correlator.get_all())


@drone_bp.route("/start", methods=["POST"])
def start():
    """Start rtl_433 on a free RTL-SDR, or fail saying why it cannot run."""
    global _drone_running, _claimed_device
    body = request.json or {}
    try:
        rtl_index = validate_device_index(body.get("rtl_sdr_index", 0))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    with _drone_lock:
        if _drone_running:
            return jsonify({"status": "ok", "running": True, "vectors": list(_drone_vectors)})

        if not shutil.which("rtl_433"):
            return api_error("Drone detection needs rtl_433, which was not found.", 400, error_type="TOOL_MISSING")
        error = app_module.claim_sdr_device(rtl_index, "drone")
        if error:
            return api_error(f"433/868 MHz: {error}", 400, error_type="TOOL_MISSING")

        _ensure_workers()
        _rf_detector.start(rtl_sdr_index=rtl_index)
        _claimed_device = rtl_index
        _drone_vectors[:] = ["RTL433"]
        _drone_running = True
        logger.info("Drone detection started on RTL-SDR %s", rtl_index)

    return jsonify({"status": "ok", "running": True, "vectors": ["RTL433"], "unavailable": []})


@drone_bp.route("/stop", methods=["POST"])
def stop():
    global _drone_running, _claimed_device
    with _drone_lock:
        if _rf_detector:
            _rf_detector.stop()
        if _obs_queue is not None:
            _obs_queue.put_nowait(_SENTINEL)
        if _claimed_device is not None:
            app_module.release_sdr_device(_claimed_device)
            _claimed_device = None
        _drone_vectors.clear()
        _drone_running = False
    logger.info("Drone detection stopped")
    return jsonify({"status": "ok", "running": False})


@drone_bp.route("/stream")
def stream():
    return Response(
        sse_stream_fanout(
            source_queue=app_module.drone_queue,
            channel_key="drone",
            timeout=SSE_QUEUE_TIMEOUT,
            keepalive_interval=SSE_KEEPALIVE_INTERVAL,
        ),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
