"""Tests for the cloud coordinator (Tapo #1)."""
from __future__ import annotations

import logging
from collections import deque
from time import monotonic
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import TPLinkCloudError
from custom_components.tapo_cloud.coordinator import (
    CloudDevice,
    CloudNotification,
    PlaybackClip,
    PlaybackSelection,
    TapoCloudCoordinator,
)


def _coordinator(bridge: MagicMock) -> MagicMock:
    coordinator = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    coordinator.bridge = bridge
    coordinator.data = None
    coordinator._offline_probed_at = {}
    coordinator._async_fetch_emeter = AsyncMock()
    coordinator._async_fetch_notifications = AsyncMock()
    coordinator._async_fetch_shadows = AsyncMock()
    return coordinator


def _notification_coordinator(bridge: MagicMock) -> TapoCloudCoordinator:
    """A coordinator with only the notification state and methods."""
    coordinator = object.__new__(TapoCloudCoordinator)
    coordinator.bridge = bridge
    coordinator.notifications = []
    coordinator.last_snapshot = {}
    coordinator.event_history = {}
    coordinator._seen_notifications = deque(maxlen=10)
    coordinator._seen_notification_keys = set()
    coordinator._notification_total = 0
    coordinator._notifications_seeded = False
    coordinator._notification_error = None
    return coordinator


def _notification(
    msg_id: str = "event-1",
    msg_type: str = "Motion",
    device_id: str = "doorbell",
    sent_ms: int = 1_797_000_000_000,
) -> dict:
    return {
        "msgId": msg_id,
        "msgType": msg_type,
        "time": str(sent_ms),
        "title": f"{msg_type} detected",
        "content": "Something happened.",
        "attachments": {
            "deviceId": device_id,
            "msgType": msg_type,
            "hasCloudVideo": "true",
            "imgUrl": "https://example.invalid/snapshot.jpeg",
        },
    }


def _notification_bridge(page: dict) -> MagicMock:
    bridge = MagicMock()
    bridge.async_get_notifications = AsyncMock(return_value=page)
    return bridge


def _playback_coordinator(bridge: MagicMock) -> TapoCloudCoordinator:
    """A coordinator with only the playback browsing state."""
    coordinator = object.__new__(TapoCloudCoordinator)
    coordinator.bridge = bridge
    coordinator.data = {
        "camera": CloudDevice(
            info={
                "deviceId": "camera",
                "deviceType": "SMART.IPCAMERA",
                "appServerUrl": "https://app.example",
            }
        )
    }
    coordinator._playback_cache = {}
    coordinator.playback_selection = {}
    coordinator._playback_user_ids = {}
    coordinator._playback_listeners = {}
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


def test_notification_identity_keeps_motion_and_person_apart() -> None:
    """The app reuses one msgId for the motion and person message of an event."""
    motion = CloudNotification.from_raw(_notification(msg_type="Motion"))
    person = CloudNotification.from_raw(_notification(msg_type="PersonDetected"))

    assert motion is not None and person is not None
    assert motion.key != person.key
    assert motion.device_id == "doorbell"
    assert person.timestamp is not None


def test_notification_without_a_device_is_ignored() -> None:
    raw = _notification()
    raw["attachments"].pop("deviceId")

    assert CloudNotification.from_raw(raw) is None


async def test_first_notification_poll_only_seeds_history() -> None:
    """Restarting must not replay old detections through automations."""
    page = {
        "notifications": [_notification("old-1"), _notification("old-2", "PersonDetected")],
        "total": 2,
        "hasNextPage": False,
        "currentIndex": 1,
    }
    coordinator = _notification_coordinator(_notification_bridge(page))

    await TapoCloudCoordinator._async_fetch_notifications(coordinator)

    assert coordinator.notifications == []
    assert coordinator._seen_notification_keys == {
        "old-1:Motion:1797000000000",
        "old-2:PersonDetected:1797000000000",
    }
    # The snapshot image entity still gets the newest picture.
    assert coordinator.last_snapshot["doorbell"].msg_type == "PersonDetected"


