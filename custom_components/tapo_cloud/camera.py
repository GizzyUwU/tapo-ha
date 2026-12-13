"""Camera platform: live view through the Tapo cloud relay."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import ssl
from collections.abc import AsyncIterator
from time import monotonic
from urllib.parse import urlparse

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.stream import Stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_TERM_ID, DOMAIN
from .coordinator import TapoCloudCoordinator
from .entity import TapoCloudEntity

_LOGGER = logging.getLogger(__name__)

CLIENT_BOUNDARY = "--client-stream-boundary--"
DEVICE_BOUNDARY = "--device-stream-boundary--"
# Seconds without a media part before the relay is considered finished.
IDLE_TIMEOUT = 15.0
PIPE_DRAIN_TIMEOUT = 30.0
# Backoff after a relay session ends on its own (battery doorbell, relay).
RECONNECT_DELAYS = (5, 15, 30)
MAX_PART_SIZE = 64 << 20
READ_LIMIT = 1 << 20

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


class _PipeProtocol(asyncio.streams.FlowControlMixin, asyncio.Protocol):
    """Flow-controlled writer for the pipe Home Assistant's stream reads."""


def _control_frame(payload: str) -> bytes:
    """One client multipart part carrying a JSON request."""
    body = payload.encode()
    return (
        f"--{CLIENT_BOUNDARY}\r\n"
        "Content-Type: application/json\r\n"
        "X-Data-Window-Size: 40\r\n"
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
    return headers.get("content-type", ""), payload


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
    or camera password is needed. The stream is written into a pipe that
    Home Assistant's stream component reads, which gives HLS live view and
    stills without a second protocol implementation.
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
        self._read_fd: int | None = None
        self._pipe_transport: asyncio.WriteTransport | None = None
        self._pipe_protocol: asyncio.streams.FlowControlMixin | None = None
        self._relay_task: asyncio.Task | None = None
        self._unregister_quality = (
            coordinator.async_register_stream_quality_listener(
                device_id, self._async_restart_relay
            )
        )

    @property
    def use_stream_for_stills(self) -> bool:
        """Let Home Assistant pull stills from the live stream."""
        return True

    async def stream_source(self) -> str | None:
        await self._async_ensure_relay()
        if self._read_fd is None:
            return None
        return f"pipe:{self._read_fd}"

    async def async_create_stream(self) -> Stream | None:
        await self._async_ensure_relay()
        return await super().async_create_stream()

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        self._unregister_quality()
        await self._async_stop_relay()

    async def _async_restart_relay(self) -> None:
        """Drop the current relay session so the next one uses the new quality."""
        if self._relay_task is None or self._relay_task.done():
            return
        self._relay_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._relay_task
        self._relay_task = None
        await self._async_ensure_relay()

    async def _async_stop_relay(self) -> None:
        if self._relay_task is not None:
            self._relay_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._relay_task
            self._relay_task = None
        if self._pipe_transport is not None:
            self._pipe_transport.close()
            self._pipe_transport = None
            self._pipe_protocol = None
        if self._read_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._read_fd)
            self._read_fd = None

    async def _async_ensure_relay(self) -> None:
        """Start the relay writer, keeping one pipe for the entity's lifetime.

        Home Assistant's stream worker inherits the read end, so the pipe
        must not be replaced while the entity lives: a new fd number would
        leave the worker reading a closed one. A finished relay is simply
        restarted into the same pipe.
        """
        loop = asyncio.get_running_loop()
        if self._read_fd is None:
            read_fd, write_fd = os.pipe()
            os.set_inheritable(read_fd, True)
            transport, protocol = await loop.connect_write_pipe(
                lambda: _PipeProtocol(loop), os.fdopen(write_fd, "wb")
            )
            self._read_fd = read_fd
            self._pipe_transport = transport
            self._pipe_protocol = protocol
        if self._relay_task is not None and not self._relay_task.done():
            return
        writer = asyncio.StreamWriter(
            self._pipe_transport, self._pipe_protocol, None, loop
        )
        _LOGGER.debug(
            "Starting live view relay for %s (pipe fd %s)", self.entity_id, self._read_fd
        )
        self._relay_task = loop.create_task(self._async_relay(writer))

    async def _async_relay(self, writer: asyncio.StreamWriter) -> None:
        """Write relay media into the pipe, reconnecting a few times.

        The doorbell is battery powered and the relay session can end on
        its own. A short backoff keeps a transient end from leaving the
        stream stuck on its last frame, without reconnecting forever.
        """
        retries = 0
        while True:
            started = monotonic()
            try:
                async for payload in self._async_media_parts():
                    writer.write(payload)
                    # A consumer that stopped reading must not wedge the
                    # relay forever; a live stream drains continuously.
                    await asyncio.wait_for(writer.drain(), PIPE_DRAIN_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - a stream failure is not fatal
                _LOGGER.info(
                    "Live view for %s ended: %s: %s",
                    self.entity_id,
                    type(err).__name__,
                    err,
                )
            else:
                _LOGGER.debug("Live view for %s ended", self.entity_id)
            if monotonic() - started >= 60:
                retries = 0
            if retries >= len(RECONNECT_DELAYS):
                return
            delay = RECONNECT_DELAYS[retries]
            retries += 1
            _LOGGER.debug(
                "Restarting live view for %s in %ss", self.entity_id, delay
            )
            await asyncio.sleep(delay)

    async def _async_media_parts(self) -> AsyncIterator[bytes]:
        """Yield MPEG-TS parts from one relay live-view session."""
        device = self.device
        if device is None or self._ssl_context is None:
            return
        track_id = f"preview-{device.device_id}"
        relay = await self.coordinator.bridge.async_request_relay(
            device.device_id,
            device.device_type or "SMART.IPCAMERA",
            track_id,
        )
        url = urlparse(relay["relayUrl"])
        host = url.netloc
        request_path = f"{url.path}?{url.query}&retryTime=0"
        term_id = self.coordinator.entry.data[CONF_TERM_ID]
        reader, writer = await asyncio.open_connection(
            relay.get("relayIp") or host,
            443,
            ssl=self._ssl_context,
            server_hostname=host,
            limit=READ_LIMIT,
        )
        _LOGGER.debug(
            "Live view connected for %s (%s track %s)",
            self.entity_id,
            host,
            track_id,
        )
        first_part = True
        try:
            writer.write(
                _relay_head(relay, track_id, request_path, host, term_id).encode()
            )
            writer.write(
                _control_frame(
                    _preview_request(
                        self.coordinator.stream_quality_for(device.device_id)
                    )
                )
            )
            await writer.drain()
            status = await _read_status(reader)
            await _read_headers(reader)
            if status != 200:
                _LOGGER.warning(
                    "Cloud relay answered HTTP %s for %s", status, self.entity_id
                )
                return
            while True:
                content_type, payload = await asyncio.wait_for(
                    _read_part(reader), IDLE_TIMEOUT
                )
                if "video/mp2t" in content_type:
                    if first_part:
                        first_part = False
                        _LOGGER.debug(
                            "Live view first media part for %s: %s bytes",
                            self.entity_id,
                            len(payload),
                        )
                    yield payload
                elif "application/json" in content_type:
                    code = _control_error(payload)
                    if code:
                        _LOGGER.warning(
                            "Camera refused live view for %s (error code %s)",
                            self.entity_id,
                            code,
                        )
                        return
        except (TimeoutError, asyncio.IncompleteReadError, OSError) as err:
            _LOGGER.info("Live view stream ended for %s: %s", self.entity_id, err)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
