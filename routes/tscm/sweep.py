"""
TSCM Sweep Routes

Handles /sweep/*, /status, /devices, /presets/*, /feed/*,
/capabilities, and /sweep/<id>/capabilities endpoints.
"""

from __future__ import annotations

import logging
import os

from flask import Response, jsonify, request

from data.tscm_frequencies import get_all_sweep_presets, get_sweep_preset
from routes.tscm import (
    _baseline_recorder,
    _emit_event,
    _start_sweep_internal,
    tscm_bp,
)
from utils.database import get_tscm_sweep, update_tscm_sweep
from utils.sse import sse_stream_fanout

logger = logging.getLogger("intercept.tscm")


@tscm_bp.route("/status")
def tscm_status():
    """Check if any TSCM operation is currently running."""
    import routes.tscm as _tscm_pkg

    return jsonify({"running": _tscm_pkg._sweep_running})


@tscm_bp.route("/sweep/start", methods=["POST"])
def start_sweep():
    """Start a TSCM sweep."""
    data = request.get_json() or {}
    sweep_type = data.get("sweep_type", "standard")
    baseline_id = data.get("baseline_id")
    if baseline_id in ("", None):
        baseline_id = None
    wifi_enabled = False  # no WiFi scanning on an RTL-SDR
    bt_enabled = False  # no Bluetooth scanning on an RTL-SDR
    rf_enabled = data.get("rf", True)
    verbose_results = bool(data.get("verbose_results", False))

    # Get interface selections
    wifi_interface = data.get("wifi_interface", "")
    bt_interface = data.get("bt_interface", "")
    sdr_device = data.get("sdr_device")

    # Validate custom frequency ranges if provided
    custom_ranges = None
    if sweep_type == "custom":
        raw_ranges = data.get("custom_ranges") or []
        validated = []
        for rng in raw_ranges:
            try:
                start = float(rng.get("start", 0))
                end = float(rng.get("end", 0))
                step = float(rng.get("step", 0.1))
                if 0 < start < end <= 6000:
                    validated.append(
                        {
                            "start": start,
                            "end": end,
                            "step": step,
                            "name": rng.get("name") or f"{start:.0f}–{end:.0f} MHz",
                        }
                    )
            except (TypeError, ValueError):
                pass
        if not validated:
            return jsonify({"status": "error", "message": "custom sweep requires valid start/end MHz"}), 400
        custom_ranges = validated

    result = _start_sweep_internal(
        sweep_type=sweep_type,
        baseline_id=baseline_id,
        wifi_enabled=wifi_enabled,
        bt_enabled=bt_enabled,
        rf_enabled=rf_enabled,
        wifi_interface=wifi_interface,
        bt_interface=bt_interface,
        sdr_device=sdr_device,
        verbose_results=verbose_results,
        custom_ranges=custom_ranges,
    )
    http_status = result.pop("http_status", 200)
    return jsonify(result), http_status


@tscm_bp.route("/sweep/stop", methods=["POST"])
def stop_sweep():
    """Stop the current TSCM sweep."""
    import routes.tscm as _tscm_pkg

    if not _tscm_pkg._sweep_running:
        return jsonify({"status": "error", "message": "No sweep running"})

    _tscm_pkg._sweep_running = False

    if _tscm_pkg._current_sweep_id:
        update_tscm_sweep(_tscm_pkg._current_sweep_id, status="aborted", completed=True)

    _emit_event("sweep_stopped", {"reason": "user_requested"})

    logger.info("TSCM sweep stopped by user")

    return jsonify({"status": "success", "message": "Sweep stopped"})


@tscm_bp.route("/sweeps")
def list_sweeps():
    """Recent sweeps, newest first, with what each detected (limit: 1-500, default 50)."""
    from utils.database import get_tscm_sweeps

    limit = request.args.get("limit", 50, type=int)
    limit = max(1, min(50 if limit is None else limit, 500))
    return jsonify({"status": "success", "sweeps": get_tscm_sweeps(limit)})


@tscm_bp.route("/sweep/status")
def sweep_status():
    """Get current sweep status."""
    import routes.tscm as _tscm_pkg

    status = {
        "running": _tscm_pkg._sweep_running,
        "sweep_id": _tscm_pkg._current_sweep_id,
    }

    if _tscm_pkg._current_sweep_id:
        sweep = get_tscm_sweep(_tscm_pkg._current_sweep_id)
        if sweep:
            status["sweep"] = sweep

    return jsonify(status)


