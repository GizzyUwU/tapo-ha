"""Tests for the event platform (Tapo #1)."""
from __future__ import annotations

from custom_components.tapo_cloud.coordinator import CloudNotification
from custom_components.tapo_cloud.event import (
    DETECTION_EVENTS,
    DETECTION_EVENT_TYPES,
    DOORBELL_EVENTS,
    DOORBELL_EVENT_TYPES,
    TapoCloudDetectionEvent,
    TapoCloudDoorbellEvent,
)


def _notification(msg_type: str) -> CloudNotification:
    parsed = CloudNotification.from_raw(
        {
            "msgId": "event-1",
            "msgType": msg_type,
            "time": "1797000000000",
            "title": f"{msg_type} detected",
            "content": "Something happened.",
            "attachments": {
                "deviceId": "doorbell",
                "msgType": msg_type,
                "imgUrl": "https://example.invalid/snapshot.jpeg",
                "hasCloudVideo": "true",
            },
        }
    )
    assert parsed is not None
    return parsed


def test_doorbell_maps_ring_and_missed_ring() -> None:
    entity = TapoCloudDoorbellEvent.__new__(TapoCloudDoorbellEvent)

    assert entity._map_notification(_notification("ringEvent")) == "ring"
    assert entity._map_notification(_notification("missRingEvent")) == "missed"
    assert entity._map_notification(_notification("Motion")) is None


def test_detection_maps_person_and_keeps_unknown_types_visible() -> None:
    entity = TapoCloudDetectionEvent.__new__(TapoCloudDetectionEvent)

    assert entity._map_notification(_notification("PersonDetected")) == "person"
    assert entity._map_notification(_notification("PersonEnhanced")) == "person"
    assert entity._map_notification(_notification("Motion")) == "motion"
    assert entity._map_notification(_notification("ringEvent")) is None
    assert entity._map_notification(_notification("SomeFutureType")) == "other"


def test_every_mapped_type_is_advertised() -> None:
    assert set(DOORBELL_EVENTS.values()) <= set(DOORBELL_EVENT_TYPES)
    assert set(DETECTION_EVENTS.values()) <= set(DETECTION_EVENT_TYPES)


def test_event_attributes_carry_the_snapshot_and_time() -> None:
    entity = TapoCloudDetectionEvent.__new__(TapoCloudDetectionEvent)
    attributes = entity._event_attributes(_notification("PersonDetected"))

    assert attributes["msg_type"] == "PersonDetected"
    assert attributes["message"] == "Something happened."
    assert attributes["image_url"] == "https://example.invalid/snapshot.jpeg"
    assert attributes["has_cloud_video"] is True
    assert attributes["notification_id"] == "event-1"
    assert attributes["timestamp"].startswith("2026-")


def test_new_notification_triggers_the_entity_once() -> None:
    """The coordinator hands each entity only events new since the last poll."""
    from unittest.mock import MagicMock

    coordinator = MagicMock()
    coordinator.data = {}
    coordinator.notifications = [_notification("PersonDetected")]
    entity = TapoCloudDetectionEvent(coordinator, "doorbell")
    entity._trigger_event = MagicMock()
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    entity._trigger_event.assert_called_once()
    assert entity._trigger_event.call_args.args[0] == "person"
    assert entity._trigger_event.call_args.args[1]["msg_type"] == "PersonDetected"
