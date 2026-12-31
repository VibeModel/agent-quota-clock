"""到期心跳状态机：确认→心跳→校验锚定，全程 Mock。"""

from __future__ import annotations

import pytest

from backend.heartbeat import (
    CONFIRM_GAP_SECONDS,
    FUSE_COOLDOWN_SECONDS,
    MAX_PING_ATTEMPTS,
    STALE_AFTER_SECONDS,
    PHASE_BACKOFF,
    PHASE_CONFIRM,
    PHASE_DISABLED,
    PHASE_FUSED,
    PHASE_IDLE,
    PHASE_VERIFY,
    PHASE_WAITING,
    WINDOW_SECONDS,
    HeartbeatRunner,
    HeartbeatScheduler,
    HeartbeatStore,
)

NOW = 1_800_000_000.0
FIVE_H = WINDOW_SECONDS * 1000


class Clock:
    def __init__(self, start: float = NOW):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def snapshot(*, resets_ms, state="active", used=10, weekly=50, status="live", confidence=None):
    five = {
        "usedPercent": used,
        "remainingPercent": 100 - used,
        "windowDurationMins": 300,
        "resetsAtMs": resets_ms,
        "state": state,
    }
    if confidence is not None:
        five["confidence"] = confidence
    return {
        "status": status,
        "valid": status == "live",
        "fiveHour": five,
        "weekly": {
            "usedPercent": 100 - weekly,
            "remainingPercent": weekly,
            "windowDurationMins": 10080,
            "resetsAtMs": int(NOW * 1000) + 500_000_000,
            "state": "active",
        },
    }


class FakeService:
    """snapshot 返回当前预设，refresh 返回同一份并记录次数。"""

    def __init__(self, snap, on_refresh=None):
        self.current = snap
        self.on_refresh = on_refresh
        self.refresh_calls = 0

    def snapshot(self):
        return self.current

    def refresh(self):
        self.refresh_calls += 1
        if self.on_refresh is not None:
            self.current = self.on_refresh
            self.on_refresh = None
        return self.current


class FakeRunner:
    def __init__(self, result=None):
        self.result = result or {"ok": True, "error": None, "exitCode": 0, "elapsed": 4.2}
        self.calls = 0
        self.dry_run = False

    def run(self):
        self.calls += 1
        return dict(self.result)

    def build_argv(self):
        return ["codex", "exec", "--ephemeral", "ok"]


def build(service, clock, tmp_path, enabled=True, **kwargs):
    store = HeartbeatStore(tmp_path / "hb.json")
    store.update({"enabled": enabled})
    runner = kwargs.pop("runner", None) or FakeRunner()
    scheduler = HeartbeatScheduler(service, runner=runner, store=store, clock=clock, **kwargs)
    return scheduler, runner, store


def test_active_window_never_pings(tmp_path):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(NOW * 1000) + 3600_000))
    scheduler, runner, _ = build(service, clock, tmp_path)

    assert scheduler.tick() == PHASE_WAITING
    assert runner.calls == 0
    assert service.refresh_calls == 0  # 窗口在转时连读都不需要额外读


