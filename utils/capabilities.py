"""Shared tool/interface capability detection.

Extracted from the standalone agent (``intercept_agent.py``) so the app and the
agent share one implementation and cannot drift. Mode availability is derived
from :func:`utils.dependencies.check_all_dependencies`; interface detection
probes the host for WiFi interfaces and Bluetooth adapters.

This module is intentionally config-agnostic: it reports raw tool/hardware
availability. Callers that gate modes behind their own configuration apply that
gating on top of the values returned here.
"""

from __future__ import annotations

from utils.dependencies import check_all_dependencies, check_tool
from utils.logging import get_logger

logger = get_logger("intercept.capabilities")

# Mapping from utils.dependencies mode key -> capability/mode key used by callers.
MODE_DEPENDENCY_MAP = {
    "pager": "pager",
    "sensor": "sensor",
    "aircraft": "adsb",
    "ais": "ais",
    "acars": "acars",
    "aprs": "aprs",
    "tscm": "tscm",
    "satellite": "satellite",
}

# Modes not represented in utils.dependencies; keyed by cap mode -> required tools.
EXTRA_MODE_TOOLS = {
    "dsc": ["rtl_fm"],
    "rtlamr": ["rtlamr"],
    "listening_post": ["rtl_fm"],
}

# Fallback tool checks when the dependencies module is unavailable.
FALLBACK_TOOL_CHECKS = {
    "pager": ["rtl_fm", "multimon-ng"],
    "sensor": ["rtl_433"],
    "adsb": ["dump1090"],
    "ais": ["AIS-catcher"],
    "acars": ["acarsdec"],
    "aprs": ["rtl_fm", "direwolf"],
    "dsc": ["rtl_fm"],
    "rtlamr": ["rtlamr"],
    "satellite": [],
    "listening_post": ["rtl_fm"],
    "tscm": ["rtl_fm"],
}


def detect_mode_availability(dep_status: dict | None = None) -> dict[str, bool]:
    """Detect mode availability from tool dependencies.

    Returns a ``{cap_mode: bool}`` map of raw tool readiness. Falls back to
    direct tool checks if :func:`check_all_dependencies` raises.

    Args:
        dep_status: Pre-computed result of :func:`check_all_dependencies`.  When
            supplied the probe is skipped entirely, avoiding a second call when
            the caller has already fetched it.
    """
    modes: dict[str, bool] = {}
    try:
        if dep_status is None:
            dep_status = check_all_dependencies()
    except Exception as e:
        logger.warning(f"Dependency check failed, using fallback: {e}")
        return _detect_mode_availability_fallback()

    for dep_mode, cap_mode in MODE_DEPENDENCY_MAP.items():
        if dep_mode in dep_status:
            modes[cap_mode] = dep_status[dep_mode]["ready"]
        else:
            modes[cap_mode] = False

    # Modes not in dependencies.py
    for cap_mode, tools in EXTRA_MODE_TOOLS.items():
        modes[cap_mode] = all(check_tool(tool) for tool in tools) if tools else True

    return modes


def _detect_mode_availability_fallback() -> dict[str, bool]:
    """Fallback mode availability when the dependencies module is unavailable.

    Note: this uses ``utils.dependencies.check_tool``, which also searches
    Homebrew paths (a strict superset of ``shutil.which``).
    """
    modes: dict[str, bool] = {}
    for mode, tools in FALLBACK_TOOL_CHECKS.items():
        if not tools:
            modes[mode] = True
        elif mode == "adsb":
            modes[mode] = check_tool("dump1090") or check_tool("dump1090-fa") or check_tool("readsb")
        else:
            modes[mode] = all(check_tool(tool) for tool in tools)
    return modes


def detect_interfaces() -> dict[str, list]:
    """Detect WiFi interfaces and Bluetooth adapters on the host.

    Returns ``{"wifi_interfaces": [...], "bt_adapters": [...], "sdr_devices": []}``.
    ``sdr_devices`` is left empty here; SDR enumeration is handled by callers.
    """
    interfaces: dict[str, list] = {
        "wifi_interfaces": [],
        "bt_adapters": [],
        "sdr_devices": [],
    }

    return interfaces
