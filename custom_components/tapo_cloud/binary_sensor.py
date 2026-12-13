"""Binary sensor platform: cloud connectivity and camera state."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MATTER_NATIVE_MODELS, base_model
from .coordinator import TapoCloudCoordinator
from .discovery import LOCALLY_SUPPORTED
from .entity import TapoCloudEntity


@dataclass(frozen=True, kw_only=True)
class TapoCloudShadowSensorDescription(BinarySensorEntityDescription):
    """Describes one boolean reported in the device shadow."""

    shadow_key: str


SHADOW_SENSORS: tuple[TapoCloudShadowSensorDescription, ...] = (
    TapoCloudShadowSensorDescription(
        key="battery_charging",
        translation_key="battery_charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        shadow_key="batteryCharging",
    ),
    TapoCloudShadowSensorDescription(
        key="low_battery",
        translation_key="low_battery",
        device_class=BinarySensorDeviceClass.BATTERY,
        shadow_key="at_low_battery",
    ),
    TapoCloudShadowSensorDescription(
        key="sd_card",
        translation_key="sd_card",
        shadow_key="sdStatus",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()
    known_shadow: set[str] = set()

    @callback
    def _sync_entities() -> None:
        new_entities: list[BinarySensorEntity] = [
            TapoCloudConnectivitySensor(coordinator, device_id)
            for device_id in (coordinator.data or {})
            if device_id not in known
        ]
        known.update(entity._device_id for entity in new_entities)
        for device_id, device in (coordinator.data or {}).items():
            reported = (device.shadow or {}).get("reported") or {}
            if not device.is_camera:
                continue
            for description in SHADOW_SENSORS:
                unique_key = f"{device_id}_{description.key}"
                if unique_key in known_shadow or description.shadow_key not in reported:
                    continue
                known_shadow.add(unique_key)
                new_entities.append(
                    TapoCloudShadowSensor(coordinator, device_id, description)
                )
        if new_entities:
            async_add_entities(new_entities)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudConnectivitySensor(TapoCloudEntity, BinarySensorEntity):
    """Whether the device is connected to the TP-Link cloud.

    Created for every device on the account — including types this
    integration cannot control (hubs, cameras, vacuums) — so automations
    can react when TP-Link firmware updates knock devices offline.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "cloud_connection"

    def __init__(self, coordinator: TapoCloudCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_cloud_connection"

    @property
    def available(self) -> bool:
        # Deliberately not gated on device.online — this sensor reports it.
        return self.coordinator.last_update_success and self.device is not None

    @property
    def is_on(self) -> bool | None:
        device = self.device
        return device.online if device else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        device = self.device
        if device is None:
            return {}
        attrs: dict[str, Any] = {
            "cloud_type": device.info.get("cloud_type"),
            "device_type": device.device_type,
            "model": device.model,
            "hardware_version": device.info.get("deviceHwVer"),
            "firmware_version": device.info.get("fwVer"),
            "device_region": device.info.get("deviceRegion"),
            # True when this hardware is Matter-certified and could be
            # commissioned into HA's local Matter integration instead.
            "matter_capable": base_model(device.model) in MATTER_NATIVE_MODELS,
        }
        if device.local is not None:
            attrs.update(
                {
                    "local_ip": device.local.ip,
                    "local_protocol": device.local.protocol,
                    # TPAP = new protocol unsupported by python-kasa;
                    # cloud (this integration) is the only control path.
                    "tpap_locked": device.local.protocol == "tpap",
                    # True when the core `tplink` integration should still
                    # be able to control this device locally.
                    "locally_controllable": device.local.protocol
                    in LOCALLY_SUPPORTED,
                }
            )
        return attrs


class TapoCloudShadowSensor(TapoCloudEntity, BinarySensorEntity):
    """One boolean from the cloud device shadow (battery, SD card, ...)."""

    entity_description: TapoCloudShadowSensorDescription

    def __init__(
        self,
        coordinator: TapoCloudCoordinator,
        device_id: str,
        description: TapoCloudShadowSensorDescription,
    ) -> None:
        super().__init__(coordinator, device_id)
        self.entity_description = description
        self._attr_unique_id = f"{device_id}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        device = self.device
        if device is None:
            return None
        reported = (device.shadow or {}).get("reported") or {}
        value = reported.get(self.entity_description.shadow_key)
        return bool(value) if value is not None else None
