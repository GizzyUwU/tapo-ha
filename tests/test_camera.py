"""Tests for the relay camera helpers (Tapo #1)."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.tapo_cloud.camera import (
    CLIENT_BOUNDARY,
    _control_error,
    _control_frame,
    _preview_request,
    _read_part,
    _relay_head,
)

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
