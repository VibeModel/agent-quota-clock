"""QQ 机器人接入（内嵌版）：官方 API 推送 + 网关收消息 + 主动查询指令。

设计约束：
- 直接使用 QQ 官方机器人 AppID / ClientSecret，不依赖外部 qqbot 服务。
- 凭据只放在 data/qq_notify.json（已 gitignore）；日志不输出 token / 消息原文。
- 推送失败、网关断线都不影响额度轮询与到期心跳主链路。
- 查询指令只读：不开启/关闭心跳、不触发 ping、不兑换重置卡。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .credentials import qq_secret
from .qq_api import DEFAULT_API_BASE, DEFAULT_TOKEN_URL, QQApiError, QQBotClient
from .qq_gateway import QQGateway
from .usage_service import STATE_ACTIVE, STATUS_LIVE

logger = logging.getLogger(__name__)

NOTIFY_TICK_SECONDS = 5.0
HTTP_RETRIES = 2
RETRY_BASE_SECONDS = 60.0
RETRY_MAX_SECONDS = 600.0
MAX_NOTIFIED_KEYS = 300
# 同一窗口的锚点毫秒级修正（如 ping 后服务端再微调 1 秒）不算新一次刷新。
REFRESH_DRIFT_TOLERANCE_MS = 5 * 60 * 1000
MAX_REPLY_CHARS = 480
DEFAULT_SCHEDULE_COUNT = 4
AG_GROUP_SHORT = {"gemini": "Gemini", "claude-gpt": "Claude/GPT"}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "appId": "",
    "clientSecret": "",
    "tokenUrl": DEFAULT_TOKEN_URL,
    "apiBase": DEFAULT_API_BASE,
    "targetType": "c2c",
    "targetId": "",
    "learnTarget": False,
    "pushAllowlist": {"c2c": [], "group": []},
    "commandAllowlist": {"c2c": [], "group": []},
    "events": {
        "windowRefreshed": True,
        "heartbeatFused": True,
        "heartbeatRecovered": True,
        "heartbeatStale": True,
        "beforeRefreshMin": 0,
    },
}


def _merge_config(raw: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        raw = {}
    for key in ("appId", "tokenUrl", "apiBase", "targetType", "targetId"):
        if key in raw and raw[key] is not None:
            cfg[key] = str(raw[key])
    if "enabled" in raw:
        cfg["enabled"] = raw["enabled"] is True
    if cfg["tokenUrl"] != DEFAULT_TOKEN_URL or cfg["apiBase"] != DEFAULT_API_BASE:
        cfg["enabled"] = False
    cfg["learnTarget"] = raw.get("learnTarget") is True
    push = raw.get("pushAllowlist")
    if isinstance(push, dict):
        for key in ("c2c", "group"):
            items = push.get(key)
            if isinstance(items, list):
                cfg["pushAllowlist"][key] = [i.strip() for i in items if isinstance(i, str) and i.strip() not in ("", "*")]
    allow = raw.get("commandAllowlist")
    if isinstance(allow, dict):
        for key in ("c2c", "group"):
            items = allow.get(key)
            if isinstance(items, list):
                cfg["commandAllowlist"][key] = [str(item).strip() for item in items if str(item).strip()]
    events = raw.get("events")
    if isinstance(events, dict):
        for key in ("windowRefreshed", "heartbeatFused", "heartbeatRecovered", "heartbeatStale"):
            if key in events:
                cfg["events"][key] = bool(events[key])
        if "beforeRefreshMin" in events:
            try:
                cfg["events"]["beforeRefreshMin"] = max(0.0, float(events["beforeRefreshMin"]))
            except (TypeError, ValueError):
                pass
    if not cfg["appId"]:
        cfg["appId"] = os.environ.get("QQ_APP_ID", "")
    if cfg["enabled"] and cfg["appId"]:
        cfg["clientSecret"] = qq_secret(cfg["appId"])
    if not str(cfg.get("targetType") or "").strip():
        cfg["targetType"] = "c2c"
    return cfg


def load_qq_config(path: Path) -> dict[str, Any]:
    """读取本地 QQ 配置；文件不存在或损坏时返回默认（关闭）配置。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    return _merge_config(raw)


def _fmt_time(value: Any) -> str:
    """把毫秒时间戳或 ISO 时间转为本地 MM-DD HH:MM。"""
    if value is None:
        return "—"
    try:
        if isinstance(value, (int, float)):
            seconds = value / 1000.0 if abs(value) > 1e11 else float(value)
            moment = datetime.fromtimestamp(seconds).astimezone()
        elif isinstance(value, str):
            moment = datetime.fromisoformat(value).astimezone()
        else:
            return "—"
    except (ValueError, OSError, OverflowError):
        return "—"
    return moment.strftime("%m-%d %H:%M")


