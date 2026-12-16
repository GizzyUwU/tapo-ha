"""Services that save Tapo SD-card recordings into Home Assistant."""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .clip import async_get_clip_file
from .const import DOMAIN
from .coordinator import PlaybackClip, TapoCloudCoordinator

_LOGGER = logging.getLogger(__name__)

SERVICE_SAVE_EVENT_CLIP = "save_event_clip"
SERVICE_DOWNLOAD_RECENT_CLIPS = "download_recent_clips"

FIELD_DEVICE_ID = "device_id"
FIELD_TIMESTAMP = "timestamp"
FIELD_BEFORE = "before"
FIELD_AFTER = "after"
FIELD_EVENT_TYPE = "event_type"
FIELD_WAIT = "wait"
FIELD_LOOKBACK = "lookback"
FIELD_INCLUDE_PAST = "include_past"
FIELD_SAVE_PATH = "save_path"

# Fired after a clip has been stored (or when no recording was available).
EVENT_CLIP_SAVED = f"{DOMAIN}_event_clip_saved"
EVENT_CLIPS_SYNCED = f"{DOMAIN}_clips_synced"

DEFAULT_BEFORE = 5
DEFAULT_AFTER = 15
MAX_WINDOW = 600
# How long to wait for the camera to index a completed recording.
DEFAULT_WAIT = 30
MAX_WAIT = 300
# A periodic sweep looks back far enough that a clip which was still being
# written on one pass is picked up finished on the next one.
DEFAULT_LOOKBACK = 900
MIN_LOOKBACK = 60
MAX_LOOKBACK = 86400
POLL_INTERVAL = 3
# Allow for the camera and Tapo cloud clocks not being perfectly aligned.
CLOCK_SKEW = 10
# Fallback search when the notification clock and the camera clock differ
# enough that the first window misses the recording.
FALLBACK_BEFORE = 30
FALLBACK_AFTER = 60
# On the first sight of a device, tracking starts just far enough in the past
# that a recording finishing right as it is enabled is not missed. Older
# history is never backfilled.
INITIAL_GRACE = 120

# Per-device boundary between new recordings and pre-existing history. It is
# persisted so restarting Home Assistant does not reset "new" to "now" and
# orphan recordings made while it was down.
STORAGE_KEY = f"{DOMAIN}.clip_watermarks"
STORAGE_VERSION = 1

SAVE_EVENT_CLIP_SCHEMA = vol.Schema(
    {
        vol.Optional(FIELD_DEVICE_ID): cv.string,
        vol.Optional(FIELD_TIMESTAMP): vol.Coerce(str),
        vol.Optional(FIELD_BEFORE, default=DEFAULT_BEFORE): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=MAX_WINDOW)
        ),
        vol.Optional(FIELD_AFTER, default=DEFAULT_AFTER): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=MAX_WINDOW)
        ),
        vol.Optional(FIELD_EVENT_TYPE): cv.string,
        vol.Optional(FIELD_WAIT, default=DEFAULT_WAIT): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=MAX_WAIT)
        ),
        vol.Optional(FIELD_INCLUDE_PAST, default=False): cv.boolean,
        vol.Optional(FIELD_SAVE_PATH): cv.string,
    }
)

DOWNLOAD_RECENT_CLIPS_SCHEMA = vol.Schema(
    {
        vol.Optional(FIELD_DEVICE_ID): cv.string,
        vol.Optional(FIELD_LOOKBACK, default=DEFAULT_LOOKBACK): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_LOOKBACK, max=MAX_LOOKBACK)
        ),
        vol.Optional(FIELD_INCLUDE_PAST, default=False): cv.boolean,
    }
)


