"""Antigravity 额度服务测试（保留本地，不纳入 git）。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from backend.antigravity_client import AntigravityError
from backend.antigravity_service import AntigravityService, normalize_groups

NOW = 1_800_000_000.0


def iso_at(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def make_payload(
    now_s: float,
    *,
    gemini_5h_frac: float = 0.8,
    gemini_5h_offset: float | None = 3600,
    gemini_week_frac: float = 0.95,
    gemini_week_offset: float | None = 500000,
    claude_5h_frac: float = 1.0,
    claude_5h_offset: float | None = None,
    claude_week_frac: float = 1.0,
    claude_week_offset: float | None = None,
    include_claude: bool = True,
):
    gemini_buckets = []
    weekly = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": gemini_week_frac}
    if gemini_week_offset is not None:
        weekly["reset_time"] = iso_at(now_s + gemini_week_offset)
    gemini_buckets.append(weekly)
    five = {"id": "gemini-5h", "window": "5h", "remaining_fraction": gemini_5h_frac}
    if gemini_5h_offset is not None:
        five["reset_time"] = iso_at(now_s + gemini_5h_offset)
    gemini_buckets.append(five)
    groups = [
        {"name": "Gemini Models", "description": "Gemini group", "buckets": gemini_buckets}
    ]
    if include_claude:
        claude_buckets = []
        cweekly = {"id": "3p-weekly", "window": "weekly", "remaining_fraction": claude_week_frac}
        if claude_week_offset is not None:
            cweekly["reset_time"] = iso_at(now_s + claude_week_offset)
        claude_buckets.append(cweekly)
        cfive = {"id": "3p-5h", "window": "5h", "remaining_fraction": claude_5h_frac}
        if claude_5h_offset is not None:
            cfive["reset_time"] = iso_at(now_s + claude_5h_offset)
        claude_buckets.append(cfive)
        groups.append(
            {"name": "Claude and GPT models", "description": "3p group", "buckets": claude_buckets}
        )
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}


class Clock:
    def __init__(self, start: float = NOW):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeAgClient:
    def __init__(self, payloads=None, errors=None):
        self.payloads = list(payloads or [])
        self.errors = list(errors or [])
        self.calls = 0
        self.available = True
        self.command = "agy"

    def run_usage(self):
        self.calls += 1
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        if not self.payloads:
            raise AssertionError("payload queue empty")
        if len(self.payloads) == 1:
            return self.payloads[0]
        return self.payloads.pop(0)


def make_service(payloads=None, errors=None, clock=None, **kwargs):
    client = FakeAgClient(payloads or [make_payload(NOW)], errors=errors)
    service = AntigravityService(
        client,
        poll_interval=60,
        clock=clock or Clock(),
        stale_after=90,
        **kwargs,
    )
    return service, client


def test_normalize_groups_maps_windows_and_percentages():
    groups = normalize_groups(make_payload(NOW), int(NOW * 1000))
    assert set(groups) == {"gemini", "claude-gpt"}
    gemini = groups["gemini"]
    assert gemini["label"] == "Gemini Models"
    assert gemini["fiveHour"]["usedPercent"] == 20.0
    assert gemini["fiveHour"]["remainingPercent"] == 80.0
    assert gemini["fiveHour"]["windowDurationMins"] == 300
    assert gemini["fiveHour"]["resetsAtMs"] == int((NOW + 3600) * 1000)
    assert gemini["weekly"]["windowDurationMins"] == 10080
    claude = groups["claude-gpt"]
    assert claude["label"] == "Claude and GPT models"
    assert claude["fiveHour"]["remainingPercent"] == 100.0
    assert claude["fiveHour"]["resetsAtMs"] is None
    with pytest.raises(ValueError):
        normalize_groups({"status": "SUCCESS"}, int(NOW * 1000))


def test_initial_snapshot_is_unavailable():
    service, _ = make_service()
    snap = service.snapshot("gemini")
    assert snap["provider"] == "antigravity"
    assert snap["status"] == "unavailable"
    assert snap["error"]["code"] == "no_data"
    assert snap["fiveHour"]["remainingPercent"] is None


def test_refresh_live_and_state_classification():
    payload = make_payload(NOW)
    clock = Clock()
    service, client = make_service(payloads=[payload], clock=clock)
    snap = service.refresh("gemini")
    assert client.calls == 1
    assert snap["status"] == "live"
    assert snap["valid"] is True
    assert snap["source"] == "agy"
    assert snap["group"] == "gemini"
    assert snap["groupLabel"] == "Gemini Models"
    assert snap["plan"]["planType"] == "antigravity"
    assert snap["fiveHour"]["remainingPercent"] == 80.0
    assert snap["fiveHour"]["state"] == "active"
    claude = service.snapshot("claude-gpt")
    assert claude["status"] == "live"
    assert claude["fiveHour"]["state"] == "unstarted"
    assert claude["fiveHour"]["resetsAtMs"] is None

    # 固定重置时间多次观测 -> 高置信 active
    clock.advance(30)
    service.refresh("gemini")
    assert service.snapshot("gemini")["fiveHour"]["state"] == "active"
    assert service.snapshot("gemini")["fiveHour"]["confidence"] == "high"


def test_full_window_with_moving_reset_is_unstarted():
    clock = Clock()
    p1 = make_payload(NOW, gemini_5h_frac=1.0, gemini_5h_offset=5 * 3600, gemini_week_frac=1.0, gemini_week_offset=7 * 86400)
    p2 = make_payload(NOW + 30, gemini_5h_frac=1.0, gemini_5h_offset=5 * 3600, gemini_week_frac=1.0, gemini_week_offset=7 * 86400)
    service, _ = make_service(payloads=[p1, p2], clock=clock)
    service.refresh("gemini")
    clock.advance(30)
    service.refresh("gemini")
    snap = service.snapshot("gemini")
    assert snap["fiveHour"]["state"] == "unstarted"
    assert snap["fiveHour"]["confidence"] == "high"
    assert snap["fiveHour"]["usedPercent"] == 0.0


def test_failure_keeps_old_values_and_marks_stale():
    clock = Clock()
    payload = make_payload(NOW)
    service, _ = make_service(
        payloads=[payload],
        errors=[None, AntigravityError("network", "offline")],
        clock=clock,
    )
    service.refresh("gemini")
    assert service.snapshot("gemini")["status"] == "live"
    clock.advance(10)
    snap = service.refresh("gemini")
    assert snap["status"] == "stale"
    assert snap["error"]["code"] == "network"
    assert snap["fiveHour"]["remainingPercent"] == 80.0
    st = service.status()
    assert st["status"] == "stale"
    assert st["lastError"]["message"] == "offline"


def test_expired_old_observations_do_not_poison_sliding_detection():
    clock = Clock()
    old = make_payload(NOW, gemini_5h_frac=0.8, gemini_5h_offset=3600)
    clock.advance(3700)
    after_expiry = make_payload(
        clock.now,
        gemini_5h_frac=1.0,
        gemini_5h_offset=5 * 3600,
        gemini_week_frac=1.0,
        gemini_week_offset=7 * 86400,
    )
    clock.advance(30)
    sliding_again = make_payload(
        clock.now,
        gemini_5h_frac=1.0,
        gemini_5h_offset=5 * 3600,
        gemini_week_frac=1.0,
        gemini_week_offset=7 * 86400,
    )
    service, _ = make_service(payloads=[old, after_expiry, sliding_again], clock=clock)
    service.refresh("gemini")
    clock.now -= 30
    service.refresh("gemini")  # 到期后的首次滑动观测：旧历史被清理，仅一次观测 -> active low
    first = service.snapshot("gemini")["fiveHour"]
    assert first["state"] == "active" and first["confidence"] == "low"
    clock.advance(30)
    service.refresh("gemini")  # 连续两次滑动漂移 -> unstarted high
    second = service.snapshot("gemini")["fiveHour"]
    assert second["state"] == "unstarted" and second["confidence"] == "high"


def test_data_age_becomes_stale():
    clock = Clock()
    service, _ = make_service(payloads=[make_payload(NOW)], clock=clock)
    service.refresh("gemini")
    clock.advance(91)
    snap = service.snapshot("gemini")
    assert snap["status"] == "stale"
    assert snap["error"]["code"] == "data_expired"


def test_disabled_service_never_calls_cli():
    payload = make_payload(NOW)
    clock = Clock()
    service, client = make_service(payloads=[payload], clock=clock, enabled=False)
    snap = service.refresh("gemini")
    assert client.calls == 0
    assert snap["status"] == "unavailable"
    assert snap["error"]["code"] == "disabled"
    assert snap["enabled"] is False
    st = service.status()
    assert st["status"] == "disabled"
    assert st["enabled"] is False


def test_missing_group_in_payload():
    service, _ = make_service(payloads=[make_payload(NOW, include_claude=False)])
    service.refresh("gemini")
    snap = service.snapshot("claude-gpt")
    assert snap["status"] == "unavailable"
    assert snap["error"]["code"] == "group_missing"


def test_schedule_and_group_view():
    service, _ = make_service(payloads=[make_payload(NOW)])
    service.refresh("gemini")
    sched = service.schedule("gemini", 4)
    assert sched["provider"] == "antigravity"
    assert sched["group"] == "gemini"
    assert sched["groupLabel"] == "Gemini Models"
    assert len(sched["nodes"]) == 4
    assert sched["nodes"][0]["kind"] == "actual"
    assert sched["nodes"][1]["kind"] == "predicted"
    claude_sched = service.schedule("claude-gpt", 4)
    assert claude_sched["status"] == "unavailable"

    view = service.for_group("gemini")
    assert view.group == "gemini"
    assert view.snapshot()["group"] == "gemini"
    assert view.schedule(2)["count"] == 2
    assert view.refresh()["group"] == "gemini"


@pytest.mark.parametrize("failure", [False, True])
def test_overlapping_group_reads_share_only_one_query(failure):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    service, client = make_service(errors=[RuntimeError("offline")] if failure else [])
    barrier = Barrier(2)
    lock = Lock()

    class SimultaneousReads:
        def __enter__(self):
            barrier.wait(timeout=5)
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    service._read_lock = SimultaneousReads()
    groups = ["gemini", "claude-gpt"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        for round_no in (1, 2):
            results = list(pool.map(service.refresh, groups))
            assert client.calls == round_no
            assert [r["group"] for r in results] == groups
            expected = "unavailable" if failure and round_no == 1 else "live"
            assert all(r["status"] == expected for r in results)
