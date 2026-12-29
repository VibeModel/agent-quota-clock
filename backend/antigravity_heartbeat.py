"""Antigravity 到期心跳执行器：调用 agy print mode 发最小请求并清理会话。

- 复用 HeartbeatScheduler 的 确认 -> ping -> 校验锚定 状态机；本模块只负责执行与结果分类。
- 每次运行会生成 Antigravity 会话 DB，成功/失败后按 conversation_id 清理。
"""

from __future__ import annotations

import json
import re
import subprocess
from .processes import child_env, workdir, capture
import time
from pathlib import Path
from typing import Any, Callable

from .antigravity_client import AntigravityClient, _is_network_error, _is_rate_limited, _looks_like_auth


DEFAULT_PROMPT = "Reply with the single word: ok"
DEFAULT_PING_TIMEOUT = 100.0
PRINT_TIMEOUT_ARG = "90s"
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,96}$")


def cleanup_session(conversation_id: Any, base_dir: Path | None = None) -> bool:
    """删除指定 Antigravity 会话的数据库与锁文件；失败静默，不影响心跳。"""
    cid = str(conversation_id or "").strip()
    if not cid or not SESSION_ID_RE.match(cid):
        return False
    base = Path(base_dir) if base_dir is not None else Path.home() / ".gemini" / "antigravity-cli"
    removed = False
    targets = [
        base / "conversations" / f"{cid}.db",
        base / "conversations" / f"{cid}.db-wal",
        base / "conversations" / f"{cid}.db-shm",
        base / "presence" / f"{cid}.lock",
    ]
    for path in targets:
        try:
            if path.is_file():
                path.unlink()
                removed = True
        except OSError:
            pass
    return removed


def _parse_json_payload(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = [raw]
    candidates.extend(line.strip() for line in reversed(raw.splitlines()) if line.strip().startswith("{"))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _extract_usage(payload: dict[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    picked = {
        key: int(usage[key])
        for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
        if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool)
    }
    return picked or None


class AntigravityRunner:
    """一次最小 agy print 请求，结果结构与 HeartbeatRunner 保持一致。"""

    def __init__(
        self,
        client: AntigravityClient,
        model: str,
        prompt: str = DEFAULT_PROMPT,
        timeout: float = DEFAULT_PING_TIMEOUT,
        dry_run: bool = False,
        session_dir: Path | None = None,
        run_fn: Callable[[list[str], float, dict[str, str], str], Any] | None = None,
    ):
        self._client = client
        self.model = model
        self.prompt = prompt
        self.timeout = float(timeout)
        self.dry_run = dry_run
        self.session_dir = session_dir
        self._run_fn = run_fn or self._default_run
        self.last_command: list[str] = []

    def workdir(self) -> Path:
        return workdir("antigravity_heartbeat")

    def build_argv(self) -> list[str] | None:
        command = getattr(self._client, "command", None)
        if not command:
            return None
        return [
            command,
            "-p",
            self.prompt,
            "--output-format",
            "json",
            "--model",
            self.model,
            "--print-timeout",
            PRINT_TIMEOUT_ARG,
        ]

    @staticmethod
    def _default_run(argv: list[str], timeout: float, env: dict[str, str], cwd: str) -> Any:
        return capture(argv, timeout, env, cwd)

    def run(self) -> dict[str, Any]:
        argv = self.build_argv()
        if argv is None:
            return {"ok": False, "error": "cli_missing", "exitCode": None, "elapsed": 0.0, "fatal": True}
        self.last_command = argv
        if self.dry_run:
            return {"ok": True, "error": None, "exitCode": 0, "elapsed": 0.0, "dryRun": True}

        try:
            env = self._client.build_env()
        except Exception:
            env = child_env()
        started = time.monotonic()
        try:
            proc = self._run_fn(argv, self.timeout, env, str(self.workdir()))
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "error": "timeout",
                "exitCode": None,
                "elapsed": round(time.monotonic() - started, 1),
            }
        except OSError as exc:
            return {
                "ok": False,
                "error": "spawn_failed",
                "exitCode": None,
                "elapsed": 0.0,
                "fatal": True,
            }
        elapsed = round(time.monotonic() - started, 1)
        stdout = str(getattr(proc, "stdout", "") or "")
        stderr = str(getattr(proc, "stderr", "") or "")
        code = getattr(proc, "returncode", None)
        payload = _parse_json_payload(stdout)
        usage = _extract_usage(payload)
        conversation_id = payload.get("conversation_id") if isinstance(payload, dict) else None
        cleaned = cleanup_session(conversation_id, self.session_dir) if conversation_id else False
        text = f"{stdout}\n{stderr}\n{payload.get('response') if isinstance(payload, dict) else ''}"

        if code == 0 and isinstance(payload, dict) and str(payload.get("status") or "").upper() == "SUCCESS":
            return {
                "ok": True,
                "error": None,
                "exitCode": 0,
                "elapsed": elapsed,
                "usage": usage,
                "sessionCleaned": cleaned,
            }

        if _is_rate_limited(text):
            error = "rate_limited"
        elif _looks_like_auth(text):
            error = "auth"
        elif _is_network_error(text) or "timeout" in text.lower():
            error = "network"
        elif code not in (0, None):
            error = "exit_nonzero"
        else:
            error = "protocol"
        result: dict[str, Any] = {
            "ok": False,
            "error": error,
            "exitCode": code,
            "elapsed": elapsed,
            "usage": usage,
        }
        if conversation_id:
            result["sessionCleaned"] = cleaned
        if error == "auth":
            # 与 Codex 心跳一致：auth 不一次熔断，先退避重试。
            result["fatal"] = False
        return result