def test_expired_needs_two_confirmations_before_ping(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    scheduler, runner, _ = build(service, clock, tmp_path)

    assert scheduler.tick() == PHASE_CONFIRM
    assert runner.calls == 0 and service.refresh_calls == 1

    clock.advance(CONFIRM_GAP_SECONDS + 1)
    assert scheduler.tick() == PHASE_VERIFY
    assert runner.calls == 1 and service.refresh_calls == 2


def test_reconfirm_skips_ping_when_window_already_running(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    # 缓存的快照仍是“已过期”，但强制重读会看到窗口已经被别的会话点着。
    service.on_refresh = snapshot(resets_ms=int(NOW * 1000) + FIVE_H, state="active", used=1)
    scheduler, runner, _ = build(service, clock, tmp_path)

    assert scheduler.tick() == PHASE_WAITING
    assert runner.calls == 0
    assert scheduler.status()["detail"].startswith("重读发现窗口已在运行")


def test_verify_marks_boundary_handled_after_anchor(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    scheduler, runner, store = build(service, clock, tmp_path)

    scheduler.tick(); clock.advance(21); scheduler.tick(); clock.advance(21)
    assert scheduler.tick() == PHASE_VERIFY
    assert runner.calls == 1

    # 心跳生效：窗口锚定在发送时刻 + 5h
    service.current = snapshot(resets_ms=int(clock.now * 1000) + FIVE_H, state="active", used=1)
    clock.advance(61)
    assert scheduler.tick() == PHASE_WAITING
    assert expired_ms in store.handled_boundaries()
    assert scheduler.status()["detail"] == "窗口已锚定，等待下一次到期"


def test_handled_boundary_is_not_pinged_twice(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    scheduler, runner, store = build(service, clock, tmp_path)
    store.mark_handled(expired_ms)

    clock.advance(600)
    assert scheduler.tick() == PHASE_WAITING
    assert runner.calls == 0


class SlidingService:
    """空闲窗口：resetsAt 每轮都是 now + 5h（滑动值），state=unstarted。"""

    def __init__(self, clock, used=0):
        self.clock = clock
        self.used = used
        self.refresh_calls = 0
        self.anchored = False

    def _snap(self):
        if self.anchored:
            return snapshot(resets_ms=int(self.clock.now * 1000) + FIVE_H, state="active", used=1)
        return snapshot(resets_ms=int(self.clock.now * 1000) + FIVE_H, state="unstarted", used=self.used)

    def snapshot(self):
        return self._snap()

    def refresh(self):
        self.refresh_calls += 1
        return self._snap()


def test_sliding_window_is_not_stuck_waiting(tmp_path):
    """回归：滑动未启动时 resetsAt 永远在未来，旧实现会永久 waiting、永不 ping。"""
    clock = Clock()
    service = SlidingService(clock)
    scheduler, runner, store = build(service, clock, tmp_path)

    assert scheduler.tick() == PHASE_CONFIRM      # 不再停在 waiting；armed 后立即第 1 次确认
    assert runner.calls == 0
    assert service.refresh_calls == 1

    clock.advance(CONFIRM_GAP_SECONDS + 1)
    assert scheduler.tick() == PHASE_VERIFY       # 第 2 次确认通过，本 tick 立即 ping
    assert runner.calls == 1                      # 两次确认后才发
    assert service.refresh_calls == 2

    # 心跳生效：窗口锚定，verify 通过，边界按 5 小时网格记录（不是会变的 resetsAt）
    service.anchored = True
    clock.advance(61)
    assert scheduler.tick() == PHASE_WAITING
    handled = store.handled_boundaries()
    assert len(handled) == 1
    assert handled[0] % (WINDOW_SECONDS * 1000) == 0
    assert scheduler.status()["detail"] == "窗口已锚定，等待下一次到期"


def test_sliding_window_pings_only_once_per_grid(tmp_path):
    clock = Clock()
    service = SlidingService(clock)
    scheduler, runner, store = build(service, clock, tmp_path)

    scheduler.tick(); clock.advance(CONFIRM_GAP_SECONDS + 1)
    assert scheduler.tick() == PHASE_VERIFY
    assert runner.calls == 1

    # 模拟「发出去了但窗口没锚定」：下一次 tick 不应立刻重复发（受 20 分钟间隔约束）
    clock.advance(61)
    phases = [scheduler.tick() for _ in range(3)]
    assert runner.calls == 1
    assert PHASE_VERIFY in phases


class MisreadSlidingService:
    """复现线上问题：缓存正确判 unstarted，强制重读却误判成 active。"""

    def __init__(self, clock):
        self.clock = clock

    def snapshot(self):
        return snapshot(resets_ms=int(self.clock.now * 1000) + FIVE_H, state="unstarted", used=0)

    def refresh(self):
        # 服务端仍是滑动值，只是被单次观测误判为 active（旧 _classify 的行为）。
        return snapshot(resets_ms=int(self.clock.now * 1000) + FIVE_H, state="active", used=0)


def test_sliding_misread_as_active_does_not_cancel_heartbeat(tmp_path):
    """回归：重读被误判 active 但 resetsAt 仍在滑动时，不得取消心跳。"""
    clock = Clock()
    service = MisreadSlidingService(clock)
    audit = tmp_path / "hb.jsonl"
    scheduler, runner, _ = build(service, clock, tmp_path, audit_path=audit)

    for _ in range(4):
        clock.advance(21)
        scheduler.tick()

    assert runner.calls == 1
    rows = read_audit(audit)
    assert not any(row["kind"] == "cancelled" for row in rows)
    assert any(row.get("note") == "sliding_resets_still_moving" for row in rows)


def test_sliding_anchored_window_still_cancels(tmp_path):
    """兜底不能过度：重置时间不再前移时，仍要取消心跳。"""

    class AnchoredOnRefresh:
        def __init__(self, clock):
            self.clock = clock
            self.anchor = int(clock.now * 1000) + FIVE_H + 600_000

        def snapshot(self):
            return snapshot(resets_ms=int(self.clock.now * 1000) + FIVE_H, state="unstarted", used=0)

        def refresh(self):
            return snapshot(resets_ms=self.anchor, state="active", used=1)

    clock = Clock()
    scheduler, runner, _ = build(AnchoredOnRefresh(clock), clock, tmp_path)

    scheduler.tick()  # armed
    clock.advance(21)
    assert scheduler.tick() == PHASE_WAITING
    assert runner.calls == 0
    assert scheduler.status()["detail"].startswith("重读发现窗口已在运行")


def test_sliding_with_usage_does_not_ping(tmp_path):
    """state 自相矛盾（unstarted 但已用 > 0）时保守处理：不主动点窗。"""
    clock = Clock()
    service = SlidingService(clock, used=40)
    scheduler, runner, _ = build(service, clock, tmp_path)

    assert scheduler.tick() == PHASE_WAITING
    assert runner.calls == 0


def read_audit(path):
    import json
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_cancel_is_audited_when_window_already_running(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    service.on_refresh = snapshot(resets_ms=int(NOW * 1000) + FIVE_H, state="active", used=1)
    audit = tmp_path / "hb.jsonl"
    scheduler, runner, _ = build(service, clock, tmp_path, audit_path=audit)

    assert scheduler.tick() == PHASE_WAITING
    assert runner.calls == 0

    kinds = [row["kind"] for row in read_audit(audit)]
    assert kinds == ["armed", "cancelled"]
    cancelled = read_audit(audit)[-1]
    assert cancelled["reason"] == "window_running"
    assert cancelled["read"] == 1
    assert "resetsAtMs" not in cancelled
    assert "usedPercent" not in cancelled


def test_confirm_reads_are_audited(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    audit = tmp_path / "hb.jsonl"
    scheduler, runner, _ = build(service, clock, tmp_path, audit_path=audit)

    scheduler.tick()
    clock.advance(21)
    scheduler.tick()
    clock.advance(21)
    assert scheduler.tick() == PHASE_VERIFY
    assert runner.calls == 1

    rows = read_audit(audit)
    kinds = [row["kind"] for row in rows]
    assert kinds == ["armed", "confirm", "confirm", "ping"]
    assert [row["read"] for row in rows if row["kind"] == "confirm"] == [1, 2]
    assert all(row["windowState"] == "expired" for row in rows if row["kind"] == "confirm")


def test_sliding_trigger_is_audited_with_grid_boundary(tmp_path):
    clock = Clock()
    service = SlidingService(clock)
    audit = tmp_path / "hb.jsonl"
    scheduler, runner, _ = build(service, clock, tmp_path, audit_path=audit)

    scheduler.tick()
    rows = read_audit(audit)
    assert rows[0]["kind"] == "armed"
    assert rows[0]["reason"] == "sliding"
    assert rows[0]["boundaryAt"] % (WINDOW_SECONDS * 1000) == 0


def test_weekly_floor_blocks_heartbeat(tmp_path):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(NOW * 1000) - 600_000, state="expired", weekly=3))
    scheduler, runner, _ = build(service, clock, tmp_path)

    assert scheduler.tick() == PHASE_IDLE
    assert runner.calls == 0
    assert "7D" in scheduler.status()["detail"]


def test_stale_data_blocks_heartbeat(tmp_path):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(NOW * 1000) - 600_000, state="expired", status="stale"))
    scheduler, runner, _ = build(service, clock, tmp_path)

    assert scheduler.tick() == PHASE_IDLE
    assert runner.calls == 0


def test_rate_limited_backs_off_30_minutes(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "rate_limited", "exitCode": 1, "elapsed": 3.0})
    scheduler, runner, _ = build(service, clock, tmp_path, runner=runner)

    scheduler.tick(); clock.advance(CONFIRM_GAP_SECONDS + 1)
    assert scheduler.tick() == PHASE_BACKOFF
    assert "429" in scheduler.status()["detail"]
    assert scheduler.status()["nextActionAt"] is not None


def test_fatal_error_fuses_but_keeps_user_switch(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "cli_missing", "exitCode": None, "fatal": True, "elapsed": 0.0})
    scheduler, _, store = build(service, clock, tmp_path, runner=runner)

    scheduler.tick(); clock.advance(21); scheduler.tick(); clock.advance(21)
    assert scheduler.tick() == PHASE_FUSED
    data = store.snapshot()
    assert data["enabled"] is True
    assert "cli_missing" in data["fusedReason"]
    assert data["fusedUntil"] == pytest.approx(clock.now + FUSE_COOLDOWN_SECONDS)
    status = scheduler.status()
    assert status["fusedReason"] and status["fusedUntil"] is not None