def _fmt_pct(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    return f"{value:g}%"


def _clip(text: str, limit: int = MAX_REPLY_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ag_prefix(group: str) -> str:
    return f"[Antigravity·{AG_GROUP_SHORT.get(group, group)}]"


def format_usage(snapshot: dict[str, Any], source: str | None = None) -> str:
    if source is None:
        source = "Antigravity" if snapshot.get("provider") == "antigravity" else "Codex"
    status = snapshot.get("status") or "unknown"
    five = snapshot.get("fiveHour") or {}
    weekly = snapshot.get("weekly") or {}
    lines = [
        f"{source} 额度（{status}）",
        f"5H：已用 {_fmt_pct(five.get('usedPercent'))}，剩余 {_fmt_pct(five.get('remainingPercent'))}，"
        f"重置 {_fmt_time(five.get('resetsAtMs'))}，状态 {five.get('state') or 'unknown'}",
        f"7D：已用 {_fmt_pct(weekly.get('usedPercent'))}，剩余 {_fmt_pct(weekly.get('remainingPercent'))}，"
        f"重置 {_fmt_time(weekly.get('resetsAtMs'))}",
        f"数据更新：{_fmt_time(snapshot.get('observedAt'))}",
    ]
    if status != STATUS_LIVE:
        lines.append("提示：数据不是 live 状态，可能已过期。")
    return _clip("\n".join(lines))


def format_status(hb: dict[str, Any], source: str = "Codex") -> str:
    enabled = "开启" if hb.get("enabled") else "关闭"
    phase_text = hb.get("phaseText") or hb.get("phase") or "—"
    phase = hb.get("phase") or "—"
    fused = hb.get("fusedReason")
    if fused:
        until = _fmt_time(hb.get("fusedUntil"))
        fused_text = f"{fused}（预计 {until} 自动恢复）"
    else:
        fused_text = "无"
    lines = [
        f"{source} 心跳状态",
        f"开关：{enabled} · 阶段：{phase_text}（{phase}）",
        f"今日心跳：{hb.get('todayCount', 0)}/{hb.get('maxPerDay', '—')} · 演练：{'是' if hb.get('dryRun') else '否'}",
        f"熔断：{fused_text}",
        f"上次成功：{_fmt_time(hb.get('lastSuccessAt'))} · 停摆告警：{'是' if hb.get('stale') else '否'}",
        f"下次动作：{_fmt_time(hb.get('nextActionAt'))}",
    ]
    last_result = hb.get("lastResult")
    if isinstance(last_result, dict) and last_result.get("ok") is False:
        lines.append(f"上次失败：{last_result.get('error') or '未知'}")
    return _clip("\n".join(lines))


def format_schedule(schedule: dict[str, Any], source: str = "Codex") -> str:
    nodes = schedule.get("nodes") or []
    status = schedule.get("status") or "unknown"
    if not nodes:
        return _clip(f"{source} 刷新日程：暂无可用时间表（{status}）。")
    kind_text = {"actual": "实际", "predicted": "预测", "estimated": "估算"}
    lines = [
        f"{source} 5H 刷新日程（{len(nodes)} 个，窗口状态 {schedule.get('windowState') or 'unknown'}）",
    ]
    for node in nodes:
        index = node.get("index", "?")
        at_text = _fmt_time(node.get("atMs"))
        kind = kind_text.get(node.get("kind"), node.get("kind") or "—")
        lines.append(f"{index}. {at_text}（{kind}）")
    lines.append("预测假设：到期后立即发一次请求启动下一轮窗口。")
    return _clip("\n".join(lines))


def _format_window_refreshed(resets_ms: int, used: Any, weekly_left: Any, source: str = "Codex") -> str:
    parts = [f"{source} 5H 窗口已刷新：新重置时间 {_fmt_time(resets_ms)}"]
    if isinstance(used, (int, float)) and not isinstance(used, bool):
        parts.append(f"当前已用 {_fmt_pct(used)}")
    if isinstance(weekly_left, (int, float)) and not isinstance(weekly_left, bool):
        parts.append(f"7D 剩余 {_fmt_pct(weekly_left)}")
    return "，".join(parts) + "。"


def _format_before_refresh(resets_ms: int, used: Any, minutes: float, source: str = "Codex") -> str:
    text = f"{source} 5H 窗口将在约 {int(round(minutes))} 分钟后刷新（{_fmt_time(resets_ms)}）"
    if isinstance(used, (int, float)) and not isinstance(used, bool):
        text += f"，当前已用 {_fmt_pct(used)}"
    return text + "。"


def _format_fused(hb: dict[str, Any], source: str = "Codex", login: str = "Codex 登录态") -> str:
    reason = hb.get("fusedReason") or "未知原因"
    until = _fmt_time(hb.get("fusedUntil"))
    return f"{source} 到期心跳已熔断：{reason}；预计 {until} 自动解除。请检查 {login}。"


def _format_recovered(hb: dict[str, Any], source: str = "Codex") -> str:
    phase_text = hb.get("phaseText") or hb.get("phase") or "—"
    last_success = _fmt_time(hb.get("lastSuccessAt"))
    return f"{source} 到期心跳已解除熔断，当前阶段：{phase_text}，上次成功：{last_success}。"


def _format_stale(hb: dict[str, Any], source: str = "Codex", login: str = "登录态与本地服务") -> str:
    last_success = _fmt_time(hb.get("lastSuccessAt"))
    return f"{source} 到期心跳可能已停摆：已超过 11 小时没有成功记录（上次成功 {last_success}），请检查 {login}。"


def format_antigravity_usage(service: Any, groups: list[str]) -> str:
    lines = ["Antigravity 额度"]
    observed: Any = None
    for gid in groups:
        try:
            snapshot = service.snapshot(gid)
        except Exception:
            lines.append(f"{_ag_prefix(gid)} 读取失败")
            continue
        if not isinstance(snapshot, dict):
            lines.append(f"{_ag_prefix(gid)} 读取失败")
            continue
        status = snapshot.get("status") or "unknown"
        if observed is None:
            observed = snapshot.get("observedAt")
        five = snapshot.get("fiveHour") or {}
        weekly = snapshot.get("weekly") or {}
        lines.append(f"{_ag_prefix(gid)}（{status}）")
        lines.append(
            f"5H：已用 {_fmt_pct(five.get('usedPercent'))}，剩余 {_fmt_pct(five.get('remainingPercent'))}，"
            f"重置 {_fmt_time(five.get('resetsAtMs'))}，状态 {five.get('state') or 'unknown'}"
        )
        lines.append(
            f"7D：已用 {_fmt_pct(weekly.get('usedPercent'))}，剩余 {_fmt_pct(weekly.get('remainingPercent'))}，"
            f"重置 {_fmt_time(weekly.get('resetsAtMs'))}"
        )
        error = snapshot.get("error")
        if isinstance(error, dict) and status != STATUS_LIVE:
            lines.append("提示：" + str(error.get("message") or error.get("code") or "数据不可用"))
    lines.append(f"数据更新：{_fmt_time(observed)}")
    return _clip("\n".join(lines))


def format_antigravity_status(heartbeats: dict[str, Any], groups: list[str]) -> str:
    lines = ["Antigravity 心跳状态"]
    for gid in groups:
        hb = heartbeats.get(gid)
        prefix = _ag_prefix(gid)
        if hb is None or not hasattr(hb, "status"):
            lines.append(f"{prefix} 未启用（未配置心跳）")
            continue
        try:
            st = hb.status()
        except Exception:
            lines.append(f"{prefix} 状态读取失败")
            continue
        if not isinstance(st, dict):
            lines.append(f"{prefix} 状态读取失败")
            continue
        enabled = "开启" if st.get("enabled") else "关闭"
        phase = f"{st.get('phaseText') or st.get('phase') or '—'}({st.get('phase') or '—'})"
        bits = [
            f"{prefix} {enabled} · {phase}",
            f"今日 {st.get('todayCount', 0)}/{st.get('maxPerDay', '—')}",
        ]
        if st.get("dryRun"):
            bits.append("演练")
        fused = st.get("fusedReason")
        if fused:
            bits.append(f"熔断：{fused}（至 {_fmt_time(st.get('fusedUntil'))}）")
        else:
            bits.append("熔断：无")
        bits.append("停摆：" + ("是" if st.get("stale") else "否"))
        if st.get("nextActionAt"):
            bits.append("下次 " + _fmt_time(st.get("nextActionAt")))
        lines.append(" · ".join(bits))
    return _clip("\n".join(lines))


def format_antigravity_schedule(service: Any, groups: list[str], count: int) -> str:
    lines = ["Antigravity 5H 刷新日程"]
    kind_text = {"actual": "实际", "predicted": "预测", "estimated": "估算"}
    for gid in groups:
        try:
            sched = service.schedule(gid, count)
        except Exception:
            lines.append(f"{_ag_prefix(gid)} 日程读取失败")
            continue
        if not isinstance(sched, dict):
            lines.append(f"{_ag_prefix(gid)} 日程读取失败")
            continue
        nodes = sched.get("nodes") or []
        if not nodes:
            lines.append(f"{_ag_prefix(gid)} 暂无可用时间表（{sched.get('status') or 'unknown'}）")
            continue
        parts = []
        for node in nodes:
            kind = kind_text.get(node.get("kind"), node.get("kind") or "—")
            parts.append(f"{node.get('index', '?')}. {_fmt_time(node.get('atMs'))}（{kind}）")
        lines.append(f"{_ag_prefix(gid)} " + "；".join(parts))
    lines.append("预测假设：到期后立即发一次请求启动下一轮窗口。")
    return _clip("\n".join(lines))


class QQNotifier:
    """内嵌 QQ 机器人：定时推送事件、网关收命令并回复、只读查询。"""

    def __init__(
        self,
        service: Any,
        heartbeat: Any,
        config_path: Path,
        state_path: Path,
        *,
        clock: Callable[[], float] = time.time,
        tick_seconds: float = NOTIFY_TICK_SECONDS,
        client_factory: Callable[[dict[str, Any]], Any] | None = None,
        antigravity: Any | None = None,
        antigravity_groups: list[str] | None = None,
        antigravity_heartbeats: dict[str, Any] | None = None,
    ):
        self._service = service
        self._heartbeat = heartbeat
        self._antigravity = antigravity
        self._antigravity_groups = (
            list(antigravity_groups)
            if antigravity_groups is not None
            else (["gemini", "claude-gpt"] if antigravity is not None else [])
        )
        self._antigravity_heartbeats = dict(antigravity_heartbeats or {})
        self._config_path = Path(config_path)
        self._state_path = Path(state_path)
        self._clock = clock
        self._tick_seconds = max(1.0, tick_seconds)
        self._lock = threading.RLock()
        self._config_lock = threading.Lock()
        self._client_lock = threading.Lock()
        self._client_factory = client_factory or self._default_client
        self._client: Any = None
        self._client_key: tuple[str, str, str, str] | None = None
        self._config_mtime: int | None = None
        self._config: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self._state: dict[str, Any] = self._empty_state()
        self._load_state()
        self.reload_config(force=True)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._gateway: QQGateway | None = None

    @staticmethod
    def _default_client(cfg: dict[str, Any]) -> QQBotClient:
        return QQBotClient(
            str(cfg.get("appId") or ""),
            str(cfg.get("clientSecret") or ""),
            token_url=str(cfg.get("tokenUrl") or DEFAULT_TOKEN_URL),
            api_base=str(cfg.get("apiBase") or DEFAULT_API_BASE),
        )

    # --- 生命周期 ---------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._gateway = QQGateway(self._gateway_client, self.handle_inbound)
        self._gateway.start()
        self._thread = threading.Thread(target=self._loop, name="qq-notify", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        if self._gateway is not None:
            self._gateway.stop()
            self._gateway = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logger.warning("qq notify tick failed", exc_info=False)
            if self._stop.wait(self._tick_seconds):
                break

    def status(self) -> dict[str, Any]:
        cfg = self.config()
        gateway = self._gateway.status() if self._gateway is not None else {"connected": False, "ready": False, "lastError": None}
        return {
            "enabled": bool(cfg.get("enabled")),
            "configured": self._ready(cfg),
            "gatewayConnected": gateway["connected"],
            "gatewayReady": gateway["ready"],
            "lastError": gateway["lastError"],
        }

    # --- 配置与客户端 -----------------------------------------------
    def reload_config(self, force: bool = False) -> dict[str, Any]:
        with self._config_lock:
            try:
                mtime = self._config_path.stat().st_mtime_ns
            except OSError:
                mtime = None
            if force or mtime != self._config_mtime:
                self._config = load_qq_config(self._config_path)
                self._config_mtime = mtime
            return self._config

    def config(self) -> dict[str, Any]:
        return self.reload_config()

    @staticmethod
    def _ready(cfg: dict[str, Any]) -> bool:
        return bool(cfg.get("enabled")) and bool(str(cfg.get("appId") or "").strip()) and bool(
            str(cfg.get("clientSecret") or "").strip()
        )

    def _get_client(self, cfg: dict[str, Any]) -> Any:
        if not str(cfg.get("appId") or "").strip() or not str(cfg.get("clientSecret") or "").strip():
            return None
        key = (
            str(cfg.get("appId")),
            str(cfg.get("clientSecret")),
            str(cfg.get("tokenUrl") or DEFAULT_TOKEN_URL),
            str(cfg.get("apiBase") or DEFAULT_API_BASE),
        )
        with self._client_lock:
            if self._client is None or self._client_key != key:
                self._client = self._client_factory(cfg)
                if isinstance(self._client, QQBotClient):
                    def authorize(path, payload):
                        from urllib.parse import unquote
                        current = self.reload_config(force=True)
                        if not self._ready(current) or current["appId"] != cfg["appId"]:
                            return False
                        kind = "c2c" if path.startswith("/v2/users/") else "group"
                        tid = unquote(path.split("/")[-2])
                        if payload and payload.get("msg_id"):
                            return self.is_allowed(kind, tid)
                        return self._resolve_target(current) == (kind, tid)
                    self._client.authorize = authorize
                self._client_key = key
            return self._client

    def _gateway_client(self) -> Any:
        cfg = self.config()
        if not self._ready(cfg):
            return None
        return self._get_client(cfg)

    # --- 状态 -------------------------------------------------------
    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "initialized": False,
            "lastFiveResetsMs": None,
            "lastFusedKey": None,
            "lastTarget": None,
            "notified": [],
            "pending": {},
            "sources": {},
        }

    def _load_state(self) -> None:
        state = self._empty_state()
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            state["initialized"] = bool(raw.get("initialized"))
            value = raw.get("lastFiveResetsMs")
            if isinstance(value, (int, float)):
                state["lastFiveResetsMs"] = int(value)
            if isinstance(raw.get("lastFusedKey"), str):
                state["lastFusedKey"] = raw["lastFusedKey"]
            last_target = raw.get("lastTarget")
            if isinstance(last_target, dict):
                kind = str(last_target.get("type") or "").strip().lower()
                tid = str(last_target.get("id") or "").strip()
                if kind in ("c2c", "group") and tid:
                    state["lastTarget"] = {"type": kind, "id": tid}
            notified = raw.get("notified")
            if isinstance(notified, list):
                state["notified"] = [str(item) for item in notified][-MAX_NOTIFIED_KEYS:]
            pending = raw.get("pending")
            if isinstance(pending, dict):
                state["pending"] = pending
            sources = raw.get("sources")
            if isinstance(sources, dict):
                clean: dict[str, dict[str, Any]] = {}
                for name, value in sources.items():
                    if not isinstance(name, str) or not isinstance(value, dict):
                        continue
                    resets = value.get("lastFiveResetsMs")
                    fused = value.get("lastFusedKey")
                    clean[name] = {
                        "initialized": bool(value.get("initialized")),
                        "lastFiveResetsMs": int(resets) if isinstance(resets, (int, float)) else None,
                        "lastFusedKey": fused if isinstance(fused, str) else None,
                    }
                state["sources"] = clean
        self._state = state

    def _save_state(self) -> None:
        state = self._state
        if len(state["notified"]) > MAX_NOTIFIED_KEYS:
            state["notified"] = state["notified"][-MAX_NOTIFIED_KEYS:]
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self._state_path)
        except OSError:
            pass

    def record_inbound_target(self, target_type: str, target_id: str) -> None:
        kind = str(target_type or "").strip().lower()
        tid = str(target_id or "").strip()
        if kind not in ("c2c", "group") or not tid:
            return
        cfg = self.config()
        if not cfg["learnTarget"] or cfg["targetId"] or tid not in cfg["pushAllowlist"][kind]:
            return
        target = {"type": kind, "id": tid}
        with self._lock:
            if self._state.get("lastTarget") != target:
                self._state["lastTarget"] = target
                self._save_state()

    # --- 推送 -------------------------------------------------------
    def _already_notified(self, key: str) -> bool:
        return key in self._state["notified"]

    def _mark_notified(self, key: str) -> None:
        if key not in self._state["notified"]:
            self._state["notified"].append(key)
        self._state["pending"].pop(key, None)

    def _resolve_target(self, cfg: dict[str, Any]) -> tuple[str, str]:
        target_type = str(cfg.get("targetType") or "c2c").strip().lower()
        target_id = str(cfg.get("targetId") or "").strip()
        if not self._ready(cfg):
            return target_type, ""
        if target_id:
            allowed = cfg["pushAllowlist"].get(target_type, [])
            return target_type, target_id if target_id in allowed else ""
        if not cfg["learnTarget"]:
            return target_type, ""
        last_target = self._state.get("lastTarget")
        if isinstance(last_target, dict):
            kind = str(last_target.get("type") or "").strip().lower()
            tid = str(last_target.get("id") or "").strip()
            if tid in cfg["pushAllowlist"].get(kind, []):
                return kind, tid
        return target_type, ""

    def _send_with_retries(self, cfg: dict[str, Any], content: str) -> None:
        client = self._get_client(cfg)
        if client is None:
            raise QQApiError("credentials_missing")
        target_type, target_id = self._resolve_target(cfg)
        if not target_id:
            raise QQApiError("no_target")
        last_error: Exception | None = None
        for _ in range(HTTP_RETRIES + 1):
            current = self.reload_config(force=True)
            if self._resolve_target(current) != (target_type, target_id) or current["appId"] != cfg["appId"]:
                raise QQApiError("revoked")
            try:
                client.send_message(target_type, target_id, content)
                return
            except Exception as exc:
                last_error = exc
        raise QQApiError("send_failed") from last_error

    def _collect_events(self, cfg: dict[str, Any], snapshot: dict[str, Any], hb: dict[str, Any], now: float) -> list[dict[str, str]]:
        state = self._state
        events_cfg = cfg.get("events") or {}
        events: list[dict[str, str]] = []
        now_ms = int(now * 1000)

        five = snapshot.get("fiveHour") or {}
        resets_ms = five.get("resetsAtMs")
        active_anchor = None
        if (
            snapshot.get("status") == STATUS_LIVE
            and five.get("state") == STATE_ACTIVE
            and five.get("confidence") != "low"
            and isinstance(resets_ms, (int, float))
            and int(resets_ms) > now_ms
        ):
            active_anchor = int(resets_ms)

        if not state.get("initialized"):
            state["initialized"] = True
            state["lastFiveResetsMs"] = active_anchor
        elif active_anchor is not None:
            previous = state.get("lastFiveResetsMs")
            if previous != active_anchor:
                state["lastFiveResetsMs"] = active_anchor
                drift = abs(active_anchor - previous) if isinstance(previous, (int, float)) else None
                if events_cfg.get("windowRefreshed", True) and (
                    drift is None or drift > REFRESH_DRIFT_TOLERANCE_MS
                ):
                    weekly_left = (snapshot.get("weekly") or {}).get("remainingPercent")
                    events.append(
                        {
                            "kind": "window_refreshed",
                            "key": f"refresh:{active_anchor}",
                            "content": _format_window_refreshed(active_anchor, five.get("usedPercent"), weekly_left),
                        }
                    )
            before_min = events_cfg.get("beforeRefreshMin") or 0
            if isinstance(before_min, (int, float)) and before_min > 0:
                lead_ms = int(before_min * 60000)
                if active_anchor - lead_ms <= now_ms < active_anchor:
                    key = f"before:{active_anchor}"
                    if not self._already_notified(key):
                        events.append(
                            {
                                "kind": "before_refresh",
                                "key": key,
                                "content": _format_before_refresh(active_anchor, five.get("usedPercent"), before_min),
                            }
                        )

        enabled = bool(hb.get("enabled"))
        fused_reason = hb.get("fusedReason")
        if enabled and fused_reason:
            fused_key = "fused:" + str(hb.get("fusedAt") or fused_reason)
            if events_cfg.get("heartbeatFused", True) and not self._already_notified(fused_key):
                events.append({"kind": "heartbeat_fused", "key": fused_key, "content": _format_fused(hb)})
            state["lastFusedKey"] = fused_key
        else:
            previous_fused_key = state.get("lastFusedKey")
            if previous_fused_key:
                recovered_key = "recovered:" + str(previous_fused_key)
                if events_cfg.get("heartbeatRecovered", True) and not self._already_notified(recovered_key):
                    events.append(
                        {"kind": "heartbeat_recovered", "key": recovered_key, "content": _format_recovered(hb)}
                    )
                state["lastFusedKey"] = None

        if enabled and hb.get("stale"):
            stale_key = "stale:" + str(hb.get("lastSuccessAt") or "none")
            if events_cfg.get("heartbeatStale", True) and not self._already_notified(stale_key):
                events.append({"kind": "heartbeat_stale", "key": stale_key, "content": _format_stale(hb)})

        return events

    def _collect_antigravity_events(self, cfg: dict[str, Any], now: float) -> list[dict[str, str]]:
        ag = self._antigravity
        if ag is None or not self._antigravity_groups:
            return []
        state = self._state
        sources = state.setdefault("sources", {})
        events_cfg = cfg.get("events") or {}
        events: list[dict[str, str]] = []
        now_ms = int(now * 1000)
        for group in self._antigravity_groups:
            try:
                snapshot = ag.snapshot(group)
            except Exception:
                continue
            if not isinstance(snapshot, dict):
                continue
            scope_key = f"antigravity:{group}"
            scope = sources.get(scope_key)
            if not isinstance(scope, dict):
                scope = {"initialized": False, "lastFiveResetsMs": None, "lastFusedKey": None}
                sources[scope_key] = scope
            source_label = _ag_prefix(group)
            five = snapshot.get("fiveHour") or {}
            resets_ms = five.get("resetsAtMs")
            active_anchor = None
            if (
                snapshot.get("status") == STATUS_LIVE
                and five.get("state") == STATE_ACTIVE
                and five.get("confidence") != "low"
                and isinstance(resets_ms, (int, float))
                and int(resets_ms) > now_ms
            ):
                active_anchor = int(resets_ms)

            if not scope.get("initialized"):
                # 新接入的分组首次观测只建基线，不补推历史刷新事件。
                scope["initialized"] = True
                scope["lastFiveResetsMs"] = active_anchor
            elif active_anchor is not None:
                previous = scope.get("lastFiveResetsMs")
                if previous != active_anchor:
                    scope["lastFiveResetsMs"] = active_anchor
                    drift = abs(active_anchor - previous) if isinstance(previous, (int, float)) else None
                    if events_cfg.get("windowRefreshed", True) and (
                        drift is None or drift > REFRESH_DRIFT_TOLERANCE_MS
                    ):
                        weekly_left = (snapshot.get("weekly") or {}).get("remainingPercent")
                        events.append(
                            {
                                "kind": "window_refreshed",
                                "key": f"refresh:{scope_key}:{active_anchor}",
                                "content": _format_window_refreshed(
                                    active_anchor, five.get("usedPercent"), weekly_left, source=source_label
                                ),
                            }
                        )
                before_min = events_cfg.get("beforeRefreshMin") or 0
                if isinstance(before_min, (int, float)) and before_min > 0:
                    lead_ms = int(before_min * 60000)
                    if active_anchor - lead_ms <= now_ms < active_anchor:
                        key = f"before:{scope_key}:{active_anchor}"
                        if not self._already_notified(key):
                            events.append(
                                {
                                    "kind": "before_refresh",
                                    "key": key,
                                    "content": _format_before_refresh(
                                        active_anchor, five.get("usedPercent"), before_min, source=source_label
                                    ),
                                }
                            )

            hb = self._antigravity_heartbeats.get(group)
            if hb is None or not hasattr(hb, "status"):
                continue
            try:
                hb_status = hb.status()
            except Exception:
                hb_status = None
            if not isinstance(hb_status, dict):
                continue
            enabled = bool(hb_status.get("enabled"))
            fused_reason = hb_status.get("fusedReason")
            if enabled and fused_reason:
                fused_key = f"fused:{scope_key}:{hb_status.get('fusedAt') or fused_reason}"
                if events_cfg.get("heartbeatFused", True) and not self._already_notified(fused_key):
                    events.append(
                        {
                            "kind": "heartbeat_fused",
                            "key": fused_key,
                            "content": _format_fused(
                                hb_status,
                                source=source_label,
                                login="Antigravity 登录态（agy login）",
                            ),
                        }
                    )
                scope["lastFusedKey"] = fused_key
            else:
                previous_fused_key = scope.get("lastFusedKey")
                if previous_fused_key:
                    recovered_key = f"recovered:{scope_key}:{previous_fused_key}"
                    if events_cfg.get("heartbeatRecovered", True) and not self._already_notified(recovered_key):
                        events.append(
                            {
                                "kind": "heartbeat_recovered",
                                "key": recovered_key,
                                "content": _format_recovered(hb_status, source=source_label),
                            }
                        )
                    scope["lastFusedKey"] = None
            if enabled and hb_status.get("stale"):
                stale_key = f"stale:{scope_key}:{hb_status.get('lastSuccessAt') or 'none'}"
                if events_cfg.get("heartbeatStale", True) and not self._already_notified(stale_key):
                    events.append(
                        {
                            "kind": "heartbeat_stale",
                            "key": stale_key,
                            "content": _format_stale(
                                hb_status,
                                source=source_label,
                                login="Antigravity 登录态（agy login）与本地服务",
                            ),
                        }
                    )
        return events

    def tick(self, now: float | None = None) -> list[str]:
        with self._lock:
            cfg = self.reload_config(force=True)
            original = json.dumps(self._state, sort_keys=True, ensure_ascii=False)
            kind, tid = self._resolve_target(cfg)
            destination = [cfg["appId"], kind, tid]
            if not tid or cfg["targetId"]:
                self._state["lastTarget"] = None
            for key, item in list(self._state["pending"].items()):
                if not tid or not isinstance(item, dict) or item.get("destination") != destination:
                    self._mark_notified(key)
            if not self._ready(cfg):
                if original != json.dumps(self._state, sort_keys=True, ensure_ascii=False):
                    self._save_state()
                return []
            now = self._clock() if now is None else now
            snapshot = self._service.snapshot()
            hb = self._heartbeat.status()
            state = self._state
            events = self._collect_events(cfg, snapshot, hb, now)
            events = events + self._collect_antigravity_events(cfg, now)
            known_keys = {event["key"] for event in events}
            retry_events: list[dict[str, str]] = []
            for key, record in state["pending"].items():
                if key in known_keys or self._already_notified(key):
                    continue
                if isinstance(record, dict):
                    retry_events.append(
                        {
                            "kind": str(record.get("kind") or "retry"),
                            "key": key,
                            "content": str(record.get("content") or ""),
                        }
                    )
            events = retry_events + events
            sent: list[str] = []
            for event in events:
                key = event["key"]
                if self._already_notified(key):
                    continue
                if not tid:
                    continue
                pending = state["pending"].get(key)
                if isinstance(pending, dict) and now < float(pending.get("nextAt") or 0):
                    continue
                try:
                    self._send_with_retries(cfg, event["content"])
                except Exception:
                    record = pending if isinstance(pending, dict) else {"attempts": 0}
                    attempts = int(record.get("attempts") or 0) + 1
                    if attempts >= 5 or self._resolve_target(self.config()) != (kind, tid):
                        self._mark_notified(key)
                        continue
                    state["pending"][key] = {
                        "destination": destination,
                        "kind": event["kind"],
                        "content": event["content"],
                        "attempts": attempts,
                        "nextAt": now + min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * attempts),
                    }
                    logger.warning("qq notification failed, attempt %s", attempts)
                    continue
                self._mark_notified(key)
                sent.append(event["kind"])
                logger.info("qq notification sent")
            for key in list(state["pending"].keys()):
                if self._already_notified(key):
                    state["pending"].pop(key, None)
            if json.dumps(state, sort_keys=True, ensure_ascii=False) != original:
                self._save_state()
            return sent

    # --- 入站消息与查询 ---------------------------------------------
    def is_allowed(self, target_type: str, target_id: str) -> bool:
        cfg = self.config()
        allow = cfg.get("commandAllowlist") or {}
        kind = (target_type or "").strip().lower()
        items = allow.get(kind) if isinstance(allow, dict) else None
        if not isinstance(items, list) or not items:
            return False
        allowed = {str(item).strip() for item in items if str(item).strip()}
        if "*" in allowed:
            allowed.discard("*")
        return (target_id or "").strip() in allowed

    @staticmethod
    def _parse_command_full(content: str) -> tuple[str, int | None, str]:
        text = (content or "").strip()
        lower = text.lower()
        if lower.startswith("/codex"):
            text = text[len("/codex"):].strip()
        if text.startswith("@"):
            parts = text.split(maxsplit=1)
            text = parts[1].strip() if len(parts) > 1 else ""
        tokens = text.split()
        if not tokens:
            return "usage", None, "codex"
        raw = tokens[0].lower()
        rest = tokens[1:]
        provider = "codex"
        if rest and rest[0].lower() == "ag":
            provider = "antigravity"
            rest = rest[1:]
        arg = rest[0] if rest else None
        mapping = {
            "额度": "usage",
            "usage": "usage",
            "quota": "usage",
            "状态": "status",
            "status": "status",
            "日程": "schedule",
            "schedule": "schedule",
            "刷新": "refresh",
            "refresh": "refresh",
            "帮助": "help",
            "help": "help",
            "?": "help",
            "？": "help",
        }
        command = mapping.get(raw)
        if command == "schedule":
            try:
                count = int(arg) if arg is not None else DEFAULT_SCHEDULE_COUNT
            except (TypeError, ValueError):
                count = DEFAULT_SCHEDULE_COUNT
            return command, max(1, min(8, count)), provider
        return command or "unknown", None, provider

    @staticmethod
    def _parse_command(content: str) -> tuple[str, int | None]:
        command, arg, _provider = QQNotifier._parse_command_full(content)
        return command, arg

    @staticmethod
    def _help_text(antigravity: bool = False) -> str:
        if antigravity:
            return _clip(
                "Antigravity 指令（后缀 ag）：\n"
                "额度 ag —— 查看 Gemini Models 与 Claude/GPT 两组 5H / 7D 额度\n"
                "状态 ag —— 查看两组心跳开关、阶段、熔断与停摆状态\n"
                "日程 ag [1-8] —— 查看两组未来 5H 刷新节点（预测）\n"
                "刷新 ag —— 只读刷新 agy usage（不消耗模型额度）\n"
                "帮助 ag —— 显示本帮助\n"
                "不带 ag 的指令仍查询 Codex"
            )
        return _clip(
            "Agent Quota Clock 指令：\n"
            "额度 —— 查看 5H / 7D 已用、剩余与重置时间\n"
            "状态 —— 查看心跳开关、阶段、熔断与停摆状态\n"
            "日程 [1-8] —— 查看未来 5H 刷新节点（预测）\n"
            "刷新 —— 只读刷新一次额度（不消耗模型额度）\n"
            "帮助 —— 显示本帮助\n"
            "Antigravity：加 ag 后缀（额度 ag / 状态 ag / 日程 ag 2 / 刷新 ag / 帮助 ag）\n"
            "也支持 /codex usage|status|schedule|refresh|help"
        )

    def _handle_antigravity_command(self, command: str, arg: int | None) -> str:
        ag = self._antigravity
        if ag is None:
            return "Antigravity 未启用或未配置。"
        groups = list(self._antigravity_groups)
        if command == "usage":
            return format_antigravity_usage(ag, groups)
        if command == "status":
            return format_antigravity_status(self._antigravity_heartbeats, groups)
        if command == "schedule":
            return format_antigravity_schedule(ag, groups, arg or DEFAULT_SCHEDULE_COUNT)
        if command == "refresh":
            ag.refresh()
            return "已只读刷新 Antigravity 额度（不消耗模型额度）。\n" + format_antigravity_usage(ag, groups)
        if command == "help":
            return self._help_text(antigravity=True)
        return "未知指令。发送「额度 ag」或「帮助 ag」查看 Antigravity 指令。"

    def handle_command(self, content: str, target_type: str, target_id: str) -> dict[str, Any]:
        if not self.is_allowed(target_type, target_id):
            return {"handled": False, "reply": ""}
        command, arg, provider = self._parse_command_full(content)
        try:
            if provider == "antigravity":
                reply = self._handle_antigravity_command(command or "unknown", arg)
            elif command == "usage":
                reply = format_usage(self._service.snapshot())
            elif command == "status":
                reply = format_status(self._heartbeat.status())
            elif command == "schedule":
                reply = format_schedule(self._service.schedule(arg or DEFAULT_SCHEDULE_COUNT))
            elif command == "refresh":
                snapshot = self._service.refresh()
                reply = "已只读刷新额度（不消耗模型额度）。\n" + format_usage(snapshot)
            elif command == "help":
                reply = self._help_text()
            else:
                reply = "未知指令。发送「帮助」或「额度」查看可用指令。"
        except Exception:
            logger.warning("qq command failed command=%s", command, exc_info=False)
            reply = "查询失败，请稍后重试。"
        return {"handled": True, "reply": _clip(reply)}

    def handle_inbound(self, target_type: str, target_id: str, msg_id: str, content: str) -> None:
        cfg = self.config()
        if not self._ready(cfg):
            return
        result = self.handle_command(content, target_type, target_id)
        if not result.get("handled"):
            return
        self.record_inbound_target(target_type, target_id)
        reply = str(result.get("reply") or "")
        if not reply:
            return
        client = self._get_client(cfg)
        if client is None:
            return
        try:
            if not self._ready(self.reload_config(force=True)) or not self.is_allowed(target_type, target_id) or self.config()["appId"] != cfg["appId"]:
                return
            client.send_message(target_type, target_id, reply, msg_id=msg_id or None)
        except QQApiError as exc:
            if msg_id:
                logger.warning("qq passive reply failed (%s), fallback to active", type(exc).__name__)
                try:
                    if self._resolve_target(self.reload_config(force=True)) == (target_type, target_id):
                        client.send_message(target_type, target_id, reply)
                except QQApiError as exc2:
                    logger.warning("qq reply failed: %s", type(exc2).__name__)
            else:
                logger.warning("qq reply failed: %s", type(exc).__name__)