class ClipWatermarks:
    """Per-device boundary between new recordings and pre-existing history."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, int]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY
        )
        self._started: dict[str, int] = {}
        self._loaded = False

    async def async_load(self) -> None:
        """Read the stored boundaries once."""
        if self._loaded:
            return
        self._started = dict((await self._store.async_load()) or {})
        self._loaded = True

    def started_at(self, device_id: str) -> int | None:
        return self._started.get(device_id)

    def mark_started(self, device_id: str) -> int:
        """Start watching a device, allowing a small grace for the moment now."""
        started = int(time.time()) - INITIAL_GRACE
        self._started[device_id] = started
        return started

    async def async_save(self) -> None:
        await self._store.async_save(self._started)


@callback
def _watermarks(hass: HomeAssistant) -> ClipWatermarks:
    domain_data = hass.data.setdefault(DOMAIN, {})
    marks = domain_data.get("clip_watermarks")
    if marks is None:
        marks = ClipWatermarks(hass)
        domain_data["clip_watermarks"] = marks
    return marks


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Tapo Cloud services once per Home Assistant instance."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_SAVE_EVENT_CLIP,
        lambda call: _async_save_event_clip(hass, call),
        schema=SAVE_EVENT_CLIP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DOWNLOAD_RECENT_CLIPS,
        lambda call: _async_download_recent_clips(hass, call),
        schema=DOWNLOAD_RECENT_CLIPS_SCHEMA,
    )


@callback
def _coordinators(hass: HomeAssistant) -> list[TapoCloudCoordinator]:
    return [
        value
        for value in hass.data.get(DOMAIN, {}).values()
        if isinstance(value, TapoCloudCoordinator)
    ]


@callback
def _coordinator_for(
    hass: HomeAssistant, device_id: str
) -> TapoCloudCoordinator | None:
    for coordinator in _coordinators(hass):
        if device_id in (coordinator.data or {}):
            return coordinator
    return None


@callback
def _device_id_from_call(hass: HomeAssistant, call: ServiceCall) -> str | None:
    """Resolve a Tapo device id from the service call."""
    # Explicit data.device_id takes precedence
    device_id = call.data.get(FIELD_DEVICE_ID)
    if device_id:
        return str(device_id)
    
    # Check for HA device_id in target
    ha_device_id = call.target.get(ATTR_DEVICE_ID)
    if ha_device_id:
        if isinstance(ha_device_id, str):
            ha_device_ids = [ha_device_id]
        else:
            ha_device_ids = ha_device_id
        
        dev_reg = dr.async_get(hass)
        for device_registry_id in ha_device_ids:
            device_entry = dev_reg.async_get(device_registry_id)
            if device_entry:
                # Find Tapo identifier from device entry
                for domain, identifier in device_entry.identifiers:
                    if domain == DOMAIN:
                        return identifier
    
    # Fall back to entity_id resolution
    entity_ids = call.target.get(ATTR_ENTITY_ID) or []
    if isinstance(entity_ids, str):
        entity_ids = [entity_ids]
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    for entity_id in entity_ids:
        entry = ent_reg.async_get(entity_id)
        if entry is None:
            continue
        if entry.device_id and (device := dev_reg.async_get(entry.device_id)):
            for domain, identifier in device.identifiers:
                if domain == DOMAIN:
                    return identifier
        # Event entities use ``<device_id>_doorbell`` / ``_detection`` ids.
        if entry.platform == DOMAIN and entry.unique_id:
            return entry.unique_id.rsplit("_", 1)[0]
    return None


def _parse_timestamp(value: Any) -> int:
    """Accept an ISO timestamp, epoch seconds, or epoch milliseconds."""
    if value is None or str(value).strip() == "":
        return int(time.time())
    text = str(value).strip()
    try:
        seconds = float(text)
    except ValueError:
        parsed = dt_util.parse_datetime(text)
        if parsed is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_clip_timestamp",
                translation_placeholders={"timestamp": text},
            )
        seconds = parsed.timestamp()
    if abs(seconds) > 100_000_000_000:  # milliseconds
        seconds /= 1000
    return int(seconds)


def _select_clip(clips: list[PlaybackClip], timestamp: int) -> PlaybackClip:
    """Pick the recording containing the event, or the nearest one."""
    containing = [clip for clip in clips if clip.start_time <= timestamp <= clip.end_time]
    if containing:
        return min(containing, key=lambda clip: clip.duration)
    return min(
        clips,
        key=lambda clip: min(
            abs(clip.start_time - timestamp), abs(clip.end_time - timestamp)
        ),
    )


def _finished_clips(clips: list[PlaybackClip]) -> list[PlaybackClip]:
    """Only segments whose end time has passed are safe to download."""
    now = int(time.time())
    return [clip for clip in clips if clip.end_time <= now + CLOCK_SKEW]


def _new_clips(
    clips: list[PlaybackClip], started: int | None, include_past: bool
) -> list[PlaybackClip]:
    """Drop recordings older than the point tracking began for the device.

    Nothing recorded before the boundary is downloaded unless the caller
    explicitly opts in with ``include_past``.
    """
    if include_past or started is None:
        return list(clips)
    return [clip for clip in clips if clip.end_time > started]


def _copy_clip_to_path(source: Path, dest: str) -> None:
    """Copy a clip to a destination path, creating directories as needed."""
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, dest_path)


def _not_found_reason(
    raw: list[PlaybackClip],
    finished: list[PlaybackClip],
    started: int | None,
    include_past: bool,
) -> str:
    """Explain why a save-event call found nothing to download.

    The reason is surfaced through the bus event so automations can react
    differently (e.g. ``still_recording`` → try again in a minute, vs
    ``no_recording`` → give up).
    """
    if not raw:
        return "no_recording"
    if not finished:
        return "still_recording"
    if (
        started is not None
        and not include_past
        and not _new_clips(finished, started, include_past)
    ):
        return "older_than_tracking"
    return "no_recording"


async def _async_save_event_clip(hass: HomeAssistant, call: ServiceCall) -> None:
    """Download the SD-card clip around an event and announce where it is."""
    device_id = _device_id_from_call(hass, call)
    if device_id is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="clip_device_not_found",
        )
    coordinator = _coordinator_for(hass, device_id)
    if coordinator is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="clip_device_unavailable",
            translation_placeholders={"device_id": device_id},
        )
    store = hass.data.get(DOMAIN, {}).get("clip_store")
    if store is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="clip_store_unavailable",
        )

    timestamp = _parse_timestamp(call.data.get(FIELD_TIMESTAMP))
    before = call.data[FIELD_BEFORE]
    after = call.data[FIELD_AFTER]
    wait = call.data[FIELD_WAIT]
    include_past = call.data[FIELD_INCLUDE_PAST]
    marks = _watermarks(hass)
    await marks.async_load()
    started = marks.started_at(device_id)
    if started is None:
        started = marks.mark_started(device_id)
        await marks.async_save()
    deadline = time.monotonic() + wait
    last_clips: list[PlaybackClip] = []
    last_finished: list[PlaybackClip] = []
    last_ready: list[PlaybackClip] = []
    while True:
        # force=True bypasses the short browse cache so a segment that was
        # still being written on the previous poll can now be seen.
        last_clips = await coordinator.async_playback_clips(
            device_id, timestamp - before, timestamp + after, force=True
        )
        if not last_clips and (before, after) != (FALLBACK_BEFORE, FALLBACK_AFTER):
            # Camera clocks can drift from the cloud notification clock.
            last_clips = await coordinator.async_playback_clips(
                device_id,
                timestamp - FALLBACK_BEFORE,
                timestamp + FALLBACK_AFTER,
                force=True,
            )
        last_finished = _finished_clips(last_clips)
        last_ready = _new_clips(last_finished, started, include_past)
        if last_ready or time.monotonic() >= deadline:
            break
        sleep_for = min(POLL_INTERVAL, deadline - time.monotonic())
        await asyncio.sleep(max(0.0, sleep_for))
    if not last_ready:
        _LOGGER.warning(
            "No SD-card recording found for %s around %s", device_id, timestamp
        )
        reason = _not_found_reason(
            last_clips, last_finished, started, include_past
        )
        hass.bus.async_fire(
            EVENT_CLIP_SAVED,
            {
                "status": "not_found",
                "reason": reason,
                "device_id": device_id,
                "timestamp": timestamp,
                "event_type": call.data.get(FIELD_EVENT_TYPE),
            },
        )
        return

    clip = _select_clip(last_ready, timestamp)
    path = await async_get_clip_file(
        store, coordinator, device_id, clip.start_time, clip.end_time
    )
    
    # Copy to save_path if provided
    saved_path = None
    save_path_template = call.data.get(FIELD_SAVE_PATH)
    if save_path_template:
        try:
            # Render the template
            template = cv.template(save_path_template)
            template.hass = hass
            save_path = template.async_render(
                {
                    "device_id": device_id,
                    "clip_start": clip.start_time,
                    "clip_end": clip.end_time,
                    "timestamp": timestamp,
                    "event_type": call.data.get(FIELD_EVENT_TYPE),
                }
            )
            
            # Copy the file
            save_path = str(save_path)
            await hass.async_add_executor_job(
                _copy_clip_to_path, path, save_path
            )
            saved_path = save_path
            _LOGGER.info(
                "Saved clip %s %s-%s to %s",
                device_id,
                clip.start_time,
                clip.end_time,
                saved_path,
            )
        except Exception as err:
            _LOGGER.error(
                "Failed to save clip to %s: %s", save_path_template, err
            )
    hass.bus.async_fire(
        EVENT_CLIP_SAVED,
        {
            "status": "saved",
            "device_id": device_id,
            "timestamp": timestamp,
            "event_type": call.data.get(FIELD_EVENT_TYPE),
            "clip_start": clip.start_time,
            "clip_end": clip.end_time,
            "path": str(path),
            "saved_path": saved_path,
            "media_content_id": (
                f"media-source://{DOMAIN}/device/{device_id}/clip/{clip.key}"
            ),
        },
    )


async def _async_download_recent_clips(hass: HomeAssistant, call: ServiceCall) -> None:
    """Sweep completed SD-card clips from the recent past into HA storage."""
    device_id = call.data.get(FIELD_DEVICE_ID)
    coordinators = [
        coordinator
        for coordinator in _coordinators(hass)
        if device_id is None or device_id in (coordinator.data or {})
    ]
    if not coordinators:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="clip_device_unavailable",
            translation_placeholders={"device_id": device_id or ""},
        )
    store = hass.data.get(DOMAIN, {}).get("clip_store")
    if store is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="clip_store_unavailable",
        )

    lookback = call.data[FIELD_LOOKBACK]
    include_past = call.data[FIELD_INCLUDE_PAST]
    marks = _watermarks(hass)
    await marks.async_load()
    now = int(time.time())
    saved: list[dict[str, Any]] = []
    dirty = False
    for coordinator in coordinators:
        for current_id in coordinator.data or {}:
            if device_id and current_id != device_id:
                continue
            started = marks.started_at(current_id)
            if started is None:
                started = marks.mark_started(current_id)
                dirty = True
                _LOGGER.info(
                    "Only new recordings will be downloaded for %s from now on",
                    current_id,
                )
            clips = await coordinator.async_playback_clips(
                current_id, now - lookback, now, force=True
            )
            for clip in _new_clips(_finished_clips(clips), started, include_past):
                path = await async_get_clip_file(
                    store, coordinator, current_id, clip.start_time, clip.end_time
                )
                saved.append(
                    {
                        "device_id": current_id,
                        "clip_start": clip.start_time,
                        "clip_end": clip.end_time,
                        "path": str(path),
                        "media_content_id": (
                            f"media-source://{DOMAIN}/device/{current_id}/clip/{clip.key}"
                        ),
                    }
                )
    if dirty:
        await marks.async_save()
    hass.bus.async_fire(
        EVENT_CLIPS_SYNCED,
        {"count": len(saved), "lookback": lookback, "clips": saved},
    )
