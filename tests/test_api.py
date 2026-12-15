"""Tests for the TP-Link cloud client (Tapo #1)."""
from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import (
    TPLinkAuthError,
    TPLinkCloud,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkMFARequiredError,
    TPLinkTokenExpiredError,
    _decode_alias,
    _envelope_error,
    _parse_detection_times,
    _parse_playback_clips,
    _parse_video_dates,
)


def _cloud(cloud_type: str = "tapo") -> TPLinkCloud:
    return TPLinkCloud(MagicMock(), MagicMock(), cloud_type, "term")


def _bridge() -> TPLinkCloudBridge:
    bridge = TPLinkCloudBridge(MagicMock(), MagicMock(), "user", "pass", "term")
    bridge.kasa.token = "kasa-token"
    bridge.tapo.token = "tapo-token"
    bridge.async_tapo_things = AsyncMock(return_value={})
    return bridge


def test_envelope_error_reads_inner_error_as_int_or_string() -> None:
    assert _envelope_error(
        {"error_code": 0, "result": {"errorCode": "-20677", "errorMsg": "code needed"}}
    ) == (-20677, "code needed")
    assert _envelope_error(
        {"error_code": 0, "result": {"errorCode": -20601, "errorMsg": "bad password"}}
    ) == (-20601, "bad password")
    assert _envelope_error({"error_code": 0, "result": {"token": "t"}}) == (0, None)
    assert _envelope_error(
        {"error_code": -20651, "msg": "token expired", "result": {}}
    ) == (-20651, "token expired")


def test_login_inner_mfa_error_is_not_swallowed() -> None:
    """error_code 0 with an inner -20677 must still ask for the code."""
    cloud = _cloud("tapo")
    with pytest.raises(TPLinkMFARequiredError):
        cloud._handle_login_result(
            {
                "error_code": 0,
                "result": {"errorCode": "-20677", "errorMsg": "verify"},
            }
        )
    assert cloud.token is None


def test_login_inner_auth_error_is_reported() -> None:
    cloud = _cloud("tapo")
    with pytest.raises(TPLinkAuthError) as err:
        cloud._handle_login_result(
            {
                "error_code": 0,
                "result": {"errorCode": "-20601", "errorMsg": "wrong password"},
            }
        )
    assert err.value.error_code == -20601
    assert "code -20601" in str(err.value)


def test_login_without_a_token_fails_loudly() -> None:
    """No token used to mean every later call was rejected as -20104."""
    cloud = _cloud("tapo")
    with pytest.raises(TPLinkCloudError, match="returned no auth token"):
        cloud._handle_login_result({"error_code": 0, "result": {}})


def test_happy_login_stores_tokens() -> None:
    cloud = _cloud("tapo")
    cloud._handle_login_result(
        {"error_code": 0, "result": {"token": "t", "refreshToken": "r"}}
    )
    assert (cloud.token, cloud.refresh_token) == ("t", "r")


def test_encoded_alias_is_decoded_only_for_tapo_names() -> None:
    assert _decode_alias("RnJvbnQgRG9vciBMb2Nr") == "Front Door Lock"
    assert _decode_alias("TD21") == "TD21"
    assert _decode_alias("Office Lamp") == "Office Lamp"
    assert _decode_alias("") == ""


async def test_merged_list_prefers_tapo_entry_for_tapo_device() -> None:
    bridge = _bridge()
    bridge.kasa.async_get_device_list = AsyncMock(
        return_value=[
            {
                "deviceId": "doorbell",
                "deviceType": "SMART.TAPODOORBELL",
                "alias": "RnJvbnQgRG9vciBEb29yYmVsbA==",
                "deviceModel": "TD21",
                "appServerUrl": "https://kasa.example",
                "status": 0,
            },
            {
                "deviceId": "plug",
                "deviceType": "IOT.SMARTPLUGSWITCH",
                "alias": "Desk Plug",
                "deviceModel": "HS103",
                "appServerUrl": "https://kasa.example",
                "status": 1,
            },
        ]
    )
    bridge.tapo.async_get_device_list = AsyncMock(
        return_value=[
            {
                "deviceId": "doorbell",
                "deviceType": "SMART.TAPODOORBELL",
                "alias": "RnJvbnQgRG9vciBEb29yYmVsbA==",
                "deviceModel": "TD21",
                "appServerUrl": "https://tapo.example",
                "status": 1,
            }
        ]
    )

    devices = {device["deviceId"]: device for device in await bridge.async_get_devices()}

    assert devices["doorbell"]["cloud_type"] == "tapo"
    assert devices["doorbell"]["appServerUrl"] == "https://tapo.example"
    assert devices["doorbell"]["alias"] == "Front Door Doorbell"
    # A Kasa device keeps the Kasa row and its alias as typed.
    assert devices["plug"]["cloud_type"] == "kasa"
    assert devices["plug"]["alias"] == "Desk Plug"


