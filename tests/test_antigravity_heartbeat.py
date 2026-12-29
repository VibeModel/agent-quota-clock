"""Antigravity 心跳执行器与调度器适配测试（保留本地，不纳入 git）。"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from types import SimpleNamespace

from backend.antigravity_heartbeat import AntigravityRunner, cleanup_session
from backend.heartbeat import HeartbeatScheduler, HeartbeatStore

NOW = 1_800_000_000.0


class Clock:
    def __init__(self, start: float = NOW):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeClient:
    def __init__(self, command: str | None = "C:/fake/agy.exe"):
        self.command = command

    def build_env(self):
        return {"PATH": "x"}


def make_runner(tmp_path, run_fn, **kwargs):
    client = kwargs.pop("client", None) or FakeClient()
    runner = AntigravityRunner(
        client,
        model="gemini-4-neon-low",
        session_dir=tmp_path,
        run_fn=run_fn,
        **kwargs,
    )
    runner.workdir = lambda: tmp_path
    return runner


def test_cleanup_session_removes_files_and_validates_id(tmp_path):
    cid = "conv-12345678"
    conv = tmp_path / "conversations"
    presence = tmp_path / "presence"
    conv.mkdir()
    presence.mkdir()
    targets = [conv / f"{cid}.db", conv / f"{cid}.db-wal", conv / f"{cid}.db-shm", presence / f"{cid}.lock"]
    for path in targets:
        path.write_text("x", encoding="utf-8")
    assert cleanup_session(cid, tmp_path) is True
    assert all(not path.exists() for path in targets)
    assert cleanup_session("../escape", tmp_path) is False
    assert cleanup_session("short", tmp_path) is False


def test_runner_build_argv_and_dry_run(tmp_path):
    calls = []

    def run_fn(argv, timeout, env, cwd):
        calls.append((argv, timeout, env, cwd))
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    runner = make_runner(tmp_path, run_fn, dry_run=True)
    argv = runner.build_argv()
    assert argv == [
        "C:/fake/agy.exe",
        "-p",
        "Reply with the single word: ok",
        "--output-format",
        "json",
        "--model",
        "gemini-4-neon-low",
        "--print-timeout",
        "90s",
    ]
    result = runner.run()
    assert result["ok"] is True and result.get("dryRun") is True
    assert calls == []

    missing = make_runner(tmp_path, run_fn, client=FakeClient(command=None))
    assert missing.build_argv() is None
    result = missing.run()
    assert result["error"] == "cli_missing" and result["fatal"] is True


def test_runner_success_parses_usage_and_cleans_session(tmp_path):
    cid = "conv-success-1"
    (tmp_path / "conversations").mkdir()
    db = tmp_path / "conversations" / f"{cid}.db"
    db.write_text("x", encoding="utf-8")
    payload = {
        "status": "SUCCESS",
        "response": "ok",
        "conversation_id": cid,
        "usage": {"input_tokens": 100, "output_tokens": 2, "thinking_tokens": 3},
    }
    captured = {}

    def run_fn(argv, timeout, env, cwd):
        captured["argv"] = argv
        captured["env"] = env
        captured["cwd"] = cwd
        return SimpleNamespace(stdout=json.dumps(payload), stderr="", returncode=0)

    runner = make_runner(tmp_path, run_fn, prompt="hi")
    result = runner.run()
    assert result["ok"] is True
    assert result["usage"] == {"input_tokens": 100, "output_tokens": 2, "thinking_tokens": 3}
    assert "conversationId" not in result
    assert result["sessionCleaned"] is True
    assert not db.exists()
    assert captured["cwd"] == str(tmp_path)
    assert "hi" in captured["argv"]


def test_runner_error_classification(tmp_path):
    cases = [
        (SimpleNamespace(stdout="", stderr="not logged in", returncode=1), "auth"),
        (SimpleNamespace(stdout="429 too many requests", stderr="", returncode=1), "rate_limited"),
        (SimpleNamespace(stdout="", stderr="Gateway Timeout", returncode=1), "network"),
        (SimpleNamespace(stdout="", stderr="boom", returncode=2), "exit_nonzero"),
        (SimpleNamespace(stdout="not json", stderr="", returncode=0), "protocol"),
        (SimpleNamespace(stdout=json.dumps({"status": "FAILED"}), stderr="", returncode=0), "protocol"),
    ]
    for proc, expected in cases:
        runner = make_runner(tmp_path, lambda *a, p=proc: p)
        result = runner.run()
        assert result["ok"] is False
        assert result["error"] == expected
        if expected == "auth":
            assert result.get("fatal") is False


def test_runner_timeout_and_spawn_failure(tmp_path):
    def timeout_fn(*args):
        raise subprocess.TimeoutExpired(["agy"], 1, stderr="slow")

    result = make_runner(tmp_path, timeout_fn).run()
    assert result["error"] == "timeout"

    def oserror_fn(*args):
        raise OSError("no such file")

    result = make_runner(tmp_path, oserror_fn).run()
    assert result["error"] == "spawn_failed" and result["fatal"] is True


class FakeRunner:
    def __init__(self, result=None):
        self.result = result or {"ok": True, "error": None, "exitCode": 0, "elapsed": 1.0}
        self.calls = 0
        self.dry_run = False

    def run(self):
        self.calls += 1
        return dict(self.result)

    def build_argv(self):
        return ["agy", "-p", "Reply with the single word: ok"]


class FakeAgView:
    def __init__(self, snapshot_data, refresh_data=None):
        self.snapshot_data = snapshot_data
        self.refresh_data = refresh_data or snapshot_data
        self.snapshot_calls = 0
        self.refresh_calls = 0

    def snapshot(self):
        self.snapshot_calls += 1
        return dict(self.snapshot_data)

    def refresh(self):
        self.refresh_calls += 1
        return dict(self.refresh_data)


def ag_snapshot(*, state="unstarted", resets_ms=None, used=0.0, weekly=100.0):
    return {
        "status": "live",
        "provider": "antigravity",
        "fiveHour": {
            "state": state,
            "usedPercent": used,
            "remainingPercent": 100.0 - used,
            "resetsAtMs": resets_ms,
        },
        "weekly": {"remainingPercent": weekly, "usedPercent": 100.0 - weekly},
    }


def test_unstarted_without_reset_time_pings_and_anchors(tmp_path):
    clock = Clock()
    view = FakeAgView(ag_snapshot(state="unstarted", resets_ms=None, used=0.0))
    runner = FakeRunner()
    scheduler = HeartbeatScheduler(view, runner=runner, store=HeartbeatStore(tmp_path / "hb.json"), clock=clock)
    scheduler.configure({"enabled": True})

    assert scheduler.tick() == "confirm"  # 首轮臂定 5H 网格，等待 20 秒
    for _ in range(2):
        clock.advance(21)
        assert scheduler.tick() == "confirm"
    clock.advance(21)
    assert scheduler.tick() == "verify"
    assert runner.calls == 1
    assert scheduler.status()["phase"] == "verify"

    # ping 后服务端给出锚定窗口：未使用组首次 ping 后变成 active 且重置在 5h 后
    view.refresh_data = ag_snapshot(
        state="active",
        resets_ms=int((clock.now + 5 * 3600) * 1000),
        used=1.0,
    )
    clock.advance(61)
    assert scheduler.tick() == "waiting"
    assert scheduler.status()["phase"] == "waiting"


def test_unstarted_without_reset_cancels_when_window_starts_elsewhere(tmp_path):
    clock = Clock()
    view = FakeAgView(
        ag_snapshot(state="unstarted", resets_ms=None, used=0.0),
        refresh_data=ag_snapshot(
            state="active",
            resets_ms=int((NOW + 5 * 3600) * 1000),
            used=0.5,
        ),
    )
    runner = FakeRunner()
    scheduler = HeartbeatScheduler(view, runner=runner, store=HeartbeatStore(tmp_path / "hb.json"), clock=clock)
    scheduler.configure({"enabled": True})
    assert scheduler.tick() == "confirm"
    clock.advance(21)
    assert scheduler.tick() == "waiting"
    assert runner.calls == 0


def test_custom_thread_name(tmp_path):
    view = FakeAgView(ag_snapshot())
    scheduler = HeartbeatScheduler(
        view,
        runner=FakeRunner(),
        store=HeartbeatStore(tmp_path / "hb.json"),
        name="heartbeat-antigravity-gemini",
    )
    scheduler.start()
    try:
        deadline = time.time() + 2
        found = False
        while time.time() < deadline:
            if any(thread.name == "heartbeat-antigravity-gemini" for thread in threading.enumerate()):
                found = True
                break
            time.sleep(0.01)
        assert found
    finally:
        scheduler.stop()
