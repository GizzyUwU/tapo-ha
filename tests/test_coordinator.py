"""Tests for the cloud coordinator (Tapo #1)."""
from __future__ import annotations

import logging
from time import monotonic
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import TPLinkCloudError
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator


def _coordinator(bridge: MagicMock) -> MagicMock:
    coordinator = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    coordinator.bridge = bridge
    coordinator.data = None
    coordinator._offline_probed_at = {}
    coordinator._async_fetch_emeter = AsyncMock()
    return coordinator


def _bridge(devices: list[dict]) -> MagicMock:
    bridge = MagicMock()
    bridge.async_get_devices = AsyncMock(return_value=devices)
    return bridge


async def test_camera_presence_comes_from_status_not_passthrough() -> None:
    """Cameras/doorbells do not answer legacy passthrough; do not probe."""
    bridge = _bridge(
        [
            {
                "deviceId": "doorbell",
                "alias": "TD21",
                "deviceModel": "TD21",
                "deviceType": "SMART.TAPODOORBELL",
                "cloud_type": "tapo",
                "status": 1,
                "category": "tapodoorbell",
            }
        ]
    )
    bridge.async_device_request = AsyncMock()

    devices = await TapoCloudCoordinator._async_update_data(_coordinator(bridge))

    bridge.async_device_request.assert_not_called()
    assert devices["doorbell"].online


async def test_camera_listed_offline_is_not_probed() -> None:
    """Passthrough can never answer a camera, so it is not worth calling."""
    bridge = _bridge(
        [
            {
                "deviceId": "doorbell",
                "alias": "TD21",
                "deviceModel": "TD21",
                "deviceType": "SMART.TAPODOORBELL",
                "cloud_type": "tapo",
                "status": 0,
                "category": "tapodoorbell",
            }
        ]
    )
    bridge.async_device_request = AsyncMock()

    devices = await TapoCloudCoordinator._async_update_data(_coordinator(bridge))

    bridge.async_device_request.assert_not_called()
    assert not devices["doorbell"].online


async def test_device_listed_offline_is_probed_and_becomes_online(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Status 0 is not the whole truth: a shared doorbell answers anyway.

    This is the TD21 case: the cloud lists it as status 0, so it used to
    be skipped on every poll and its sysinfo was never fetched.
    """
    bridge = _bridge(
        [
            {
                "deviceId": "doorbell",
                "alias": "TD21",
                "deviceModel": "TD21",
                "cloud_type": "tapo",
                "status": 0,
            }
        ]
    )
    bridge.async_device_request = AsyncMock(
        return_value={"system": {"get_sysinfo": {"alias": "Front Door"}}}
    )

    caplog.set_level(logging.DEBUG, logger="custom_components.tapo_cloud.coordinator")
    devices = await TapoCloudCoordinator._async_update_data(_coordinator(bridge))

    bridge.async_device_request.assert_awaited_once()
    assert devices["doorbell"].online
    assert devices["doorbell"].sysinfo["alias"] == "Front Door"
    assert "Probing TD21 (TD21) via tapo despite status 0" in caplog.text


async def test_offline_probe_is_throttled(caplog: pytest.LogCaptureFixture) -> None:
    """Once probed, an offline-listed device waits before the next try."""
    bridge = _bridge(
        [
            {
                "deviceId": "dev1",
                "alias": "Lounge",
                "deviceModel": "L510E",
                "status": 0,
            }
        ]
    )
    bridge.async_device_request = AsyncMock()

    coordinator = _coordinator(bridge)
    coordinator._offline_probed_at = {"dev1": monotonic()}

    caplog.set_level(logging.DEBUG, logger="custom_components.tapo_cloud.coordinator")
    devices = await TapoCloudCoordinator._async_update_data(coordinator)

    bridge.async_device_request.assert_not_called()
    assert not devices["dev1"].online
    assert "Skipping Lounge (L510E) via kasa: status 0, probed" in caplog.text


async def test_device_listed_offline_goes_offline_when_probe_fails() -> None:
    """A failing passthrough confirms the cloud's status 0."""
    bridge = _bridge(
        [
            {
                "deviceId": "dev1",
                "alias": "Lounge",
                "deviceModel": "L510E",
                "status": 0,
            }
        ]
    )
    bridge.async_device_request = AsyncMock(
        side_effect=TPLinkCloudError("Device is offline", error_code=-1001)
    )

    devices = await TapoCloudCoordinator._async_update_data(_coordinator(bridge))

    assert not devices["dev1"].online


async def test_device_without_list_status_is_probed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Tapo device listed by Kasa has no usable status; probe it."""
    bridge = _bridge(
        [
            {
                "deviceId": "doorbell",
                "alias": "TD21",
                "deviceModel": "TD21",
                "cloud_type": "tapo",
            }
        ]
    )
    bridge.async_device_request = AsyncMock(
        return_value={"system": {"get_sysinfo": {"alias": "Front Door"}}}
    )

    caplog.set_level(logging.DEBUG, logger="custom_components.tapo_cloud.coordinator")
    devices = await TapoCloudCoordinator._async_update_data(_coordinator(bridge))

    bridge.async_device_request.assert_awaited_once()
    assert devices["doorbell"].online
    assert devices["doorbell"].sysinfo["alias"] == "Front Door"
    assert "Skipping" not in caplog.text


async def test_device_without_list_status_goes_offline_when_probe_fails() -> None:
    """A failed passthrough is the only real offline signal for these."""
    bridge = _bridge(
        [
            {
                "deviceId": "doorbell",
                "alias": "TD21",
                "deviceModel": "TD21",
                "cloud_type": "tapo",
            }
        ]
    )
    bridge.async_device_request = AsyncMock(
        side_effect=TPLinkCloudError("Device is offline", error_code=-1001)
    )

    devices = await TapoCloudCoordinator._async_update_data(_coordinator(bridge))

    assert not devices["doorbell"].online
