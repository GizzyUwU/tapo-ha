"""Download a bounded Tapo SD-card clip and serve it as an MP4.

Tapo playback over the cloud relay is a forward-only MPEG-TS pipe whose
timestamps do not always decode cleanly through Home Assistant's HLS
worker. For a clip browser the reliable path is the app's bounded
``download`` request, remuxed to MP4 and served with HTTP Range support.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .api import RELAY_STREAM_TYPE_PLAYBACK
from .camera import (
    ACK_WINDOW,
    IDLE_TIMEOUT,
    READ_LIMIT,
    _ack_frame,
    _control_frame,
    _is_clip_end,
    _is_clip_finished,
    _read_headers,
    _read_part_ex,
    _read_status,
    _relay_head,
)
from .const import CONF_TERM_ID, DOMAIN
from .coordinator import TapoCloudCoordinator

_LOGGER = logging.getLogger(__name__)

TOKEN_TTL = 60 * 10
MAX_CLIP_BYTES = 256 << 20
CLIP_CACHE_VERSION = "v4"


def _download_request(
    user_id: int,
    player_id: str,
    start_time: int,
    end_time: int,
    device_id: str = "",
    camera_mac: str = "",
    media_type: int = 0,
    event_type: list[int] | None = None,
    last_pts: str | None = None,
    download_type: str | None = None,
    streams: list[int] | None = None,
) -> str:
    """The app's bounded SD-card clip request.

    This mirrors the Tapo ``GetDownloadParams`` builder: it identifies the
    camera, the clip, and the requested media type. Unlike realtime
    ``playback``, ``download`` sends the clip as fast as the link allows
    and stops at ``end_time``.
    """
    if download_type is None:
        device_md5 = hashlib.md5(device_id.encode()).hexdigest()
        download_type = (
            f"{device_md5}_{media_type}_{start_time}_{end_time}_"
            f"{time.time_ns() // 1000}"
        )
    download: dict[str, Any] = {
        "channels": [0],
        "client_id": user_id,
        "download_type": download_type,
        "end_time": str(end_time),
        "media_type": media_type,
        "player_id": player_id,
        "start_time": str(start_time),
        "streams": streams if streams is not None else [1, 2],
    }
    if device_id:
        download["dev_id"] = device_id
    if camera_mac:
        download["mac"] = camera_mac
    if event_type:
        download["event_type"] = event_type
    if last_pts:
        download["last_pts"] = last_pts
    return json.dumps(
        {
            "type": "request",
            "seq": 1,
            "params": {
                "download": download,
                "method": "get",
            },
        },
        separators=(",", ":"),
    )


def _download_stop_request(user_id: int, seq: int) -> str:
    """Release the camera's bounded clip-download slot."""
    return json.dumps(
        {
            "type": "request",
            "seq": seq,
            "params": {
                "download": {"client_id": user_id},
                "method": "stop",
            },
        },
        separators=(",", ":"),
    )


