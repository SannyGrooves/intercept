"""Tests for shared capability detection."""

from unittest.mock import patch

from utils.capabilities import detect_mode_availability


class TestModeAvailability:
    def test_all_tools_present(self):
        with patch("utils.capabilities.check_all_dependencies") as mock_deps:
            mock_deps.return_value = {
                key: {"ready": True}
                for key in (
                    "pager",
                    "sensor",
                    "aircraft",
                    "ais",
                    "acars",
                    "aprs",
                    "wifi",
                    "bluetooth",
                    "tscm",
                    "satellite",
                )
            }
            modes = detect_mode_availability()
        assert modes.get("sensor") is True
        assert modes.get("pager") is True
        assert modes.get("adsb") is True  # maps from dep key "aircraft"

    def test_no_tools_present(self):
        with patch("utils.capabilities.check_all_dependencies") as mock_deps:
            mock_deps.return_value = {}
            modes = detect_mode_availability()
        assert modes.get("sensor") is False

    def test_pre_computed_dep_status_skips_probe(self):
        """Passing dep_status must not trigger a second check_all_dependencies call."""
        pre_computed = {
            key: {"ready": True}
            for key in (
                "pager",
                "sensor",
                "aircraft",
                "ais",
                "acars",
                "aprs",
                "wifi",
                "bluetooth",
                "tscm",
                "satellite",
            )
        }
        with patch("utils.capabilities.check_all_dependencies") as mock_deps:
            modes = detect_mode_availability(dep_status=pre_computed)
        mock_deps.assert_not_called()
        assert modes.get("sensor") is True
        assert modes.get("adsb") is True


class TestFallback:
    def test_fallback_uses_check_tool(self):
        """When check_all_dependencies raises, fall back to per-tool checks."""
        with (
            patch(
                "utils.capabilities.check_all_dependencies",
                side_effect=RuntimeError("module unavailable"),
            ),
            patch("utils.capabilities.check_tool", return_value=False) as mock_check,
        ):
            modes = detect_mode_availability()
        assert modes.get("sensor") is False
        assert mock_check.called

    def test_fallback_extra_mode_tools(self):
        """EXTRA_MODE_TOOLS modes (dsc, rtlamr, listening_post) reflect check_tool's return."""
        with (
            patch(
                "utils.capabilities.check_all_dependencies",
                side_effect=RuntimeError("module unavailable"),
            ),
            patch("utils.capabilities.check_tool", return_value=False),
        ):
            modes = detect_mode_availability()
        assert modes.get("dsc") is False
        assert modes.get("rtlamr") is False
        assert modes.get("listening_post") is False
