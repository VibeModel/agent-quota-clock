"""额度读取、标准化与降级。

职责：
- 把 app-server 的原始响应标准化成前端固定结构（前端不依赖上游 JSON）。
- 按 windowDurationMins 识别 5H(300) 与 7D(10080) 窗口，而不是假设 primary 就是 5H。
- 用多次观测判断窗口状态：进行中 / 已到期 / 尚未启动 / 额度耗尽 / 未知。
- 读取失败时保留最后一次有效数据，并把状态降级为 stale / unavailable。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable

from .codex_client import (
    ERR_PROCESS,
    ERR_PROTOCOL,
    ERR_TIMEOUT,
    CodexAppServer,
    CodexError,
)
from .window_predictor import STATUS_EXPIRED, build_schedule, iso_utc, ms_to_seconds

WINDOW_5H_MINS = 300
WINDOW_7D_MINS = 10080
FIVE_HOUR_RANGE = (240, 420)
WEEKLY_RANGE = (6000, 20000)
SLIDE_TOLERANCE_MS = 120_000

STATUS_LIVE = "live"
STATUS_STALE = "stale"
STATUS_UNAVAILABLE = "unavailable"

STATE_ACTIVE = "active"
STATE_EXPIRED = "expired"
STATE_UNSTARTED = "unstarted"
STATE_EXHAUSTED = "exhausted"
STATE_UNKNOWN = "unknown"

RESET_CREDIT_STATUSES = {"available", "redeeming", "redeemed", "unknown"}
RESET_CREDIT_TYPES = {"codexRateLimits", "unknown"}

DEFAULT_POLL_SECONDS = 30.0
MIN_POLL_SECONDS = 5.0
MAX_POLL_SECONDS = 600.0


class UsageDataInvalid(Exception):
    """上游返回了无法使用的额度结构。"""


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def normalize_timestamp_ms(value: Any) -> int | None:
    """把 resetsAt 归一化到毫秒；兼容秒、毫秒与 ISO 字符串。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            numeric = _as_number(text)
            return None if numeric is None else normalize_timestamp_ms(numeric)
        return int(moment.timestamp() * 1000)
    numeric = _as_number(value)
    if numeric is None or numeric <= 0:
        return None
    # 1e11 秒约为公元 5138 年，1e11 毫秒是 1973 年，用它区分单位足够安全。
    if numeric < 1e11:
        numeric *= 1000
    return int(numeric)


def _reset_credit_countdown(entry: dict[str, Any], now_ms: int) -> dict[str, Any]:
    """按当前时间重算单张重置卡的剩余秒数；没有到期时间就留空，不猜测。"""
    expires_ms = entry.get("expiresAtMs")
    if not isinstance(expires_ms, (int, float)):
        entry["remainingSeconds"] = None
        entry["expired"] = False
    else:
        remaining = (int(expires_ms) - now_ms) // 1000
        entry["remainingSeconds"] = remaining
        entry["expired"] = remaining < 0
    return entry


def refresh_reset_credits(data: dict[str, Any] | None, now_ms: int) -> dict[str, Any]:
    """基于缓存的重置卡数据重新计算倒计时（时间相关字段不能缓存）。"""
    source = data if isinstance(data, dict) else {}
    result = dict(source)
    credits = []
    for row in source.get("credits") or []:
        if isinstance(row, dict):
            credits.append(_reset_credit_countdown(dict(row), now_ms))
    result["credits"] = credits
    expiries = [c["expiresAtMs"] for c in credits if isinstance(c.get("expiresAtMs"), (int, float))]
    result["earliestExpiresAtMs"] = min(expiries) if expiries else None
    result["expiresUnknownCount"] = sum(1 for c in credits if c.get("expiresAtMs") is None)
    return result


