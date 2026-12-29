"""未来 5H 刷新节点预测。

预测假设（必须在界面上说明，不能当作 Codex 服务器状态）：
    每个 5 小时窗口结束后，立即有有效请求启动下一轮窗口。

因此：
    第 1 个节点 = 服务端返回的实际重置时间（以及窗口状态是否可信）
    第 N 个节点 = 第 1 个节点 + (N-1) * 5 小时

当服务端没有给出真实重置时间，或者窗口已到期而新窗口尚未确认启动时，
本模块只返回明确的状态，不伪造时间表。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

WINDOW_SECONDS = 5 * 3600
WINDOW_MS = WINDOW_SECONDS * 1000
MIN_NODES = 1
MAX_NODES = 8
DEFAULT_NODES = 4

NODE_ACTUAL = "actual"          # 服务端返回的真实重置时间
NODE_PREDICTED = "predicted"    # 由 5 小时等差推算
NODE_ESTIMATED = "estimated"    # 服务端给了时间，但窗口尚未确认锚定

STATUS_LIVE = "live"                # 第 1 个节点可信
STATUS_UNCONFIRMED = "unconfirmed"  # 有重置时间但尚未确认窗口已锚定
STATUS_EXPIRED = "expired"          # 窗口已到期，新窗口未确认启动
STATUS_UNAVAILABLE = "unavailable"  # 拿不到真实重置时间

ASSUMPTION = "假设每次窗口结束后立即发送有效请求启动下一轮窗口"

MESSAGES = {
    STATUS_EXPIRED: {
        "title": "当前窗口已到期",
        "detail": "下一轮窗口尚未确认启动",
        "hint": "未来刷新时间等待校准",
    },
    STATUS_UNAVAILABLE: {
        "title": "暂无真实重置时间",
        "detail": "未从 Codex 读取到有效的 5H 重置时间",
        "hint": "可切换到手动模式指定时间基准",
    },
    STATUS_UNCONFIRMED: {
        "title": "窗口尚未确认锚定",
        "detail": "服务端返回的重置时间随读取推进，可能尚未真正启动窗口",
        "hint": "以下时间按该重置时间推算，需再次读取确认",
    },
}


def clamp_count(count: Any) -> int:
    """把外部传入的段数限制在 1..8。"""
    try:
        value = int(count)
    except (TypeError, ValueError):
        return DEFAULT_NODES
    return max(MIN_NODES, min(MAX_NODES, value))


def ms_to_seconds(value: int | None) -> int | None:
    return None if value is None else int(value // 1000)


def iso_utc(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def iso_local(ms: int, tz=None) -> str:
    """按指定时区（默认本机时区）输出带偏移量的 ISO 时间。"""
    moment = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    if tz is None:
        tz = moment.astimezone().tzinfo
    return moment.astimezone(tz).isoformat(timespec="seconds")


def build_schedule(
    now_ms: int,
    resets_at_ms: int | None,
    count: int = DEFAULT_NODES,
    *,
    confirmed: bool = True,
    window_seconds: int = WINDOW_SECONDS,
    tz=None,
) -> dict[str, Any]:
    """构造未来刷新节点表。

    confirmed=False 表示第一个节点的重置时间尚未被服务端确认为已锚定的窗口。
    """
    count = clamp_count(count)
    window_ms = window_seconds * 1000
    base: dict[str, Any] = {
        "generatedAt": iso_utc(now_ms),
        "generatedAtMs": now_ms,
        "windowSeconds": window_seconds,
        "assumption": ASSUMPTION,
        "count": count,
        "nodes": [],
    }

    if resets_at_ms is None:
        return {**base, "status": STATUS_UNAVAILABLE, "message": MESSAGES[STATUS_UNAVAILABLE]}

    if resets_at_ms <= now_ms:
        return {
            **base,
            "status": STATUS_EXPIRED,
            "actualResetsAt": ms_to_seconds(resets_at_ms),
            "message": MESSAGES[STATUS_EXPIRED],
        }

    nodes = []
    for index in range(count):
        at_ms = resets_at_ms + index * window_ms
        if index == 0:
            kind = NODE_ACTUAL if confirmed else NODE_ESTIMATED
        else:
            kind = NODE_PREDICTED
        nodes.append(
            {
                "index": index + 1,
                "at": ms_to_seconds(at_ms),
                "atMs": at_ms,
                "atLocal": iso_local(at_ms, tz),
                "kind": kind,
                "confirmed": kind == NODE_ACTUAL,
                "assumption": None if index == 0 else ASSUMPTION,
            }
        )

    status = STATUS_LIVE if confirmed else STATUS_UNCONFIRMED
    payload = {**base, "status": status, "nodes": nodes}
    if status == STATUS_UNCONFIRMED:
        payload["message"] = MESSAGES[STATUS_UNCONFIRMED]
    return payload