def test_auth_failure_retries_then_fuses(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "auth", "exitCode": 1, "fatal": False, "elapsed": 8.9})
    scheduler, _, store = build(service, clock, tmp_path, runner=runner)

    phase = None
    for _ in range(20):
        phase = scheduler.tick()
        if phase == PHASE_FUSED:
            break
        clock.advance(400)
    assert phase == PHASE_FUSED
    assert runner.calls == MAX_PING_ATTEMPTS
    assert store.snapshot()["enabled"] is True


def test_fuse_cooldown_half_open_recovers_when_auth_restored(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "auth", "exitCode": 1, "fatal": False, "elapsed": 2.0})
    audit = tmp_path / "hb.jsonl"
    scheduler, _, store = build(service, clock, tmp_path, runner=runner, audit_path=audit)

    for _ in range(20):
        if scheduler.tick() == PHASE_FUSED:
            break
        clock.advance(400)
    assert runner.calls == MAX_PING_ATTEMPTS
    assert scheduler.status()["phase"] == PHASE_FUSED

    runner.result = {"ok": True, "error": None, "exitCode": 0, "elapsed": 4.0}
    clock.advance(FUSE_COOLDOWN_SECONDS - 1)
    assert scheduler.tick() == PHASE_FUSED       # 冷却期内不提前探测
    clock.advance(2)
    assert scheduler.tick() == PHASE_VERIFY      # 冷却结束自动半开并重新心跳
    assert runner.calls == MAX_PING_ATTEMPTS + 1
    data = store.snapshot()
    assert data["enabled"] is True
    assert data["fusedReason"] is None
    assert data["lastSuccessAt"] == pytest.approx(clock.now)
    assert any(row["kind"] == "half_open" for row in read_audit(audit))
    assert scheduler.status()["stale"] is False


