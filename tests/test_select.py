"""Tests for the select platform (Tapo #1)."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.select import TapoCloudStreamQuality


def test_quality_select_reads_and_sets_the_coordinator_value() -> None:
    coordinator = MagicMock()
    coordinator.stream_quality_for = MagicMock(return_value="HD")
    coordinator.async_set_stream_quality = AsyncMock()
    entity = TapoCloudStreamQuality(coordinator, "doorbell")

    assert entity.current_option == "HD (1296p)"
    assert list(entity.options) == ["HD (1296p)", "VGA (360p)"]

    asyncio.run(entity.async_select_option("VGA (360p)"))
    coordinator.async_set_stream_quality.assert_awaited_once_with("doorbell", "VGA")


async def test_quality_change_notifies_the_camera() -> None:
    coordinator = object.__new__(TapoCloudCoordinator)
    coordinator.stream_quality = {}
    coordinator._quality_listeners = {}
    restarts: list[str] = []

    async def _restart() -> None:
        restarts.append(coordinator.stream_quality_for("doorbell"))

    unregister = coordinator.async_register_stream_quality_listener(
        "doorbell", _restart
    )

    await coordinator.async_set_stream_quality("doorbell", "VGA")
    assert restarts == ["VGA"]

    # Selecting the same value again must not restart the stream.
    await coordinator.async_set_stream_quality("doorbell", "VGA")
    assert restarts == ["VGA"]

    unregister()
    await coordinator.async_set_stream_quality("doorbell", "HD")
    assert restarts == ["VGA"]
    assert coordinator.stream_quality_for("doorbell") == "HD"