@tscm_bp.route("/sweep/stream")
def sweep_stream():
    """SSE stream for real-time sweep updates."""

    import routes.tscm as _tscm_pkg

    return Response(
        sse_stream_fanout(
            source_queue=_tscm_pkg.tscm_queue,
            channel_key="tscm",
            timeout=1.0,
            keepalive_interval=30.0,
        ),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@tscm_bp.route("/devices")
def get_tscm_devices():
    """Get available scanning devices for TSCM sweeps."""
    devices = {"wifi_interfaces": [], "bt_adapters": [], "sdr_devices": []}

    # Detect SDR devices
    try:
        from utils.sdr import SDRFactory

        sdr_list = SDRFactory.detect_devices()
        for sdr in sdr_list:
            # SDRDevice is a dataclass with attributes, not a dict
            sdr_type_name = sdr.sdr_type.value if hasattr(sdr.sdr_type, "value") else str(sdr.sdr_type)
            # Create a friendly display name
            display_name = sdr.name
            if sdr.serial and sdr.serial not in ("N/A", "Unknown"):
                display_name = f"{sdr.name} (SN: {sdr.serial[-8:]})"
            devices["sdr_devices"].append(
                {
                    "index": sdr.index,
                    "name": sdr.name,
                    "display_name": display_name,
                    "type": sdr_type_name,
                    "serial": sdr.serial,
                    "driver": sdr.driver,
                }
            )
    except ImportError:
        logger.debug("SDR module not available")
    except Exception as e:
        logger.warning(f"Error detecting SDR devices: {e}")

    # Check if running as root
    from flask import current_app

    running_as_root = current_app.config.get("RUNNING_AS_ROOT", os.geteuid() == 0)

    warnings = []
    if not running_as_root:
        warnings.append(
            {
                "type": "privileges",
                "message": "Not running as root. Some systems need sudo for USB SDR access.",
                "action": "Run with: sudo -E venv/bin/python intercept.py",
            }
        )

    return jsonify({"status": "success", "devices": devices, "running_as_root": running_as_root, "warnings": warnings})


# =============================================================================
# Preset Endpoints
# =============================================================================


@tscm_bp.route("/presets")
def list_presets():
    """List available sweep presets."""
    presets = get_all_sweep_presets()
    return jsonify({"status": "success", "presets": presets})


@tscm_bp.route("/presets/<preset_name>")
def get_preset(preset_name: str):
    """Get details for a specific preset."""
    preset = get_sweep_preset(preset_name)
    if not preset:
        return jsonify({"status": "error", "message": "Preset not found"}), 404

    return jsonify({"status": "success", "preset": preset})


# =============================================================================
# Data Feed Endpoints (for adding data during sweeps/baselines)
# =============================================================================


@tscm_bp.route("/feed/wifi", methods=["POST"])
def feed_wifi():
    """Feed WiFi device data for baseline recording."""

    data = request.get_json()
    if data:
        if data.get("is_client"):
            _baseline_recorder.add_wifi_client(data)
        else:
            _baseline_recorder.add_wifi_device(data)
    return jsonify({"status": "success"})


@tscm_bp.route("/feed/bluetooth", methods=["POST"])
def feed_bluetooth():
    """Feed Bluetooth device data for baseline recording."""

    data = request.get_json()
    if data:
        _baseline_recorder.add_bt_device(data)
    return jsonify({"status": "success"})


@tscm_bp.route("/feed/rf", methods=["POST"])
def feed_rf():
    """Feed RF signal data for baseline recording."""

    data = request.get_json()
    if data:
        _baseline_recorder.add_rf_signal(data)
    return jsonify({"status": "success"})


# =============================================================================
# Capabilities & Coverage Endpoints
# =============================================================================


@tscm_bp.route("/capabilities")
def get_capabilities():
    """
    Get current system capabilities for TSCM sweeping.

    Returns what the system CAN and CANNOT detect based on OS,
    privileges, adapters, and SDR hardware.
    """
    try:
        from utils.tscm.advanced import detect_sweep_capabilities

        wifi_interface = request.args.get("wifi_interface", "")
        bt_adapter = request.args.get("bt_adapter", "")

        caps = detect_sweep_capabilities(wifi_interface=wifi_interface, bt_adapter=bt_adapter)

        return jsonify({"status": "success", "capabilities": caps.to_dict()})

    except Exception as e:
        logger.error(f"Get capabilities error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@tscm_bp.route("/sweep/<int:sweep_id>/capabilities")
def get_sweep_stored_capabilities(sweep_id: int):
    """Get stored capabilities for a specific sweep."""
    from utils.database import get_sweep_capabilities

    caps = get_sweep_capabilities(sweep_id)
    if not caps:
        return jsonify({"status": "error", "message": "No capabilities stored for this sweep"}), 404

    return jsonify({"status": "success", "capabilities": caps})
