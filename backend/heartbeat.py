"""到期心跳：确认 5H 窗口未启动后，发一次最小请求把它点着。

状态机（A 方案：到期即心跳，心跳只是兜底）
    disabled  开关关闭，不做任何事
    idle      没有可信数据 / 周额度见底 / 今日次数用尽
    waiting   窗口 active 且未到点，或已过点但确认无需动作
    confirm   越过 resetsAt + grace，强制重读额度，确认是否真的没启动（两次观测）
    ping      确认未启动，发一次最小 codex exec
    verify    发完读三次，靠“多次观测 resetsAt 固定”判定是否锚定
    backoff   失败退避
    fused     熔断（不改用户开关；冷却后自动半开探测，也可人工重新开启）

关键约束：
- 只在“已经到期、且重读确认仍未启动”时才 ping；窗口在转时绝不打扰。
- 每个 resetsAt 边界最多打一次（持久化，重启不会重复）。
- 心跳走独立子进程，失败不影响 /api/usage 的只读链路。
- 不读 auth.json、不直连私有接口、不覆盖 model。
"""

from __future__ import annotations

import json
import re
import subprocess
from .processes import child_env, workdir, capture
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .codex_client import find_codex_command
from .usage_service import STATE_ACTIVE, STATE_UNSTARTED, STATUS_LIVE

WINDOW_SECONDS = 5 * 3600
WINDOW_MS = WINDOW_SECONDS * 1000
DEFAULT_GRACE_SECONDS = 3
CONFIRM_GAP_SECONDS = 3
VERIFY_OFFSETS = (60, 180, 360)
MAX_PING_ATTEMPTS = 3
DEFAULT_MAX_PER_DAY = 12
MIN_INTERVAL_SECONDS = 20 * 60
WEEKLY_FLOOR_PERCENT = 5.0
RETRY_DELAYS = (90.0, 300.0)
RATE_LIMIT_BACKOFF = 1800.0
TURN_TIMEOUT = 90.0
HEARTBEAT_PROMPT = "ok"
FUSE_COOLDOWN_SECONDS = 1800.0
STALE_AFTER_SECONDS = 2 * WINDOW_SECONDS + 3600

# 禁用会增加工具定义的特性。
DISABLE_FEATURES = (
    "browser_use",
    "browser_use_external",
    "in_app_browser",
    "computer_use",
    "apps",
    "skill_search",
    "tool_suggest",
    "sleep_tool",
    "search_tool",
    "image_generation",
    "view_image",
    "plugins",
    "memories",
)

PHASE_DISABLED = "disabled"
PHASE_IDLE = "idle"
PHASE_WAITING = "waiting"
PHASE_CONFIRM = "confirm"
PHASE_PING = "ping"
PHASE_VERIFY = "verify"
PHASE_BACKOFF = "backoff"
PHASE_FUSED = "fused"

PHASE_TEXT = {
    PHASE_DISABLED: "已关闭",
    PHASE_IDLE: "待命",
    PHASE_WAITING: "等待到期",
    PHASE_CONFIRM: "确认窗口状态",
    PHASE_PING: "正在心跳",
    PHASE_VERIFY: "校验是否锚定",
    PHASE_BACKOFF: "退避重试中",
    PHASE_FUSED: "已熔断（冷却后自动恢复）",
}


def _iso(seconds: float | None) -> str | None:
    if not seconds:
        return None
    return datetime.fromtimestamp(seconds).astimezone().isoformat(timespec="seconds")


def _day_key(seconds: float) -> str:
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d")


_AUTH_RE = re.compile(
    r"(?i)(\b401\b|\b403\b|unauthor|not logged in|codex login|authentication (?:failed|required)"
    r"|invalid[ _]?api[ _]?key|token (?:expired|revoked)|please log ?in)"
)


def _looks_like_auth_error(text: str) -> bool:
    """只认明确的认证失败字样，避免把普通输出里的 login 误判成未登录。"""
    return bool(_AUTH_RE.search(text or ""))


