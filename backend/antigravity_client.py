"""Antigravity CLI（agy）只读客户端。

- 定位 agy 可执行文件（配置路径 -> 常见安装路径 -> PATH）。
- 执行 agy usage --json 并解析配额，失败时返回分类错误。
- 仅传递必要环境变量，支持显式代理配置。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from .processes import child_env, workdir, capture, trusted_path
from pathlib import Path
from typing import Any, Callable

USAGE_TIMEOUT = 25.0

_AUTH_RE = re.compile(
    r"(?i)(not logged (?:in|into)|please log ?in|unauthori[sz]ed|\b401\b|\b403\b|"
    r"login required|authentication (?:failed|required)|invalid[ _]?token|token (?:expired|revoked))"
)


def _looks_like_auth(text: str) -> bool:
    return bool(_AUTH_RE.search(text or ""))


class AntigravityError(Exception):
    """Antigravity CLI 调用或解析失败（附带固定错误类别）。"""

    def __init__(self, code: str, message: str = "", status: int | None = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


def find_agy_command(configured: str | os.PathLike[str] | None = None) -> str | None:
    """按配置路径 / 常见安装位置 / PATH 顺序查找 agy 可执行文件。"""
    if configured:
        text = str(configured).strip()
        if not text:
            return None
        candidate = Path(text).expanduser()
        if candidate.is_absolute():
            return trusted_path(candidate)
        found = shutil.which(text)
        return trusted_path(found)

    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "agy" / "bin" / "agy.exe")
    candidates.append(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    for path in candidates:
        if trusted_path(path):
            return trusted_path(path)
    return trusted_path(shutil.which("agy.exe") or shutil.which("agy"))


class AntigravityClient:
    """调用 agy CLI 读取配额；runner 可注入便于测试。"""

    def __init__(
        self,
        command: str | None = None,
        timeout: float = USAGE_TIMEOUT,
        runner: Callable[[list[str], float, dict[str, str]], Any] | None = None,
        env: dict[str, str] | None = None,
    ):
        self._configured_command = command or None
        self.timeout = float(timeout)
        self._runner = runner or self._default_runner
        self._env_overrides = dict(env or {})

    @property
    def command(self) -> str | None:
        return find_agy_command(self._configured_command)

    @property
    def available(self) -> bool:
        return self.command is not None

    def build_env(self) -> dict[str, str]:
        return child_env(overrides=self._env_overrides)

    def build_usage_argv(self) -> list[str] | None:
        command = self.command
        if not command:
            return None
        return [command, "usage", "--json"]

    @staticmethod
    def _default_runner(argv: list[str], timeout: float, env: dict[str, str]) -> Any:
        return capture(argv, timeout, env, str(workdir("usage")))

    def run_usage(self) -> dict[str, Any]:
        """执行 agy usage --json，返回解析后的完整 JSON 对象。"""
        argv = self.build_usage_argv()
        if argv is None:
            raise AntigravityError("cli_missing", "未找到 agy 可执行文件（请检查 data/antigravity.json 的 command 或 PATH）")
        try:
            proc = self._runner(argv, self.timeout, self.build_env())
        except subprocess.TimeoutExpired as exc:
            raise AntigravityError("timeout", "读取 Antigravity 额度超时") from exc
        except OSError as exc:
            raise AntigravityError("spawn_failed", f"无法启动 agy：{exc}") from exc

        stdout = str(getattr(proc, "stdout", "") or "")
        stderr = str(getattr(proc, "stderr", "") or "")
        code = getattr(proc, "returncode", None)
        text = stdout.strip()
        combined = f"{stdout}\n{stderr}"

        if code not in (0, None):
            if _looks_like_auth(combined):
                raise AntigravityError("auth", "Antigravity 未登录或登录已失效，请运行 agy login")
            if _is_rate_limited(combined):
                raise AntigravityError("rate_limited", "Antigravity 暂时限流")
            raise AntigravityError("exit_nonzero", f"agy 退出码 {code}")

        try:
            payload = json.loads(text[-200000:]) if text else None
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if _looks_like_auth(text):
                raise AntigravityError("auth", "Antigravity 未登录或登录已失效，请运行 agy login")
            if _is_network_error(text) or not text:
                raise AntigravityError("network", "无法访问 Antigravity 服务（请检查网络或代理）")
            if _is_rate_limited(text):
                raise AntigravityError("rate_limited", "Antigravity 暂时限流")
            raise AntigravityError("protocol", "agy usage 输出不是有效的 JSON")

        status = payload.get("status")
        if isinstance(status, str) and status and status.upper() != "SUCCESS":
            response_text = str(payload.get("response") or "")
            if _looks_like_auth(response_text):
                raise AntigravityError("auth", "Antigravity 未登录或登录已失效，请运行 agy login")
            if _is_network_error(response_text):
                raise AntigravityError("network", "无法访问 Antigravity 服务（请检查网络或代理）")
            if _is_rate_limited(response_text):
                raise AntigravityError("rate_limited", "Antigravity 暂时限流")
            raise AntigravityError("protocol", f"agy usage 状态异常：{status}")
        return payload


def _is_rate_limited(text: str) -> bool:
    low = (text or "").lower()
    return "429" in low or "rate limit" in low or "resource exhausted" in low or "too many requests" in low


def _is_network_error(text: str) -> bool:
    low = (text or "").lower()
    return any(
        token in low
        for token in (
            "gateway timeout",
            "eligibility check failed",
            "i/o timeout",
            "connection refused",
            "no such host",
            "proxyconnect",
            "tls handshake",
            "network is unreachable",
            "timed out",
        )
    )