async def test_kasa_only_tapo_device_is_routed_to_the_tapo_cloud() -> None:
    """A Tapo-typed row the Tapo list omits (e.g. shared) still uses Tapo."""
    bridge = _bridge()
    bridge.kasa.async_get_device_list = AsyncMock(
        return_value=[
            {
                "deviceId": "doorbell",
                "deviceType": "SMART.TAPODOORBELL",
                "alias": "TD21",
                "deviceModel": "TD21",
                "appServerUrl": "https://kasa.example",
                "status": 0,
            }
        ]
    )
    bridge.tapo.async_get_device_list = AsyncMock(return_value=[])

    devices = await bridge.async_get_devices()

    assert devices[0]["cloud_type"] == "tapo"
    assert devices[0]["appServerUrl"] == bridge.tapo.host
    # The Kasa list's status is not this device's reachability: drop it so
    # the coordinator probes instead of skipping the doorbell forever.
    assert "status" not in devices[0]


async def test_tapo_app_server_status_wins_for_shared_device() -> None:
    """Both account clouds say 0; the Tapo app's own view says online."""
    bridge = _bridge()
    row = {
        "deviceId": "doorbell",
        "deviceType": "SMART.TAPODOORBELL",
        "alias": "TD21",
        "deviceModel": "TD21",
        "status": 0,
    }
    bridge.kasa.async_get_device_list = AsyncMock(return_value=[dict(row)])
    bridge.tapo.async_get_device_list = AsyncMock(return_value=[dict(row)])
    bridge.async_tapo_things = AsyncMock(
        return_value={
            "doorbell": {
                "thingName": "doorbell",
                "status": 1,
                "category": "tapodoorbell",
            }
        }
    )

    devices = await bridge.async_get_devices()

    assert devices[0]["status"] == 1
    assert devices[0]["category"] == "tapodoorbell"