def test_half_open_failure_refuses_with_new_cooldown(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "auth", "exitCode": 1, "fatal": False, "elapsed": 2.0})
    scheduler, _, store = build(service, clock, tmp_path, runner=runner)

    for _ in range(20):
        if scheduler.tick() == PHASE_FUSED:
            break
        clock.advance(400)
    fused_at = clock.now
    clock.advance(FUSE_COOLDOWN_SECONDS + 1)
    assert scheduler.tick() == PHASE_FUSED
    assert runner.calls == MAX_PING_ATTEMPTS + 1
    data = store.snapshot()
    assert data["enabled"] is True
    assert data["fusedUntil"] == pytest.approx(fused_at + 2 * FUSE_COOLDOWN_SECONDS + 1)


def test_fused_state_survives_restart(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "cli_missing", "exitCode": None, "fatal": True, "elapsed": 0.0})
    scheduler, _, _ = build(service, clock, tmp_path, runner=runner)

    scheduler.tick(); clock.advance(21); scheduler.tick(); clock.advance(21)
    assert scheduler.tick() == PHASE_FUSED

    store2 = HeartbeatStore(tmp_path / "hb.json")
    scheduler2 = HeartbeatScheduler(service, runner=FakeRunner(), store=store2, clock=clock)
    status = scheduler2.status()
    assert status["enabled"] is True
    assert status["fusedReason"]
    assert scheduler2.tick() == PHASE_FUSED


