"""Event platform: doorbell rings and camera detections from app notifications."""
from __future__ import annotations

from typing import Any, ClassVar

from homeassistant.components.event import (
    DoorbellEventType,
    EventDeviceClass,
    EventEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CloudNotification, TapoCloudCoordinator
from .entity import TapoCloudEntity

# Tapo app message types -> doorbell event types.
DOORBELL_EVENTS = {
    "ringEvent": DoorbellEventType.RING,
    "missRingEvent": "missed",
}
DOORBELL_EVENT_TYPES = [DoorbellEventType.RING, "missed"]

# Tapo app message types -> detection event types. Person and motion are
# sent as separate notifications for the same detection, which is why they
# are separate event types here as well.
DETECTION_EVENTS = {
    "PersonDetected": "person",
    "PersonEnhanced": "person",
    "Motion": "motion",
    "PetDetected": "pet",
    "VehicleDetected": "vehicle",
    "deliverPackageDetected": "package",
    "pickUpPackageDetected": "package",
    "BabyCry": "baby_cry",
    "tapoGlassBreakingDetected": "glass_break",
    "tapoCameraCameraTampering": "tamper",
    "tapoCameraAreaIntrusionDetection": "area_intrusion",
    "tapoCameraLinecrossingDetection": "line_crossing",
}
DETECTION_EVENT_TYPES = [
    "person",
    "motion",
    "pet",
    "vehicle",
    "package",
    "baby_cry",
    "glass_break",
    "tamper",
    "area_intrusion",
    "line_crossing",
    "other",
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _sync_entities() -> None:
        new_entities = []
        for device_id, device in (coordinator.data or {}).items():
            if not device.is_camera:
                continue
            if f"{device_id}_detection" not in known:
                known.add(f"{device_id}_detection")
                new_entities.append(
                    TapoCloudDetectionEvent(coordinator, device_id)
                )
            if device.is_doorbell and f"{device_id}_doorbell" not in known:
                known.add(f"{device_id}_doorbell")
                new_entities.append(TapoCloudDoorbellEvent(coordinator, device_id))
        if new_entities:
            async_add_entities(new_entities)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudEventEntity(TapoCloudEntity, EventEntity):
    """Event entity fed by the app notification history.

    The coordinator keeps only the notifications new since the previous
    refresh, so each entity sees every event exactly once per update.
    """

    _event_map: ClassVar[dict[str, str]] = {}

    def __init__(
        self, coordinator: TapoCloudCoordinator, device_id: str, key: str
    ) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_{key}"

    @callback
    def _handle_coordinator_update(self) -> None:
        for notification in self.coordinator.notifications:
            if notification.device_id != self._device_id:
                continue
            event_type = self._map_notification(notification)
            if event_type is None or event_type not in self.event_types:
                continue
            self._trigger_event(event_type, self._event_attributes(notification))
        super()._handle_coordinator_update()

    def _map_notification(self, notification: CloudNotification) -> str | None:
        return self._event_map.get(notification.msg_type)

    def _event_attributes(self, notification: CloudNotification) -> dict[str, Any]:
        return {
            "message": notification.content or notification.title,
            "msg_type": notification.msg_type,
            "timestamp": (
                notification.timestamp.isoformat()
                if notification.timestamp is not None
                else None
            ),
            "image_url": notification.image_url,
            "has_cloud_video": notification.has_cloud_video,
            "notification_id": notification.msg_id,
        }


class TapoCloudDoorbellEvent(TapoCloudEventEntity):
    """Doorbell ring (and missed ring) events."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = DOORBELL_EVENT_TYPES
    _attr_translation_key = "doorbell"
    _event_map = DOORBELL_EVENTS

    def __init__(self, coordinator: TapoCloudCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "doorbell")


class TapoCloudDetectionEvent(TapoCloudEventEntity):
    """Person, motion and other camera detection events."""

    _attr_device_class = EventDeviceClass.MOTION
    _attr_event_types = DETECTION_EVENT_TYPES
    _attr_translation_key = "detection"
    _event_map = DETECTION_EVENTS

    def __init__(self, coordinator: TapoCloudCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "detection")

    def _map_notification(self, notification: CloudNotification) -> str | None:
        # Ring notifications belong to the doorbell entity.
        if notification.msg_type in DOORBELL_EVENTS:
            return None
        return DETECTION_EVENTS.get(notification.msg_type, "other")
