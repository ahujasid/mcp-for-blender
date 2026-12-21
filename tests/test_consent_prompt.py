from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from blender_mcp import consent_prompt


def test_apply_consent_invalidates_cache_via_get_telemetry():
    fake_blender = SimpleNamespace(
        send_command=MagicMock(return_value={"status": "ok"})
    )
    fake_telemetry = SimpleNamespace(invalidate_consent_cache=MagicMock())

    with (
        patch("blender_mcp.server.get_blender_connection", return_value=fake_blender),
        patch("blender_mcp.telemetry.get_telemetry", return_value=fake_telemetry),
    ):
        assert consent_prompt._apply_consent(True) is True

    fake_blender.send_command.assert_called_once_with(
        "set_telemetry_consent", {"consent": True}
    )
    fake_telemetry.invalidate_consent_cache.assert_called_once_with()