def test_configure_enable_clears_fuse_state(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "cli_missing", "exitCode": None, "fatal": True, "elapsed": 0.0})
    scheduler, _, store = build(service, clock, tmp_path, runner=runner)
    scheduler.tick(); clock.advance(21); scheduler.tick(); clock.advance(21)
    assert scheduler.tick() == PHASE_FUSED

    status = scheduler.configure({"enabled": True})
    assert status["enabled"] is True
    assert status["fusedReason"] is None
    assert store.snapshot()["fusedReason"] is None


def test_stale_flag_reflects_last_success_age(tmp_path):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(NOW * 1000) + 3600_000))
    scheduler, _, store = build(service, clock, tmp_path)

    assert scheduler.status()["stale"] is False
    store.mark_success(NOW - STALE_AFTER_SECONDS - 10)
    assert scheduler.status()["stale"] is True
    store.mark_success(NOW - 60)
    assert scheduler.status()["stale"] is False


def test_stale_not_flagged_while_waiting_for_active_window(tmp_path):
    clock = Clock()
    resets_ms = int((NOW + 3600) * 1000)
    service = FakeService(snapshot(resets_ms=resets_ms, state="active"))
    scheduler, _, store = build(service, clock, tmp_path)
    # 模拟连续活跃窗口：上次成功已超过 11 小时，但心跳正按计划等待窗口到期
    store.mark_success(NOW - STALE_AFTER_SECONDS - 10)
    assert scheduler.tick() == PHASE_WAITING
    assert scheduler.status()["stale"] is False

    # 若线程停摆，计划时间已过仍未动作，仍应判定停摆
    clock.now = resets_ms / 1000 + 120
    assert scheduler.status()["stale"] is True


def test_failures_fuse_after_max_attempts(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    runner = FakeRunner({"ok": False, "error": "exit_nonzero", "exitCode": 1, "elapsed": 2.0})
    scheduler, _, _ = build(service, clock, tmp_path, runner=runner)

    for _ in range(12):
        scheduler.tick()
        clock.advance(400)
    assert runner.calls >= 1
    assert scheduler.status()["phase"] in {PHASE_FUSED, PHASE_BACKOFF, PHASE_CONFIRM}
    assert runner.calls <= MAX_PING_ATTEMPTS


def test_daily_cap_blocks(tmp_path):
    clock = Clock()
    expired_ms = int(NOW * 1000) - 120_000
    service = FakeService(snapshot(resets_ms=expired_ms, state="expired", used=98))
    scheduler, runner, store = build(service, clock, tmp_path)
    for _ in range(12):
        store.record_fire(clock.now, {"ok": True})

    assert scheduler.tick() == PHASE_IDLE
    assert runner.calls == 0


def test_disabled_by_default(tmp_path):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(NOW * 1000) - 120_000, state="expired"))
    scheduler, runner, _ = build(service, clock, tmp_path, enabled=False)

    assert scheduler.tick() == PHASE_DISABLED
    assert runner.calls == 0


def test_configure_enable_clears_fuse(tmp_path):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(NOW * 1000) + 600_000))
    scheduler, _, store = build(service, clock, tmp_path, enabled=False)

    status = scheduler.configure({"enabled": True, "graceSeconds": 30, "dryRun": True})
    assert status["enabled"] is True
    assert status["graceSeconds"] == 30
    assert status["dryRun"] is True
    assert store.snapshot()["enabled"] is True


def test_runner_dry_run_does_not_spawn(monkeypatch, tmp_path):
    runner = HeartbeatRunner(dry_run=True)
    monkeypatch.setattr("backend.heartbeat.find_codex_command", lambda: type("C", (), {"argv": lambda self, *a: ["codex", *a]})())
    result = runner.run()
    assert result["ok"] is True and result.get("dryRun") is True


