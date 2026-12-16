"""Async client for the TP-Link cloud V2 API (Kasa and Tapo clouds).

TP-Link runs two parallel cloud services for the same account:

  Kasa: https://n-wap.tplinkcloud.com     (appType Kasa_Android_Mix)
  Tapo: https://n-wap.i.tplinkcloud.com   (appType TP-Link_Tapo_Android)

Both use the same V2 protocol: every request is signed with HMAC-SHA1
using an app-level AccessKey/SecretKey pair, and device commands are
relayed to the device over its own cloud connection ("passthrough").

Because commands travel device->cloud, control keeps working even when
the device's local API is unreachable — e.g. after a firmware update
switched the device to the (still unsupported) TPAP local protocol.

The Tapo app also keeps device presence on its own app-server (the
"NBU" service), which is the source of truth for shared cameras and
doorbells: the account cloud can list them as offline while the app
shows them online. That service is resolved per account and uses a
bearer token instead of HMAC signing.

Protocol details derived from the GPL-3.0 project
https://github.com/piekstra/tplink-cloud-api
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import ssl
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

KASA_HOST = "https://n-wap.tplinkcloud.com"
TAPO_HOST = "https://n-wap.i.tplinkcloud.com"

KASA_APP_TYPE = "Kasa_Android_Mix"
TAPO_APP_TYPE = "TP-Link_Tapo_Android"
APP_VER = "3.4.451"

# App-level signing keys from the official Android apps. These identify
# the client application, not the user account.
KASA_ACCESS_KEY = "e37525375f8845999bcc56d5e6faa76d"
KASA_SECRET_KEY = "314bc6700b3140ca80bc655e527cb062"
TAPO_ACCESS_KEY = "4d11b6b9d5ea4d19a829adbb9714b057"
TAPO_SECRET_KEY = "6ed7d97f3e73467f8a5bab90b577ba4c"

# Both official apps sign with this fixed timestamp.
SIGNING_TIMESTAMP = "9999999999"

PATH_ACCOUNT_STATUS = "/api/v2/account/getAccountStatusAndUrl"
PATH_LOGIN = "/api/v2/account/login"
PATH_REFRESH = "/api/v2/account/refreshToken"
PATH_MFA_LOGIN = "/api/v2/account/checkMFACodeAndLogin"
PATH_TAPO_PASSTHROUGH = "/api/v2/common/passthrough"
PATH_APP_SERVICE_URL = "/api/v2/common/getAppServiceUrl"
PATH_APP_NOTIFICATIONS = "/api/v2/common/getAppNotificationByPage"
PATH_THING_SHADOWS = "/v1/things/shadows"
PATH_SERVICES_SYNC = "/v1/things/{device_id}/services-sync"

# The Tapo app reads device presence from its own app-server (the "NBU"
# service), not from the legacy account cloud: a shared camera/doorbell can
# be listed there with status 0 while the app shows it online. This service
# is resolved per account and uses a different auth style (see
# _async_nbu_get). Decoded from the Tapo Android app.
NBU_SERVICE_ID = "nbu.iot-app-server.app-v2"
NBU_APP_VER = "3.20.753"
# The app's camera services-sync calls advertise the current Tapo client.
NBU_SERVICES_APP_VER = "3.23.114"
NBU_PAGE_SIZE = 20
NBU_MAX_PAGES = 50

# Cloud relay (CIPC) that carries the camera live stream. The app asks this
# service for a relay session and then pulls MPEG-TS from the relay; no LAN
# address or camera password is involved.
CIPC_SERVICE_ID = "cipc.api"
RELAY_STREAM_TYPE_PREVIEW = 0
RELAY_STREAM_TYPE_PLAYBACK = 1
RELAY_RESOLUTION_HD = "HD"

# The Tapo app surfaces camera and doorbell detections (motion, person,
# ring) as app notifications; the device event log itself is empty for
# shared cameras and doorbells. This history is the cloud-side event
# source. Message types are the app's own names, decoded from the Tapo
# Android app; unknown ones are simply never returned.
NOTIFICATION_PAGE_SIZE = 50
NOTIFICATION_MSG_TYPES = [
    "Motion",
    "PersonDetected",
    "PersonEnhanced",
    "Audio",
    "BabyCry",
    "PetDetected",
    "VehicleDetected",
    "deliverPackageDetected",
    "pickUpPackageDetected",
    "antiTheft",
    "ringEvent",
    "missRingEvent",
    "tapoCameraAreaIntrusionDetection",
    "tapoCameraLinecrossingDetection",
    "tapoCameraCameraTampering",
    "tapoGlassBreakingDetected",
    "CameraLowBattery",
    "BatteryEmpty",
    "tapoDeviceLowBattery",
    "smartTapoDeviceActivity",
    "tapoHubTriggered",
    "tapoSmartButtonTriggered",
    "other",
]

ERR_MFA_REQUIRED = -20677
ERR_TOKEN_EXPIRED = -20651
ERR_REFRESH_TOKEN_EXPIRED = -20655
ERR_WRONG_CREDENTIALS = -20601
ERR_ACCOUNT_LOCKED = -20675

_CA_CHAIN = Path(__file__).parent / "certs" / "tplink-ca-chain.pem"

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class TPLinkCloudError(Exception):
    """Base error for cloud API failures."""

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code

    def __str__(self) -> str:
        """Include TP-Link's own code so logs can be diagnosed without guessing."""
        message = super().__str__()
        if self.error_code is None or str(self.error_code) in message:
            return message
        return f"{message} (code {self.error_code})"


class TPLinkAuthError(TPLinkCloudError):
    """Wrong credentials or locked account."""