def safe_result(result):
    if not isinstance(result, dict):
        return None
    safe = {k: v for k, v in result.items() if k in (
        "ok", "exitCode", "elapsed", "dryRun", "fatal", "sessionCleaned"
    ) and isinstance(v, (int, float, bool))}
    error = result.get("error")
    safe["error"] = error if error in (
        None, "cli_missing", "timeout", "rate_limited", "auth", "exit_nonzero",
        "spawn_failed", "network", "protocol"
    ) else "failed"
    return safe


class HeartbeatStore:
    """心跳开关、已完成边界与每日次数的本地持久化（不含任何凭据）。"""

    def __init__(self, path: Path | None):
        self._path = path
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {
            "enabled": False,
            "consentVersion": 0,
            "graceSeconds": DEFAULT_GRACE_SECONDS,
            "maxPerDay": DEFAULT_MAX_PER_DAY,
            "dryRun": False,
            "handled": [],
            "lastFireAt": None,
            "verifiedResetMs": None,
            "lastResult": None,
            "dayKey": None,
            "dayCount": 0,
            "fusedReason": None,
            "fusedAt": None,
            "fusedUntil": None,
            "lastSuccessAt": None,
        }
        self._load()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for key in self._data:
            if key in raw and raw[key] is not None:
                self._data[key] = raw[key]
        self._data["lastResult"] = safe_result(self._data.get("lastResult"))
        if self._data.get("fusedReason"):
            self._data["fusedReason"] = "上次心跳失败"
        if type(self._data["consentVersion"]) is not int or self._data["consentVersion"] != 1 or self._data["enabled"] is not True:
            self._data["enabled"] = False
        if not isinstance(self._data.get("handled"), list):
            self._data["handled"] = []
        for key, default, low, high in (
            ("graceSeconds", DEFAULT_GRACE_SECONDS, 0, 600), ("maxPerDay", DEFAULT_MAX_PER_DAY, 1, 48),
            ("dayCount", 0, 0, 48),
        ):
            value = self._data.get(key)
            if type(value) is not int or not low <= value <= high:
                self._data[key] = default
                self._data["enabled"] = False
        if type(self._data["dryRun"]) is not bool:
            self._data["dryRun"] = True
            self._data["enabled"] = False

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_suffix(".tmp")
            temp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self._path)
        except OSError:
            pass

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "enabled" in patch and patch["enabled"] is not None:
                self._data["enabled"] = patch["enabled"] is True
                self._data["consentVersion"] = 1
            if patch.get("graceSeconds") is not None:
                self._data["graceSeconds"] = max(0, min(600, int(patch["graceSeconds"])))
            if patch.get("maxPerDay") is not None:
                self._data["maxPerDay"] = max(1, min(48, int(patch["maxPerDay"])))
            if patch.get("dryRun") is not None:
                self._data["dryRun"] = bool(patch["dryRun"])
            data = dict(self._data)
        self._save()
        return data

    def handled_boundaries(self) -> list[int]:
        with self._lock:
            return [int(v) for v in self._data.get("handled") or [] if isinstance(v, (int, float))]

    def mark_handled(self, boundary_ms: int, verified_reset_ms: int | None = None) -> None:
        with self._lock:
            handled = [int(v) for v in self._data.get("handled") or [] if isinstance(v, (int, float))]
            handled.append(int(boundary_ms))
            self._data["handled"] = handled[-20:]
            self._data["verifiedResetMs"] = verified_reset_ms
        self._save()

    def daily_count(self, now: float) -> int:
        key = _day_key(now)
        with self._lock:
            if self._data.get("dayKey") != key:
                self._data["dayKey"] = key
                self._data["dayCount"] = 0
                self._save()
            return int(self._data.get("dayCount") or 0)

    def record_fire(self, now: float, result: dict[str, Any]) -> int:
        key = _day_key(now)
        with self._lock:
            if self._data.get("dayKey") != key:
                self._data["dayKey"] = key
                self._data["dayCount"] = 0
            self._data["dayCount"] = int(self._data.get("dayCount") or 0) + 1
            self._data["lastFireAt"] = now
            self._data["lastResult"] = safe_result(result)
            count = self._data["dayCount"]
        self._save()
        return count

    def set_fused(self, reason: str, at: float, until: float) -> None:
        with self._lock:
            self._data["fusedReason"] = reason
            self._data["fusedAt"] = at
            self._data["fusedUntil"] = until
        self._save()

    def clear_fused(self) -> None:
        with self._lock:
            self._data["fusedReason"] = None
            self._data["fusedAt"] = None
            self._data["fusedUntil"] = None
        self._save()

    def mark_success(self, at: float) -> None:
        with self._lock:
            self._data["lastSuccessAt"] = at
        self._save()