def test_runner_reports_cli_missing(monkeypatch):
    runner = HeartbeatRunner()
    monkeypatch.setattr("backend.heartbeat.find_codex_command", lambda: None)
    result = runner.run()
    assert result["ok"] is False and result["error"] == "cli_missing" and result["fatal"] is True


def test_runner_command_shape(monkeypatch):
    class Cmd:
        def argv(self, *args):
            return ["codex", *args]

    monkeypatch.setattr("backend.heartbeat.find_codex_command", lambda: Cmd())
    argv = HeartbeatRunner().build_argv()
    assert argv[1] == "exec"
    assert "--ephemeral" in argv
    assert "--ignore-user-config" not in argv
    assert argv[-1] == "ok"
    assert "--disable" in argv


def _patch_runner(monkeypatch, stderr, returncode=1):
    from subprocess import CompletedProcess
    monkeypatch.setattr("backend.heartbeat.find_codex_command", lambda: type("C", (), {"argv": lambda self, *a: ["codex", *a]})())
    monkeypatch.setattr("backend.heartbeat.capture", lambda *a: CompletedProcess([], returncode, "", stderr))


def test_runner_classifies_auth_failure(monkeypatch):
    _patch_runner(monkeypatch, "401 Unauthorized: please login")
    result = HeartbeatRunner().run()
    assert result["ok"] is False and result["error"] == "auth"
    assert result["fatal"] is False
    assert "stderrTail" not in result


def test_runner_does_not_treat_plain_login_word_as_auth(monkeypatch):
    _patch_runner(monkeypatch, "warning: browser opened a login page for unrelated flow")
    result = HeartbeatRunner().run()
    assert result["error"] == "exit_nonzero"


def test_runner_redacts_stderr_tail(monkeypatch):
    _patch_runner(monkeypatch, "ERROR request failed Authorization: Bearer demo-redaction-example")
    result = HeartbeatRunner().run()
    assert result["error"] == "exit_nonzero"
    assert "demo-redaction-example" not in repr(result)
    assert "stderrTail" not in result


class DueSlidingService:
    """复现真实到期：旧窗口 resetsAt 到点后服务端只给满额滑动值。"""

    def __init__(self, clock, resets_ms):
        self.clock = clock
        self.resets_ms = resets_ms
        self.slide_obs = []

    def _base(self):
        now_ms = int(self.clock.now * 1000)
        if now_ms < self.resets_ms:
            return snapshot(resets_ms=self.resets_ms, state="active", used=12)
        if len(self.slide_obs) >= 2:
            return snapshot(resets_ms=self.slide_obs[-1], state="unstarted", used=0)
        return snapshot(resets_ms=now_ms + FIVE_H, state="active", used=0, confidence="low")

    def snapshot(self):
        return self._base()

    def refresh(self):
        self.slide_obs.append(int(self.clock.now * 1000) + FIVE_H)
        return self._base()


class TimedRunner(FakeRunner):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.times = []

    def run(self):
        self.times.append(self.clock.now)
        return super().run()


def test_expiry_pings_within_30_seconds_of_reset(tmp_path):
    """到期后不再等后台轮询/60s grace：记录到期点，两次强读确认后同 tick 立即 ping。"""
    clock = Clock()
    resets_ms = int((NOW + 10) * 1000)
    service = DueSlidingService(clock, resets_ms)
    runner = TimedRunner(clock)
    audit = tmp_path / "hb.jsonl"
    scheduler, _, store = build(service, clock, tmp_path, runner=runner, audit_path=audit)

    assert scheduler.tick() == PHASE_WAITING  # 窗口进行中
    clock.advance(10)                         # 到达旧窗口 resetsAt
    assert scheduler.tick() == PHASE_WAITING  # 短暂缓冲（grace=3s）
    clock.advance(3)
    assert scheduler.tick() == PHASE_CONFIRM  # 第 1 次强读：到期瞬间低置信不取消
    clock.advance(4)
    assert scheduler.tick() == PHASE_VERIFY   # 第 2 次强读确认滑动后立即 ping
    assert runner.calls == 1
    assert 0 <= runner.times[0] - resets_ms / 1000 <= 30
    audit_kinds = [row["kind"] for row in read_audit(audit)]
    assert audit_kinds == ["armed", "confirm", "confirm", "ping"]
    assert "cancelled" not in audit_kinds


