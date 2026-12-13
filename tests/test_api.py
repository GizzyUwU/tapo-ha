"""Tests for the TP-Link cloud client (Tapo #1)."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import (
    TPLinkAuthError,
    TPLinkCloud,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkMFARequiredError,
    _decode_alias,
    _envelope_error,
)


def _cloud(cloud_type: str = "tapo") -> TPLinkCloud:
    return TPLinkCloud(MagicMock(), MagicMock(), cloud_type, "term")


def _bridge() -> TPLinkCloudBridge:
    bridge = TPLinkCloudBridge(MagicMock(), MagicMock(), "user", "pass", "term")
    bridge.kasa.token = "kasa-token"
    bridge.tapo.token = "tapo-token"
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
