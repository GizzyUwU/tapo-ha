"""Tests for the Tapo event clip service helpers."""
from __future__ import annotations

import time

from custom_components.tapo_cloud.coordinator import PlaybackClip
from custom_components.tapo_cloud.services import (
    DOWNLOAD_RECENT_CLIPS_SCHEMA,
    SAVE_EVENT_CLIP_SCHEMA,
    _finished_clips,
    _new_clips,
    _parse_timestamp,
    _select_clip,
)


def test_timestamp_accepts_iso_seconds_and_milliseconds() -> None:
    assert _parse_timestamp("2026-12-16T14:00:00+00:00") == 1797429600
    assert _parse_timestamp("1797401337") == 1797401337
    assert _parse_timestamp("1797401337000") == 1797401337


def test_save_clip_schema_supplies_safe_defaults() -> None:
    data = SAVE_EVENT_CLIP_SCHEMA({"timestamp": "1797401337"})
    assert data["before"] == 5
    assert data["after"] == 15
    assert data["wait"] == 30
    assert data["include_past"] is False
    recent = DOWNLOAD_RECENT_CLIPS_SCHEMA({})
    assert recent["lookback"] == 900
    assert recent["include_past"] is False


def test_only_finished_recordings_are_downloaded() -> None:
    now = int(time.time())
    done = PlaybackClip(now - 30, now - 5)
    writing = PlaybackClip(now - 4, now + 20)
    assert _finished_clips([done, writing]) == [done]


def test_past_recordings_are_skipped_without_the_flag() -> None:
    now = int(time.time())
    old = PlaybackClip(now - 600, now - 500)
    fresh = PlaybackClip(now - 30, now - 5)
    assert _new_clips([old, fresh], started=now - 60, include_past=False) == [fresh]
    assert _new_clips([old, fresh], started=now - 60, include_past=True) == [
        old,
        fresh,
    ]


def test_clip_selection_prefers_the_containing_shortest_clip() -> None:
    clips = [
        PlaybackClip(100, 300),
        PlaybackClip(140, 200),
        PlaybackClip(210, 260),
    ]
    assert _select_clip(clips, 150) == clips[1]


def test_clip_selection_falls_back_to_nearest_clip() -> None:
    clips = [PlaybackClip(100, 160), PlaybackClip(210, 260)]
    assert _select_clip(clips, 205) == clips[1]
