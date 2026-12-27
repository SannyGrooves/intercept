"""Antenna autoscan: find active frequencies for any of the tools."""

from __future__ import annotations

import shutil
import threading

from flask import Blueprint, jsonify, request

import app as app_module
from utils.autoscan import BANDS, BANDS_BY_ID, scanner
from utils.dependencies import install_hint
from utils.responses import api_error, api_success
from utils.validation import validate_device_index, validate_gain, validate_ppm

autoscan_bp = Blueprint("autoscan", __name__, url_prefix="/autoscan")

_start_lock = threading.Lock()


@autoscan_bp.route("/bands")
def bands():
    return jsonify({"bands": BANDS})


@autoscan_bp.route("/status")
def status():
    signals = sorted(scanner.signals(), key=lambda s: s["freq_mhz"])
    return jsonify({**scanner.state, "signals": signals})


@autoscan_bp.route("/start", methods=["POST"])
def start():
    body = request.get_json(silent=True) or {}
    try:
        device = validate_device_index(body.get("device", 0))
        gain = validate_gain(body.get("gain") or 0)
        ppm = validate_ppm(body.get("ppm") or 0)
        threshold = float(body.get("threshold", 10))
        if not 3 <= threshold <= 40:
            raise ValueError("Threshold must be between 3 and 40 dB")
        ids = body.get("bands") or []
        if not isinstance(ids, list) or not ids or any(i not in BANDS_BY_ID for i in ids):
            raise ValueError("Choose at least one known band")
    except (ValueError, TypeError) as exc:
        return api_error(str(exc), 400)

    rtl_power = shutil.which("rtl_power")
    if not rtl_power:
        return api_error(f"rtl_power not found. {install_hint('rtl_power')}", 400, error_type="TOOL_MISSING")

    with _start_lock:
        if scanner.running:
            return api_error("A scan is already running", 409)
        error = app_module.claim_sdr_device(device, "autoscan")
        if error:
            return api_error(error, 409, error_type="DEVICE_BUSY")

        def release():
            # "Stop all" may already have handed the dongle to someone else
            if app_module.get_sdr_device_status().get(f"rtlsdr:{device}") == "autoscan":
                app_module.release_sdr_device(device)

        scanner.start(rtl_power, [BANDS_BY_ID[i] for i in ids], device, gain, ppm, threshold, release)
    return api_success(message="Scan started")


@autoscan_bp.route("/stop", methods=["POST"])
def stop():
    scanner.stop()
    return api_success(message="Scan stopped")


@autoscan_bp.route("/signals", methods=["DELETE"])
def clear():
    scanner.clear()
    return api_success(message="Results cleared")