class TPLinkMFARequiredError(TPLinkCloudError):
    """Login requires a multi-factor verification code."""

    def __init__(self, message: str, mfa_type: str | None = None) -> None:
        super().__init__(message, error_code=ERR_MFA_REQUIRED)
        self.mfa_type = mfa_type


class TPLinkTokenExpiredError(TPLinkCloudError):
    """Auth or refresh token has expired."""


def build_ssl_context() -> ssl.SSLContext:
    """Build an SSL context trusting both public CAs and TP-Link's private CA.

    The n-*.tplinkcloud.com V2 endpoints present certificates issued by
    TP-Link's own CA, which is not in the system trust store. Blocking —
    call from an executor.
    """
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=str(_CA_CHAIN))
    return context


def _signing_headers(
    body_json: str, url_path: str, access_key: str, secret_key: str
) -> dict[str, str]:
    """Compute Content-MD5 and X-Authorization headers for a V2 request."""
    content_md5 = base64.b64encode(hashlib.md5(body_json.encode()).digest()).decode()
    nonce = str(uuid.uuid4())
    sig_string = f"{content_md5}\n{SIGNING_TIMESTAMP}\n{nonce}\n{url_path}"
    signature = hmac.new(
        secret_key.encode(), sig_string.encode(), hashlib.sha1
    ).hexdigest()
    return {
        "Content-MD5": content_md5,
        "X-Authorization": (
            f"Timestamp={SIGNING_TIMESTAMP}, Nonce={nonce}, "
            f"AccessKey={access_key}, Signature={signature}"
        ),
    }


def _envelope_error(envelope: dict[str, Any]) -> tuple[int | None, str | None]:
    """Return the error a v2 account answer really carries.

    The cloud can answer ``error_code: 0`` while the failure sits inside
    ``result`` as ``{"errorCode": ...|"<int>", "errorMsg": ...}``. Login,
    MFA and refresh all do this. Reading only the top level leaves the
    client with no token, and the next call is rejected as a malformed
    request (-20104) instead of reporting the real problem.
    """
    result = envelope.get("result") or {}
    inner_code = result.get("errorCode")
    if inner_code is not None:
        try:
            code = int(inner_code)
        except (TypeError, ValueError):
            return None, result.get("errorMsg")
        if code != 0:
            return code, result.get("errorMsg")
    return envelope.get("error_code"), envelope.get("msg")


