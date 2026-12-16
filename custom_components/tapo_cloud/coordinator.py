"""Data update coordinator polling device state through the TP-Link cloud."""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    NOTIFICATION_PAGE_SIZE,
    TPLinkAuthError,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkMFARequiredError,
)
from .const import (
    CONF_KASA_HOST,
    CONF_KASA_REFRESH_TOKEN,
    CONF_LOCAL_PROBE,
    CONF_TAPO_HOST,
    CONF_TAPO_REFRESH_TOKEN,
    DEFAULT_LOCAL_PROBE,
    DEFAULT_STREAM_QUALITY,
    DOMAIN,
    EMETER_MODEL_PREFIXES,
    EVENT_DEVICE_OFFLINE,
    EVENT_DEVICE_ONLINE,
    STATUS_ONLINE,
)
from .discovery import LocalInfo, async_probe_local, normalize_mac

_LOGGER = logging.getLogger(__name__)

# Limit concurrent cloud requests per refresh cycle.
_MAX_CONCURRENCY = 6

# How often to re-probe a device the cloud lists as offline. Trusting the
# list status alone can hide a device that answers passthrough anyway
# (seen with a shared Tapo doorbell); probing every poll would hammer the
# cloud for devices that genuinely are off.
OFFLINE_PROBE_INTERVAL = 300.0

# App notifications are the cloud-side event source for camera and
# doorbell detections. Keep enough history to recognise repeats, and read
# at most a few pages per poll so a long backlog cannot stall the refresh.
NOTIFICATION_HISTORY = 2000
NOTIFICATION_MAX_PAGES = 5

# SD-card playback browsing is fetched from the camera on demand and kept
# briefly, so opening the media browser does not hit the cloud every time.
PLAYBACK_CACHE_TTL = 60.0

SYSINFO_REQUEST = {"system": {"get_sysinfo": None}}
EMETER_REQUEST = {"emeter": {"get_realtime": {}}}


@dataclass(frozen=True)
class CloudNotification:
    """One camera or doorbell event from the Tapo app's notification history."""

    key: str
    msg_id: str
    device_id: str
    msg_type: str
    timestamp: datetime | None
    title: str
    content: str
    image_url: str | None
    has_cloud_video: bool
    raw: dict[str, Any]

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> CloudNotification | None:
        """Parse one notification, or None when it names no device/type.

        The app sends one notification per message type for the same event
        (motion and person share a ``msgId``), so the identity is the
        message id *and* type and time, not the id alone.
        """
        attachments = raw.get("attachments") or {}
        device_id = attachments.get("deviceId")
        msg_type = raw.get("msgType") or attachments.get("msgType")
        if not isinstance(device_id, str) or not isinstance(msg_type, str):
            return None
        msg_id = str(raw.get("msgId") or attachments.get("msgId") or "")
        sent_ms = raw.get("time")
        timestamp = None
        try:
            timestamp = datetime.fromtimestamp(int(sent_ms) / 1000, tz=UTC)
        except (TypeError, ValueError):
            sent_ms = None
        image_url = attachments.get("imgUrl")
        return cls(
            key=f"{msg_id}:{msg_type}:{sent_ms}",
            msg_id=msg_id,
            device_id=device_id,
            msg_type=msg_type,
            timestamp=timestamp,
            title=str(raw.get("title") or ""),
            content=str(raw.get("content") or ""),
            image_url=image_url if isinstance(image_url, str) else None,
            has_cloud_video=str(attachments.get("hasCloudVideo")).lower() == "true",
            raw=raw,
        )


@dataclass(frozen=True)
class PlaybackClip:
    """One recorded SD-card video span from the camera."""

    start_time: int
    end_time: int
    channel: int = 0
    video_type: str = ""

    @property
    def duration(self) -> int:
        return max(0, self.end_time - self.start_time)

    @property
    def key(self) -> str:
        return f"{self.start_time}-{self.end_time}-{self.channel}"


@dataclass(frozen=True)
class PlaybackSelection:
    """The clip a playback request should play."""

    start_time: int
    end_time: int
    user_id: int | None = None