async def test_new_notifications_are_reported_once() -> None:
    bridge = _notification_bridge(
        {
            "notifications": [_notification("old-1"), _notification("new-1", "PersonDetected")],
            "total": 2,
            "hasNextPage": False,
            "currentIndex": 1,
        }
    )
    coordinator = _notification_coordinator(bridge)
    coordinator._notifications_seeded = True
    coordinator._seen_notifications.append("old-1:Motion:1797000000000")
    coordinator._seen_notification_keys.add("old-1:Motion:1797000000000")

    await TapoCloudCoordinator._async_fetch_notifications(coordinator)
    assert [event.msg_id for event in coordinator.notifications] == ["new-1"]
    # The snapshot was also recorded in per-device history (newest first),
    # which is the media browser's feed and keeps already-seen events.
    assert coordinator.event_history["doorbell"][0].msg_id == "new-1"

    await TapoCloudCoordinator._async_fetch_notifications(coordinator)
    assert coordinator.notifications == []


async def test_event_history_keeps_multiple_snapshots_newest_first() -> None:
    bridge = _notification_bridge(
        {
            "notifications": [
                _notification("old-1", "Motion", sent_ms=1_797_000_000_000),
                _notification("new-1", "PersonDetected", sent_ms=1_797_000_100_000),
            ],
            "total": 2,
            "hasNextPage": False,
            "currentIndex": 1,
        }
    )
    coordinator = _notification_coordinator(bridge)
    coordinator._notifications_seeded = True

    await TapoCloudCoordinator._async_fetch_notifications(coordinator)

    assert [n.msg_id for n in coordinator.event_history["doorbell"]] == ["new-1", "old-1"]


async def test_notification_failure_is_logged_once_and_keeps_the_last_events(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = MagicMock()
    bridge.async_get_notifications = AsyncMock(
        side_effect=TPLinkCloudError("HTTP 500 from the Tapo cloud")
    )
    coordinator = _notification_coordinator(bridge)

    with caplog.at_level(logging.DEBUG, logger="custom_components.tapo_cloud.coordinator"):
        await TapoCloudCoordinator._async_fetch_notifications(coordinator)
        await TapoCloudCoordinator._async_fetch_notifications(coordinator)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "notification lookup failed" in warnings[0].getMessage()
    assert coordinator.notifications == []


async def test_device_shadow_is_stored_per_device() -> None:
    bridge = MagicMock()
    bridge.async_get_thing_shadows = AsyncMock(
        return_value={
            "doorbell": {
                "thingName": "doorbell",
                "state": {"reported": {"batteryRemainingPercent": 79}},
            }
        }
    )
    coordinator = object.__new__(TapoCloudCoordinator)
    coordinator.bridge = bridge
    coordinator._shadow_error = None
    devices = {
        "doorbell": CloudDevice(
            info={"deviceId": "doorbell", "deviceType": "SMART.TAPODOORBELL"}
        )
    }

    await TapoCloudCoordinator._async_fetch_shadows(coordinator, devices)

    assert devices["doorbell"].shadow["reported"]["batteryRemainingPercent"] == 79


async def test_playback_clips_are_cached_per_window() -> None:
    bridge = MagicMock()
    bridge.async_search_playback_clips = AsyncMock(
        return_value=[{"start_time": 1, "end_time": 2, "channel": 0}]
    )
    coordinator = _playback_coordinator(bridge)

    first = await coordinator.async_playback_clips("camera", 10, 20)
    second = await coordinator.async_playback_clips("camera", 10, 20)

    assert first == second
    assert first[0] == PlaybackClip(
        start_time=1, end_time=2, channel=0, video_type=""
    )
    assert bridge.async_search_playback_clips.await_count == 1


async def test_playback_selection_restarts_the_camera_listener() -> None:
    coordinator = _playback_coordinator(MagicMock())
    listener = AsyncMock()
    coordinator.async_register_playback_listener("camera", listener)

    await coordinator.async_select_playback(
        "camera", PlaybackSelection(start_time=1, end_time=2)
    )
    await coordinator.async_clear_playback("camera")

    assert listener.await_count == 2
    assert coordinator.playback_selection_for("camera") is None