class HeartbeatRunner:
    """一次最小 codex exec，只认退出码。"""

    def __init__(self, timeout: float = TURN_TIMEOUT, dry_run: bool = False, measure: bool = False):
        self.timeout = timeout
        self.dry_run = dry_run
        self.measure = measure
        self.last_command: list[str] = []

    def workdir(self) -> Path:
        return workdir("heartbeat")

    def build_argv(self) -> list[str] | None:
        command = find_codex_command()
        if command is None:
            return None
        # 保留用户配置中的连接设置。
        args = [
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-rules",
            "-s",
            "read-only",
            "-C",
            str(self.workdir()),
        ]
        for feature in DISABLE_FEATURES:
            args.extend(["--disable", feature])
        if self.measure:
            args.append("--json")
        args.append(HEARTBEAT_PROMPT)
        return command.argv(*args)

    def run(self) -> dict[str, Any]:
        argv = self.build_argv()
        if argv is None:
            return {"ok": False, "error": "cli_missing", "exitCode": None, "elapsed": 0.0, "fatal": True}
        self.last_command = argv
        if self.dry_run:
            return {"ok": True, "error": None, "exitCode": 0, "elapsed": 0.0, "dryRun": True}

        env = child_env(codex=True)
        started = time.monotonic()
        try:
            proc = capture(argv, self.timeout, env, str(self.workdir()))
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "timeout", "elapsed": round(time.monotonic() - started, 1)}
        except OSError:
            return {"ok": False, "error": "spawn_failed", "fatal": True}
        out, err = proc.stdout, proc.stderr
        elapsed = round(time.monotonic() - started, 1)
        text = (err or "")[:4000].lower()
        code = proc.returncode
        usage = _extract_usage(out or "")
        if code == 0:
            return {"ok": True, "error": None, "exitCode": 0, "elapsed": elapsed, "usage": usage}
        if "429" in text or "too many requests" in text or "rate limit" in text:
            return {"ok": False, "error": "rate_limited", "exitCode": code, "elapsed": elapsed, "usage": usage}
        if _looks_like_auth_error(text):
            # auth 不再一次就熔断：先按普通失败退避重试，连续多次失败才熔断。
            return {"ok": False, "error": "auth", "exitCode": code, "elapsed": elapsed, "fatal": False, "usage": usage}
        return {"ok": False, "error": "exit_nonzero", "exitCode": code, "elapsed": elapsed, "usage": usage}


def _extract_usage(stdout: str) -> dict[str, int] | None:
    """从 --json 事件里取 token 用量，只用于第一次实测。"""
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get("usage") or (event.get("msg") or {}).get("usage") if isinstance(event, dict) else None
        if isinstance(payload, dict):
            picked = {
                key: int(payload[key])
                for key in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens")
                if isinstance(payload.get(key), (int, float))
            }
            if picked:
                return picked
    return None