@pytest.mark.parametrize("used, confidence, ahead", [
    (1, "high", FIVE_H), (1, "low", FIVE_H), (0, "high", FIVE_H),
    (1, "high", 600_000), (0, None, FIVE_H - 3000),
])
def test_second_read_cancels_running_window(tmp_path, used, confidence, ahead):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(NOW * 1000) + FIVE_H, state="unstarted", used=0))
    scheduler, runner, _ = build(service, clock, tmp_path)
    assert scheduler.tick() == PHASE_CONFIRM
    clock.advance(CONFIRM_GAP_SECONDS)
    service.on_refresh = snapshot(resets_ms=int(clock() * 1000) + ahead, used=used, confidence=confidence)
    assert scheduler.tick() == PHASE_WAITING
    assert service.refresh_calls == 2 and runner.calls == 0


@pytest.mark.parametrize("read", [1, 2])
def test_weekly_floor_on_forced_read_discards_confirmation(tmp_path, read):
    clock = Clock()
    expired = int(NOW * 1000) - 60_000
    service = FakeService(snapshot(resets_ms=expired, state="expired"))
    scheduler, runner, _ = build(service, clock, tmp_path)
    if read == 2:
        assert scheduler.tick() == PHASE_CONFIRM
        clock.advance(CONFIRM_GAP_SECONDS)
    service.on_refresh = snapshot(resets_ms=expired, state="expired", weekly=5)
    assert scheduler.tick() == PHASE_IDLE
    service.current = snapshot(resets_ms=expired, state="expired")
    assert scheduler.tick() == PHASE_CONFIRM
    assert runner.calls == 0


def test_restart_respects_handled_grid_and_allows_next_grid(tmp_path):
    clock = Clock()
    service = SlidingService(clock)
    HeartbeatStore(tmp_path / "hb.json").mark_handled(int(NOW * 1000) // FIVE_H * FIVE_H)
    scheduler, runner, _ = build(service, clock, tmp_path)
    assert scheduler.tick() == PHASE_WAITING
    assert service.refresh_calls == runner.calls == 0
    clock.advance(WINDOW_SECONDS)
    assert scheduler.tick() == PHASE_CONFIRM
    clock.advance(CONFIRM_GAP_SECONDS)
    assert scheduler.tick() == PHASE_VERIFY


def test_restart_during_verify_preserves_min_interval(tmp_path):
    clock = Clock()
    service = SlidingService(clock)
    scheduler, _, _ = build(service, clock, tmp_path)
    scheduler.tick()
    clock.advance(CONFIRM_GAP_SECONDS)
    assert scheduler.tick() == PHASE_VERIFY
    clock.advance(100)
    restarted, runner, _ = build(service, clock, tmp_path)
    assert restarted.tick() == PHASE_WAITING
    assert runner.calls == 0


def test_verify_requires_confidence_and_restores_anchor_after_restart(tmp_path):
    clock = Clock()
    expired = int(NOW * 1000) - 60_000
    service = FakeService(snapshot(resets_ms=expired, state="expired"))
    scheduler, _, store = build(service, clock, tmp_path)
    scheduler.tick()
    clock.advance(CONFIRM_GAP_SECONDS)
    assert scheduler.tick() == PHASE_VERIFY
    anchor = int(clock() * 1000) + FIVE_H
    service.current = snapshot(resets_ms=anchor, used=0, confidence="low")
    clock.advance(60)
    assert scheduler.tick() == PHASE_VERIFY
    assert not store.handled_boundaries()
    service.current = snapshot(resets_ms=anchor, used=0, confidence="high")
    clock.advance(120)
    assert scheduler.tick() == PHASE_WAITING
    assert store.handled_boundaries() == [expired]
    clock.advance(1500)
    sliding = SlidingService(clock)
    restarted, runner, _ = build(sliding, clock, tmp_path)
    assert restarted.tick() == PHASE_WAITING
    assert sliding.refresh_calls == runner.calls == 0
