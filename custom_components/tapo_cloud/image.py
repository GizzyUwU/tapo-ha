"""Image platform: snapshot of the latest camera or doorbell event."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CloudDevice, TapoCloudCoordinator
from .entity import build_device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _sync_entities() -> None:
        new_entities = [
            TapoCloudEventImage(hass, coordinator, device_id)
            for device_id, device in (coordinator.data or {}).items()
            if device.is_camera and device_id not in known
        ]
        known.update(entity._device_id for entity in new_entities)
        if new_entities:
            async_add_entities(new_entities)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudEventImage(ImageEntity):
    """Latest detection snapshot the Tapo app stored for this device.

    App notifications carry a signed JPEG URL; this entity shows that
    picture in Home Assistant. It is a snapshot of the last event, not a
    live view: the cloud APIs do not expose the camera stream.
    """

    _attr_has_entity_name = True
    _attr_content_type = "image/jpeg"
    _attr_translation_key = "last_event"

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TapoCloudCoordinator,
        device_id: str,
    ) -> None:
        super().__init__(hass)
        self.coordinator = coordinator
        self._device_id = device_id
        self._attr_unique_id = f"{device_id}_last_event"
        self._fetched_url: str | None = None
        self._fetched_image: bytes | None = None
        self.async_on_remove(coordinator.async_add_listener(self.async_write_ha_state))

    @property
    def device(self) -> CloudDevice | None:
        return (self.coordinator.data or {}).get(self._device_id)

    @property
    def device_info(self) -> DeviceInfo | None:
        return build_device_info(self._device_id, self.device)

    @property
    def available(self) -> bool:
        device = self.device
        return (
            self.coordinator.last_update_success
            and device is not None
            and device.online
        )

    @property
    def image_last_updated(self) -> datetime | None:
        notification = self.coordinator.last_snapshot.get(self._device_id)
        return notification.timestamp if notification else None

    async def async_image(self) -> bytes | None:
        """Return the JPEG of the latest event, fetched once per URL."""
        notification = self.coordinator.last_snapshot.get(self._device_id)
        if notification is None or not notification.image_url:
            return None
        if notification.image_url != self._fetched_url:
            session = async_get_clientsession(self.hass)
            async with session.get(notification.image_url, timeout=30) as response:
                if response.status != 200:
                    return None
                self._fetched_image = await response.read()
                self._fetched_url = notification.image_url
        return self._fetched_image