def normalize_reset_credits(
    raw: dict[str, Any], now_ms: int, snapshot: dict[str, Any] | None = None
) -> dict[str, Any]:
    """归一化 rateLimitResetCredits；上游只给张数时绝不编造有效期。"""
    summary = raw.get("rateLimitResetCredits") if isinstance(raw, dict) else None
    # 正常响应里该字段在顶层；兼容个别把字段塞进 bucket 的上游版本。
    if not isinstance(summary, dict) and isinstance(snapshot, dict):
        candidate = snapshot.get("rateLimitResetCredits")
        if isinstance(candidate, dict):
            summary = candidate
    if not isinstance(summary, dict):
        summary = {}

    count_value = _as_number(summary.get("availableCount"))
    count = max(0, int(count_value)) if count_value is not None else None
    rows = summary.get("credits")
    details_available = isinstance(rows, list)
    credits = []
    if details_available:
        for row in rows:
            if not isinstance(row, dict):
                continue
            credit_id = row.get("id")
            if not isinstance(credit_id, str) or not credit_id:
                continue
            status = row.get("status")
            reset_type = row.get("resetType")
            granted_ms = normalize_timestamp_ms(row.get("grantedAt"))
            expires_ms = normalize_timestamp_ms(row.get("expiresAt"))
            title = row.get("title") if isinstance(row.get("title"), str) else None
            description = row.get("description") if isinstance(row.get("description"), str) else None
            credits.append(
                {
                    "id": credit_id,
                    "title": title,
                    "description": description,
                    "status": status if status in RESET_CREDIT_STATUSES else "unknown",
                    "resetType": reset_type if reset_type in RESET_CREDIT_TYPES else "unknown",
                    "grantedAt": ms_to_seconds(granted_ms),
                    "grantedAtMs": granted_ms,
                    "expiresAt": ms_to_seconds(expires_ms),
                    "expiresAtMs": expires_ms,
                    "remainingSeconds": None,
                    "expired": False,
                }
            )

    if count is None:
        count = len(credits)
    base = {
        "availableCount": count,
        "detailsAvailable": details_available,
        # 上游说明 credits 可能被截断：张数多于明细行数时不假装有全部有效期。
        "listTruncated": details_available and count > len(credits),
        "credits": credits,
    }
    return refresh_reset_credits(base, now_ms)


def _snapshot_from(payload: dict[str, Any]) -> dict[str, Any] | None:
    by_id = payload.get("rateLimitsByLimitId")
    buckets = []
    if isinstance(by_id, dict):
        buckets = [(str(key), value) for key, value in by_id.items() if isinstance(value, dict)]

    for key, snapshot in buckets:
        if key.lower() == "codex":
            return snapshot

    def has_duration(snapshot: dict[str, Any], low: int, high: int) -> bool:
        for slot in ("primary", "secondary"):
            window = snapshot.get(slot)
            if isinstance(window, dict):
                duration = _as_number(window.get("windowDurationMins"))
                if duration is not None and low <= duration <= high:
                    return True
        return False

    for _, snapshot in buckets:
        if has_duration(snapshot, *FIVE_HOUR_RANGE):
            return snapshot

    if len(buckets) == 1:
        return buckets[0][1]

    legacy = payload.get("rateLimits")
    if isinstance(legacy, dict):
        return legacy
    if buckets:
        return buckets[0][1]
    return None


def _assign_windows(snapshot: dict[str, Any]) -> tuple[tuple | None, tuple | None]:
    """按 windowDurationMins 分配 5H / 7D，返回 (window, durationMins, inferred)。"""
    slots = []
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if isinstance(window, dict):
            slots.append((key, window))

    five = None
    weekly = None
    leftovers = []
    for key, window in slots:
        duration = _as_number(window.get("windowDurationMins"))
        if duration is not None and FIVE_HOUR_RANGE[0] <= duration <= FIVE_HOUR_RANGE[1]:
            if five is None:
                five = (window, int(duration), False)
        elif duration is not None and WEEKLY_RANGE[0] <= duration <= WEEKLY_RANGE[1]:
            if weekly is None:
                weekly = (window, int(duration), False)
        else:
            leftovers.append((key, window))

    for key, window in leftovers:
        # 缺少 windowDurationMins 时退回历史约定，但显式标记为推断值。
        if key == "primary" and five is None:
            five = (window, None, True)
        elif key == "secondary" and weekly is None:
            weekly = (window, None, True)
        elif five is None:
            five = (window, None, True)
        elif weekly is None:
            weekly = (window, None, True)
    return five, weekly


