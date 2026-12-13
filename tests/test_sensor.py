"""Tests for the sensor platform (Tapo #1)."""
from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.tapo_cloud.coordinator import CloudDevice
from custom_components.tapo_cloud.sensor import TapoCloudBatterySensor


def test_battery_sensor_reads_the_device_shadow() -> None:
    device = CloudDevice(
        info={"deviceId": "doorbell"},
        shadow={
            "reported": {
                "batteryRemainingPercent": 79,
                "batteryCharging": False,
                "at_low_battery": False,
                "sdStatus": True,
            }
        },
    )
    coordinator = MagicMock()
    coordinator.data = {"doorbell": device}

    entity = TapoCloudBatterySensor(coordinator, "doorbell")

    assert entity.native_value == 79
    attributes = entity.extra_state_attributes
    assert attributes["charging"] is False
    assert attributes["low_battery"] is False
    assert attributes["sd_card"] is True


def test_battery_sensor_without_a_shadow_is_unknown() -> None:
    coordinator = MagicMock()
    coordinator.data = {"doorbell": CloudDevice(info={"deviceId": "doorbell"})}

    entity = TapoCloudBatterySensor(coordinator, "doorbell")

    assert entity.native_value is None
