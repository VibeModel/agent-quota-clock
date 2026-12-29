"""QQ 官方机器人 API 客户端：access_token、发送消息、网关地址。

只依赖标准库；WebSocket 收发由 qq_gateway.py 负责。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
DEFAULT_API_BASE = "https://api.sgroup.qq.com"
DEFAULT_TIMEOUT = 10.0
TOKEN_REFRESH_MARGIN = 300.0


class QQApiError(RuntimeError):
    """QQ API / 网络错误的固定分类错误，不携带凭据。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise QQApiError("redirect_blocked")


def _request_json(
    url: str,
    method: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str] | None,
    timeout: float,
) -> dict[str, Any]:
    data = None
    final_headers = {"Accept": "application/json"}
    if headers:
        final_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        final_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    request = urllib.request.Request(url, data=data, headers=final_headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(2**20 + 1)
            if len(raw) > 2**20:
                raise QQApiError("response_limit")
            status = getattr(response, "status", 200)
    except urllib.error.HTTPError as exc:
        raise QQApiError(f"http_{exc.code}", status=exc.code) from exc
    except urllib.error.URLError as exc:
        raise QQApiError("network") from exc
    except TimeoutError as exc:
        raise QQApiError("timeout") from exc
    if status < 200 or status >= 300:
        raise QQApiError(f"http_{status}", status=status)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise QQApiError("invalid_json") from exc
    return parsed if isinstance(parsed, dict) else {}


def _as_seconds(value: Any, default: float = 7200.0) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    return seconds if seconds > 0 else default


class QQBotClient:
    """最小 QQ 机器人 HTTP 客户端（token 缓存 + 发消息 + 网关地址）。"""

    def __init__(
        self,
        app_id: str,
        client_secret: str,
        *,
        token_url: str = DEFAULT_TOKEN_URL,
        api_base: str = DEFAULT_API_BASE,
        timeout: float = DEFAULT_TIMEOUT,
        transport: Any = None,
    ):
        self._app_id = str(app_id or "").strip()
        self._client_secret = str(client_secret or "").strip()
        self._token_url = str(token_url or DEFAULT_TOKEN_URL).strip()
        self._api_base = str(api_base or DEFAULT_API_BASE).rstrip("/")
        if transport is None and (self._token_url != DEFAULT_TOKEN_URL or self._api_base != DEFAULT_API_BASE):
            raise QQApiError("untrusted_endpoint")
        self._timeout = timeout
        self._request = transport or _request_json
        self.authorize = None
        self._lock = threading.Lock()
        self._token = ""
        self._token_expires_at = 0.0

    def access_token(self) -> str:
        if not self._app_id or not self._client_secret:
            raise QQApiError("credentials_missing")
        with self._lock:
            now = time.time()
            if self._token and now < self._token_expires_at:
                return self._token
            data = self._request(
                self._token_url,
                "POST",
                {"appId": self._app_id, "clientSecret": self._client_secret},
                None,
                self._timeout,
            )
            token = str(data.get("access_token") or "")
            if not token:
                raise QQApiError("token_missing")
            expires = _as_seconds(data.get("expires_in"), 7200.0)
            margin = min(TOKEN_REFRESH_MARGIN, expires * 0.2)
            self._token = token
            self._token_expires_at = now + max(30.0, expires - margin)
            return self._token

    def _invalidate_token(self) -> None:
        with self._lock:
            self._token = ""
            self._token_expires_at = 0.0

    def _api_request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        last_error: QQApiError | None = None
        for attempt in range(2):
            token = self.access_token()
            if method == "POST" and self.authorize and not self.authorize(path, payload):
                raise QQApiError("revoked")
            headers = {"Authorization": f"QQBot {token}"}
            try:
                return self._request(f"{self._api_base}{path}", method, payload, headers, self._timeout)
            except QQApiError as exc:
                last_error = exc
                if exc.status == 401 and attempt == 0:
                    self._invalidate_token()
                    continue
                raise
        raise last_error or QQApiError("request_failed")

    def gateway_url(self) -> str:
        data = self._api_request("GET", "/gateway")
        url = str(data.get("url") or "")
        if not url:
            raise QQApiError("gateway_url_missing")
        return url

    def send_message(self, target_type: str, target_id: str, content: str, msg_id: str | None = None) -> dict[str, Any]:
        kind = str(target_type or "").strip().lower()
        target = str(target_id or "").strip()
        text = str(content or "").strip()
        if not target:
            raise QQApiError("target_id_missing")
        if not text:
            raise QQApiError("content_empty")
        if kind == "c2c":
            path = f"/v2/users/{urllib.parse.quote(target, safe='')}/messages"
        elif kind == "group":
            path = f"/v2/groups/{urllib.parse.quote(target, safe='')}/messages"
        else:
            raise QQApiError("unsupported_target_type")
        payload: dict[str, Any] = {"content": text, "msg_type": 0}
        if msg_id:
            payload["msg_id"] = str(msg_id)
        return self._api_request("POST", path, payload)
