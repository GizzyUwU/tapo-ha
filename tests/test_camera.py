"""Tests for the relay camera helpers (Tapo #1)."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.tapo_cloud.camera import (
    ACK_WINDOW,
    CLIENT_BOUNDARY,
    TapoCloudCamera,
    _ack_frame,
    _control_error,
    _control_frame,
    _is_clip_end,
    _is_clip_finished,
    _playback_request,
    _playback_stop_request,
    _preview_request,
    _read_part,
    _read_part_ex,
    _relay_head,
    _should_ack,
)
from custom_components.tapo_cloud.coordinator import PlaybackSelection

RELAY = {
    "relayUrl": "https://relay.example/rs?blob",
    "relayToken": "token=x;tokenType=cipcAuthToken",
}


def test_control_frame_is_a_client_multipart_part() -> None:
    payload = '{"type":"request"}'
    frame = _control_frame(payload)

    assert frame.startswith(f"--{CLIENT_BOUNDARY}\r\n".encode())
    assert b"Content-Type: application/json\r\n" in frame
    assert f"Content-Length: {len(payload)}\r\n\r\n".encode() in frame
    assert frame.endswith(payload.encode() + b"\r\n")


def test_relay_head_carries_the_session_token() -> None:
    head = _relay_head(RELAY, "preview-device", "/rs?blob&retryTime=0", "relay.example", "term")

    assert head.startswith("POST /rs?blob&retryTime=0 HTTP/1.1\r\n")
    assert "Host: relay.example\r\n" in head
    assert "X-token: token=x;tokenType=cipcAuthToken\r\n" in head
    assert "X-Track-Id: preview-device\r\n" in head
    assert "Keep-Relay: 3600\r\n" in head
    assert "Cookie:" not in head
    assert head.endswith("\r\n\r\n")


def test_relay_head_uses_the_cloud_session_cookie() -> None:
    relay = {
        **RELAY,
        "elbCookie": "AWSELB=abc",
        "preConnIdleTime": 120,
    }
    head = _relay_head(relay, "preview-device", "/rs", "relay.example", "term")

    assert "Cookie: AWSELB=abc\r\n" in head
    assert "Keep-Relay: 120\r\n" in head


def test_relay_head_rejects_control_characters() -> None:
    with pytest.raises(ValueError):
        _relay_head(RELAY, "preview\r\nInjected: 1", "/rs", "relay.example", "term")


async def test_read_part_parses_a_device_multipart_part() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(
        b"--device-stream-boundary--\r\n"
        b"Content-Type: video/mp2t\r\n"
        b"Content-Length: 4\r\n\r\n"
        b"\x47\x00\x00\x00"
    )
    reader.feed_eof()

    content_type, payload = await _read_part(reader)

    assert content_type == "video/mp2t"
    assert payload == b"\x47\x00\x00\x00"


def test_control_error_reads_device_refusals() -> None:
    assert (
        _control_error(
            b'{"type":"response","params":{"error_code":-52405}}'
        )
        == -52405
    )
    assert _control_error(b'{"type":"response","params":{"error_code":0}}') == 0
    assert _control_error(b"not json") == 0


def test_preview_request_uses_the_selected_resolution() -> None:
    import json

    request = json.loads(_preview_request("VGA"))

    assert request["params"]["preview"]["resolutions"] == ["VGA"]
    assert request["params"]["preview"]["audio"] == ["default"]
    assert request["params"]["method"] == "get"


def test_playback_request_matches_the_app_contract() -> None:
    import json

    request = json.loads(_playback_request(1, "player", 1797293633, 1797293653))

    playback = request["params"]["playback"]
    assert request["params"]["method"] == "get"
    assert playback["client_id"] == 1
    assert playback["player_id"] == "player"
    assert playback["start_time"] == "1797293633"
    assert playback["end_time"] == "1797293653"
    assert playback["scale"] == "1/1"
    assert playback["vod_type"] == 0


def test_playback_stop_request_releases_the_session() -> None:
    import json

    request = json.loads(_playback_stop_request(1, 2))

    assert request["params"]["method"] == "stop"
    assert request["params"]["playback"]["client_id"] == 1
    assert request["seq"] == 2


def test_clip_finished_only_stops_on_a_finished_status() -> None:
    assert _is_clip_finished(b'{"type":"notification","params":{"event_type":"stream_status","status":"finished"}}')
    assert not _is_clip_finished(b'{"type":"notification","params":{"event_type":"stream_status","status":"start"}}')
    assert not _is_clip_finished(b'{"type":"response","seq":1,"params":{"error_code":0,"session_id":"2"}}')


def test_clip_end_uses_the_camera_wall_clock_pts() -> None:
    assert _is_clip_end({"x-data-pts": "1797293653000"}, 1797293653)
    assert not _is_clip_end({"x-data-pts": "1797293652999"}, 1797293653)
    assert not _is_clip_end({}, 1797293653)


def test_ack_window_acks_when_the_camera_needs_it() -> None:
    assert _should_ack("123", ACK_WINDOW, 0)
    assert not _should_ack("123", ACK_WINDOW - 1, 0)
    assert not _should_ack("", ACK_WINDOW, 0)
    # After an ack at 24, the next one is due a full window later.
    assert _should_ack("123", 24 + ACK_WINDOW, 24)
    assert not _should_ack("123", 24 + ACK_WINDOW - 1, 24)


def test_clear_playback_selection_only_drops_its_own_clip() -> None:
    from unittest.mock import MagicMock

    old = PlaybackSelection(start_time=1, end_time=2)
    new = PlaybackSelection(start_time=3, end_time=4)
    coordinator = MagicMock()
    coordinator.playback_selection = {"camera": new}
    camera = object.__new__(TapoCloudCamera)
    camera.coordinator = coordinator
    camera._device_id = "camera"

    camera._clear_playback_selection(old)
    assert coordinator.playback_selection == {"camera": new}

    camera._clear_playback_selection(new)
    assert coordinator.playback_selection == {}


def test_still_stream_is_disabled_during_playback() -> None:
    from unittest.mock import MagicMock

    coordinator = MagicMock()
    camera = object.__new__(TapoCloudCamera)
    camera.coordinator = coordinator
    camera._device_id = "camera"

    coordinator.playback_selection_for.return_value = None
    assert camera.use_stream_for_stills is True

    coordinator.playback_selection_for.return_value = PlaybackSelection(
        start_time=1, end_time=2
    )
    assert camera.use_stream_for_stills is False


def test_control_frame_uses_the_requested_window_size() -> None:
    frame = _control_frame("{}", 50)

    assert b"X-Data-Window-Size: 50" in frame
    assert b"X-Data-Window-Size: 40" not in frame


def test_ack_frame_acknowledges_the_data_window() -> None:
    frame = _ack_frame("123", 25)

    assert b"X-Data-Received: 25" in frame
    assert b"X-Session-Id: 123" in frame
    assert b'"event_type":"stream_sequence"' in frame


async def test_read_part_ex_keeps_part_headers() -> None:
    import asyncio

    reader = asyncio.StreamReader()
    reader.feed_data(
        b"--device-stream-boundary--\r\n"
        b"Content-Type: video/mp2t\r\n"
        b"X-Data-Sequence: 7\r\n"
        b"X-Session-Id: 42\r\n"
        b"Content-Length: 4\r\n\r\n"
        b"\x47\x00\x00\x00"
    )
    reader.feed_eof()

    headers, payload = await _read_part_ex(reader)

    assert headers["x-data-sequence"] == "7"
    assert headers["x-session-id"] == "42"
    assert payload == b"\x47\x00\x00\x00"
