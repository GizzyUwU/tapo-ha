"""Camera platform: live view through the Tapo cloud relay."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
from collections.abc import AsyncIterator
from urllib.parse import urlparse

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.stream import Stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import RELAY_STREAM_TYPE_PLAYBACK
from .const import CONF_TERM_ID, DOMAIN
from .coordinator import PlaybackSelection, TapoCloudCoordinator
from .entity import TapoCloudEntity

_LOGGER = logging.getLogger(__name__)

CLIENT_BOUNDARY = "--client-stream-boundary--"
DEVICE_BOUNDARY = "--device-stream-boundary--"
ACK_WINDOW = 25
# Seconds without a media part before the relay is considered finished.
IDLE_TIMEOUT = 15.0
MAX_PART_SIZE = 64 << 20
READ_LIMIT = 1 << 20
# Media parts buffered per viewer before it is considered too slow.
STREAM_QUEUE_SIZE = 64
# Keep the relay running briefly across viewer reconnects.
RELAY_STOP_GRACE = 5.0


def _preview_request(resolution: str) -> str:
    """The control frame that starts a live preview in the given resolution."""
    return json.dumps(
        {
            "type": "request",
            "seq": 1,
            "params": {
                "preview": {
                    "audio": ["default"],
                    "channels": [0],
                    "resolutions": [resolution],
                },
                "method": "get",
            },
        },
        separators=(",", ":"),
    )


def _playback_request(
    user_id: int, player_id: str, start_time: int, end_time: int
) -> str:
    """The control frame that plays one SD-card clip.

    The app uses the realtime ``playback`` request with ``auto_seek: 0``
    so the camera starts exactly at ``start_time``. The clip is bounded
    by the caller using the camera's ``X-Data-PTS`` timestamps.
    """
    return json.dumps(
        {
            "type": "request",
            "seq": 1,
            "params": {
                "playback": {
                    "audio_config": {
                        "encode_type": "G711ulaw",
                        "sample_rate": "16",
                    },
                    "auto_seek": 0,
                    "auto_switch_date": "0",
                    "channels": [0],
                    "client_id": user_id,
                    "event_type": [1, 2],
                    "filter": True,
                    "player_id": player_id,
                    "scale": "1/1",
                    "start_time": str(start_time),
                    "end_time": str(end_time),
                    "vod_type": 0,
                },
                "method": "get",
            },
        },
        separators=(",", ":"),
    )


def _playback_stop_request(user_id: int, seq: int) -> str:
    """The control frame that releases the camera's playback slot."""
    return json.dumps(
        {
            "type": "request",
            "seq": seq,
            "params": {
                "playback": {"client_id": user_id},
                "method": "stop",
            },
        },
        separators=(",", ":"),
    )


