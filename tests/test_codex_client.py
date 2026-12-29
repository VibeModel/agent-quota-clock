"""app-server 客户端：握手、错误分类、进程复用与重启。"""

from __future__ import annotations

import json
import queue

import pytest

from backend import codex_client
from backend.codex_client import (
    ERR_NETWORK,
    ERR_NOT_LOGGED_IN,
    ERR_PROCESS,
    ERR_RPC,
    CodexAppServer,
    CodexCommand,
    CodexError,
    _classify_error,
    find_codex_command,
)


class FakeStdout:
    def __init__(self):
        self.queue: queue.Queue = queue.Queue()
        self.closed = False

    def __iter__(self):
        while True:
            item = self.queue.get()
            if item is None:
                return
            yield item

    def close(self):
        self.closed = True
        self.queue.put(None)


class FakeStdin:
    def __init__(self, owner):
        self.owner = owner
        self.closed = False

    def write(self, text):
        for line in text.splitlines():
            if line.strip():
                self.owner.handle(json.loads(line))

    def flush(self):
        pass

    def close(self):
        self.closed = True
        self.owner.stdout.close()


class FakeProcess:
    """模拟 codex app-server 的 stdio 行为。"""

    instances: list = []
    rate_error: str | None = None
    rate_result: dict | None = None
    stop_after_initialize = False

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.pid = 4242
        self.alive = True
        self.stdout = FakeStdout()
        self.stdin = FakeStdin(self)
        FakeProcess.instances.append(self)

    def emit(self, message):
        self.stdout.queue.put(json.dumps(message) + "\n")

    def handle(self, message):
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            self.emit({"jsonrpc": "2.0", "id": request_id, "result": {"userAgent": "fake", "platformOs": "windows"}})
            if FakeProcess.stop_after_initialize:
                self.alive = False
        elif method == "account/rateLimits/read":
            if FakeProcess.rate_error:
                self.emit({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": FakeProcess.rate_error}})
            else:
                self.emit({"jsonrpc": "2.0", "id": request_id, "result": FakeProcess.rate_result or {}})

    def poll(self):
        return None if self.alive else 1

    def terminate(self):
        self.alive = False

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def fake_popen(monkeypatch):
    FakeProcess.instances = []
    FakeProcess.rate_error = None
    FakeProcess.rate_result = {"rateLimits": {"primary": {"usedPercent": 1}}}
    FakeProcess.stop_after_initialize = False
    monkeypatch.setattr(codex_client.subprocess, "Popen", FakeProcess)
    return FakeProcess


def make_client() -> CodexAppServer:
    return CodexAppServer(command=CodexCommand("codex", ["codex"], False), request_timeout=5, handshake_timeout=5)


def test_handshake_and_read(fake_popen):
    client = make_client()
    result = client.read_rate_limits()
    assert result == {"rateLimits": {"primary": {"usedPercent": 1}}}
    assert client.running is True
    client.close()
    assert client.running is False


def test_single_process_is_reused_between_reads(fake_popen):
    client = make_client()
    for _ in range(3):
        client.read_rate_limits()
    assert len(fake_popen.instances) == 1
    client.close()


def test_dead_process_is_restarted(fake_popen):
    client = make_client()
    client.read_rate_limits()
    fake_popen.instances[0].alive = False
    result = client.read_rate_limits()
    assert result["rateLimits"]["primary"]["usedPercent"] == 1
    assert len(fake_popen.instances) == 2
    client.close()


def test_login_required_error_is_classified(fake_popen):
    fake_popen.rate_error = "authentication required"
    client = make_client()
    with pytest.raises(CodexError) as excinfo:
        client.read_rate_limits()
    assert excinfo.value.code == ERR_NOT_LOGGED_IN
    client.close()


def test_network_error_is_classified(fake_popen):
    fake_popen.rate_error = "failed to fetch codex rate limits: error sending request for url (https://chatgpt.com/x)"
    client = make_client()
    with pytest.raises(CodexError) as excinfo:
        client.read_rate_limits()
    assert excinfo.value.code == ERR_NETWORK
    # 错误信息里不应带出原始 URL 或账户细节
    assert "chatgpt.com" not in excinfo.value.message
    client.close()


def test_unknown_upstream_error_falls_back_to_rpc(fake_popen):
    fake_popen.rate_error = "workspace routing discovery failed"
    client = make_client()
    with pytest.raises(CodexError) as excinfo:
        client.read_rate_limits()
    assert excinfo.value.code == ERR_RPC
    client.close()


def test_routing_timeout_is_treated_as_network(fake_popen):
    # account/read 可能返回该文案，本质是网络/路由不可达。
    fake_popen.rate_error = "workspace routing discovery timed out"
    client = make_client()
    with pytest.raises(CodexError) as excinfo:
        client.read_rate_limits()
    assert excinfo.value.code == ERR_NETWORK
    client.close()


def test_process_error_when_pipe_is_gone(fake_popen):
    client = make_client()
    client.read_rate_limits()
    client._proc.stdin.closed = True
    client._proc.alive = False
    with pytest.raises(CodexError) as excinfo:
        client._request("account/rateLimits/read", None)
    assert excinfo.value.code in {ERR_PROCESS, ERR_NOT_LOGGED_IN}
    client.close()


def test_classify_error_table():
    assert _classify_error("401 Unauthorized") == ERR_NOT_LOGGED_IN
    assert _classify_error("dns error") == ERR_NETWORK
    assert _classify_error("some rpc thing") == ERR_RPC


def test_cli_missing(monkeypatch):
    monkeypatch.setattr(codex_client, "find_codex_command", lambda: None)
    client = CodexAppServer()
    with pytest.raises(CodexError) as excinfo:
        client.start()
    assert excinfo.value.code == "cli_missing"


def test_cli_path_override(monkeypatch, tmp_path):
    exe = tmp_path / "codex.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("CODEX_CLI_PATH", str(exe))
    command = find_codex_command()
    assert command is not None
    assert command.path == str(exe)
    assert command.wrapper is False


def test_windows_cmd_wrapper_is_rejected(monkeypatch, tmp_path):
    monkeypatch.delenv("CODEX_CLI_PATH", raising=False)
    wrapper = tmp_path / "codex.cmd"
    wrapper.write_text("", encoding="utf-8")

    def fake_which(name):
        return str(wrapper) if name == "codex" else None

    monkeypatch.setattr(codex_client.shutil, "which", fake_which)
    monkeypatch.setattr(codex_client.sys, "platform", "linux")  # 跳过 Windows 专用分支
    command = find_codex_command()
    assert command is None