def _classify(observations: list[dict[str, Any]], now_ms: int, duration_mins: int | None, exhausted: bool):
    """返回 (state, confidence, evidence)。宁可 unknown，也不给虚假的确定。"""
    if exhausted:
        return STATE_EXHAUSTED, "high", "服务端报告额度已耗尽"
    if not observations:
        return STATE_UNKNOWN, "none", "尚未获得有效的重置时间"

    latest = observations[-1]
    resets_at = latest.get("resetsAt")
    used = latest.get("used")
    if resets_at is None:
        return STATE_UNKNOWN, "none", "服务端未返回重置时间"
    if resets_at <= now_ms:
        return STATE_EXPIRED, "high", "实际重置时间已过，且服务端未报告新窗口"
    if used is not None and used >= 100:
        return STATE_EXHAUSTED, "high", "已用额度达到 100%"

    duration_ms = (duration_mins or 0) * 60_000
    near_full = bool(duration_ms) and abs((resets_at - latest["observedAtMs"]) - duration_ms) <= SLIDE_TOLERANCE_MS

    if near_full and used == 0:
        if len(observations) >= 2:
            previous = observations[-2]
            elapsed = latest["observedAtMs"] - previous["observedAtMs"]
            drift = resets_at - (previous.get("resetsAt") or resets_at)
            # 漂移须与观测间隔对得上才能判为滑动窗口。这里只按间隔比例判定，
            # 不能再加「至少漂移 5 秒」的绝对下界：心跳的强制重读常紧跟轮询之后
            # （间隔不足 5 秒），旧下界会把滑动窗口误判成 active，进而让心跳
            # 以为窗口已在运行而反复取消。真正锚定的窗口 drift=0，
            # drift > 0 加上比例下界已足以和滑动窗口区分。
            if elapsed > 0 and drift > 0 and elapsed * 0.5 <= drift <= elapsed * 3 + 60_000:
                return STATE_UNSTARTED, "high", "每次读取重置时间都向前推进，5H 窗口尚未真正启动"
            # 同一锚点在多次观测中保持不变，才能确认是新窗口而不是满额未锚定的临时读数。
            if elapsed > 0 and drift == 0:
                return STATE_ACTIVE, "high", "多次观测中重置时间保持固定，窗口进行中"
        # 跨窗口（上一条还是旧窗口）或单次满额读数：既不满足滑动漂移，也没有
        # 同锚点固定证据，只能给低置信，避免心跳/通知把临时滑动值当成已刷新。
        return STATE_ACTIVE, "low", "满额窗口尚未确认锚定（需要再次观测）"
    if len(observations) >= 2:
        return STATE_ACTIVE, "high", "多次观测中重置时间保持固定，窗口进行中"
    return STATE_ACTIVE, "medium", "重置时间在未来，窗口进行中"


def _window_payload(entry, observations, now_ms: int, exhausted: bool, label: str) -> dict[str, Any]:
    if entry is None:
        return {
            "label": label,
            "usedPercent": None,
            "remainingPercent": None,
            "windowDurationMins": None,
            "resetsAt": None,
            "resetsAtMs": None,
            "resetsAtIso": None,
            "state": STATE_UNKNOWN,
            "confidence": "none",
            "evidence": "服务端未返回该窗口",
            "durationInferred": False,
        }

    window, duration_mins, inferred = entry
    used = _as_number(window.get("usedPercent"))
    reset_ms = normalize_timestamp_ms(window.get("resetsAt"))
    state, confidence, evidence = _classify(observations, now_ms, duration_mins, exhausted)
    return {
        "label": label,
        "usedPercent": None if used is None else round(used, 1),
        "remainingPercent": None if used is None else round(max(0.0, 100.0 - used), 1),
        "windowDurationMins": duration_mins,
        "resetsAt": ms_to_seconds(reset_ms),
        "resetsAtMs": reset_ms,
        "resetsAtIso": iso_utc(reset_ms),
        "state": state,
        "confidence": confidence,
        "evidence": evidence,
        "durationInferred": inferred,
    }


