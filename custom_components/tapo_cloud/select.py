"""Select platform: live-view stream quality."""
from __future__ import annotations

from typing import ClassVar

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, STREAM_QUALITIES

# User-facing labels; the relay itself only knows HD and VGA.
QUALITY_LABELS = {"HD": "HD (1296p)", "VGA": "VGA (360p)"}
QUALITY_VALUES = {label: value for value, label in QUALITY_LABELS.items()}
from .coordinator import TapoCloudCoordinator
from .entity import TapoCloudEntity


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
            TapoCloudStreamQuality(coordinator, device_id)
            for device_id, device in (coordinator.data or {}).items()
            if device.is_camera and device_id not in known
        ]
        known.update(entity._device_id for entity in new_entities)
        if new_entities:
            async_add_entities(new_entities)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudStreamQuality(TapoCloudEntity, SelectEntity, RestoreEntity):
    """HD or VGA resolution for the camera's relay live view."""

    _attr_options: ClassVar[list[str]] = [
        QUALITY_LABELS[quality] for quality in STREAM_QUALITIES
    ]
    _attr_translation_key = "stream_quality"
    _attr_icon = "mdi:video-high-definition"

    def __init__(
        self, coordinator: TapoCloudCoordinator, device_id: str
    ) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_stream_quality"

    @property
    def current_option(self) -> str:
        return QUALITY_LABELS[
            self.coordinator.stream_quality_for(self._device_id)
        ]

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_stream_quality(
            self._device_id, QUALITY_VALUES[option]
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (
            state := await self.async_get_last_state()
        ) and state.state in QUALITY_VALUES:
            # The relay reads this when its next session starts.
            self.coordinator.stream_quality[self._device_id] = QUALITY_VALUES[
                state.state
            ]