def _control_message(payload: bytes) -> dict[str, Any]:
    """Parse a JSON control part, or return an empty mapping."""
    try:
        message = json.loads(payload.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(message, dict):
        return {}
    params = message.get("params")
    return params if isinstance(params, dict) else {}


def _aes_cbc_decrypt(payload: bytes, key: bytes, iv: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import (
        Cipher,
        algorithms,
        modes,
    )

    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(payload) + decryptor.finalize()


def _decrypt_part(
    payload: bytes, media_key: dict[str, str], headers: dict[str, str]
) -> bytes:
    """Decrypt one relay media part using Tapo's media key variant."""
    nonce_hex = headers.get("x-nonce")
    data_hmac = headers.get("x-data-hmac")
    if nonce_hex and data_hmac:
        nonce = bytes.fromhex(nonce_hex)
        hmac_key = bytes.fromhex(media_key["hkdf_hmac_key"])
        digest = hmac.new(hmac_key, payload, hashlib.sha256).digest()
        if hmac.compare_digest(base64.b64encode(digest).decode(), data_hmac) is False:
            raise ValueError("Tapo media HMAC mismatch")
        key = bytes.fromhex(media_key["hkdf_aes_key"])
        data = _aes_cbc_decrypt(payload, key, nonce)
        # HKDF media parts are block-aligned and not PKCS#7 padded.
        return data[: len(payload)]
    key = bytes.fromhex(media_key["aes_key"])
    iv_hex = media_key.get("aes_iv") or "0" * 32
    iv = bytes.fromhex(iv_hex) or b"\x00" * 16
    data = _aes_cbc_decrypt(payload, key, iv)
    if data:
        padding = data[-1]
        if 1 <= padding <= 16 and data.endswith(bytes([padding]) * padding):
            data = data[:-padding]
    return data


class ClipStore:
    """Short-lived clip tokens, download locks and generated MP4 files."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._tokens: dict[str, tuple[str, int, int, float]] = {}
        self._locks: dict[tuple[str, int, int], asyncio.Lock] = {}
        self._clip_dir = Path(hass.config.path("media", "tapo_cloud"))

    def issue_token(self, device_id: str, start_time: int, end_time: int) -> str:
        token = secrets.token_urlsafe(24)
        self._tokens[token] = (
            device_id,
            start_time,
            end_time,
            time.monotonic() + TOKEN_TTL,
        )
        return token

    def resolve_token(
        self, token: str | None
    ) -> tuple[str, int, int] | None:
        if not token:
            return None
        item = self._tokens.get(token)
        if item is None:
            return None
        device_id, start_time, end_time, expires = item
        if time.monotonic() >= expires:
            self._tokens.pop(token, None)
            return None
        return device_id, start_time, end_time

    def clip_path(self, device_id: str, start_time: int, end_time: int) -> Path:
        self._clip_dir.mkdir(parents=True, exist_ok=True)
        return self._clip_dir / (
            f"{device_id}-{start_time}-{end_time}-{CLIP_CACHE_VERSION}.mp4"
        )

    def lock_for(
        self, device_id: str, start_time: int, end_time: int
    ) -> asyncio.Lock:
        key = (device_id, start_time, end_time)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]


async def _async_fetch_clip_ts(
    coordinator: TapoCloudCoordinator,
    device_id: str,
    start_time: int,
    end_time: int,
) -> bytes:
    """Fetch one bounded clip from the cloud relay as MPEG-TS bytes."""
    device = (coordinator.data or {}).get(device_id)
    if device is None:
        raise ValueError("Tapo device is not available")
    ssl_context = coordinator.hass.data[DOMAIN].get("ssl_context")
    if ssl_context is None:
        raise ValueError("Tapo TLS context is not available")
    user_id = await coordinator.async_playback_user_id(device_id) or 1
    media_key = await coordinator.bridge.async_get_media_key(device.info)
    term_id = coordinator.entry.data[CONF_TERM_ID]
    player_id = f"{term_id}-{start_time}-{end_time}"
    camera_mac = device.info.get("deviceMac") or ""
    track_id = f"clip-{device_id}-{start_time}-{end_time}"
    relay = await coordinator.bridge.async_request_relay(
        device_id,
        device.device_type or "SMART.IPCAMERA",
        track_id,
        stream_type=RELAY_STREAM_TYPE_PLAYBACK,
    )
    url = urlparse(relay["relayUrl"])
    host = url.netloc
    request_path = f"{url.path}?{url.query}&retryTime=0"
    reader, writer = await asyncio.open_connection(
        relay.get("relayIp") or host,
        443,
        ssl=ssl_context,
        server_hostname=host,
        limit=READ_LIMIT,
    )
    _LOGGER.debug(
        "Clip download connected for %s (%s %s-%s)",
        device_id,
        host,
        start_time,
        end_time,
    )
    chunks: list[bytes] = []
    total = 0
    session_id = ""
    last_acked = 0
    part_count = 0
    encrypted_parts = 0
    try:
        writer.write(
            _relay_head(relay, track_id, request_path, host, term_id).encode()
        )
        writer.write(
            _control_frame(
                _download_request(
                    user_id,
                    player_id,
                    start_time,
                    end_time,
                    device_id=device_id,
                    camera_mac=camera_mac,
                ),
                50,
            )
        )
        await writer.drain()
        status = await _read_status(reader)
        response_headers = await _read_headers(reader)
        _LOGGER.debug("Clip relay response headers: %s", response_headers)
        if status != 200:
            raise ValueError(f"Cloud relay answered HTTP {status}")
        deadline = time.monotonic() + max(1, end_time - start_time) + 5
        while True:
            if time.monotonic() >= deadline:
                break
            headers, payload = await asyncio.wait_for(
                _read_part_ex(reader), IDLE_TIMEOUT
            )
            content_type = headers.get("content-type", "")
            if "video/mp2t" in content_type:
                part_count += 1
                if part_count <= 5:
                    _LOGGER.debug("Clip video part headers: %s", headers)
                if (
                    headers.get("x-if-encrypt") == "1"
                    or headers.get("x-nonce")
                    or headers.get("x-data-hmac")
                ):
                    encrypted_parts += 1
                    if media_key:
                        payload = _decrypt_part(payload, media_key, headers)
                if payload:
                    chunks.append(payload)
                    total += len(payload)
                    if total > MAX_CLIP_BYTES:
                        raise ValueError("Tapo clip exceeded the size limit")
                sequence_text = headers.get("x-data-sequence", "")
                if sequence_text.isdigit():
                    sequence = int(sequence_text)
                    if session_id and sequence - last_acked >= ACK_WINDOW:
                        writer.write(_ack_frame(session_id, sequence))
                        await writer.drain()
                        last_acked = sequence
                if _is_clip_end(headers, end_time):
                    break
            elif "application/json" in content_type:
                if part_count <= 5:
                    _LOGGER.debug("Clip json part: %s", payload[:500])
                message = _control_message(payload)
                session_id = message.get("session_id") or session_id
                if _is_clip_finished(payload):
                    break
    finally:
        with contextlib.suppress(Exception):
            writer.write(
                _control_frame(_download_stop_request(user_id, 2), 50)
            )
            await writer.drain()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    _LOGGER.debug(
        "Clip download finished for %s %s-%s: %s parts, %s encrypted, %s bytes",
        device_id,
        start_time,
        end_time,
        part_count,
        encrypted_parts,
        total,
    )
    return b"".join(chunks)


_ST_TAPO_PCMA = 0x90  # G.711 A-law, 8 kHz
_ST_TAPO_PCMU = 0x91  # G.711 u-law, 16 kHz
_TS_PACKET = 188


def _extract_g711_audio(ts_bytes: bytes) -> tuple[bytes, str, int]:
    """Extract Tapo's private G.711 audio PES stream from an MPEG-TS clip.

    The PMT marks it with a private stream type (0x90 A-law / 0x91 u-law)
    that ffmpeg cannot decode itself. Parse PAT -> PMT -> PES like ontapo's
    TS demuxer; return ``(raw_samples, ffmpeg_format, sample_rate)``.
    """
    pmt_pid = -1
    audio_pid = -1
    audio_type = 0
    raw = bytearray()
    for off in range(0, len(ts_bytes) - _TS_PACKET + 1, _TS_PACKET):
        pkt = ts_bytes[off:off + _TS_PACKET]
        if pkt[0] != 0x47:  # resync to next sync byte
            continue
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        pusi = bool(pkt[1] & 0x40)
        afc = (pkt[3] >> 4) & 3
        if afc in (0, 2):
            continue
        pos = 4 + (1 + pkt[4] if afc == 3 else 0)
        if pos >= _TS_PACKET:
            continue
        payload = pkt[pos:]
        if pid == 0 and pusi and payload and payload[0] == 0:
            q = payload[0] + 1
            sec_len = ((payload[q + 1] & 0x0F) << 8) | payload[q + 2]
            j = q + 8
            while j + 4 <= q + 3 + sec_len - 4:
                if payload[j] or payload[j + 1]:
                    pmt_pid = ((payload[j + 2] & 0x1F) << 8) | payload[j + 3]
                j += 4
        elif pid == pmt_pid and pusi and payload and payload[0] == 0:
            q = payload[0] + 1
            sec_len = ((payload[q + 1] & 0x0F) << 8) | payload[q + 2]
            prog_len = ((payload[q + 10] & 0x0F) << 8) | payload[q + 11]
            j = q + 12 + prog_len
            end = q + 3 + sec_len - 4
            while j + 5 <= end:
                stream_type = payload[j]
                epid = ((payload[j + 1] & 0x1F) << 8) | payload[j + 2]
                es_len = ((payload[j + 3] & 0x0F) << 8) | payload[j + 4]
                if stream_type in (_ST_TAPO_PCMA, _ST_TAPO_PCMU):
                    audio_pid, audio_type = epid, stream_type
                j += 5 + es_len
        elif pid == audio_pid and audio_pid >= 0:
            if pusi:
                if len(payload) < 9 or payload[:3] != b"\x00\x00\x01":
                    continue
                hdr = 9 + payload[8]
                if hdr > len(payload):
                    continue
                raw += payload[hdr:]
            else:
                raw += payload
    if audio_type == _ST_TAPO_PCMU:
        return bytes(raw), "mulaw", 16000
    if audio_type == _ST_TAPO_PCMA:
        return bytes(raw), "alaw", 8000
    return b"", "", 0


def _remux_ts_to_mp4(ts_path: Path, out_path: Path) -> None:
    """Remux Tapo MPEG-TS into a browser-safe MP4.

    The relay download delivers a normal MPEG-TS H.264 stream. Remux it
    directly (copy video) instead of rebuilding NALs heuristically, which
    corrupts the bitstream and produces diagonal/tearing artifacts.

    Audio is G.711 carried as a Tapo private TS stream type that ffmpeg
    cannot decode itself; extract it via PAT/PMT and transcode it to AAC
    alongside the copied video.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("ffmpeg is not available")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ts_bytes = ts_path.read_bytes()
    audio, audio_fmt, audio_rate = _extract_g711_audio(ts_bytes)
    with tempfile.NamedTemporaryFile(suffix=".g711") as a_file:
        if audio:
            a_file.write(audio)
            a_file.flush()
        tail = ["-movflags", "+faststart", "-f", "mp4", str(out_path)]
        result = None
        if audio:
            result = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(ts_path),
                    "-f",
                    audio_fmt,
                    "-ar",
                    str(audio_rate),
                    "-ac",
                    "1",
                    "-i",
                    a_file.name,
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "64k",
                    *tail,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        if result is None or result.returncode != 0:
            # No/unknown audio, or audio mux failed: keep the clean video.
            result = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(ts_path),
                    "-map",
                    "0:v:0",
                    "-an",
                    "-c:v",
                    "copy",
                    *tail,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        if result.returncode != 0:
            out_path.unlink(missing_ok=True)
            raise ValueError(f"ffmpeg failed: {result.stderr[-400:]}")


async def async_get_clip_file(
    store: ClipStore,
    coordinator: TapoCloudCoordinator,
    device_id: str,
    start_time: int,
    end_time: int,
) -> Path:
    """Return a cached MP4 for the clip, downloading it if needed."""
    path = store.clip_path(device_id, start_time, end_time)
    if path.exists():
        return path
    async with store.lock_for(device_id, start_time, end_time):
        if path.exists():
            return path
        ts_path = path.with_suffix(".ts")
        # Reuse cached TS file if it exists
        if ts_path.exists():
            _LOGGER.debug("Reusing cached TS file for %s %s-%s", device_id, start_time, end_time)
        else:
            ts_bytes = await _async_fetch_clip_ts(
                coordinator, device_id, start_time, end_time
            )
            await coordinator.hass.async_add_executor_job(ts_path.write_bytes, ts_bytes)
        await coordinator.hass.async_add_executor_job(
            _remux_ts_to_mp4, ts_path, path
        )
        _LOGGER.debug(
            "Generated clip MP4 for %s %s-%s (%s bytes)",
            device_id,
            start_time,
            end_time,
            path.stat().st_size,
        )
        return path


class TapoClipView(HomeAssistantView):
    """Serve a generated Tapo clip MP4 with HTTP Range support."""

    url = "/api/tapo_cloud/clip/{device_id}/{start_time}/{end_time}"
    name = "api:tapo_cloud:clip"
    requires_auth = False

    async def get(
        self,
        request: web.Request,
        device_id: str,
        start_time: str,
        end_time: str,
    ) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        store: ClipStore | None = hass.data.get(DOMAIN, {}).get("clip_store")
        if store is None:
            raise web.HTTPServiceUnavailable()
        token = store.resolve_token(request.query.get("token"))
        if token != (device_id, int(start_time), int(end_time)):
            raise web.HTTPUnauthorized()
        coordinator = _coordinator_for(hass, device_id)
        if coordinator is None:
            raise web.HTTPNotFound()
        path = await async_get_clip_file(
            store, coordinator, device_id, int(start_time), int(end_time)
        )
        return web.FileResponse(
            path,
            headers={
                "Content-Type": "video/mp4",
                "Accept-Ranges": "bytes",
            },
        )


def _coordinator_for(
    hass: HomeAssistant, device_id: str
) -> TapoCloudCoordinator | None:
    for value in hass.data.get(DOMAIN, {}).values():
        if isinstance(value, TapoCloudCoordinator) and device_id in (
            value.data or {}
        ):
            return value
    return None