@dataclass
class CloudDevice:
    """State snapshot for one cloud device."""

    info: dict[str, Any]
    sysinfo: dict[str, Any] | None = None
    emeter: dict[str, Any] | None = None
    emeter_supported: bool | None = None
    local: LocalInfo | None = None
    # Reported state from the cloud device shadow (cameras): battery,
    # lens mask, power-save mode and the like.
    shadow: dict[str, Any] | None = None
    # Set by the last passthrough probe. Only used when the device list
    # carries no status (a Tapo device listed by the Kasa cloud).
    reachable: bool | None = None

    @property
    def device_id(self) -> str:
        return self.info["deviceId"]

    @property
    def alias(self) -> str:
        # Device-list alias can lag behind; sysinfo alias is authoritative.
        if self.sysinfo and self.sysinfo.get("alias"):
            return self.sysinfo["alias"]
        return self.info.get("alias") or self.info.get("deviceName") or self.device_id

    @property
    def model(self) -> str:
        return self.info.get("deviceModel") or "Unknown"

    @property
    def device_type(self) -> str:
        return self.info.get("deviceType") or ""

    @property
    def online(self) -> bool:
        status = self.info.get("status")
        if status == STATUS_ONLINE:
            return True
        # The account-cloud list is not always truthful for shared
        # devices, so a successful probe still wins over a status of 0.
        return bool(self.reachable)

    @property
    def is_doorbell(self) -> bool:
        """Whether this device is a video doorbell."""
        return (
            "DOORBELL" in self.device_type.upper()
            or "doorbell" in str(self.info.get("category") or "").lower()
        )

    @property
    def is_camera(self) -> bool:
        """Whether this is a camera or doorbell.

        They answer the Tapo app over its own app-server, so the legacy
        account-cloud passthrough always reports them offline.
        """
        device_type = self.device_type.upper()
        category = str(self.info.get("category") or "").lower()
        return (
            self.is_doorbell
            or "CAMERA" in device_type
            or "camera" in category
        )

    @property
    def children(self) -> list[dict[str, Any]]:
        if self.sysinfo:
            return self.sysinfo.get("children") or []
        return []