def _decode_alias(raw: str) -> str:
    """Undo Tapo's base64 device names.

    Tapo firmware reports aliases base64-encoded and the cloud passes them
    through as-is, on both the Tapo list and the Kasa list (where Tapo
    devices appear typed ``SMART.TAPO*``). A value that is valid base64 of
    clean UTF-8 text is decoded; anything else is kept as typed.
    """
    if not raw or len(raw) % 4:
        return raw
    try:
        decoded = base64.b64decode(raw, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return raw
    if not decoded or any(ord(char) < 32 or ord(char) == 127 for char in decoded):
        return raw
    return decoded


def _is_tapo_device(device: dict[str, Any]) -> bool:
    """Whether the cloud typed this row as one of Tapo's own devices."""
    device_type = device.get("deviceType") or ""
    return device_type.upper().startswith("SMART.TAPO")


def _coerce_status(value: Any) -> int | None:
    """Read a status that the app-server may send as int or string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return None


def _prepare_device(device: dict[str, Any], cloud_type: str) -> None:
    """Attach the source cloud and normalize a discovered Tapo name."""
    device["cloud_type"] = cloud_type
    alias = device.get("alias")
    if isinstance(alias, str) and (cloud_type == "tapo" or _is_tapo_device(device)):
        device["alias"] = _decode_alias(alias)


def _iter_response_results(response: Any) -> list[dict[str, Any]]:
    """Flatten ``multipleRequest`` response items from an answer."""
    if isinstance(response, list):
        return [item for item in response if isinstance(item, dict)]
    if not isinstance(response, dict):
        return []
    result = response.get("result")
    if not isinstance(result, dict):
        return []
    responses = result.get("responses")
    if not isinstance(responses, list):
        return []
    return [item for item in responses if isinstance(item, dict)]


def _iter_nested_entries(value: Any) -> list[dict[str, Any]]:
    """Collect Tapo's ``foo_1``/``foo_2`` list-shaped maps.

    A list may also carry plain entry dicts, so only unwrap a wrapper item
    when it actually nests dicts; otherwise the item is the entry itself.
    """
    if isinstance(value, dict):
        return [value]
    if not isinstance(value, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        nested = [entry for entry in item.values() if isinstance(entry, dict)]
        entries.extend(nested or [item])
    return entries


def _parse_playback_clips(response: Any) -> list[dict[str, Any]]:
    """Parse ``searchVideoWithUTC`` results into clip dicts."""
    clips: list[dict[str, Any]] = []
    for item in _iter_response_results(response):
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        playback = result.get("playback")
        if not isinstance(playback, dict):
            continue
        raw_clips = playback.get("search_video_results")
        for entry in _iter_nested_entries(raw_clips):
            try:
                start_time = int(entry.get("startTime"))
                end_time = int(entry.get("endTime"))
            except (TypeError, ValueError):
                continue
            if end_time <= start_time:
                continue
            clips.append(
                {
                    "start_time": start_time,
                    "end_time": end_time,
                    "channel": int(entry.get("channel") or 0),
                    "video_type": str(entry.get("video_type") or ""),
                }
            )
    clips.sort(key=lambda clip: (clip["start_time"], clip["end_time"]))
    return clips


def _parse_detection_times(response: Any) -> list[dict[str, Any]]:
    """Parse ``searchDetectionList`` results into event-span dicts."""
    events: list[dict[str, Any]] = []
    for item in _iter_response_results(response):
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        playback = result.get("playback")
        if not isinstance(playback, dict):
            continue
        raw_events = playback.get("search_detection_list")
        for entry in _iter_nested_entries(raw_events):
            try:
                start_time = int(entry.get("start_time"))
                end_time = int(entry.get("end_time"))
            except (TypeError, ValueError):
                continue
            if end_time < start_time:
                continue
            events.append(
                {
                    "start_time": start_time,
                    "end_time": end_time,
                    "alarm_type": int(entry.get("alarm_type") or 0),
                    "events": int(entry.get("events_1") or 0),
                }
            )
    events.sort(key=lambda event: event["start_time"], reverse=True)
    return events


def _parse_video_dates(response: Any) -> list[str]:
    """Parse ``searchDateWithVideo`` results into unique ``YYYYMMDD`` dates."""
    dates: set[str] = set()
    for item in _iter_response_results(response):
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        playback = result.get("playback")
        if not isinstance(playback, dict):
            continue
        for entry in _iter_nested_entries(playback.get("search_results")):
            date = entry.get("date")
            if isinstance(date, str) and len(date) == 8 and date.isdigit():
                dates.add(date)
    return sorted(dates, reverse=True)


class TPLinkCloud:
    """Client for one of the two TP-Link clouds ("kasa" or "tapo")."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        ssl_context: ssl.SSLContext,
        cloud_type: str,
        term_id: str,
    ) -> None:
        self._session = session
        self._ssl = ssl_context
        self.cloud_type = cloud_type
        self._term_id = term_id

        if cloud_type == "tapo":
            self._access_key = TAPO_ACCESS_KEY
            self._secret_key = TAPO_SECRET_KEY
            self._app_type = TAPO_APP_TYPE
            self.host = TAPO_HOST
        else:
            self._access_key = KASA_ACCESS_KEY
            self._secret_key = KASA_SECRET_KEY
            self._app_type = KASA_APP_TYPE
            self.host = KASA_HOST

        self.token: str | None = None
        self.refresh_token: str | None = None
        self._cipc_url: str | None = None

        self._query_params = {
            "appName": self._app_type,
            "appVer": APP_VER,
            "netType": "wifi",
            "termID": term_id,
            "ospf": "Android 14",
            "brand": "TPLINK",
            "locale": "en_US",
            "model": "Pixel",
            "termName": "Pixel",
            "termMeta": "Pixel",
        }
        self._headers = {
            "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; Pixel Build/UP1A)",
            "Content-Type": "application/json;charset=UTF-8",
        }

    @property
    def term_id(self) -> str:
        """Stable terminal/player id used by the Tapo clients."""
        return self._term_id

    async def _post(
        self,
        base_url: str,
        url_path: str,
        body: dict[str, Any],
        with_token: bool = True,
    ) -> dict[str, Any]:
        """POST a signed request and return the parsed JSON envelope."""
        body_json = json.dumps(body)
        params = dict(self._query_params)
        if with_token and self.token:
            params["token"] = self.token
        headers = {
            **self._headers,
            **_signing_headers(body_json, url_path, self._access_key, self._secret_key),
        }
        url = base_url if url_path == "/" else f"{base_url}{url_path}"
        try:
            async with self._session.post(
                url,
                data=body_json,
                params=params,
                headers=headers,
                ssl=self._ssl,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status != 200:
                    raise TPLinkCloudError(
                        f"HTTP {response.status} from {url_path}: {response.reason}"
                    )
                return await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError) as err:
            raise TPLinkCloudError(f"Connection error calling {url_path}: {err}") from err

    async def _get_regional_url(self, username: str) -> str:
        body = {"appType": self._app_type, "cloudUserName": username}
        envelope = await self._post(self.host, PATH_ACCOUNT_STATUS, body, with_token=False)
        if envelope.get("error_code") == 0:
            return (envelope.get("result") or {}).get("appServerUrl", self.host)
        return self.host

    async def async_login(self, username: str, password: str) -> None:
        """Log in with account credentials.

        Raises TPLinkMFARequiredError when the account needs a
        verification code; complete the login with async_verify_mfa().
        """
        self.host = await self._get_regional_url(username)
        body = {
            "appType": self._app_type,
            "appVersion": APP_VER,
            "cloudPassword": password,
            "cloudUserName": username,
            "platform": "Android",
            "refreshTokenNeeded": True,
            "supportBindAccount": False,
            "terminalUUID": self._term_id,
            "terminalName": "Home Assistant",
            "terminalMeta": "Home Assistant",
        }
        envelope = await self._post(self.host, PATH_LOGIN, body, with_token=False)
        self._handle_login_result(envelope)

    async def async_verify_mfa(self, username: str, password: str, code: str) -> None:
        """Complete a login challenged with MFA."""
        body = {
            "appType": self._app_type,
            "cloudPassword": password,
            "cloudUserName": username,
            "code": code,
            "terminalUUID": self._term_id,
        }
        envelope = await self._post(self.host, PATH_MFA_LOGIN, body, with_token=False)
        result = envelope.get("result") or {}
        error_code, error_message = _envelope_error(envelope)
        if error_code != 0:
            raise TPLinkAuthError(
                error_message or f"MFA verification failed ({error_code})",
                error_code=error_code,
            )
        self._store_tokens(result)
        self._require_token("MFA login")

    def _handle_login_result(self, envelope: dict[str, Any]) -> None:
        result = envelope.get("result") or {}
        error_code, error_message = _envelope_error(envelope)
        if error_code == 0:
            self._store_tokens(result)
            self._require_token("Login")
            return
        if error_code == ERR_MFA_REQUIRED:
            raise TPLinkMFARequiredError(
                "MFA verification required", mfa_type=result.get("mfaType")
            )
        if error_code in (ERR_WRONG_CREDENTIALS, ERR_ACCOUNT_LOCKED):
            raise TPLinkAuthError(
                error_message or "Authentication failed", error_code=error_code
            )
        raise TPLinkCloudError(
            error_message or f"Login failed ({error_code})", error_code=error_code
        )

    def _require_token(self, action: str) -> None:
        """Refuse to continue with a token the cloud never gave us.

        Without this, a "successful" login that carried no token turned
        every later request into -20104 "Parameter doesn't exist".
        """
        if not self.token:
            raise TPLinkCloudError(f"{action} returned no auth token")

    def _store_tokens(self, result: dict[str, Any]) -> None:
        self.token = result.get("token")
        self.refresh_token = result.get("refreshToken") or self.refresh_token

    async def async_refresh_login(self) -> None:
        """Get a fresh auth token using the stored refresh token."""
        if not self.refresh_token:
            raise TPLinkTokenExpiredError("No refresh token available")
        body = {
            "appType": self._app_type,
            "refreshToken": self.refresh_token,
            "terminalUUID": self._term_id,
        }
        envelope = await self._post(self.host, PATH_REFRESH, body, with_token=False)
        result = envelope.get("result") or {}
        error_code, error_message = _envelope_error(envelope)
        if error_code == 0:
            self._store_tokens(result)
            self._require_token("Token refresh")
            return
        if error_code == ERR_REFRESH_TOKEN_EXPIRED:
            self.refresh_token = None
            raise TPLinkTokenExpiredError(
                "Refresh token expired", error_code=error_code
            )
        raise TPLinkCloudError(
            error_message or f"Token refresh failed ({error_code})",
            error_code=error_code,
        )

    async def async_get_device_list(self) -> list[dict[str, Any]]:
        """Return the raw device list registered to this cloud."""
        envelope = await self._post(self.host, "/", {"method": "getDeviceList"})
        error_code = envelope.get("error_code")
        if error_code == 0:
            return (envelope.get("result") or {}).get("deviceList", [])
        if error_code == ERR_TOKEN_EXPIRED:
            raise TPLinkTokenExpiredError("Auth token expired", error_code=error_code)
        raise TPLinkCloudError(
            envelope.get("msg") or f"getDeviceList failed ({error_code})",
            error_code=error_code,
        )

    async def async_resolve_service(self, service_id: str) -> str:
        """Resolve one of the account's regional service URLs by id."""
        envelope = await self._post(
            self.host, PATH_APP_SERVICE_URL, {"serviceIds": [service_id]}
        )
        error_code, error_message = _envelope_error(envelope)
        if error_code != 0:
            raise TPLinkCloudError(
                error_message or f"getAppServiceUrl failed ({error_code})",
                error_code=error_code,
            )
        urls = (envelope.get("result") or {}).get("serviceUrls") or {}
        url = urls.get(service_id)
        if not isinstance(url, str) or not url:
            raise TPLinkCloudError(f"Cloud did not return a URL for {service_id}")
        return url

    async def async_get_app_server_url(self) -> str:
        """Resolve the Tapo app-server ("NBU") host for this account."""
        return await self.async_resolve_service(NBU_SERVICE_ID)

    def _nbu_headers(
        self,
        *,
        app_version: str = NBU_APP_VER,
        ospf: str = "Android 14",
        locale: str = "en_US",
        user_agent: str | None = None,
    ) -> dict[str, str]:
        if not self.token:
            raise TPLinkTokenExpiredError("No Tapo auth token")
        return {
            "Authorization": f"ut|{self.token}",
            "app-cid": f"app:{self._app_type}:{self._term_id}",
            "x-app-name": self._app_type,
            "x-app-version": app_version,
            "x-term-id": self._term_id,
            "x-ospf": ospf,
            "x-net-type": "wifi",
            "x-strict": "0",
            "x-locale": locale,
            "User-Agent": user_agent
            or f"{self._app_type}/{app_version}(Pixel/;{ospf})",
        }

    async def _nbu_get(
        self, app_server_url: str, url_path: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """GET from the Tapo app-server (bare JSON, ``ut|`` bearer auth)."""
        headers = self._nbu_headers()
        try:
            async with self._session.get(
                f"{app_server_url.rstrip('/')}{url_path}",
                params=params,
                headers=headers,
                ssl=self._ssl,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status in (401, 403):
                    raise TPLinkTokenExpiredError(
                        "Tapo app-server rejected the token "
                        f"(HTTP {response.status})"
                    )
                if response.status != 200:
                    raise TPLinkCloudError(
                        f"HTTP {response.status} from {url_path}: {response.reason}"
                    )
                return await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError) as err:
            raise TPLinkCloudError(
                f"Connection error calling the Tapo app-server: {err}"
            ) from err

    async def _nbu_post(
        self,
        app_server_url: str,
        url_path: str,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST to the Tapo app-server (bare JSON, ``ut|`` bearer auth)."""
        post_headers = {
            **(headers or self._nbu_headers()),
            "Content-Type": "application/json; charset=UTF-8",
        }
        try:
            async with self._session.post(
                f"{app_server_url.rstrip('/')}{url_path}",
                data=json.dumps(body).encode(),
                headers=post_headers,
                ssl=self._ssl,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status in (401, 403):
                    raise TPLinkTokenExpiredError(
                        "Tapo app-server rejected the token "
                        f"(HTTP {response.status})"
                    )
                if response.status != 200:
                    text = await response.text()
                    raise TPLinkCloudError(
                        f"HTTP {response.status} from {url_path}: "
                        f"{response.reason} {text[:200]}"
                    )
                return await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError) as err:
            raise TPLinkCloudError(
                f"Connection error calling the Tapo app-server: {err}"
            ) from err

    async def async_services_sync(
        self,
        app_server_url: str,
        device_id: str,
        requests: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Run device methods through the Tapo app-server's passthrough.

        This is the endpoint the app uses for camera/doorbell methods,
        including the SD-card playback index. The legacy account-cloud
        passthrough reports these devices offline.
        """
        body = {
            "inputParams": {
                "requestData": {
                    "method": "multipleRequest",
                    "params": {"requests": requests},
                }
            },
            "serviceId": "passthrough",
        }
        payload = await self._nbu_post(
            app_server_url,
            PATH_SERVICES_SYNC.format(device_id=device_id),
            body,
            headers=self._nbu_headers(
                app_version=NBU_SERVICES_APP_VER,
                ospf="Android 16",
                locale="en_GB",
                user_agent=(
                    f"{self._app_type}/{NBU_SERVICES_APP_VER}"
                    "(SM-S711B/;Android 16)"
                ),
            ),
        )
        output = payload.get("outputParams")
        data = output.get("responseData") if isinstance(output, dict) else None
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            raise TPLinkCloudError("Tapo device did not answer")
        error_code = data.get("error_code")
        if error_code not in (0, None):
            raise TPLinkCloudError(
                f"Tapo device rejected the request ({error_code})",
                error_code=error_code if isinstance(error_code, int) else None,
            )
        result = data.get("result")
        responses = result.get("responses") if isinstance(result, dict) else None
        return [item for item in responses or [] if isinstance(item, dict)]

    async def async_get_thing_shadows(
        self, app_server_url: str, thing_names: list[str]
    ) -> list[dict[str, Any]]:
        """Reported device state (battery, lens mask, ...) from the cloud."""
        payload = await self._nbu_get(
            app_server_url, PATH_THING_SHADOWS, {"thingNames": thing_names}
        )
        shadows = payload.get("shadows")
        return (
            [entry for entry in shadows if isinstance(entry, dict)]
            if isinstance(shadows, list)
            else []
        )

    async def async_get_things(self, app_server_url: str) -> list[dict[str, Any]]:
        """List the devices the Tapo app sees, with its own online status."""
        things: list[dict[str, Any]] = []
        for page in range(NBU_MAX_PAGES):
            payload = await self._nbu_get(
                app_server_url,
                "/v2/things",
                {
                    "page": page,
                    "pageSize": NBU_PAGE_SIZE,
                    "includePcDevice": "true",
                    "includeKasaShareDevices": "true",
                    "includeMatterDevice": "true",
                    "includeExternalVendorDeviceInfo": "true",
                },
            )
            data = payload.get("data") or []
            things.extend(entry for entry in data if isinstance(entry, dict))
            total = payload.get("total")
            if not data or (isinstance(total, int) and len(things) >= total):
                break
        return things

    async def async_get_notifications(
        self, index: int = 0, index_time: int | None = None
    ) -> dict[str, Any]:
        """Fetch one page of the Tapo app's notification history.

        Results are ordered oldest first; ``index`` is the offset into that
        list and ``index_time`` a time cursor the app sends (the server
        currently ignores it for plain paging). The answer carries
        ``notifications``, ``total``, ``currentIndex`` and ``hasNextPage``.
        """
        body = {
            "appType": TAPO_APP_TYPE,
            "contentVersion": 2,
            "deviceToken": "",
            "direction": "asc",
            "index": index,
            "indexTime": index_time if index_time is not None else int(time.time()),
            "limit": NOTIFICATION_PAGE_SIZE,
            "locale": "en_US",
            "mobileType": "ANDROID",
            "msgTypes": NOTIFICATION_MSG_TYPES,
            "terminalUUID": "'",
        }
        envelope = await self._post(self.host, PATH_APP_NOTIFICATIONS, body)
        error_code, error_message = _envelope_error(envelope)
        if error_code == ERR_TOKEN_EXPIRED:
            raise TPLinkTokenExpiredError("Auth token expired", error_code=error_code)
        if error_code != 0:
            raise TPLinkCloudError(
                error_message or f"getAppNotificationByPage failed ({error_code})",
                error_code=error_code,
            )
        result = envelope.get("result")
        return result if isinstance(result, dict) else {}

    async def async_get_cipc_url(self) -> str:
        """Resolve (and cache) the cloud relay API for this account."""
        if not self._cipc_url:
            self._cipc_url = await self.async_resolve_service(CIPC_SERVICE_ID)
        return self._cipc_url

    async def async_request_relay(
        self,
        device_id: str,
        device_type: str,
        track_id: str,
        resolution: str = RELAY_RESOLUTION_HD,
        stream_type: int = RELAY_STREAM_TYPE_PREVIEW,
    ) -> dict[str, Any]:
        """Ask the cloud relay for a media session to a camera.

        This is the app's own remote live-view path: the relay API takes
        the raw account token (no ``ut|`` prefix) and answers with the
        stream address plus a short-lived relay token. ``stream_type`` 0
        is the live preview; 1 opens the SD-card playback channel.
        """
        cipc_url = await self.async_get_cipc_url()
        body = {
            "cloudType": 2,
            "customParams": json.dumps(
                {
                    "audio_config": {
                        "encode_type": "G711ulaw",
                        "sample_rate": "16",
                    }
                }
            ),
            "dataTimeoutCount": 0,
            "deviceId": device_id,
            "deviceType": device_type,
            "playerId": self._term_id,
            "preConnection": 0,
            "resolution": resolution,
            "rootCaVer": "1",
            "streamType": stream_type,
            "trackId": track_id,
        }
        headers = {
            "Authorization": self.token or "",
            "X-Client-Id": self._term_id,
            "X-Source": "tapo-app",
            "X-Brand": "TPLINK",
            "X-Ca-Type": "cloud-self",
            "X-Request-Signature": "tapo_cloud",
            "Content-Type": "application/json; charset=UTF-8",
            "User-Agent": f"Tapo_APP/tapo_cloud/{APP_VER}_Android/Android 14",
        }
        try:
            async with self._session.post(
                f"{cipc_url.rstrip('/')}/v2/relay/request",
                data=json.dumps(body).encode(),
                headers=headers,
                ssl=self._ssl,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status in (401, 403):
                    raise TPLinkTokenExpiredError(
                        "Cloud relay rejected the token "
                        f"(HTTP {response.status})"
                    )
                if response.status != 200:
                    raise TPLinkCloudError(
                        f"HTTP {response.status} from the cloud relay: "
                        f"{response.reason}"
                    )
                answer = await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError) as err:
            self._cipc_url = None
            raise TPLinkCloudError(
                f"Connection error calling the cloud relay: {err}"
            ) from err
        code = answer.get("errorCode", answer.get("error_code"))
        if code not in (0, None):
            raise TPLinkCloudError(
                f"Cloud relay refused the session ({code})",
                error_code=code if isinstance(code, int) else None,
            )
        result = answer.get("result") or {}
        if not result.get("relayUrl") or not result.get("relayToken"):
            raise TPLinkCloudError("Cloud relay answer is missing the stream address")
        return result

    async def async_passthrough(
        self, app_server_url: str, device_id: str, request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Relay a command to a device over its cloud connection."""
        if self.cloud_type == "tapo":
            body: dict[str, Any] = {
                "deviceId": device_id,
                "requestData": json.dumps(request_data),
            }
            envelope = await self._post(app_server_url, PATH_TAPO_PASSTHROUGH, body)
        else:
            body = {
                "method": "passthrough",
                "params": {
                    "deviceId": device_id,
                    "requestData": json.dumps(request_data),
                },
            }
            envelope = await self._post(app_server_url, "/", body)

        error_code = envelope.get("error_code")
        if error_code == ERR_TOKEN_EXPIRED:
            raise TPLinkTokenExpiredError("Auth token expired", error_code=error_code)
        if error_code != 0:
            raise TPLinkCloudError(
                envelope.get("msg") or f"passthrough failed ({error_code})",
                error_code=error_code,
            )
        response_data = (envelope.get("result") or {}).get("responseData")
        if isinstance(response_data, str):
            return json.loads(response_data)
        return response_data


class TPLinkCloudBridge:
    """Manages both clouds for one TP-Link account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        ssl_context: ssl.SSLContext,
        username: str,
        password: str,
        term_id: str,
    ) -> None:
        self.username = username
        self._password = password
        self.kasa = TPLinkCloud(session, ssl_context, "kasa", term_id)
        self.tapo = TPLinkCloud(session, ssl_context, "tapo", term_id)
        self._lock = asyncio.Lock()
        # Last device-list error per cloud, so a repeating failure is not
        # written as a WARNING on every poll.
        self._device_list_errors: dict[str, str] = {}
        # Tapo app-server host and the last status-lookup error (that
        # lookup is optional; failures must not break a Kasa-only setup).
        self._nbu_host: str | None = None
        self._things_error: str | None = None

    def cloud_for(self, cloud_type: str) -> TPLinkCloud:
        return self.tapo if cloud_type == "tapo" else self.kasa

    async def _async_ensure_login(self, cloud: TPLinkCloud) -> None:
        """Make sure a cloud has a usable token (refresh first, then password)."""
        if cloud.token:
            return
        if cloud.refresh_token:
            try:
                await cloud.async_refresh_login()
                return
            except TPLinkTokenExpiredError:
                _LOGGER.debug(
                    "%s refresh token expired, falling back to password login",
                    cloud.cloud_type,
                )
        await cloud.async_login(self.username, self._password)

    async def _async_call(self, cloud: TPLinkCloud, coro_factory):
        """Run a cloud call, transparently re-authenticating once on expiry."""
        async with self._lock:
            await self._async_ensure_login(cloud)
        try:
            return await coro_factory()
        except TPLinkTokenExpiredError:
            async with self._lock:
                cloud.token = None
                await self._async_ensure_login(cloud)
            return await coro_factory()

    async def async_get_devices(self) -> list[dict[str, Any]]:
        """Merged device list from both clouds.

        Each device dict gains a "cloud_type" key. A device listed by both
        clouds is kept once: Tapo-typed devices (``SMART.TAPO*``) keep the
        Tapo entry, because that is the cloud whose passthrough reaches
        them. Everything else keeps Kasa, the older and better-tested path.
        """
        devices: dict[str, dict[str, Any]] = {}
        tapo_ok = False

        try:
            kasa_devices = await self._async_call(
                self.kasa, lambda: self.kasa.async_get_device_list()
            )
        except (TPLinkAuthError, TPLinkMFARequiredError):
            raise
        except TPLinkCloudError as err:
            self._log_device_list_failure("Kasa", "kasa", err)
        else:
            self._clear_device_list_failure("kasa")
            for device in kasa_devices:
                device_id = device.get("deviceId")
                if device_id:
                    _prepare_device(device, "kasa")
                    devices[device_id] = device

        try:
            tapo_devices = await self._async_call(
                self.tapo, lambda: self.tapo.async_get_device_list()
            )
        except (TPLinkAuthError, TPLinkMFARequiredError) as err:
            # The Tapo cloud rejects accounts that have never used the Tapo
            # app; that must not break Kasa-only setups.
            if not devices:
                raise
            _LOGGER.debug(
                "Tapo cloud login rejected (%s); continuing with Kasa only", err
            )
        except TPLinkCloudError as err:
            self._log_device_list_failure("Tapo", "tapo", err)
        else:
            self._clear_device_list_failure("tapo")
            tapo_ok = True
            for device in tapo_devices:
                device_id = device.get("deviceId")
                if not device_id:
                    continue
                existing = devices.get(device_id)
                if (
                    existing is None
                    or _is_tapo_device(device)
                    or _is_tapo_device(existing)
                ):
                    _prepare_device(device, "tapo")
                    devices[device_id] = device

        if tapo_ok:
            # A Tapo device can be listed by the Kasa cloud only (for
            # example, shared into the account). It still answers on the
            # Tapo cloud, so do not relay it through Kasa's passthrough.
            for device in devices.values():
                if device["cloud_type"] == "kasa" and _is_tapo_device(device):
                    _prepare_device(device, "tapo")
                    device["appServerUrl"] = self.tapo.host
                    # The Kasa cloud cannot report reachability for a Tapo
                    # device it merely lists for the account: a shared
                    # doorbell shows status 0 even while the Tapo cloud
                    # answers it. Nobody knows its status, so drop it and
                    # let the coordinator probe instead of skipping.
                    device.pop("status", None)
                    _LOGGER.debug(
                        "Device %s (%s) is listed only via the Kasa cloud; "
                        "probing it through the Tapo cloud",
                        device.get("alias") or device.get("deviceName"),
                        device.get("deviceModel"),
                    )

            # The legacy account clouds can both report a shared Tapo
            # camera/doorbell as status 0 while the Tapo app shows it
            # online. The app reads presence from its own app-server, so
            # that is the status to trust for Tapo devices.
            try:
                things = await self.async_tapo_things()
            except TPLinkCloudError as err:
                self._log_things_failure(err)
            else:
                self._clear_things_failure()
                for device in devices.values():
                    thing = things.get(device.get("deviceId", ""))
                    if thing is None or not _is_tapo_device(device):
                        continue
                    status = _coerce_status(thing.get("status"))
                    if status is not None:
                        device["status"] = status
                    category = thing.get("category")
                    if isinstance(category, str) and category:
                        device["category"] = category

        return list(devices.values())

    def _log_device_list_failure(
        self, label: str, cloud_type: str, err: TPLinkCloudError
    ) -> None:
        """Warn once per distinct failure instead of once per poll."""
        message = str(err)
        if self._device_list_errors.get(cloud_type) == message:
            _LOGGER.debug("%s cloud device list still failing: %s", label, message)
            return
        self._device_list_errors[cloud_type] = message
        _LOGGER.warning("%s cloud device list failed: %s", label, message)

    def _clear_device_list_failure(self, cloud_type: str) -> None:
        self._device_list_errors.pop(cloud_type, None)

    async def _async_app_server(self) -> str:
        """Resolve (and cache) the Tapo app-server host for this account."""
        if not self._nbu_host:
            self._nbu_host = await self._async_call(
                self.tapo, self.tapo.async_get_app_server_url
            )
        return self._nbu_host

    async def async_tapo_services_sync(
        self, device: dict[str, Any], requests: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Run camera methods through the Tapo app-server passthrough."""
        app_server = await self._async_app_server()
        device_id = device["deviceId"]
        try:
            return await self._async_call(
                self.tapo,
                lambda: self.tapo.async_services_sync(
                    app_server, device_id, requests
                ),
            )
        except TPLinkCloudError:
            # The host is per account and may move; resolve it again on
            # the next call instead of failing forever.
            self._nbu_host = None
            raise

    async def async_tapo_things(self) -> dict[str, dict[str, Any]]:
        """Devices as the Tapo app sees them, keyed by device id.

        Shared devices can be listed by the legacy account cloud with
        status 0 while the app shows them online; the app-server is where
        that presence comes from.
        """
        app_server = await self._async_app_server()
        try:
            things = await self._async_call(
                self.tapo, lambda: self.tapo.async_get_things(app_server)
            )
        except TPLinkCloudError:
            # The host is per account and may move; resolve it again on
            # the next poll instead of failing forever.
            self._nbu_host = None
            raise
        return {
            thing["thingName"]: thing
            for thing in things
            if isinstance(thing.get("thingName"), str)
        }

    async def async_get_thing_shadows(
        self, thing_names: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Reported state of each device (battery, lens mask, ...)."""
        app_server = await self._async_app_server()
        try:
            shadows = await self._async_call(
                self.tapo,
                lambda: self.tapo.async_get_thing_shadows(app_server, thing_names),
            )
        except TPLinkCloudError:
            self._nbu_host = None
            raise
        return {
            shadow["thingName"]: shadow
            for shadow in shadows
            if isinstance(shadow.get("thingName"), str)
        }

    async def async_get_notifications(self, index: int = 0) -> dict[str, Any]:
        """One page of Tapo app notifications, with token refresh."""
        return await self._async_call(
            self.tapo, lambda: self.tapo.async_get_notifications(index)
        )

    async def async_request_relay(
        self,
        device_id: str,
        device_type: str,
        track_id: str,
        resolution: str = RELAY_RESOLUTION_HD,
        stream_type: int = RELAY_STREAM_TYPE_PREVIEW,
    ) -> dict[str, Any]:
        """Open a cloud relay media session for a camera, refreshing if needed."""
        return await self._async_call(
            self.tapo,
            lambda: self.tapo.async_request_relay(
                device_id, device_type, track_id, resolution, stream_type
            ),
        )

    def _log_things_failure(self, err: TPLinkCloudError) -> None:
        """Warn once per distinct app-server failure."""
        message = str(err)
        if self._things_error == message:
            _LOGGER.debug("Tapo app-server status lookup still failing: %s", message)
            return
        self._things_error = message
        _LOGGER.warning("Tapo app-server status lookup failed: %s", message)

    def _clear_things_failure(self) -> None:
        self._things_error = None

    async def async_device_request(
        self, device: dict[str, Any], request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Send a passthrough command to a device from the merged list."""
        cloud = self.cloud_for(device.get("cloud_type", "kasa"))
        app_server_url = device.get("appServerUrl") or cloud.host
        device_id = device["deviceId"]
        return await self._async_call(
            cloud,
            lambda: cloud.async_passthrough(app_server_url, device_id, request_data),
        )

    async def async_get_media_key(
        self, device: dict[str, Any]
    ) -> dict[str, str] | None:
        """AES key used to decrypt encrypted relay media parts.

        The app calls ``getAESEncryptKey`` before opening playback; the
        relay then marks encrypted bodies with ``X-If-Encrypt: 1`` or the
        HKDF/HMAC variant with ``X-Nonce`` and ``X-Data-Hmac``.
        """
        try:
            responses = await self.async_tapo_services_sync(
                device,
                [
                    {
                        "method": "getAESEncryptKey",
                        "params": {"cet": {"get_aes_key": {}}},
                    }
                ],
            )
        except TPLinkCloudError:
            return None
        for response in responses:
            result = response.get("result")
            if not isinstance(result, dict):
                continue
            aes_key = result.get("aes_key")
            if not isinstance(aes_key, str) or not aes_key:
                continue
            return {
                "aes_key": aes_key,
                "aes_iv": result.get("aes_iv")
                if isinstance(result.get("aes_iv"), str)
                else "0" * 32,
                "hkdf_aes_key": result.get("hkdf_aes_key", aes_key),
                "hkdf_hmac_key": result.get("hkdf_hmac_key", ""),
            }
        return None

    async def async_get_playback_user_id(
        self, device: dict[str, Any]
    ) -> int | None:
        """The camera's playback client id, as the app fetches before playing.

        Older firmware answers this as ``user_id`` on the response result;
        the app tolerates a missing id and falls back to 1.
        """
        try:
            responses = await self.async_tapo_services_sync(
                device,
                [
                    {
                        "method": "getUserID",
                        "params": {"system": {"get_user_id": "null"}},
                    }
                ],
            )
        except TPLinkCloudError:
            return None
        for response in responses:
            result = response.get("result")
            if not isinstance(result, dict):
                continue
            raw = result.get("user_id")
            if raw is None:
                system = result.get("system")
                if isinstance(system, dict):
                    get_user_id = system.get("get_user_id")
                    if isinstance(get_user_id, dict):
                        raw = get_user_id.get("user_id")
            try:
                user_id = int(raw)
            except (TypeError, ValueError):
                continue
            if user_id:
                return user_id
        return None

    async def async_search_playback_clips(
        self,
        device: dict[str, Any],
        start_time: int,
        end_time: int,
        channel: int = 0,
    ) -> list[dict[str, Any]]:
        """Recorded SD-card video spans overlapping ``[start_time, end_time]``.

        This is the app's playback browsing call: the device answers with
        ``search_video_results`` entries carrying absolute UTC ``startTime``
        and ``endTime`` epoch seconds.
        """
        responses = await self.async_tapo_services_sync(
            device,
            [
                {
                    "method": "searchVideoWithUTC",
                    "params": {
                        "playback": {
                            "search_video_with_utc": {
                                "channel": channel,
                                "end_index": 999999999,
                                "end_time": int(end_time),
                                "player_id": self.tapo.term_id,
                                "start_index": 0,
                                "start_time": int(start_time),
                            }
                        }
                    },
                }
            ],
        )
        return _parse_playback_clips(responses)

    async def async_search_detection_times(
        self,
        device: dict[str, Any],
        start_time: int,
        end_time: int,
        channel: int = 0,
    ) -> list[dict[str, Any]]:
        """Detection spans (motion/person/…) over a time window."""
        responses = await self.async_tapo_services_sync(
            device,
            [
                {
                    "method": "searchDetectionList",
                    "params": {
                        "playback": {
                            "search_detection_list": {
                                "channel": channel,
                                "end_index": 999999999,
                                "end_time": int(end_time),
                                "start_index": 0,
                                "start_time": int(start_time),
                            }
                        }
                    },
                }
            ],
        )
        return _parse_detection_times(responses)

    async def async_search_dates_with_video(
        self, device: dict[str, Any], start_date: str, end_date: str, channel: int = 0
    ) -> list[str]:
        """Camera-local dates (``YYYYMMDD``) that contain recordings."""
        responses = await self.async_tapo_services_sync(
            device,
            [
                {
                    "method": "searchDateWithVideo",
                    "params": {
                        "playback": {
                            "search_year_utility": {
                                "channel": [channel],
                                "end_date": str(end_date),
                                "start_date": str(start_date),
                            }
                        }
                    },
                }
            ],
        )
        return _parse_video_dates(responses)