async def test_app_server_failure_keeps_cloud_status_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The app-server lookup is optional; the account-cloud status still works."""
    bridge = _bridge()
    bridge.kasa.async_get_device_list = AsyncMock(return_value=[])
    bridge.tapo.async_get_device_list = AsyncMock(
        return_value=[
            {
                "deviceId": "doorbell",
                "deviceType": "SMART.TAPODOORBELL",
                "alias": "TD21",
                "deviceModel": "TD21",
                "status": 0,
            }
        ]
    )
    bridge.async_tapo_things = AsyncMock(
        side_effect=TPLinkCloudError("HTTP 500 from the Tapo app-server")
    )

    with caplog.at_level(logging.DEBUG, logger="custom_components.tapo_cloud.api"):
        first = await bridge.async_get_devices()
        second = await bridge.async_get_devices()

    assert first[0]["status"] == 0
    assert second[0]["status"] == 0
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "app-server" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_repeated_device_list_failure_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _bridge()
    error = TPLinkCloudError("Parameter doesn't exist", error_code=-20104)

    with caplog.at_level(logging.DEBUG, logger="custom_components.tapo_cloud.api"):
        bridge._log_device_list_failure("Tapo", "tapo", error)
        bridge._log_device_list_failure("Tapo", "tapo", error)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Tapo cloud device list failed: Parameter doesn't exist (code -20104)" in (
        warnings[0].getMessage()
    )
    # A different failure is reported again.
    bridge._log_device_list_failure(
        "Tapo", "tapo", TPLinkCloudError("Device is offline", error_code=-1001)
    )
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


async def test_notifications_are_read_from_the_tapo_cloud() -> None:
    cloud = _cloud("tapo")
    cloud._post = AsyncMock(
        return_value={
            "error_code": 0,
            "result": {"notifications": [{"msgId": "a"}], "total": 1},
        }
    )

    result = await cloud.async_get_notifications(index=7)

    assert result["total"] == 1
    host, path, body = cloud._post.await_args.args
    assert host == cloud.host
    assert path == "/api/v2/common/getAppNotificationByPage"
    assert body["index"] == 7
    assert body["direction"] == "asc"
    assert body["appType"] == "TP-Link_Tapo_Android"
    assert "ringEvent" in body["msgTypes"]
    assert "PersonDetected" in body["msgTypes"]


async def test_expired_notification_token_is_reported() -> None:
    cloud = _cloud("tapo")
    cloud._post = AsyncMock(
        return_value={"error_code": -20651, "msg": "token expired"}
    )

    with pytest.raises(TPLinkTokenExpiredError):
        await cloud.async_get_notifications()


async def test_notification_error_is_reported() -> None:
    cloud = _cloud("tapo")
    cloud._post = AsyncMock(
        return_value={"error_code": -20105, "msg": "Parameter has different type"}
    )

    with pytest.raises(TPLinkCloudError, match="Parameter has different type"):
        await cloud.async_get_notifications()


async def test_relay_session_is_requested_from_the_cipc_api() -> None:
    cloud = _cloud("tapo")
    cloud.token = "account-token"
    cloud._cipc_url = "https://cipc.example"
    response = MagicMock()
    response.status = 200
    response.json = AsyncMock(
        return_value={
            "errorCode": 0,
            "result": {
                "relayUrl": "https://relay.example/rs?blob",
                "relayToken": "token=x;tokenType=cipcAuthToken",
            },
        }
    )
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    cloud._session.post = MagicMock(return_value=response)

    relay = await cloud.async_request_relay(
        "device", "SMART.TAPODOORBELL", "preview-device"
    )

    assert relay["relayUrl"] == "https://relay.example/rs?blob"
    request = cloud._session.post.call_args
    assert request.args[0] == "https://cipc.example/v2/relay/request"
    body = json.loads(request.kwargs["data"])
    assert body["deviceId"] == "device"
    assert body["deviceType"] == "SMART.TAPODOORBELL"
    assert body["trackId"] == "preview-device"
    assert body["streamType"] == 0
    # The relay API takes the raw token, unlike the ut|-prefixed app-server.
    assert request.kwargs["headers"]["Authorization"] == "account-token"


async def test_relay_rejection_is_reported() -> None:
    cloud = _cloud("tapo")
    cloud.token = "account-token"
    cloud._cipc_url = "https://cipc.example"
    response = MagicMock()
    response.status = 200
    response.json = AsyncMock(return_value={"errorCode": -1, "result": {}})
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    cloud._session.post = MagicMock(return_value=response)

    with pytest.raises(TPLinkCloudError, match="refused the session"):
        await cloud.async_request_relay("device", "SMART.TAPODOORBELL", "track")


async def test_relay_unauthorized_expires_the_token() -> None:
    cloud = _cloud("tapo")
    cloud.token = "account-token"
    cloud._cipc_url = "https://cipc.example"
    response = MagicMock()
    response.status = 401
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    cloud._session.post = MagicMock(return_value=response)

    with pytest.raises(TPLinkTokenExpiredError):
        await cloud.async_request_relay("device", "SMART.TAPODOORBELL", "track")


async def test_thing_shadows_are_listed() -> None:
    cloud = _cloud("tapo")
    cloud._nbu_get = AsyncMock(
        return_value={
            "shadows": [
                {
                    "thingName": "doorbell",
                    "state": {"reported": {"batteryRemainingPercent": 79}},
                }
            ],
            "failThingList": [],
        }
    )
    shadows = await cloud.async_get_thing_shadows(
        "https://app.example", ["doorbell"]
    )

    assert shadows[0]["state"]["reported"]["batteryRemainingPercent"] == 79
    cloud._nbu_get.assert_awaited_once_with(
        "https://app.example", "/v1/things/shadows", {"thingNames": ["doorbell"]}
    )


def test_parse_playback_clips_reads_search_video_results() -> None:
    response = {
        "result": {
            "responses": [
                {
                    "method": "searchVideoWithUTC",
                    "error_code": 0,
                    "result": {
                        "playback": {
                            "search_video_results": [
                                {
                                    "search_video_results_1": {
                                        "startTime": 1797293633,
                                        "endTime": 1797293653,
                                        "channel": 0,
                                        "video_type": "2",
                                    }
                                },
                                {
                                    "search_video_results_2": {
                                        "startTime": 1797317463,
                                        "endTime": 1797317481,
                                        "channel": 0,
                                        "video_type": "2",
                                    }
                                },
                            ]
                        }
                    },
                }
            ]
        }
    }

    clips = _parse_playback_clips(response)

    assert clips == [
        {
            "start_time": 1797293633,
            "end_time": 1797293653,
            "channel": 0,
            "video_type": "2",
        },
        {
            "start_time": 1797317463,
            "end_time": 1797317481,
            "channel": 0,
            "video_type": "2",
        },
    ]


def test_parse_video_dates_reads_search_results() -> None:
    response = {
        "result": {
            "responses": [
                {
                    "method": "searchDateWithVideo",
                    "result": {
                        "playback": {
                            "search_results": [
                                {"search_results_1": {"date": "20261214"}},
                                {"search_results_2": {"date": "20261215"}},
                            ]
                        }
                    },
                }
            ]
        }
    }

    assert _parse_video_dates(response) == ["20261215", "20261214"]


def test_parse_detection_times_reads_search_detection_list() -> None:
    response = {
        "result": {
            "responses": [
                {
                    "method": "searchDetectionList",
                    "result": {
                        "playback": {
                            "search_detection_list": [
                                {
                                    "start_time": 1797344737,
                                    "end_time": 1797344749,
                                    "alarm_type": 2,
                                    "events_1": 2,
                                }
                            ]
                        }
                    },
                }
            ]
        }
    }

    assert _parse_detection_times(response) == [
        {
            "start_time": 1797344737,
            "end_time": 1797344749,
            "alarm_type": 2,
            "events": 2,
        }
    ]


async def test_search_playback_clips_uses_the_app_server_passthrough() -> None:
    bridge = _bridge()
    bridge.async_tapo_services_sync = AsyncMock(
        return_value=[
            {
                "method": "searchVideoWithUTC",
                "result": {
                    "playback": {
                        "search_video_results": [
                            {
                                "search_video_results_1": {
                                    "startTime": 1,
                                    "endTime": 2,
                                    "channel": 0,
                                    "video_type": "2",
                                }
                            }
                        ]
                    }
                },
            }
        ]
    )

    clips = await bridge.async_search_playback_clips(
        {"deviceId": "abc", "deviceType": "SMART.IPCAMERA"},
        100,
        200,
    )

    assert clips[0]["start_time"] == 1
    requests = bridge.async_tapo_services_sync.await_args.args[1]
    search = requests[0]
    assert search["method"] == "searchVideoWithUTC"
    assert search["params"]["playback"]["search_video_with_utc"]["start_time"] == 100
    assert search["params"]["playback"]["search_video_with_utc"]["end_time"] == 200


async def test_search_dates_with_video_uses_the_app_server_passthrough() -> None:
    bridge = _bridge()
    bridge.async_tapo_services_sync = AsyncMock(
        return_value=[
            {
                "method": "searchDateWithVideo",
                "result": {
                    "playback": {
                        "search_results": [{"search_results_1": {"date": "20261215"}}]
                    }
                },
            }
        ]
    )

    dates = await bridge.async_search_dates_with_video(
        {"deviceId": "abc"}, "20261201", "20261215"
    )

    assert dates == ["20261215"]