def _normalize_emeter(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize emeter get_realtime fields across firmware generations.

    Older firmware reports base units (power, voltage, current, total);
    newer firmware reports milli-units (power_mw, voltage_mv, ...).
    """
    normalized: dict[str, Any] = {}
    conversions = (
        ("power", "power_mw", 1000),
        ("voltage", "voltage_mv", 1000),
        ("current", "current_ma", 1000),
        ("total", "total_wh", 1000),
    )
    for base_key, milli_key, factor in conversions:
        if raw.get(milli_key) is not None:
            normalized[base_key] = raw[milli_key] / factor
        elif raw.get(base_key) is not None:
            normalized[base_key] = raw[base_key]
    return normalized


class TapoCloudCoordinator(DataUpdateCoordinator[dict[str, CloudDevice]]):
    """Polls the TP-Link cloud for device presence and state."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        bridge: TPLinkCloudBridge,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.entry = entry
        self.bridge = bridge
        self._emeter_support: dict[str, bool] = {}
        # When a device listed as offline was last probed, so genuinely
        # offline devices are not hammered every poll.
        self._offline_probed_at: dict[str, float] = {}
        # Camera/doorbell events new since the previous refresh. Event
        # entities consume this list once per coordinator update.
        self.notifications: list[CloudNotification] = []
        # Newest notification carrying a snapshot per device, kept across
        # refreshes for the snapshot image entity.
        self.last_snapshot: dict[str, CloudNotification] = {}
        # Recent notifications per device (newest first). Used by the media
        # browser so past event snapshots can be reviewed in Home Assistant.
        self.event_history: dict[str, deque[CloudNotification]] = {}
        self._seen_notifications: deque[str] = deque(maxlen=NOTIFICATION_HISTORY)
        self._seen_notification_keys: set[str] = set()
        self._notification_total = 0
        self._notifications_seeded = False
        self._notification_error: str | None = None
        # SD-card playback browsing/selection state for the media source and
        # the camera's playback relay.
        self._playback_cache: dict[
            str, tuple[float, tuple[int, int], list[PlaybackClip]]
        ] = {}
        self.playback_selection: dict[str, PlaybackSelection] = {}
        self._playback_user_ids: dict[str, int] = {}
        self._playback_listeners: dict[str, Callable[[], Awaitable[None]]] = {}
        self._shadow_error: str | None = None
        # Live-view resolution per camera, chosen by the select entity.
        self.stream_quality: dict[str, str] = {}
        self._quality_listeners: dict[
            str, Callable[[], Awaitable[None]]
        ] = {}

    async def _async_update_data(self) -> dict[str, CloudDevice]:
        probe_enabled = self.entry.options.get(CONF_LOCAL_PROBE, DEFAULT_LOCAL_PROBE)
        probe_task = (
            asyncio.create_task(async_probe_local()) if probe_enabled else None
        )
        try:
            raw_devices = await self.bridge.async_get_devices()
        except (TPLinkAuthError, TPLinkMFARequiredError) as err:
            if probe_task:
                probe_task.cancel()
            raise ConfigEntryAuthFailed(str(err)) from err
        except TPLinkCloudError as err:
            if probe_task:
                probe_task.cancel()
            raise UpdateFailed(f"TP-Link cloud unreachable: {err}") from err

        previous_devices = self.data or {}
        now = monotonic()
        devices: dict[str, CloudDevice] = {}
        for raw in raw_devices:
            device_id = raw.get("deviceId")
            if not device_id:
                continue
            device = CloudDevice(info=raw)
            previous = previous_devices.get(device_id)
            if previous is not None:
                # Carry the last probe forward: a device listed offline is
                # only re-probed every OFFLINE_PROBE_INTERVAL seconds.
                device.sysinfo = previous.sysinfo
                device.emeter = previous.emeter
                device.emeter_supported = previous.emeter_supported
                device.reachable = previous.reachable
                device.local = previous.local
                device.shadow = previous.shadow
            devices[device_id] = device

        semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)

        async def fetch_state(device: CloudDevice) -> None:
            if device.is_camera:
                # Cameras and doorbells only answer the Tapo app-server.
                # Legacy passthrough always reports them offline, so
                # their presence is the status already in info.
                return
            status = device.info.get("status")
            if status is not None and status != STATUS_ONLINE:
                last = self._offline_probed_at.get(device.device_id)
                if last is not None and now - last < OFFLINE_PROBE_INTERVAL:
                    _LOGGER.debug(
                        "Skipping %s (%s) via %s: status %r, probed %.0fs ago",
                        device.alias,
                        device.model,
                        device.info.get("cloud_type", "kasa"),
                        status,
                        now - last,
                    )
                    return
                self._offline_probed_at[device.device_id] = now
                _LOGGER.debug(
                    "Probing %s (%s) via %s despite status %r",
                    device.alias,
                    device.model,
                    device.info.get("cloud_type", "kasa"),
                    status,
                )
            async with semaphore:
                try:
                    response = await self.bridge.async_device_request(
                        device.info, SYSINFO_REQUEST
                    )
                except TPLinkCloudError as err:
                    device.reachable = False
                    device.sysinfo = None
                    _LOGGER.debug(
                        "get_sysinfo failed for %s (%s) via %s: %s",
                        device.alias,
                        device.model,
                        device.info.get("cloud_type", "kasa"),
                        err,
                    )
                    return
                device.reachable = bool(response)
                if response:
                    device.sysinfo = (response.get("system") or {}).get("get_sysinfo")
                await self._async_fetch_emeter(device)

        await asyncio.gather(*(fetch_state(device) for device in devices.values()))

        if probe_task:
            try:
                local_results = await probe_task
            except Exception:  # noqa: BLE001 — probe is strictly best-effort
                local_results = {}
            for device in devices.values():
                mac = normalize_mac(device.info.get("deviceMac"))
                if mac and mac in local_results:
                    device.local = local_results[mac]

        self._fire_presence_events(devices)
        if any(device.is_camera for device in devices.values()):
            await self._async_fetch_notifications()
        else:
            # No camera or doorbell on the account: skip the extra cloud call.
            self.notifications = []
        await self._async_fetch_shadows(devices)
        self._persist_refresh_tokens()
        return devices

    async def _async_fetch_emeter(self, device: CloudDevice) -> None:
        """Fetch energy readings for devices that support them.

        Support is probed once per device: known energy-monitoring models,
        or a sysinfo feature string containing ENE.
        """
        device_id = device.device_id
        supported = self._emeter_support.get(device_id)
        if supported is None:
            feature = (device.sysinfo or {}).get("feature") or ""
            supported = "ENE" in feature or device.model.upper().startswith(
                EMETER_MODEL_PREFIXES
            )
        if not supported:
            device.emeter_supported = False
            return
        try:
            response = await self.bridge.async_device_request(
                device.info, EMETER_REQUEST
            )
        except TPLinkCloudError:
            response = None
        realtime = ((response or {}).get("emeter") or {}).get("get_realtime")
        if realtime and realtime.get("err_code", 0) == 0:
            device.emeter = _normalize_emeter(realtime)
            device.emeter_supported = True
            self._emeter_support[device_id] = True
        elif self._emeter_support.get(device_id):
            # Previously worked: keep the entity, report unknown this cycle.
            device.emeter_supported = True
        else:
            device.emeter_supported = False
            self._emeter_support[device_id] = False

    def _fire_presence_events(self, devices: dict[str, CloudDevice]) -> None:
        """Fire events when devices join or drop off the TP-Link cloud."""
        if not self.data:
            return
        for device_id, device in devices.items():
            previous = self.data.get(device_id)
            if previous is None or previous.online == device.online:
                continue
            event = EVENT_DEVICE_ONLINE if device.online else EVENT_DEVICE_OFFLINE
            self.hass.bus.async_fire(
                event,
                {
                    "device_id": device_id,
                    "alias": device.alias,
                    "model": device.model,
                    "cloud_type": device.info.get("cloud_type"),
                },
            )
            _LOGGER.info(
                "%s (%s) went %s on the TP-Link cloud",
                device.alias,
                device.model,
                "online" if device.online else "offline",
            )

    def stream_quality_for(self, device_id: str) -> str:
        """Resolution the camera should request for live view."""
        return self.stream_quality.get(device_id, DEFAULT_STREAM_QUALITY)

    def async_register_stream_quality_listener(
        self, device_id: str, listener: Callable[[], Awaitable[None]]
    ) -> Callable[[], None]:
        """Call ``listener`` when the device's stream quality changes."""
        self._quality_listeners[device_id] = listener

        def _unregister() -> None:
            self._quality_listeners.pop(device_id, None)

        return _unregister

    async def async_set_stream_quality(self, device_id: str, quality: str) -> None:
        """Change the live-view resolution and restart a running relay."""
        if self.stream_quality_for(device_id) == quality:
            return
        self.stream_quality[device_id] = quality
        if listener := self._quality_listeners.get(device_id):
            await listener()

    def async_register_playback_listener(
        self, device_id: str, listener: Callable[[], Awaitable[None]]
    ) -> Callable[[], None]:
        """Call ``listener`` when the selected playback clip changes."""
        self._playback_listeners[device_id] = listener

        def _unregister() -> None:
            self._playback_listeners.pop(device_id, None)

        return _unregister

    async def async_select_playback(
        self, device_id: str, selection: PlaybackSelection
    ) -> None:
        """Play one recorded clip through the camera's playback stream."""
        self.playback_selection[device_id] = selection
        if listener := self._playback_listeners.get(device_id):
            await listener()

    async def async_clear_playback(self, device_id: str) -> None:
        """Return the camera to live view."""
        if device_id not in self.playback_selection:
            return
        self.playback_selection.pop(device_id, None)
        if listener := self._playback_listeners.get(device_id):
            await listener()

    def playback_selection_for(self, device_id: str) -> PlaybackSelection | None:
        """The clip the camera should play, if any."""
        return self.playback_selection.get(device_id)

    async def async_playback_user_id(self, device_id: str) -> int | None:
        """The playback client id for a camera (cached per device)."""
        if device_id in self._playback_user_ids:
            return self._playback_user_ids[device_id]
        device = (self.data or {}).get(device_id)
        if device is None:
            return None
        user_id = await self.bridge.async_get_playback_user_id(device.info)
        if user_id:
            self._playback_user_ids[device_id] = user_id
        return user_id

    async def async_playback_clips(
        self,
        device_id: str,
        start_time: int,
        end_time: int,
        *,
        force: bool = False,
    ) -> list[PlaybackClip]:
        """Recorded clips overlapping a time window, with a short cache.

        Pass ``force=True`` when polling for a recording that has just
        finished, so a cached empty result cannot hide the new segment.
        """
        window = (int(start_time), int(end_time))
        cached = self._playback_cache.get(device_id)
        if cached is not None and not force:
            expires, cached_window, clips = cached
            if cached_window == window and monotonic() < expires:
                return clips
        device = (self.data or {}).get(device_id)
        if device is None:
            return []
        raw_clips = await self.bridge.async_search_playback_clips(
            device.info, window[0], window[1]
        )
        clips = [
            PlaybackClip(
                start_time=clip["start_time"],
                end_time=clip["end_time"],
                channel=clip.get("channel", 0),
                video_type=clip.get("video_type", ""),
            )
            for clip in raw_clips
            if clip.get("start_time") is not None and clip.get("end_time") is not None
        ]
        self._playback_cache[device_id] = (
            monotonic() + PLAYBACK_CACHE_TTL,
            window,
            clips,
        )
        return clips

    async def async_playback_dates(
        self, device_id: str, start_date: str, end_date: str
    ) -> list[str]:
        """Camera-local dates containing recordings, newest first."""
        device = (self.data or {}).get(device_id)
        if device is None:
            return []
        return await self.bridge.async_search_dates_with_video(
            device.info, start_date, end_date
        )

    async def _async_fetch_notifications(self) -> None:
        """Collect camera/doorbell events from the app notification history.

        The first poll only records what is already there: replaying old
        detections after every restart would fire automations for events
        long past. Later polls start a page before the previously known
        end, so an event cannot fall between two polls.
        """
        fresh: list[CloudNotification] = []
        total = self._notification_total
        try:
            index = max(0, total - NOTIFICATION_PAGE_SIZE)
            for _ in range(NOTIFICATION_MAX_PAGES):
                page = await self.bridge.async_get_notifications(index)
                notifications = page.get("notifications") or []
                page_total = page.get("total")
                if isinstance(page_total, int):
                    total = page_total
                for raw in notifications:
                    if not isinstance(raw, dict):
                        continue
                    notification = CloudNotification.from_raw(raw)
                    if notification is None:
                        continue
                    if notification.image_url:
                        self.last_snapshot[notification.device_id] = notification
                        history = self.event_history.setdefault(
                            notification.device_id,
                            deque(maxlen=NOTIFICATION_HISTORY),
                        )
                        if not history or history[0].key != notification.key:
                            history.appendleft(notification)
                    if notification.key in self._seen_notification_keys:
                        continue
                    self._remember_notification(notification.key)
                    if self._notifications_seeded:
                        fresh.append(notification)
                if not page.get("hasNextPage") or not notifications:
                    break
                current = page.get("currentIndex")
                index = (
                    int(current) + 1
                    if isinstance(current, (int, str)) and str(current).isdigit()
                    else index + len(notifications)
                )
        except TPLinkCloudError as err:
            self._log_notification_failure(err)
        else:
            self._notification_total = total
            self._clear_notification_failure()
            if not self._notifications_seeded:
                self._notifications_seeded = True
                _LOGGER.debug(
                    "Seeded %s Tapo app notifications; new events will be reported",
                    len(self._seen_notification_keys),
                )
        self.notifications = fresh

    async def _async_fetch_shadows(self, devices: dict[str, CloudDevice]) -> None:
        """Read the cloud shadow (battery and other reported state) of cameras."""
        thing_names = [
            device.device_id for device in devices.values() if device.is_camera
        ]
        if not thing_names:
            return
        try:
            shadows = await self.bridge.async_get_thing_shadows(thing_names)
        except TPLinkCloudError as err:
            self._log_shadow_failure(err)
            return
        self._clear_shadow_failure()
        for device_id, device in devices.items():
            shadow = shadows.get(device_id)
            if shadow is not None:
                device.shadow = shadow.get("state") or {}

    def _log_shadow_failure(self, err: TPLinkCloudError) -> None:
        """Warn once per distinct device-shadow failure."""
        message = str(err)
        if self._shadow_error == message:
            _LOGGER.debug("Tapo device shadow still failing: %s", message)
            return
        self._shadow_error = message
        _LOGGER.warning("Tapo device shadow lookup failed: %s", message)

    def _clear_shadow_failure(self) -> None:
        self._shadow_error = None

    def _remember_notification(self, key: str) -> None:
        """Track a notification key, forgetting the oldest beyond the bound."""
        if (
            self._seen_notifications.maxlen is not None
            and len(self._seen_notifications) == self._seen_notifications.maxlen
        ):
            self._seen_notification_keys.discard(self._seen_notifications[0])
        self._seen_notifications.append(key)
        self._seen_notification_keys.add(key)

    def _log_notification_failure(self, err: TPLinkCloudError) -> None:
        """Warn once per distinct app-notification failure."""
        message = str(err)
        if self._notification_error == message:
            _LOGGER.debug("Tapo app notification lookup still failing: %s", message)
            return
        self._notification_error = message
        _LOGGER.warning("Tapo app notification lookup failed: %s", message)

    def _clear_notification_failure(self) -> None:
        self._notification_error = None

    def _persist_refresh_tokens(self) -> None:
        """Keep rotated refresh tokens and regional hosts in the config entry."""
        updates: dict[str, Any] = {}
        stored = self.entry.data
        current = {
            CONF_KASA_REFRESH_TOKEN: self.bridge.kasa.refresh_token,
            CONF_TAPO_REFRESH_TOKEN: self.bridge.tapo.refresh_token,
            CONF_KASA_HOST: self.bridge.kasa.host,
            CONF_TAPO_HOST: self.bridge.tapo.host,
        }
        for key, value in current.items():
            if value and value != stored.get(key):
                updates[key] = value
        if updates:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**stored, **updates}
            )

    async def async_send_command(
        self, device_id: str, request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Send a command to a device and schedule a state refresh."""
        device = (self.data or {}).get(device_id)
        if device is None:
            raise UpdateFailed(f"Unknown device {device_id}")
        try:
            response = await self.bridge.async_device_request(
                device.info, request_data
            )
        except (TPLinkAuthError, TPLinkMFARequiredError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        return response
