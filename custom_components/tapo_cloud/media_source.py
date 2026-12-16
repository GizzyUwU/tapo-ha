"""Media source for browsing and playing past Tapo camera footage.

The Tapo cloud exposes two past-footage sources:

* app notification history, which carries event snapshots and a flag
  saying the app recorded a cloud video;
* the camera's SD-card recording index, which lists playable video spans
  with absolute UTC start/end times.

Recorded clips are played by pointing the camera entity's existing relay
stream at the selected span, so Home Assistant serves the clip as HLS just
like live view.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .clip import ClipStore
from .coordinator import (
    CloudNotification,
    PlaybackClip,
    TapoCloudCoordinator,
)

MIME_TYPE_IMAGE = "image/jpeg"
MIME_TYPE_MP4 = "video/mp4"
# The HA frontend's browser media dialog only routes this exact type to
# its HLS player.
MIME_TYPE_HLS = "application/x-mpegURL"

ROOT = "root"
DEVICE = "device"
CLIPS = "clips"
CLIP = "clip"
SNAP = "snap"

# How far back the recording-date browser looks.
RECORDING_LOOKBACK_DAYS = 31


def _device_identifier(device_id: str) -> str:
    return f"{DEVICE}/{device_id}"


def _clips_identifier(device_id: str) -> str:
    return f"{DEVICE}/{device_id}/{CLIPS}"


def _date_identifier(device_id: str, date: str) -> str:
    return f"{DEVICE}/{device_id}/{CLIPS}/{date}"


def _clip_identifier(device_id: str, clip: PlaybackClip) -> str:
    return f"{DEVICE}/{device_id}/{CLIP}/{clip.key}"


def _snap_identifier(device_id: str, key: str) -> str:
    return f"{DEVICE}/{device_id}/{SNAP}/{key}"


def _clip_title(clip: PlaybackClip) -> str:
    start = datetime.fromtimestamp(clip.start_time, tz=UTC).astimezone()
    end = datetime.fromtimestamp(clip.end_time, tz=UTC).astimezone()
    duration = max(0, clip.end_time - clip.start_time)
    minutes, seconds = divmod(duration, 60)
    return (
        f"{start:%Y-%m-%d %H:%M:%S} - {end:%H:%M:%S} "
        f"({minutes}m{seconds:02d}s)"
    )


class TapoCloudMediaSource(MediaSource):
    """Browse past camera/doorbell event snapshots and SD-card recordings."""

    name = "Tapo Cloud"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Return a playable URL for a clip, live view, or event snapshot."""
        identifier = item.identifier or ""
        if identifier.startswith(f"{DEVICE}/"):
            parts = identifier.split("/")
            if len(parts) < 3:
                raise Unresolvable("Malformed Tapo media item")
            device_id = parts[1]
            kind = parts[2]
            if kind == CLIP and len(parts) >= 4:
                return await self._resolve_clip(device_id, parts[3])
            if kind == SNAP and len(parts) >= 4:
                return self._resolve_snapshot(device_id, parts[3])
            raise Unresolvable("Tapo media item is not playable")

        # Legacy identifiers: "device_id" and "device_id/event_key".
        device_id, _, key = identifier.partition("/")
        coordinator = self._coordinator_for(device_id)
        notification = self._notification(coordinator, device_id, key)
        if notification is None or not notification.image_url:
            raise Unresolvable("Tapo event snapshot is no longer available")
        return PlayMedia(notification.image_url, MIME_TYPE_IMAGE)

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """List cameras, live view, recordings, or event snapshots."""
        identifier = item.identifier or ""
        if not identifier or identifier == ROOT:
            return self._build_root()

        if identifier.startswith(f"{DEVICE}/"):
            return await self._browse_device_identifier(identifier)

        # Legacy bare device id, or legacy "device_id/event_key" folder.
        device_id, _, key = identifier.partition("/")
        coordinator = self._coordinator_for(device_id)
        if coordinator is None:
            raise Unresolvable("Tapo device is not available")
        if key:
            return self._snapshots_item(device_id, coordinator)
        return self._device_item(device_id, coordinator)

    async def _browse_device_identifier(
        self, identifier: str
    ) -> BrowseMediaSource:
        parts = identifier.split("/")
        device_id = parts[1] if len(parts) > 1 else ""
        coordinator = self._coordinator_for(device_id)
        if coordinator is None:
            raise Unresolvable("Tapo device is not available")
        if len(parts) == 2:
            return self._device_item(device_id, coordinator)
        kind = parts[2]
        if kind == CLIPS:
            if len(parts) == 3:
                return await self._clips_item(device_id, coordinator)
            return await self._date_item(device_id, coordinator, parts[3])
        if kind == SNAP:
            return self._snapshots_item(device_id, coordinator)
        raise Unresolvable("Tapo media folder is not browsable")

    def _build_root(self) -> BrowseMediaSource:
        """List cameras that have event history or can produce it."""
        children: list[BrowseMediaSource] = []
        seen: set[str] = set()
        for coordinator in self._coordinators():
            for device_id, device in (coordinator.data or {}).items():
                if not device.is_camera or device_id in seen:
                    continue
                seen.add(device_id)
                history = coordinator.event_history.get(device_id)
                children.append(
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=_device_identifier(device_id),
                        media_class=MediaClass.DIRECTORY,
                        media_content_type=MediaType.VIDEO,
                        title=device.alias,
                        can_play=False,
                        can_expand=True,
                        thumbnail=history[0].image_url if history else None,
                    )
                )
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=ROOT,
            media_class=MediaClass.APP,
            media_content_type="",
            title=self.name,
            can_play=False,
            can_expand=True,
            children=children,
        )

    def _device_item(
        self, device_id: str, coordinator: TapoCloudCoordinator
    ) -> BrowseMediaSource:
        device = (coordinator.data or {}).get(device_id)
        title = device.alias if device else device_id
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=_device_identifier(device_id),
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=title,
            can_play=False,
            can_expand=True,
            children=self._device_children(device_id, coordinator),
        )

    def _device_children(
        self, device_id: str, coordinator: TapoCloudCoordinator
    ) -> list[BrowseMediaSource]:
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=_clips_identifier(device_id),
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.VIDEO,
                title="Recorded clips",
                can_play=False,
                can_expand=True,
            ),
        ]
        if coordinator.event_history.get(device_id):
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=_snap_identifier(device_id, ""),
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.IMAGE,
                    title="Event snapshots",
                    can_play=False,
                    can_expand=True,
                )
            )
        return children

    async def _clips_item(
        self, device_id: str, coordinator: TapoCloudCoordinator
    ) -> BrowseMediaSource:
        now = datetime.now(UTC)
        start_date = (now - timedelta(days=RECORDING_LOOKBACK_DAYS)).strftime(
            "%Y%m%d"
        )
        end_date = now.strftime("%Y%m%d")
        dates = await coordinator.async_playback_dates(
            device_id, start_date, end_date
        )
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=_date_identifier(device_id, date),
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.VIDEO,
                title=f"{date[:4]}-{date[4:6]}-{date[6:]}",
                can_play=False,
                can_expand=True,
            )
            for date in dates
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=_clips_identifier(device_id),
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title="Recorded clips",
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _date_item(
        self, device_id: str, coordinator: TapoCloudCoordinator, date: str
    ) -> BrowseMediaSource:
        if len(date) != 8 or not date.isdigit():
            raise Unresolvable("Recording date must be YYYYMMDD")
        day_start = int(
            datetime.strptime(date, "%Y%m%d").replace(tzinfo=UTC).timestamp()
        )
        clips = await coordinator.async_playback_clips(
            device_id, day_start, day_start + 24 * 60 * 60
        )
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=_clip_identifier(device_id, clip),
                media_class=MediaClass.VIDEO,
                media_content_type=MIME_TYPE_MP4,
                title=_clip_title(clip),
                can_play=True,
                can_expand=False,
            )
            for clip in clips
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=_date_identifier(device_id, date),
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=f"{date[:4]}-{date[4:6]}-{date[6:]}",
            can_play=False,
            can_expand=True,
            children=children,
        )

    def _snapshots_item(
        self, device_id: str, coordinator: TapoCloudCoordinator
    ) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=_snap_identifier(device_id, ""),
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.IMAGE,
            title="Event snapshots",
            can_play=False,
            can_expand=True,
            children=self._event_children(device_id, coordinator),
        )

    def _event_children(
        self, device_id: str, coordinator: TapoCloudCoordinator
    ) -> list[BrowseMediaSource]:
        children: list[BrowseMediaSource] = []
        for notification in coordinator.event_history.get(device_id, []):
            if not notification.image_url:
                continue
            children.append(self._event_item(device_id, notification))
        return children

    def _event_item(
        self, device_id: str, notification: CloudNotification
    ) -> BrowseMediaSource:
        stamp = (
            notification.timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            if notification.timestamp
            else "Unknown time"
        )
        label = notification.msg_type or "event"
        title = f"{stamp} - {label}"
        if notification.has_cloud_video:
            title = f"{title} (cloud video)"
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=_snap_identifier(device_id, notification.key),
            media_class=MediaClass.IMAGE,
            media_content_type=MediaType.IMAGE,
            title=title,
            can_play=True,
            can_expand=False,
            thumbnail=notification.image_url,
        )

    async def _resolve_clip(self, device_id: str, key: str) -> PlayMedia:
        coordinator = self._coordinator_for(device_id)
        if coordinator is None:
            raise Unresolvable("Tapo device is not available")
        start_text, _, end_text = key.partition("-")
        try:
            start_time = int(start_text)
            end_time = int(end_text.rsplit("-", 1)[0])
        except (TypeError, ValueError) as err:
            raise Unresolvable("Malformed Tapo clip identifier") from err
        if end_time <= start_time:
            raise Unresolvable("Tapo clip has an empty time span")
        store = self._clip_store()
        token = store.issue_token(device_id, start_time, end_time)
        # Return a relative URL so the browser loads the clip through the
        # same origin it is already using to reach Home Assistant. An
        # absolute get_url() would pin the internal/docker address and fail
        # for clients connecting via the external URL.
        url = (
            f"/api/tapo_cloud/clip/"
            f"{device_id}/{start_time}/{end_time}?token={token}"
        )
        return PlayMedia(url, MIME_TYPE_MP4)

    def _resolve_snapshot(self, device_id: str, key: str) -> PlayMedia:
        coordinator = self._coordinator_for(device_id)
        notification = self._notification(coordinator, device_id, key)
        if notification is None or not notification.image_url:
            raise Unresolvable("Tapo event snapshot is no longer available")
        return PlayMedia(notification.image_url, MIME_TYPE_IMAGE)

    def _clip_store(self) -> ClipStore:
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        store = domain_data.get("clip_store")
        if store is None:
            store = ClipStore(self.hass)
            domain_data["clip_store"] = store
        return store

    def _notification(
        self, coordinator: TapoCloudCoordinator | None, device_id: str, key: str
    ) -> CloudNotification | None:
        if coordinator is None or not key:
            return None
        for notification in coordinator.event_history.get(device_id, []):
            if notification.key == key:
                return notification
        # Fall back to the latest snapshot.
        latest = coordinator.last_snapshot.get(device_id)
        if latest and latest.key == key:
            return latest
        return None

    def _coordinators(self) -> list[TapoCloudCoordinator]:
        return [
            value
            for value in self.hass.data.get(DOMAIN, {}).values()
            if isinstance(value, TapoCloudCoordinator)
        ]

    def _coordinator_for(self, device_id: str) -> TapoCloudCoordinator | None:
        for coordinator in self._coordinators():
            if device_id in (coordinator.data or {}):
                return coordinator
        return None


async def async_get_media_source(hass: HomeAssistant) -> TapoCloudMediaSource:
    """Set up Tapo Cloud media source."""
    return TapoCloudMediaSource(hass)