def normalize_rate_limits(raw: dict[str, Any], now_ms: int) -> dict[str, Any]:
    """把 account/rateLimits/read 的 result 转成固定结构。"""
    if not isinstance(raw, dict):
        raise UsageDataInvalid("额度响应不是对象")
    snapshot = _snapshot_from(raw)
    if snapshot is None:
        raise UsageDataInvalid("响应中没有可用的额度 bucket")

    five_entry, weekly_entry = _assign_windows(snapshot)
    reached = snapshot.get("rateLimitReachedType")
    plan_type = snapshot.get("planType")

    # 观测记录用于判断窗口是否锚定，只保留最近 8 次。
    def observations_for(entry) -> list[dict[str, Any]]:
        if entry is None:
            return []
        window = entry[0]
        reset_ms = normalize_timestamp_ms(window.get("resetsAt"))
        used = _as_number(window.get("usedPercent"))
        if reset_ms is None:
            return []
        return [{"observedAtMs": now_ms, "resetsAt": reset_ms, "used": used}]

    return {
        "plan": {
            "planType": plan_type if isinstance(plan_type, str) else None,
            "limitId": snapshot.get("limitId") if isinstance(snapshot.get("limitId"), str) else None,
            "limitName": snapshot.get("limitName") if isinstance(snapshot.get("limitName"), str) else None,
        },
        "fiveHour": _window_payload(five_entry, observations_for(five_entry), now_ms, bool(reached), "5H"),
        "weekly": _window_payload(weekly_entry, observations_for(weekly_entry), now_ms, bool(reached), "7D"),
        "resetCredits": normalize_reset_credits(raw, now_ms, snapshot),
        "rateLimitReachedType": reached if isinstance(reached, str) else None,
    }


def empty_window(label: str) -> dict[str, Any]:
    return _window_payload(None, [], 0, False, label)


