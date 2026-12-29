"""QQ 官方机器人 WebSocket 网关：接收私聊 / 群 @ 消息并回调。

协议要点（最小实现）：
- 连接 /gateway 返回的 wss 地址；
- 收到 op=10 Hello 后启动识别（intent=GROUP_AND_C2C_EVENT）并周期发送 op=1 心跳；
- op=0 分发 C2C_MESSAGE_CREATE / GROUP_AT_MESSAGE_CREATE；
- op=7 / op=9 断开重连；断线 3 秒后自动重连，配置关闭时等待。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from typing import Any, Callable

logger = logging.getLogger(__name__)

INTENT_GROUP_AND_C2C = 1 << 25
RECONNECT_SECONDS = 3.0
IDLE_WAIT_SECONDS = 5.0
MAX_SEEN_IDS = 500


class QQGateway:
    """守护线程内维持 QQ 网关连接，把入站消息交给 on_message 回调。"""

    def __init__(
        self,
        client_provider: Callable[[], Any],
        on_message: Callable[[str, str, str, str], None],
        *,
        connect_fn: Callable[..., Any] | None = None,
        reconnect_seconds: float = RECONNECT_SECONDS,
        idle_wait_seconds: float = IDLE_WAIT_SECONDS,
    ):
        self._client_provider = client_provider
        self._on_message = on_message
        self._slots = threading.BoundedSemaphore(4)
        self._connect_fn = connect_fn
        self._reconnect = max(0.5, reconnect_seconds)
        self._idle_wait = max(0.5, idle_wait_seconds)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._connected = False
        self._ready = False
        self._last_error: str | None = None
        self._seen_order: deque[str] = deque()
        self._seen: set[str] = set()

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def status(self) -> dict[str, Any]:
        return {"connected": self._connected, "ready": self._ready, "lastError": self._last_error}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="qq-gateway", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            client = None
            try:
                client = self._client_provider()
            except Exception:
                logger.warning("qq gateway client provider failed")
            if client is None:
                self._connected = False
                self._ready = False
                self._stop.wait(self._idle_wait)
                continue
            try:
                self._run_session(client)
            except Exception as exc:
                if not self._stop.is_set():
                    self._last_error = type(exc).__name__
                    logger.warning("qq gateway disconnected: %s", type(exc).__name__)
            finally:
                self._connected = False
                self._ready = False
            self._stop.wait(self._reconnect)

    def _run_session(self, client: Any) -> None:
        token = client.access_token()
        url = client.gateway_url()
        from urllib.parse import urlsplit
        parsed = urlsplit(url)
        if self._connect_fn is None and (
            parsed.scheme != "wss" or parsed.port not in (None, 443) or parsed.username is not None
            or parsed.hostname != "api.sgroup.qq.com"
        ):
            raise ValueError("untrusted_gateway")
        connect_fn = self._connect_fn
        options = {}
        if connect_fn is None:
            from websockets.sync.client import connect as connect_fn
            options["address"] = (parsed.hostname, 443)
            options["proxy"] = None
        with connect_fn(url, open_timeout=10, close_timeout=5, ping_interval=None, max_size=1 << 20, **options) as ws:
            if self._connect_fn is None:
                final = ws.protocol.uri
                if not final.secure or final.host != parsed.hostname or final.port != 443:
                    raise ValueError("gateway_redirect")
            self._connected = True
            self._ready = False
            self._session(ws, token)

    def _session(self, ws: Any, token: str) -> None:
        last_seq: Any = None
        heartbeat_ms: float | None = None
        next_heartbeat: float | None = None
        while not self._stop.is_set():
            timeout = 0.5
            if next_heartbeat is not None:
                timeout = max(0.05, min(0.5, next_heartbeat - time.monotonic()))
            raw = None
            try:
                raw = ws.recv(timeout=timeout)
            except TimeoutError:
                raw = None
            if self._stop.is_set():
                break
            if raw is not None:
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8", "replace")
                try:
                    payload = json.loads(raw)
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    seq = payload.get("s")
                    if isinstance(seq, int) and not isinstance(seq, bool):
                        last_seq = seq
                    op = payload.get("op")
                    if op == 10:
                        data = payload.get("d")
                        interval = data.get("heartbeat_interval") if isinstance(data, dict) else None
                        if isinstance(interval, (int, float)) and interval > 0:
                            heartbeat_ms = float(interval)
                        ws.send(
                            json.dumps(
                                {
                                    "op": 2,
                                    "d": {
                                        "token": f"QQBot {token}",
                                        "intents": INTENT_GROUP_AND_C2C,
                                        "shard": [0, 1],
                                    },
                                }
                            )
                        )
                        if heartbeat_ms:
                            next_heartbeat = time.monotonic() + heartbeat_ms / 1000.0
                    elif op == 1:
                        ws.send(json.dumps({"op": 1, "d": last_seq}))
                    elif op == 7:
                        break
                    elif op == 9:
                        self._last_error = "invalid_session"
                        break
                    elif op == 0:
                        event_type = str(payload.get("t") or "")
                        if event_type == "READY":
                            self._ready = True
                            logger.info("qq gateway ready")
                        elif event_type:
                            self._dispatch(event_type, payload.get("d"))
            now = time.monotonic()
            if heartbeat_ms and next_heartbeat is not None and now >= next_heartbeat:
                ws.send(json.dumps({"op": 1, "d": last_seq}))
                next_heartbeat = now + heartbeat_ms / 1000.0

    def _dispatch(self, event_type: str, data: Any) -> None:
        if not isinstance(data, dict):
            return
        if event_type == "C2C_MESSAGE_CREATE":
            author = data.get("author") if isinstance(data.get("author"), dict) else {}
            target_id = str(author.get("user_openid") or "")
            target_type = "c2c"
        elif event_type == "GROUP_AT_MESSAGE_CREATE":
            target_id = str(data.get("group_openid") or "")
            target_type = "group"
        else:
            return
        if not target_id:
            return
        msg_id = str(data.get("id") or "")
        content = str(data.get("content") or "")
        if msg_id and not self._remember_message(msg_id):
            return
        self._submit(target_type, target_id, msg_id, content)

    def _remember_message(self, msg_id: str) -> bool:
        with self._lock:
            if msg_id in self._seen:
                return False
            self._seen_order.append(msg_id)
            self._seen.add(msg_id)
            while len(self._seen_order) > MAX_SEEN_IDS:
                old = self._seen_order.popleft()
                self._seen.discard(old)
            return True

    def _submit(self, target_type: str, target_id: str, msg_id: str, content: str) -> None:
        if not self._slots.acquire(blocking=False):
            return
        def worker() -> None:
            try:
                self._on_message(target_type, target_id, msg_id, content)
            except Exception:
                logger.warning("qq gateway message handler failed")
            finally:
                self._slots.release()

        threading.Thread(target=worker, name="qq-message", daemon=True).start()
