"""与本地 codex app-server 通信的只读客户端。

设计要点：
- 复用同一个 stdio 子进程，不随前端轮询反复创建。
- 只使用 initialize / initialized / account/rateLimits/read 三个握手级方法。
- 不读取 auth.json，不接触 OAuth token，不发送任何模型请求
  （不调用 thread/start 或 turn/start）。
- 上游错误信息可能带有账户细节，因此对外只暴露固定的错误分类。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
from .processes import child_env, workdir, trusted_path
import sys
import threading
import time
from pathlib import Path
from typing import Any

CLIENT_NAME = "codex-5h-clock"
CLIENT_VERSION = "0.2.0"
DEFAULT_REQUEST_TIMEOUT = 20.0

ERR_CLI_MISSING = "cli_missing"
ERR_NOT_LOGGED_IN = "not_logged_in"
ERR_NETWORK = "network_error"
ERR_FORBIDDEN = "forbidden"
ERR_TIMEOUT = "timeout"
ERR_RPC = "rpc_error"
ERR_PROTOCOL = "protocol_error"
ERR_PROCESS = "process_error"

MESSAGES = {
    ERR_CLI_MISSING: "未找到 Codex CLI，请先安装并登录 codex",
    ERR_NOT_LOGGED_IN: "Codex 未登录，请先在终端执行 codex login",
    ERR_NETWORK: "无法连接 Codex 服务（网络或代理不可用）",
    ERR_FORBIDDEN: "当前账户无权读取额度",
    ERR_TIMEOUT: "读取额度超时",
    ERR_RPC: "Codex 返回错误，无法读取额度",
    ERR_PROTOCOL: "Codex 返回了无法解析的额度数据",
    ERR_PROCESS: "app-server 连接已中断",
}


class CodexError(RuntimeError):
    """带固定错误分类的读取失败。"""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.message = message or MESSAGES.get(code, "读取失败")
        super().__init__(self.message)

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


class CodexCommand:
    """可执行文件的启动方式（Windows 下 npm 安装的是 .cmd 包装器）。"""

    def __init__(self, path: str, argv_prefix: list[str], wrapper: bool):
        self.path = path
        self.argv_prefix = argv_prefix
        self.wrapper = wrapper

    def argv(self, *args: str) -> list[str]:
        return [*self.argv_prefix, *args]


def find_codex_command() -> CodexCommand | None:
    """按可靠程度发现 Codex CLI，优先真正的 exe，避免 npm 的 cmd 包装器。"""
    override = os.environ.get("CODEX_CLI_PATH")
    if override:
        path = trusted_path(override)
        return _command_for(Path(path)) if path else None

    if sys.platform == "win32":
        exe = trusted_path(shutil.which("codex.exe"))
        if exe:
            return CodexCommand(exe, [exe], False)

        local = os.environ.get("LOCALAPPDATA")
        if local:
            for name in ("OpenAI/Codex/bin/codex.exe", "Programs/Codex/codex.exe"):
                candidate = Path(local) / name
                if trusted_path(candidate):
                    return CodexCommand(str(candidate), [str(candidate)], False)

        # npm 全局安装时真正的二进制藏在 vendor 目录里，比 cmd 包装器更好终止。
        npm_root = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "@openai" / "codex"
        if npm_root.is_dir():
            for candidate in npm_root.rglob("codex.exe"):
                if trusted_path(candidate):
                    return CodexCommand(str(candidate), [str(candidate)], False)

    found = trusted_path(shutil.which("codex"))
    if found:
        return _command_for(Path(found))
    return None


def _command_for(path: Path) -> CodexCommand:
    return CodexCommand(str(path), [str(path)], False)


def codex_home() -> Path:
    custom = os.environ.get("CODEX_HOME")
    return Path(custom) if custom else Path.home() / ".codex"


def _classify_error(message: str) -> str:
    text = (message or "").lower()
    if any(word in text for word in ("401", "unauthor", "authentication", "not logged in", "login")):
        return ERR_NOT_LOGGED_IN
    if "403" in text or "forbidden" in text:
        return ERR_FORBIDDEN
    if any(word in text for word in ("error sending request", "connection", "network", "dns", "timed out", "timedout", "reset by peer", "proxy")):
        return ERR_NETWORK
    return ERR_RPC


class CodexAppServer:
    """常驻的 app-server 子进程 + JSON-RPC 请求/响应。"""

    def __init__(
        self,
        command: CodexCommand | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        handshake_timeout: float = 25.0,
    ):
        self._command = command
        self.request_timeout = request_timeout
        self.handshake_timeout = handshake_timeout
        self._proc = None
        self._responses: queue.Queue = queue.Queue(maxsize=128)
        self._reader = None
        self._request_id = 0
        self._io_lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.running:
            return
        self.close()
        command = self._command or find_codex_command()
        if command is None:
            raise CodexError(ERR_CLI_MISSING)
        self._command = command

        env = child_env(codex=True)
        # 强制走 ChatGPT 订阅凭据，避免误用 API Key 额度。
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self._proc = subprocess.Popen(
                command.argv("app-server"),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(workdir("app-server")),
                creationflags=creationflags,
            )
        except OSError as exc:
            self._proc = None
            raise CodexError(ERR_CLI_MISSING, "无法启动 Codex CLI") from exc

        self._responses = queue.Queue(maxsize=128)
        self._reader = threading.Thread(target=self._read_loop, name="codex-app-server-reader", daemon=True)
        self._reader.start()

        try:
            self._request(
                "initialize",
                {
                    "clientInfo": {"name": CLIENT_NAME, "title": "Agent Quota Clock", "version": CLIENT_VERSION},
                    "capabilities": {"experimentalApi": False},
                },
                timeout=self.handshake_timeout,
            )
            self._notify("initialized", {})
        except CodexError:
            self.close()
            raise

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if proc.poll() is None:
            _kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
        except (OSError, ValueError):
            pass

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            read = getattr(proc.stdout, "readline", None)
            lines = iter(lambda: read(4194305), "") if read else proc.stdout
            for line in lines:
                if len(line) > 4194304:
                    proc.kill()
                    return
                line = line.strip()
                if not line or len(line) > 4 * 1024 * 1024:
                    continue
                try:
                    message = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and "method" in message:
                    self._reject_server_request(message.get("id"))
                    continue
                if "id" in message:
                    try:
                        self._responses.put_nowait(message)
                    except queue.Full:
                        continue
        except (OSError, ValueError):
            pass

    def _reject_server_request(self, request_id: Any) -> None:
        """本客户端不承接任何服务端回调，直接拒绝以免阻塞。"""
        if request_id is None:
            return
        try:
            self._write({"id": request_id, "error": {"code": -32601, "message": "method not supported by this client"}})
        except CodexError:
            pass

    def _write(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
            raise CodexError(ERR_PROCESS)
        try:
            self._proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise CodexError(ERR_PROCESS) from exc

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: Any, timeout: float | None = None) -> dict[str, Any]:
        with self._io_lock:
            self._request_id += 1
            request_id = self._request_id
            message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
            if params is not None:
                message["params"] = params
            self._write(message)

            deadline = time.monotonic() + (timeout or self.request_timeout)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CodexError(ERR_TIMEOUT)
                try:
                    response = self._responses.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    if self._proc is None or self._proc.poll() is not None:
                        raise CodexError(ERR_PROCESS)
                    continue
                if response.get("id") != request_id:
                    continue
                if "error" in response:
                    error = response.get("error") or {}
                    detail = str(error.get("message", "")) if isinstance(error, dict) else str(error)
                    raise CodexError(_classify_error(detail))
                result = response.get("result")
                if not isinstance(result, dict):
                    raise CodexError(ERR_PROTOCOL)
                return result

    def read_rate_limits(self) -> dict[str, Any]:
        """account/rateLimits/read —— 只读，不产生模型请求。"""
        if not self.running:
            self.start()
        return self._request("account/rateLimits/read", None)


def _kill_process_tree(pid: int) -> None:
    if os.name != "nt":
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        return
    try:
        subprocess.run(
            [str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"), "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10, env=child_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def cli_info() -> dict[str, Any]:
    command = find_codex_command()
    home = codex_home()
    return {
        "found": command is not None,
        "path": command.path if command else None,
        "wrapper": command.wrapper if command else False,
        "codexHome": str(home),
        "codexHomeExists": home.is_dir(),
    }
