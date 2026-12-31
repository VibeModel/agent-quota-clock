"""Antigravity 额度服务：解析 agy usage 输出、按组维护快照与降级。

与 Codex 的 UsageService 暴露相同的窗口结构（fiveHour / weekly / status / observedAt / error 等），
额外带 provider=antigravity、group、groupLabel 字段，便于前端同屏卡片与 QQ 统一处理。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from .antigravity_client import AntigravityClient, AntigravityError
from .usage_service import (
    STATE_ACTIVE,
    STATE_UNKNOWN,
    STATE_UNSTARTED,
    STATUS_LIVE,
    STATUS_STALE,
    STATUS_UNAVAILABLE,
    _classify,
    empty_window,
)
from .window_predictor import STATUS_EXPIRED as SCHED_STATUS_EXPIRED
from .window_predictor import build_schedule, iso_utc, ms_to_seconds

DEFAULT_POLL_SECONDS = 60.0
MIN_POLL_SECONDS = 15.0
MAX_POLL_SECONDS = 600.0

WINDOW_MINS = {"5h": 300, "weekly": 10080}
WINDOW_KEYS = {"5h": ("fiveHour", "5H"), "weekly": ("weekly", "7D")}

GROUP_ID_BY_NAME = {
    "Gemini Models": "gemini",
    "Claude and GPT models": "claude-gpt",
}
GROUP_LABEL_BY_ID = {
    "gemini": "Gemini Models",
    "claude-gpt": "Claude and GPT models",
}


def _parse_iso_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def _fraction(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


def _group_id(name: str) -> str:
    if name in GROUP_ID_BY_NAME:
        return GROUP_ID_BY_NAME[name]
    slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in name).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug or "antigravity"


def _bucket_window(bucket: dict[str, Any], window_key: str, now_ms: int) -> dict[str, Any]:
    key, label = WINDOW_KEYS[window_key]
    duration = WINDOW_MINS[window_key]
    frac = _fraction(bucket.get("remaining_fraction"))
    used = None if frac is None else round((1.0 - frac) * 100.0, 1)
    remain = None if frac is None else round(frac * 100.0, 1)
    reset_ms = _parse_iso_ms(bucket.get("reset_time"))
    return {
        "label": label,
        "bucketId": bucket.get("id"),
        "usedPercent": used,
        "remainingPercent": remain,
        "windowDurationMins": duration,
        "resetsAt": ms_to_seconds(reset_ms),
        "resetsAtMs": reset_ms,
        "resetsAtIso": iso_utc(reset_ms),
        "state": STATE_UNKNOWN,
        "confidence": "none",
        "evidence": "",
        "durationInferred": False,
        "remainingFraction": frac,
    }


def _empty_antigravity_window(label: str) -> dict[str, Any]:
    data = empty_window(label)
    data["bucketId"] = None
    data["remainingFraction"] = None
    return data


def normalize_groups(payload: dict[str, Any], now_ms: int) -> dict[str, dict[str, Any]]:
    """把 agy usage --json 解析成 {group_id: {id,label,description,fiveHour,weekly}}。"""
    command = payload.get("command") if isinstance(payload, dict) else None
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ValueError("agy usage 输出缺少 command.data.groups")

    result: dict[str, dict[str, Any]] = {}
    for raw_group in groups:
        if not isinstance(raw_group, dict):
            continue
        name = str(raw_group.get("name") or "").strip() or "Antigravity"
        gid = _group_id(name)
        windows: dict[str, dict[str, Any]] = {
            "fiveHour": _empty_antigravity_window("5H"),
            "weekly": _empty_antigravity_window("7D"),
        }
        buckets = raw_group.get("buckets") if isinstance(raw_group.get("buckets"), list) else []
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            window = str(bucket.get("window") or "").strip().lower()
            bucket_id = str(bucket.get("id") or "").lower()
            if window not in WINDOW_MINS:
                if "weekly" in bucket_id or "week" in bucket_id:
                    window = "weekly"
                elif "5h" in bucket_id:
                    window = "5h"
                else:
                    continue
            key, _ = WINDOW_KEYS[window]
            windows[key] = _bucket_window(bucket, window, now_ms)
        result[gid] = {
            "id": gid,
            "label": name,
            "description": str(raw_group.get("description") or ""),
            "fiveHour": windows["fiveHour"],
            "weekly": windows["weekly"],
        }
    if not result:
        raise ValueError("agy usage 输出没有可用分组")
    return result


def _apply_state(window: dict[str, Any], observations: list[dict[str, Any]], now_ms: int) -> dict[str, Any]:
    result = dict(window)
    reset_ms = result.get("resetsAtMs")
    remain = result.get("remainingPercent")
    used = result.get("usedPercent")
    exhausted = bool(
        (isinstance(used, (int, float)) and used >= 100)
        or (isinstance(remain, (int, float)) and remain <= 0)
    )
    if reset_ms is None:
        if isinstance(remain, (int, float)) and remain >= 99.95 and not exhausted:
            result.update(
                state=STATE_UNSTARTED,
                confidence="high",
                evidence="满额且未使用（服务端未返回重置时间）",
            )
        else:
            result.update(state=STATE_UNKNOWN, confidence="none", evidence="服务端未返回重置时间")
    elif observations:
        state, confidence, evidence = _classify(
            list(observations), now_ms, result.get("windowDurationMins"), exhausted
        )
        result.update(state=state, confidence=confidence, evidence=evidence)
    else:
        result.update(state=STATE_UNKNOWN, confidence="none", evidence="尚无有效观测")
    return result


class AntigravityService:
    """周期性执行 agy usage --json，并按分组提供与 Codex 同构的快照。"""

    def __init__(
        self,
        client: AntigravityClient | None = None,
        poll_interval: float = DEFAULT_POLL_SECONDS,
        clock: Callable[[], float] = time.time,
        stale_after: float | None = None,
        enabled: bool = True,
    ):
        self._client = client or AntigravityClient()
        self._clock = clock
        self._poll_interval = self._clamp_interval(poll_interval)
        self._stale_after = stale_after
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._read_lock = threading.Lock()
        self._read_generation = 0
        self._payload: dict[str, dict[str, Any]] | None = None
        self._group_order: list[str] = []
        self._observations: dict[str, dict[str, deque]] = {}
        self._last_success_s: float | None = None
        self._last_attempt_s: float | None = None
        self._last_error: dict[str, str] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _clamp_interval(value: float) -> float:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return DEFAULT_POLL_SECONDS
        return max(MIN_POLL_SECONDS, min(MAX_POLL_SECONDS, seconds))

    @property
    def client(self) -> AntigravityClient:
        return self._client

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def available(self) -> bool:
        return bool(getattr(self._client, "available", True))

    def known_groups(self) -> list[str]:
        """已成功读取到的分组顺序；尚未读取时为空。"""
        with self._lock:
            return list(self._group_order)

    @property
    def poll_interval(self) -> float:
        return self._poll_interval

    @property
    def stale_after(self) -> float:
        if self._stale_after is not None:
            return self._stale_after
        return max(self._poll_interval * 3, 90.0)

    @property
    def client_running(self) -> bool:
        return self.available

    def set_poll_interval(self, value: float) -> float:
        self._poll_interval = self._clamp_interval(value)
        return self._poll_interval

    def for_group(self, group: str) -> "AntigravityGroupView":
        return AntigravityGroupView(self, group)

    def _resolve_group(self, group: str | None) -> str:
        if group is not None and str(group).strip():
            return str(group).strip()
        if self._group_order:
            return self._group_order[0]
        return "gemini"

    def refresh(self, group: str | None = None) -> dict[str, Any]:
        """执行一次 agy usage 查询；成功更新全部分组，失败保留旧值。"""
        if not self._enabled:
            return self.snapshot(group)
        # 一次查询覆盖全部分组。等待锁期间已有查询完成时共享结果，
        # 下一次独立确认仍要重新查询。
        generation = self._read_generation
        with self._read_lock:
            if generation != self._read_generation:
                return self.snapshot(group)
            try:
                return self._refresh_all(group)
            finally:
                self._read_generation += 1

    def _refresh_all(self, group: str | None) -> dict[str, Any]:
        now_s = self._clock()
        self._last_attempt_s = now_s
        try:
            payload = self._client.run_usage()
            normalized = normalize_groups(payload, int(now_s * 1000))
        except AntigravityError as exc:
            self._last_error = exc.as_dict()
            return self.snapshot(group)
        except Exception:
            self._last_error = {"code": "process", "message": "读取 Antigravity 额度时发生异常"}
            return self.snapshot(group)

        with self._lock:
            for gid, data in normalized.items():
                obs = self._observations.setdefault(
                    gid, {"fiveHour": deque(maxlen=8), "weekly": deque(maxlen=8)}
                )
                for key in ("fiveHour", "weekly"):
                    window = data.get(key) or {}
                    reset_ms = window.get("resetsAtMs")
                    used = window.get("usedPercent")
                    if reset_ms is not None and used is not None:
                        history = obs[key]
                        # 旧窗口已过期后的新观测属于新窗口/重新滑动，不能把跨窗口历史
                        # 混进 _classify，否则会被误判成「多次观测固定」的 active。
                        if history and reset_ms > int(now_s * 1000):
                            previous_reset = history[-1].get("resetsAt")
                            if isinstance(previous_reset, (int, float)) and previous_reset <= int(now_s * 1000):
                                history.clear()
                        history.append(
                            {
                                "observedAtMs": int(now_s * 1000),
                                "resetsAt": reset_ms,
                                "used": used,
                            }
                        )
            self._payload = normalized
            self._group_order = list(normalized.keys())
            self._last_success_s = now_s
            self._last_error = None
        return self.snapshot(group)

    def _freshness(self, now_s: float) -> tuple[str, bool]:
        if self._last_success_s is None:
            return STATUS_UNAVAILABLE, False
        age = now_s - self._last_success_s
        if age > self.stale_after:
            return STATUS_STALE, False
        if self._last_error is not None:
            return STATUS_STALE, False
        return STATUS_LIVE, True

    def snapshot(self, group: str | None = None) -> dict[str, Any]:
        with self._lock:
            now_s = self._clock()
            now_ms = int(now_s * 1000)
            disabled = not self._enabled
            if disabled:
                status, valid = STATUS_UNAVAILABLE, False
                error = {"code": "disabled", "message": "Antigravity 已在配置中关闭"}
            else:
                status, valid = self._freshness(now_s)
                error = dict(self._last_error) if self._last_error else None
            payload = self._payload
            gid = self._resolve_group(group)
            label = GROUP_LABEL_BY_ID.get(gid, gid)
            description = ""
            five = _empty_antigravity_window("5H")
            weekly = _empty_antigravity_window("7D")
            if payload is not None:
                data = payload.get(gid)
                if data is None:
                    if status == STATUS_LIVE:
                        status, valid = STATUS_UNAVAILABLE, False
                        error = error or {"code": "group_missing", "message": f"agy 输出中没有分组：{gid}"}
                else:
                    label = str(data.get("label") or label)
                    description = str(data.get("description") or "")
                    obs = self._observations.get(gid) or {}
                    five = _apply_state(data["fiveHour"], list(obs.get("fiveHour") or []), now_ms)
                    weekly = _apply_state(data["weekly"], list(obs.get("weekly") or []), now_ms)
            if not disabled:
                if status == STATUS_UNAVAILABLE and error is None:
                    error = {"code": "no_data", "message": "尚未读取到 Antigravity 额度"}
                if status == STATUS_STALE and error is None:
                    error = {"code": "data_expired", "message": "最后一次成功的 Antigravity 额度数据已过期"}

            age = None if self._last_success_s is None else round(now_s - self._last_success_s, 1)
            return {
                "source": "agy",
                "provider": "antigravity",
                "group": gid,
                "groupLabel": label,
                "groupDescription": description,
                "status": status,
                "valid": valid,
                "stale": status == STATUS_STALE,
                "observedAt": iso_utc(int(self._last_success_s * 1000)) if self._last_success_s else None,
                "observedAtMs": int(self._last_success_s * 1000) if self._last_success_s else None,
                "lastAttemptAt": iso_utc(int(self._last_attempt_s * 1000)) if self._last_attempt_s else None,
                "dataAgeSeconds": age,
                "plan": {"planType": "antigravity", "limitId": gid, "limitName": label},
                "fiveHour": five,
                "weekly": weekly,
                "resetCredits": None,
                "error": error,
                "enabled": not disabled,
                "pollIntervalSeconds": self._poll_interval,
                "serverTime": iso_utc(now_ms),
            }

    def schedule(self, group: str | None = None, count: int = 4) -> dict[str, Any]:
        snapshot = self.snapshot(group)
        now_ms = int(self._clock() * 1000)
        five = snapshot["fiveHour"]
        confirmed = five.get("state") == STATE_ACTIVE
        result = build_schedule(now_ms, five.get("resetsAtMs"), count, confirmed=confirmed)
        result["usageStatus"] = snapshot["status"]
        result["stale"] = snapshot["status"] == STATUS_STALE
        result["windowState"] = five.get("state")
        result["provider"] = "antigravity"
        result["group"] = snapshot["group"]
        result["groupLabel"] = snapshot["groupLabel"]
        if result["status"] == SCHED_STATUS_EXPIRED:
            result["expiredAt"] = ms_to_seconds(five.get("resetsAtMs"))
        return result

    def status(self) -> dict[str, Any]:
        with self._lock:
            now_s = self._clock()
            now_ms = int(now_s * 1000)
            disabled = not self._enabled
            if disabled:
                status = "disabled"
                last_error = {"code": "disabled", "message": "Antigravity 已在配置中关闭"}
            else:
                status, _ = self._freshness(now_s)
                last_error = dict(self._last_error) if self._last_error else None
            groups = []
            for gid in self._group_order:
                snap = self.snapshot(gid)
                groups.append(
                    {
                        "id": gid,
                        "label": snap.get("groupLabel"),
                        "status": snap.get("status"),
                        "observedAt": snap.get("observedAt"),
                    }
                )
            return {
                "enabled": not disabled,
                "status": status,
                "available": self.available,
                "command": getattr(self._client, "command", None),
                "lastError": last_error,
                "pollIntervalSeconds": self._poll_interval,
                "groups": groups,
                "serverTime": iso_utc(now_ms),
            }

    # --- 后台轮询 -------------------------------------------------
    def start(self) -> None:
        if not self._enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="antigravity-poller", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:
                pass
            if self._stop.wait(self._poll_interval):
                break

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None


class AntigravityGroupView:
    """把 AntigravityService 适配成单个分组的 service 视图（心跳与 QQ 使用）。"""

    def __init__(self, service: AntigravityService, group: str):
        self._service = service
        self._group = group

    @property
    def group(self) -> str:
        return self._group

    def snapshot(self) -> dict[str, Any]:
        return self._service.snapshot(self._group)

    def refresh(self) -> dict[str, Any]:
        return self._service.refresh(self._group)

    def schedule(self, count: int = 4) -> dict[str, Any]:
        return self._service.schedule(self._group, count)