class HeartbeatScheduler:
    """定期读重置时间；确认未启动才 ping，ping 完再确认锚定。"""

    def __init__(
        self,
        service: Any,
        runner: HeartbeatRunner | None = None,
        store: HeartbeatStore | None = None,
        clock: Callable[[], float] = time.time,
        tick_seconds: float = 1.0,
        audit_path: Path | None = None,
        name: str = "heartbeat",
    ):
        self._service = service
        self._runner = runner or HeartbeatRunner()
        self._store = store or HeartbeatStore(None)
        self._clock = clock
        self._tick_seconds = max(1.0, tick_seconds)
        self._audit_path = audit_path
        self._name = name or "heartbeat"
        self._lock = threading.RLock()
        self._phase = PHASE_DISABLED
        self._detail = "开关未开启"
        self._boundary_ms: int | None = None
        self._confirm_reads = 0
        self._attempts = 0
        self._verify_step = 0
        self._next_at = 0.0
        self._ping_sent_at: float | None = None
        self._armed_at: float | None = None
        self._armed_resets_ms: int | None = None
        saved = self._store.snapshot()
        verified = saved.get("verifiedResetMs")
        self._expected_resets_ms = int(verified) if isinstance(verified, (int, float)) else None
        last_fire = saved.get("lastFireAt")
        self._last_fire_at = last_fire if isinstance(last_fire, (int, float)) else None
        self._last_result: dict[str, Any] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- 生命周期 ---------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                # 心跳永不影响主服务；具体异常在 tick 内部已降级。
                pass
            if self._stop.wait(self._tick_seconds):
                break

    # --- 对外状态 ---------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            data = self._store.snapshot()
            now = self._clock()
            fused_reason = data.get("fusedReason")
            fused_at = data.get("fusedAt")
            fused_until = data.get("fusedUntil")
            last_success = data.get("lastSuccessAt")
            last_success_at = float(last_success) if isinstance(last_success, (int, float)) else None
            last_fire_at = self._last_fire_at if self._last_fire_at is not None else data.get("lastFireAt")
            last_result = self._last_result if self._last_result is not None else data.get("lastResult")
            # 窗口持续 active 时状态机会一直在 waiting 等它到期（不会 ping），
            # 期间没有新的 lastSuccessAt 属正常计划内等待，不判定停摆；
            # 若计划时间已过仍未动作（例如心跳线程卡死），仍按超时告警。
            waiting_on_schedule = self._phase == PHASE_WAITING and self._next_at > now
            stale = bool(
                data.get("enabled")
                and not fused_reason
                and last_success_at is not None
                and now - last_success_at > STALE_AFTER_SECONDS
                and not waiting_on_schedule
            )
            return {
                "enabled": bool(data.get("enabled")),
                "phase": self._phase,
                "phaseText": PHASE_TEXT.get(self._phase, self._phase),
                "detail": self._detail,
                "dryRun": bool(data.get("dryRun")),
                "graceSeconds": data.get("graceSeconds", DEFAULT_GRACE_SECONDS),
                "maxPerDay": data.get("maxPerDay", DEFAULT_MAX_PER_DAY),
                "todayCount": self._store.daily_count(now),
                "boundaryAt": _iso((self._boundary_ms or 0) / 1000) if self._boundary_ms else None,
                "nextActionAt": _iso(self._next_at or None),
                "lastFireAt": _iso(last_fire_at if isinstance(last_fire_at, (int, float)) else None),
                "lastResult": last_result,
                "attempts": self._attempts,
                "handledCount": len(self._store.handled_boundaries()),
                "fusedReason": fused_reason,
                "fusedAt": _iso(fused_at if isinstance(fused_at, (int, float)) else None),
                "fusedUntil": _iso(fused_until if isinstance(fused_until, (int, float)) else None),
                "lastSuccessAt": _iso(last_success_at),
                "stale": stale,
            }

    def configure(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._store.update(patch)
            if patch.get("enabled") is True:
                self._store.clear_fused()
                self._phase = PHASE_IDLE
                self._detail = "已开启，等待下一次到期检查"
                self._reset_attempt_state()
            elif patch.get("enabled") is False:
                self._phase = PHASE_DISABLED
                self._detail = "开关未开启"
            if patch.get("dryRun") is not None:
                self._runner.dry_run = bool(patch["dryRun"])
            return self.status()

    # --- 状态机 -----------------------------------------------------
    def tick(self, now: float | None = None) -> str:
        with self._lock:
            now = self._clock() if now is None else now
            data = self._store.snapshot()
            if not data.get("enabled"):
                self._phase = PHASE_DISABLED
                self._detail = "开关未开启"
                return self._phase

            fused_reason = data.get("fusedReason")
            if fused_reason:
                fused_until = data.get("fusedUntil")
                if isinstance(fused_until, (int, float)) and now < float(fused_until):
                    remain_min = max(1, int((float(fused_until) - now + 59) // 60))
                    self._phase = PHASE_FUSED
                    self._detail = f"{fused_reason}（约 {remain_min} 分钟后自动探测恢复）"
                    self._next_at = float(fused_until)
                    return self._phase
                # 冷却结束：半开探测，清除熔断并回到正常状态机；若再次失败会重新熔断。
                self._store.clear_fused()
                self._audit("half_open", now, {"previousReason": fused_reason})

            # 校验阶段优先：发完心跳后必须由 verify 收尾，不能被“窗口已 active”提前短路。
            if self._phase == PHASE_VERIFY:
                return self._verify(now)

            snapshot = self._service.snapshot()
            if snapshot.get("status") != STATUS_LIVE:
                self._phase = PHASE_IDLE
                self._detail = "额度数据不是 live，跳过（避免用旧时间乱点）"
                return self._phase

            five = snapshot.get("fiveHour") or {}
            if self._weekly_blocked(snapshot):
                return self._phase

            raw_resets_ms = five.get("resetsAtMs")
            state = five.get("state")
            confidence = five.get("confidence")
            now_ms = int(now * 1000)
            synthetic_resets = False
            if not isinstance(raw_resets_ms, (int, float)):
                if state == STATE_UNSTARTED:
                    # 满额但服务端未返回重置时间（如 Antigravity 从未使用的分组）：
                    # 视为滑动未启动窗口，按 5H 网格兜底触发，而不是永远待命。
                    resets_ms = now_ms + WINDOW_MS
                    synthetic_resets = True
                else:
                    self._phase = PHASE_IDLE
                    self._detail = "服务端未给出 5H 重置时间"
                    return self._phase
            else:
                resets_ms = int(raw_resets_ms)

            grace = float(data.get("graceSeconds", DEFAULT_GRACE_SECONDS))
            used_percent = five.get("usedPercent")
            # 「疑似未启动」：unstarted 且未使用；或 active 低置信（满额但还没有
            # 滑动漂移/同锚点固定证据，属于到期瞬间或窗口切换时的临时读数）。
            # 这类读数不能按 now+5h 等待，否则会错过真正的到期点。
            low_conf_active = state == STATE_ACTIVE and confidence == "low"
            sliding = (
                state == STATE_UNSTARTED and (used_percent is None or used_percent <= 0)
            ) or low_conf_active

            if state == STATE_ACTIVE and not low_conf_active and resets_ms > now_ms:
                # 窗口正在转：记住真正的到期时刻，不打扰；到点后由 tick 主动确认，
                # 不必等后台轮询先发现到期。
                self._expected_resets_ms = resets_ms
                self._phase = PHASE_WAITING
                self._detail = "窗口进行中，无需心跳"
                self._reset_attempt_state(keep_boundary=False)
                self._next_at = resets_ms / 1000.0 + grace
                return self._phase

            expected_ms = self._expected_resets_ms
            if expected_ms is not None and not (now_ms - WINDOW_MS <= expected_ms <= now_ms + WINDOW_MS):
                # 太旧或异常的到期记忆丢弃，回退到滑动/网格兜底。
                expected_ms = None
                self._expected_resets_ms = None

            if expected_ms is not None and now_ms < expected_ms:
                # 服务端在旧窗口到期前就提前给出下一轮滑动值：继续等原定到期点。
                self._phase = PHASE_WAITING
                self._detail = "窗口进行中，等待本次到期"
                self._next_at = expected_ms / 1000.0 + grace
                return self._phase

            # 到期边界与去重键：
            # - 已记录到期点：用 expected 作边界（旧窗口的 resetsAt），期间读数漂移不影响；
            # - 滑动未启动且无到期记忆：resetsAt 每轮都在变，改用 5 小时网格点；
            # - 其余：用服务端 resetsAt。
            if expected_ms is not None:
                boundary_candidate = expected_ms
                reason = "sliding" if (sliding or state == STATE_UNSTARTED) else str(state or "unknown")
            elif sliding:
                boundary_candidate = (now_ms // WINDOW_MS) * WINDOW_MS
                reason = "sliding"
            else:
                boundary_candidate = resets_ms
                reason = str(state or "unknown")

            scheduled_ms: int | None = expected_ms if expected_ms is not None else (None if sliding else resets_ms)
            if scheduled_ms is not None and now_ms < scheduled_ms + int(grace * 1000):
                self._phase = PHASE_WAITING
                self._detail = "等待窗口重置" if now_ms < scheduled_ms else "刚到重置点，等待缓冲结束"
                self._next_at = scheduled_ms / 1000.0 + grace
                return self._phase

            if boundary_candidate in self._store.handled_boundaries():
                self._reset_attempt_state(keep_boundary=False)
                self._phase = PHASE_WAITING
                self._detail = "该重置点已心跳过，等待下一窗口"
                return self._phase

            # 一个「到期事件」只开一次。
            if self._boundary_ms is None:
                self._boundary_ms = boundary_candidate
                self._confirm_reads = 0
                # armed 后立即做第 1 次强制重读，两次确认间隔 CONFIRM_GAP_SECONDS；
                # 记下 armed 时的读数，供取消前兜底判断它是否仍在滑动。
                self._next_at = 0.0
                real_sliding = sliding and not synthetic_resets
                self._armed_at = now if real_sliding else None
                self._armed_resets_ms = int(raw_resets_ms) if real_sliding else None
                self._audit(
                    "armed",
                    now,
                    {
                        "reason": reason,
                        "boundaryAt": self._boundary_ms,
                        "resetsAtMs": resets_ms,
                    },
                )

            if self._store.daily_count(now) >= int(data.get("maxPerDay", DEFAULT_MAX_PER_DAY)):
                self._phase = PHASE_IDLE
                self._detail = "今日心跳次数已达上限"
                return self._phase
            if self._last_fire_at is not None and now - self._last_fire_at < MIN_INTERVAL_SECONDS:
                self._phase = PHASE_WAITING
                self._detail = "距上次心跳不足 20 分钟"
                self._next_at = self._last_fire_at + MIN_INTERVAL_SECONDS
                return self._phase

            # 阶段一：重读确认（两次观测，避免单次抖动就开打）
            if self._confirm_reads < 2:
                if now < self._next_at:
                    self._phase = PHASE_CONFIRM
                    self._detail = "等待第二次确认"
                    return self._phase
                fresh = self._force_refresh()
                if fresh is None:
                    self._phase = PHASE_BACKOFF
                    self._detail = "确认时读取额度失败，稍后重试"
                    self._next_at = now + RETRY_DELAYS[0]
                    self._audit("confirm_failed", now, {"read": self._confirm_reads + 1})
                    return self._phase
                if self._weekly_blocked(fresh):
                    return self._phase
                five_fresh = fresh.get("fiveHour") or {}
                reset_fresh = five_fresh.get("resetsAtMs")
                used = five_fresh.get("usedPercent")
                future = isinstance(reset_fresh, (int, float)) and reset_fresh > now_ms
                has_usage = isinstance(used, (int, float)) and used > 0
                # 仅兼容缺少置信度的旧读数，已有用量或可信的运行状态优先。
                legacy_slide = (
                    five_fresh.get("state") == STATE_ACTIVE
                    and five_fresh.get("confidence") is None and used == 0 and future
                    and self._still_sliding(reset_fresh, now)
                )
                if not legacy_slide and (self._window_running(fresh, now_ms) or (future and has_usage)):
                    self._audit("cancelled", now, {
                        "reason": "window_running", "read": self._confirm_reads + 1,
                        "boundaryAt": self._boundary_ms, "resetsAtMs": reset_fresh,
                        "usedPercent": used, "aheadSeconds": round((reset_fresh - now_ms) / 1000),
                    })
                    self._phase = PHASE_WAITING
                    self._detail = "重读发现窗口已在运行，取消心跳"
                    self._expected_resets_ms = int(reset_fresh)
                    self._reset_attempt_state(keep_boundary=False)
                    return self._phase
                if self._confirm_reads == 0 and future and used == 0:
                    self._armed_at, self._armed_resets_ms = now, int(reset_fresh)
                self._confirm_reads += 1
                self._next_at = now + CONFIRM_GAP_SECONDS
                self._phase = PHASE_CONFIRM
                self._detail = f"确认中（{self._confirm_reads}/2），窗口仍未启动"
                self._audit(
                    "confirm",
                    now,
                    {
                        "read": self._confirm_reads,
                        "windowState": (fresh.get("fiveHour") or {}).get("state"),
                        "resetsAtMs": (fresh.get("fiveHour") or {}).get("resetsAtMs"),
                        "usedPercent": used,
                        **({"note": "sliding_resets_still_moving"} if legacy_slide else {}),
                    },
                )
                if self._confirm_reads < 2:
                    return self._phase
                # 第 2 次确认通过：本 tick 立即 ping，不再多等一个 tick。

            # 阶段二：发心跳
            self._phase = PHASE_PING
            self._detail = "发一次最小请求"
            result = safe_result(self._runner.run()) or {"ok": False, "error": "failed"}
            self._last_fire_at = now
            self._last_result = result
            self._store.record_fire(now, result)
            self._audit("ping", now, result)
            if result.get("ok"):
                self._store.mark_success(now)
                self._ping_sent_at = now
                self._verify_step = 0
                self._next_at = now + VERIFY_OFFSETS[0]
                self._phase = PHASE_VERIFY
                self._detail = "已发送，等待确认窗口锚定"
                return self._phase
            if result.get("fatal"):
                self._fuse(f"心跳失败且不可重试：{result.get('error')}", now)
                return self._phase
            if result.get("error") == "rate_limited":
                self._phase = PHASE_BACKOFF
                self._detail = "被限流（429），30 分钟后再试"
                self._next_at = now + RATE_LIMIT_BACKOFF
                self._confirm_reads = 0
                return self._phase
            self._attempts += 1
            if self._attempts >= MAX_PING_ATTEMPTS:
                self._fuse(f"连续 {self._attempts} 次心跳失败（{result.get('error')}）", now)
                return self._phase
            delay = RETRY_DELAYS[min(self._attempts - 1, len(RETRY_DELAYS) - 1)]
            self._phase = PHASE_BACKOFF
            self._detail = f"心跳失败（{result.get('error')}），{int(delay)} 秒后重试"
            self._next_at = now + delay
            self._confirm_reads = 0
            return self._phase

    def _verify(self, now: float) -> str:
        if now < self._next_at:
            self._phase = PHASE_VERIFY
            return self._phase
        fresh = self._force_refresh()
        if fresh is not None and self._window_running(
            fresh, int(now * 1000), min_ahead_ms=4 * 3600 * 1000
        ):
            self._expected_resets_ms = int(fresh["fiveHour"]["resetsAtMs"])
            self._store.mark_handled(self._boundary_ms or 0, self._expected_resets_ms)
            self._audit("anchored", now, {"resetsAtMs": (fresh.get("fiveHour") or {}).get("resetsAtMs")})
            self._phase = PHASE_WAITING
            self._detail = "窗口已锚定，等待下一次到期"
            self._reset_attempt_state(keep_boundary=False)
            return self._phase
        self._verify_step += 1
        if self._verify_step >= len(VERIFY_OFFSETS):
            self._attempts += 1
            if self._attempts >= MAX_PING_ATTEMPTS:
                self._fuse("心跳后三次校验仍未锚定", now)
                return self._phase
            delay = RETRY_DELAYS[min(self._attempts - 1, len(RETRY_DELAYS) - 1)]
            self._phase = PHASE_BACKOFF
            self._detail = f"发送后仍未锚定，{int(delay)} 秒后重试"
            self._next_at = now + delay
            self._confirm_reads = 0
            return self._phase
        self._next_at = (self._ping_sent_at or now) + VERIFY_OFFSETS[self._verify_step]
        self._phase = PHASE_VERIFY
        self._detail = f"校验中（{self._verify_step}/{len(VERIFY_OFFSETS)}）"
        return self._phase

    # --- 内部工具 ---------------------------------------------------
    def _weekly_blocked(self, snapshot: dict[str, Any]) -> bool:
        remaining = (snapshot.get("weekly") or {}).get("remainingPercent")
        if isinstance(remaining, (int, float)) and remaining <= WEEKLY_FLOOR_PERCENT:
            self._reset_attempt_state(keep_boundary=False)
            self._phase = PHASE_IDLE
            self._detail = f"7D 剩余 {remaining:.0f}% 已触及保护线，暂停心跳"
            return True
        return False

    def _still_sliding(self, resets_ms: int, now: float) -> bool:
        if self._armed_at is None or self._armed_resets_ms is None:
            return False
        elapsed = (now - self._armed_at) * 1000
        drift = resets_ms - self._armed_resets_ms
        # 首读可能与缓存同秒，第二次必须能看见实际漂移。
        if self._confirm_reads == 0 and elapsed < 1000:
            return abs(drift) <= 1000
        return drift > 0 and abs(drift - elapsed) <= max(1000, elapsed * 0.25)

    def _window_running(
        self, snapshot: dict[str, Any], now_ms: int, min_ahead_ms: int = 0,
    ) -> bool:
        five = snapshot.get("fiveHour") or {}
        resets = five.get("resetsAtMs")
        return (
            isinstance(resets, (int, float)) and resets > now_ms + min_ahead_ms
            and five.get("state") == STATE_ACTIVE
            and five.get("confidence") not in ("low", "none")
        )

    def _force_refresh(self) -> dict[str, Any] | None:
        try:
            result = self._service.refresh()
        except Exception:
            return None
        if not isinstance(result, dict):
            return None
        if result.get("status") != STATUS_LIVE:
            return None
        return result

    def _reset_attempt_state(self, keep_boundary: bool = True) -> None:
        self._confirm_reads = 0
        self._attempts = 0
        self._verify_step = 0
        if not keep_boundary:
            self._boundary_ms = None
            self._next_at = 0.0
            self._ping_sent_at = None
            self._armed_at = None
            self._armed_resets_ms = None

    def _fuse(self, reason: str, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        until = now + FUSE_COOLDOWN_SECONDS
        self._store.set_fused(reason, now, until)
        self._phase = PHASE_FUSED
        self._detail = reason
        self._next_at = until
        self._audit(
            "fused",
            now,
            {"reason": reason, "fusedUntil": int(until * 1000), "lastResult": self._last_result},
        )

    def _audit(self, kind: str, now: float, payload: dict[str, Any]) -> None:
        if self._audit_path is None:
            return
        line = {"at": _iso(now), "kind": kind}
        for key in ("ok", "elapsed", "exitCode", "read", "boundaryAt", "dryRun"):
            if isinstance(payload.get(key), (bool, float, int)):
                line[key] = payload[key]
        for key in ("reason", "windowState", "error"):
            if payload.get(key) in ("window_running", "sliding", "expired", "active", "unstarted",
                                    "exhausted", "auth", "rate_limited", "timeout", "network",
                                    "cli_missing", "spawn_failed", "exit_nonzero", "protocol"):
                line[key] = payload[key]
        if payload.get("note") == "sliding_resets_still_moving":
            line["note"] = payload["note"]
        # New audit stream only. Leave pre-upgrade logs untouched.
        try:
            path = self._audit_path
            path.parent.mkdir(parents=True, exist_ok=True)
            rows = []
            if path.exists():
                with path.open("rb") as handle:
                    handle.seek(max(0, path.stat().st_size - 512 * 1024))
                    for raw in handle:
                        try:
                            row = json.loads(raw)
                            if datetime.fromisoformat(row["at"]).timestamp() >= now - 7 * 86400:
                                rows.append(raw)
                        except (KeyError, TypeError, ValueError, OverflowError, OSError):
                            continue
            rows.append((json.dumps(line, ensure_ascii=False) + "\n").encode())
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_bytes(b"".join(rows[-2000:]))
            tmp.replace(path)
        except OSError:
            pass
