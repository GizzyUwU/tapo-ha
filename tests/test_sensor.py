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


def test_shadow_binary_sensor_reads_reported_state() -> None:
    from custom_components.tapo_cloud.binary_sensor import (
        SHADOW_SENSORS,
        TapoCloudShadowSensor,
    )

    device = CloudDevice(
        info={"deviceId": "doorbell"},
        shadow={"reported": {"batteryCharging": True, "sdStatus": False}},
    )
    coordinator = MagicMock()
    coordinator.data = {"doorbell": device}
    charging = next(d for d in SHADOW_SENSORS if d.key == "battery_charging")
    sd_card = next(d for d in SHADOW_SENSORS if d.key == "sd_card")

    assert TapoCloudShadowSensor(coordinator, "doorbell", charging).is_on is True
    assert TapoCloudShadowSensor(coordinator, "doorbell", sd_card).is_on is False