def _control_frame(payload: str, window_size: int = 40) -> bytes:
    """One client multipart part carrying a JSON request."""
    body = payload.encode()
    return (
        f"--{CLIENT_BOUNDARY}\r\n"
        "Content-Type: application/json\r\n"
        f"X-Data-Window-Size: {window_size}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body + b"\r\n"


def _relay_head(
    relay: dict,
    track_id: str,
    request_path: str,
    host: str,
    term_id: str,
) -> str:
    """The HTTP head that opens a relay media session."""
    keep_relay = relay.get("preConnIdleTime")
    if not isinstance(keep_relay, int) or keep_relay <= 0:
        keep_relay = 3600
    cookie = relay.get("elbCookie")
    if not isinstance(cookie, str):
        cookie = ""
    fields = (host, request_path, relay["relayToken"], track_id, term_id, cookie)
    if any("\r" in value or "\n" in value for value in fields):
        raise ValueError("Relay parameters contain control characters")
    cookie_line = f"Cookie: {cookie}\r\n" if cookie else ""
    return (
        f"POST {request_path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "User-Agent: Client=TP-Link_Tapo_Android Android 3.20.753/1.3\r\n"
        "Accept: */*\r\n"
        f"Keep-Relay: {keep_relay}\r\n"
        f"Content-Type: multipart/mixed;boundary={CLIENT_BOUNDARY}\r\n"
        "Content-Length: 9223372036854775807\r\n"
        f"X-token: {relay['relayToken']}\r\n"
        "X-Client-Model: tapo_cloud\r\n"
        f"X-Client-UUID: {term_id}\r\n"
        f"X-Track-Id: {track_id}\r\n"
        "X-Redirect-Times: 0\r\n"
        "X-Pull-Mode: 2\r\n"
        "X-Compete: 1\r\n"
        "X-Version: 2.0\r\n"
        "X-Arrive-Latency: 0\r\n"
        f"{cookie_line}"
        "\r\n"
    )


async def _read_line(reader: asyncio.StreamReader) -> str:
    return (await reader.readuntil(b"\n")).decode("latin-1")


async def _read_status(reader: asyncio.StreamReader) -> int:
    line = (await _read_line(reader)).strip()
    parts = line.split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise ValueError(f"Bad relay status line: {line!r}")
    return int(parts[1])


async def _read_headers(reader: asyncio.StreamReader) -> dict[str, str]:
    headers: dict[str, str] = {}
    while True:
        line = (await _read_line(reader)).rstrip("\r\n")
        if not line:
            return headers
        key, _, value = line.partition(":")
        if key:
            headers[key.strip().lower()] = value.strip()


async def _read_part(reader: asyncio.StreamReader) -> tuple[str, bytes]:
    """Read one device multipart part: boundary, headers, payload."""
    headers, payload = await _read_part_ex(reader)
    return headers.get("content-type", ""), payload


async def _read_part_ex(reader: asyncio.StreamReader) -> tuple[dict[str, str], bytes]:
    """Read one device multipart part and keep all of its headers."""
    while True:
        line = await _read_line(reader)
        if DEVICE_BOUNDARY in line:
            break
    headers = await _read_headers(reader)
    length_text = headers.get("content-length", "")
    if not length_text.isdigit():
        raise ValueError(f"Invalid multipart Content-Length {length_text!r}")
    length = int(length_text)
    if length > MAX_PART_SIZE:
        raise ValueError(f"Oversized multipart Content-Length {length}")
    payload = await reader.readexactly(length) if length else b""
    return headers, payload


def _ack_frame(session_id: str, sequence: int) -> bytes:
    """Acknowledge a playback data window so the camera keeps sending."""
    body = json.dumps(
        {
            "type": "notification",
            "params": {"event_type": "stream_sequence"},
        },
        separators=(",", ":"),
    ).encode()
    return (
        f"--{CLIENT_BOUNDARY}\r\n"
        "Content-Type: application/json\r\n"
        f"X-Data-Received: {sequence}\r\n"
        f"X-Session-Id: {session_id}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body + b"\r\n"


def _should_ack(session_id: str, data_sequence: int, last_acked: int) -> bool:
    """Whether the camera's data window needs an acknowledgement."""
    return bool(session_id) and data_sequence - last_acked >= ACK_WINDOW


def _control_error(payload: bytes) -> int:
    """The device's error code from a JSON control answer, or 0."""
    try:
        message = json.loads(payload.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return 0
    if not isinstance(message, dict) or message.get("type") != "response":
        return 0
    params = message.get("params")
    if not isinstance(params, dict):
        return 0
    code = params.get("error_code", 0)
    return code if isinstance(code, int) else 0


def _is_clip_finished(payload: bytes) -> bool:
    """Whether a control part says the bounded clip is finished."""
    return (
        b"playback_done" in payload
        or b"playfinished" in payload
        or b'"status":"finished"' in payload
        or b'"status": "finished"' in payload
    )


def _is_clip_end(headers: dict[str, str], end_time: int) -> bool:
    """Whether a media part has reached the clip's requested end time."""
    pts_text = headers.get("x-data-pts", "")
    return pts_text.isdigit() and int(pts_text) >= end_time * 1000


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    ssl_context: ssl.SSLContext | None = hass.data[DOMAIN].get("ssl_context")
    known: set[str] = set()

    @callback
    def _sync_entities() -> None:
        new_entities = [
            TapoCloudCamera(coordinator, ssl_context, device_id)
            for device_id, device in (coordinator.data or {}).items()
            if device.is_camera and device_id not in known
        ]
        known.update(entity._device_id for entity in new_entities)
        if new_entities:
            async_add_entities(new_entities)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudCamera(TapoCloudEntity, Camera):
    """Live view of a Tapo camera or doorbell over the cloud relay.

    The relay carries the same MPEG-TS the app receives, so no local address
    or camera password is needed. The stream is served to Home Assistant on
    a local TCP port: each viewer (the HLS worker, or go2rtc for WebRTC)
    connects like to an ordinary camera and can reconnect without touching
    the relay session.
    """

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_translation_key = "live_view"

    def __init__(
        self,
        coordinator: TapoCloudCoordinator,
        ssl_context: ssl.SSLContext | None,
        device_id: str,
    ) -> None:
        # CoordinatorEntity's init does not chain to Camera's, so both
        # bases are initialized explicitly.
        TapoCloudEntity.__init__(self, coordinator, device_id)
        Camera.__init__(self)
        self._attr_unique_id = f"{device_id}_camera"
        self._ssl_context = ssl_context
        self._server: asyncio.AbstractServer | None = None
        self._server_port: int | None = None
        self._viewers: set[asyncio.Queue[bytes | None]] = set()
        self._relay_task: asyncio.Task | None = None
        self._relay_stop_task: asyncio.Task | None = None
        self._relay_lock = asyncio.Lock()
        self._unregister_quality = (
            coordinator.async_register_stream_quality_listener(
                device_id, self._async_restart_relay
            )
        )
        self._unregister_playback = coordinator.async_register_playback_listener(
            device_id, self._async_restart_relay
        )

    @property
    def use_stream_for_stills(self) -> bool:
        """Let Home Assistant pull stills from the live stream.

        During clip playback an extra still viewer would join the same
        relay mid-stream and could trigger a restart that drops the clip.
        """
        return self.coordinator.playback_selection_for(self._device_id) is None

    async def stream_source(self) -> str | None:
        await self._async_ensure_server()
        if self._server_port is None:
            return None
        return f"tcp://127.0.0.1:{self._server_port}"

    async def async_create_stream(self) -> Stream | None:
        await self._async_ensure_server()
        return await super().async_create_stream()

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        self._unregister_quality()
        self._unregister_playback()
        await self._async_stop_relay()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
            self._server_port = None

    async def _async_ensure_server(self) -> None:
        """Start the local media server viewers connect to."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._async_handle_viewer, "127.0.0.1", 0
        )
        self._server_port = self._server.sockets[0].getsockname()[1]
        _LOGGER.debug(
            "Live view server for %s on port %s", self.entity_id, self._server_port
        )

    async def _async_handle_viewer(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Forward relay media to one connected viewer."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(STREAM_QUEUE_SIZE)
        self._viewers.add(queue)
        self._cancel_relay_stop()
        await self._async_ensure_relay()
        _LOGGER.debug("Live view viewer connected for %s", self.entity_id)
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, OSError, asyncio.QueueShutDown):
            pass
        finally:
            self._viewers.discard(queue)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            _LOGGER.debug("Live view viewer disconnected for %s", self.entity_id)
            if not self._viewers:
                self._schedule_relay_stop()

    def _broadcast(self, payload: bytes) -> None:
        for queue in list(self._viewers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # A viewer that cannot keep up must not stall the relay.
                _LOGGER.debug(
                    "Dropping a slow live view viewer for %s", self.entity_id
                )
                queue.shutdown()

    def _end_viewers(self) -> None:
        for queue in list(self._viewers):
            queue.shutdown()

    def _schedule_relay_stop(self) -> None:
        self._cancel_relay_stop()
        self._relay_stop_task = asyncio.get_running_loop().create_task(
            self._async_delayed_stop()
        )

    async def _async_delayed_stop(self) -> None:
        await asyncio.sleep(RELAY_STOP_GRACE)
        if not self._viewers:
            await self._async_stop_relay_task()

    def _cancel_relay_stop(self) -> None:
        if self._relay_stop_task is not None:
            self._relay_stop_task.cancel()
            self._relay_stop_task = None

    async def _async_stop_relay_task(self) -> None:
        if self._relay_task is not None:
            self._relay_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._relay_task
            self._relay_task = None

    async def _async_stop_relay(self) -> None:
        self._cancel_relay_stop()
        await self._async_stop_relay_task()

    async def _async_ensure_relay(self) -> None:
        async with self._relay_lock:
            await self._async_ensure_relay_locked()

    async def _async_ensure_relay_locked(self) -> None:
        if self._relay_task is not None and not self._relay_task.done():
            return
        self._relay_task = asyncio.get_running_loop().create_task(
            self._async_relay()
        )

    async def _async_restart_relay(self) -> None:
        """Apply a new stream quality or clip by restarting the relay session."""
        async with self._relay_lock:
            await self._async_stop_relay_task()
            if self._viewers:
                self._relay_task = asyncio.get_running_loop().create_task(
                    self._async_relay()
                )

    def _clear_playback_selection(
        self, playback: PlaybackSelection | None
    ) -> None:
        """Drop this session's clip selection, but never someone else's."""
        if (
            playback is not None
            and self.coordinator.playback_selection.get(self._device_id) is playback
        ):
            self.coordinator.playback_selection.pop(self._device_id, None)

    async def _async_relay(self) -> None:
        """Send relay media to the viewers until the session ends."""
        try:
            async for payload in self._async_media_parts():
                self._broadcast(payload)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - a stream failure is not fatal
            _LOGGER.info(
                "%s for %s ended: %s: %s",
                "Playback" if self.coordinator.playback_selection_for(self._device_id) else "Live view",
                self.entity_id,
                type(err).__name__,
                err,
            )
        else:
            _LOGGER.debug(
                "%s for %s ended",
                "Playback" if self.coordinator.playback_selection_for(self._device_id) else "Live view",
                self.entity_id,
            )
        finally:
            # A restarted session has fresh timestamps, so viewers are
            # ended and reconnect to the new one instead of mixing both.
            self._end_viewers()

    async def _async_media_parts(self) -> AsyncIterator[bytes]:
        """Yield MPEG-TS parts from one relay session (live or playback)."""
        device = self.device
        if device is None or self._ssl_context is None:
            return
        term_id = self.coordinator.entry.data[CONF_TERM_ID]
        playback = self.coordinator.playback_selection_for(self._device_id)
        if playback is not None:
            user_id = playback.user_id or 1
            if playback.user_id is None:
                user_id = await self.coordinator.async_playback_user_id(
                    self._device_id
                ) or 1
            track_id = f"playback-{device.device_id}-{playback.start_time}"
            relay = await self.coordinator.bridge.async_request_relay(
                device.device_id,
                device.device_type or "SMART.IPCAMERA",
                track_id,
                stream_type=RELAY_STREAM_TYPE_PLAYBACK,
            )
            control_payload = _playback_request(
                user_id,
                f"{term_id}-{playback.start_time}",
                playback.start_time,
                playback.end_time,
            )
            control_window = 50
        else:
            user_id = None
            track_id = f"preview-{device.device_id}"
            relay = await self.coordinator.bridge.async_request_relay(
                device.device_id,
                device.device_type or "SMART.IPCAMERA",
                track_id,
            )
            control_payload = _preview_request(
                self.coordinator.stream_quality_for(device.device_id)
            )
            control_window = 40
        url = urlparse(relay["relayUrl"])
        host = url.netloc
        request_path = f"{url.path}?{url.query}&retryTime=0"
        reader, writer = await asyncio.open_connection(
            relay.get("relayIp") or host,
            443,
            ssl=self._ssl_context,
            server_hostname=host,
            limit=READ_LIMIT,
        )
        _LOGGER.debug(
            "%s connected for %s (%s track %s)",
            "Playback" if playback else "Live view",
            self.entity_id,
            host,
            track_id,
        )
        first_part = True
        session_id = ""
        data_sequence = 0
        last_acked = 0
        try:
            writer.write(
                _relay_head(relay, track_id, request_path, host, term_id).encode()
            )
            writer.write(_control_frame(control_payload, control_window))
            await writer.drain()
            status = await _read_status(reader)
            await _read_headers(reader)
            if status != 200:
                _LOGGER.warning(
                    "Cloud relay answered HTTP %s for %s", status, self.entity_id
                )
                return
            while True:
                headers, payload = await asyncio.wait_for(
                    _read_part_ex(reader), IDLE_TIMEOUT
                )
                content_type = headers.get("content-type", "")
                if "video/mp2t" in content_type:
                    if first_part:
                        first_part = False
                        _LOGGER.debug(
                            "%s first media part for %s: %s bytes",
                            "Playback" if playback else "Live view",
                            self.entity_id,
                            len(payload),
                        )
                    if playback:
                        session_id = headers.get("x-session-id", session_id)
                        sequence_text = headers.get("x-data-sequence", "")
                        if sequence_text.isdigit():
                            data_sequence = int(sequence_text)
                        if _should_ack(session_id, data_sequence, last_acked):
                            writer.write(_ack_frame(session_id, data_sequence))
                            await writer.drain()
                            last_acked = data_sequence
                    yield payload
                    if playback and _is_clip_end(headers, playback.end_time):
                        return
                elif "application/json" in content_type:
                    code = _control_error(payload)
                    if code:
                        _LOGGER.warning(
                            "Camera refused %s for %s (error code %s)",
                            "playback" if playback else "live view",
                            self.entity_id,
                            code,
                        )
                        return
                    if playback and _is_clip_finished(payload):
                        return
        except (TimeoutError, asyncio.IncompleteReadError, OSError) as err:
            _LOGGER.info(
                "%s stream ended for %s: %s",
                "Playback" if playback else "Live view",
                self.entity_id,
                err,
            )
        finally:
            if playback and user_id is not None:
                with contextlib.suppress(Exception):
                    writer.write(_control_frame(_playback_stop_request(user_id, 2), 50))
                    await writer.drain()
                self._clear_playback_selection(playback)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
