"""Tests for the bounded SD-card clip downloader (Tapo #1)."""
from __future__ import annotations

import json

from custom_components.tapo_cloud.clip import (
    _control_message,
    _download_request,
    _download_stop_request,
)


def test_download_request_is_bounded_and_not_realtime() -> None:
    request = json.loads(_download_request(1, "player", 1797293633, 1797293653))

    download = request["params"]["download"]
    assert request["params"]["method"] == "get"
    assert download["client_id"] == 1
    assert download["player_id"] == "player"
    assert download["start_time"] == "1797293633"
    assert download["end_time"] == "1797293653"
    assert download["media_type"] == 0
    assert "playback" not in request["params"]


def test_download_stop_request_releases_the_slot() -> None:
    request = json.loads(_download_stop_request(1, 2))

    assert request["params"]["method"] == "stop"
    assert request["params"]["download"]["client_id"] == 1
    assert request["seq"] == 2


def test_control_message_reads_the_session_id() -> None:
    assert _control_message(
        b'{"type":"response","params":{"error_code":0,"session_id":"2"}}'
    ) == {"error_code": 0, "session_id": "2"}
    assert _control_message(b"not json") == {}