class UsageService:
    """周期性读取额度，并对外提供稳定的快照。"""

    def __init__(
        self,
        client_factory: Callable[[], Any] | None = None,
        poll_interval: float = DEFAULT_POLL_SECONDS,
        clock: Callable[[], float] = time.time,
        stale_after: float | None = None,
    ):
        self._client_factory = client_factory or (lambda: CodexAppServer())
        self._client = None
        self._clock = clock
        self._poll_interval = self._clamp_interval(poll_interval)
        self._stale_after = stale_after
        self._payload: dict[str, Any] | None = None
        self._observations: dict[str, deque] = {"fiveHour": deque(maxlen=8), "weekly": deque(maxlen=8)}
        self._last_success_s: float | None = None
        self._last_attempt_s: float | None = None
        self._last_error: dict[str, str] | None = None
        self._read_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- 配置 -----------------------------------------------------
    @staticmethod
    def _clamp_interval(value: float) -> float:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return DEFAULT_POLL_SECONDS
        return max(MIN_POLL_SECONDS, min(MAX_POLL_SECONDS, seconds))

    @property
    def poll_interval(self) -> float:
        return self._poll_interval

    @property
    def stale_after(self) -> float:
        if self._stale_after is not None:
            return self._stale_after
        return max(self._poll_interval * 3, 90.0)

    def set_poll_interval(self, value: float) -> float:
        self._poll_interval = self._clamp_interval(value)
        return self._poll_interval

    @property
    def client_running(self) -> bool:
        client = self._client
        return bool(client is not None and getattr(client, "running", False))

    # --- 读取 -----------------------------------------------------
    def _ensure_client(self):
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def _drop_client(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            client.close()
        except Exception:
            pass

    def refresh(self) -> dict[str, Any]:
        """执行一次额度读取；成功则更新缓存，失败则保留旧数据。"""
        with self._read_lock:
            now_s = self._clock()
            self._last_attempt_s = now_s
            try:
                raw = self._ensure_client().read_rate_limits()
                now_ms = int(now_s * 1000)
                parsed = normalize_rate_limits(raw, now_ms)
            except UsageDataInvalid:
                self._last_error = {"code": ERR_PROTOCOL, "message": "Codex 返回了无法解析的额度数据"}
                self._drop_client()
                return self.snapshot()
            except CodexError as exc:
                self._last_error = exc.as_dict()
                if exc.code in (ERR_PROCESS, ERR_TIMEOUT, ERR_PROTOCOL):
                    self._drop_client()
                return self.snapshot()
            except Exception:
                # 任何未预期的异常都降级为「数据不可用」，不把细节暴露给前端。
                self._last_error = {"code": ERR_PROCESS, "message": "读取额度时发生异常"}
                self._drop_client()
                return self.snapshot()

            with self._state_lock:
                for key in ("fiveHour", "weekly"):
                    window = parsed[key]
                    if window.get("resetsAtMs") is not None and window.get("usedPercent") is not None:
                        self._observations[key].append(
                            {
                                "observedAtMs": now_ms,
                                "resetsAt": window["resetsAtMs"],
                                "used": window["usedPercent"],
                            }
                        )
                self._payload = parsed
                self._last_success_s = now_s
                self._last_error = None
            return self.snapshot()

    # --- 快照 -----------------------------------------------------
    def _freshness(self, now_s: float) -> tuple[str, bool]:
        if self._last_success_s is None:
            return STATUS_UNAVAILABLE, False
        age = now_s - self._last_success_s
        if age > self.stale_after:
            return STATUS_STALE, False
        if self._last_error is not None:
            return STATUS_STALE, False
        return STATUS_LIVE, True

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            now_s = self._clock()
            now_ms = int(now_s * 1000)
            status, valid = self._freshness(now_s)
            payload = self._payload
            last_success = self._last_success_s
            error = dict(self._last_error) if self._last_error else None

            if payload is None:
                five = empty_window("5H")
                weekly = empty_window("7D")
                plan = {"planType": None, "limitId": None, "limitName": None}
            else:
                five = dict(payload["fiveHour"])
                weekly = dict(payload["weekly"])
                plan = dict(payload["plan"])
                # 用观测历史重新判定，避免缓存的旧结论掩盖时间流逝。
                exhausted = payload.get("rateLimitReachedType") is not None
                for window, entry_key in ((five, "fiveHour"), (weekly, "weekly")):
                    observations = list(self._observations[entry_key])
                    if observations:
                        state, confidence, evidence = _classify(
                            observations, now_ms, window.get("windowDurationMins"), exhausted
                        )
                        window["state"] = state
                        window["confidence"] = confidence
                        window["evidence"] = evidence

            # 重置卡的剩余期限随时间递减，必须在每次快照时重算，不能用缓存值。
            reset_credits = refresh_reset_credits(
                payload.get("resetCredits") if payload is not None else None, now_ms
            )

            if status == STATUS_UNAVAILABLE and error is None:
                error = {"code": "no_data", "message": "尚未读取到 Codex 额度"}
            if status == STATUS_STALE and error is None:
                error = {"code": "data_expired", "message": "最后一次成功的额度数据已过期"}

            age = None if last_success is None else round(now_s - last_success, 1)
            return {
                "source": "app-server",
                "status": status,
                "valid": valid,
                "stale": status == STATUS_STALE,
                "observedAt": iso_utc(int(last_success * 1000)) if last_success else None,
                "observedAtMs": int(last_success * 1000) if last_success else None,
                "lastAttemptAt": iso_utc(int(self._last_attempt_s * 1000)) if self._last_attempt_s else None,
                "dataAgeSeconds": age,
                "plan": plan,
                "fiveHour": five,
                "weekly": weekly,
                "resetCredits": reset_credits,
                "error": error,
                "pollIntervalSeconds": self._poll_interval,
                "serverTime": iso_utc(int(now_s * 1000)),
            }

    def schedule(self, count: int = 4) -> dict[str, Any]:
        snapshot = self.snapshot()
        now_ms = int(self._clock() * 1000)
        five = snapshot["fiveHour"]
        confirmed = five.get("state") == STATE_ACTIVE
        result = build_schedule(now_ms, five.get("resetsAtMs"), count, confirmed=confirmed)
        result["usageStatus"] = snapshot["status"]
        result["stale"] = snapshot["status"] == STATUS_STALE
        result["windowState"] = five.get("state")
        if result["status"] == STATUS_EXPIRED:
            result["expiredAt"] = ms_to_seconds(five.get("resetsAtMs"))
        return result

    # --- 后台轮询 -------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="usage-poller", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            if self._stop.wait(self._poll_interval):
                break

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        with self._read_lock:
            self._drop_client()
