"""预测算法：真实节点 + 等差预测、跨午夜、异常状态。"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.window_predictor import (
    STATUS_EXPIRED,
    STATUS_LIVE,
    STATUS_UNAVAILABLE,
    STATUS_UNCONFIRMED,
    WINDOW_MS,
    build_schedule,
    clamp_count,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def ts(year, month, day, hour, minute=0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=SHANGHAI).timestamp() * 1000)


def test_first_node_actual_rest_predicted():
    now = ts(2026, 10, 27, 18, 0)
    reset = ts(2026, 10, 27, 20, 10)
    schedule = build_schedule(now, reset, 4, tz=SHANGHAI)

    assert schedule["status"] == STATUS_LIVE
    assert [n["kind"] for n in schedule["nodes"]] == ["actual", "predicted", "predicted", "predicted"]
    assert schedule["nodes"][0]["confirmed"] is True
    assert all(n["confirmed"] is False for n in schedule["nodes"][1:])
    assert schedule["nodes"][0]["atLocal"] == "2026-10-27T20:10:00+08:00"
    # 第二个节点 = 第一个节点 + 5 小时
    for index in range(1, 4):
        assert schedule["nodes"][index]["atMs"] - schedule["nodes"][index - 1]["atMs"] == WINDOW_MS
    assert schedule["nodes"][3]["atLocal"] == "2026-10-28T11:10:00+08:00"


def test_midnight_crossing_keeps_local_dates_correct():
    now = ts(2026, 10, 27, 22, 0)
    reset = ts(2026, 10, 27, 23, 30)
    schedule = build_schedule(now, reset, 4, tz=SHANGHAI)
    local = [n["atLocal"] for n in schedule["nodes"]]
    assert local[0] == "2026-10-27T23:30:00+08:00"
    assert local[1] == "2026-10-28T04:30:00+08:00"
    assert local[2] == "2026-10-28T09:30:00+08:00"
    assert local[3] == "2026-10-28T14:30:00+08:00"


def test_expired_reset_returns_no_fabricated_schedule():
    now = ts(2026, 10, 27, 21, 0)
    reset = ts(2026, 10, 27, 20, 10)
    schedule = build_schedule(now, reset, 4)
    assert schedule["status"] == STATUS_EXPIRED
    assert schedule["nodes"] == []
    assert schedule["message"]["title"] == "当前窗口已到期"
    assert schedule["message"]["hint"] == "未来刷新时间等待校准"


def test_missing_reset_is_unavailable():
    schedule = build_schedule(ts(2026, 10, 27, 21, 0), None, 8)
    assert schedule["status"] == STATUS_UNAVAILABLE
    assert schedule["nodes"] == []


def test_unconfirmed_marks_first_node_estimated():
    now = ts(2026, 10, 27, 21, 0)
    schedule = build_schedule(now, ts(2026, 10, 28, 2, 0), 4, confirmed=False)
    assert schedule["status"] == STATUS_UNCONFIRMED
    assert schedule["nodes"][0]["kind"] == "estimated"
    assert schedule["nodes"][0]["confirmed"] is False


def test_count_is_clamped_to_supported_range():
    now = ts(2026, 10, 27, 21, 0)
    reset = ts(2026, 10, 27, 23, 0)
    assert len(build_schedule(now, reset, 8)["nodes"]) == 8
    assert len(build_schedule(now, reset, 99)["nodes"]) == 8
    assert len(build_schedule(now, reset, 0)["nodes"]) == 1
    assert clamp_count("8") == 8
    assert clamp_count(None) == 4


def test_local_timezone_conversion_matches_offsets():
    now = ts(2026, 10, 27, 12, 0)
    reset = ts(2026, 10, 27, 20, 10)
    shanghai = build_schedule(now, reset, 2, tz=SHANGHAI)
    new_york = build_schedule(now, reset, 2, tz=ZoneInfo("America/New_York"))
    assert shanghai["nodes"][0]["atMs"] == new_york["nodes"][0]["atMs"]
    assert shanghai["nodes"][0]["atLocal"] == "2026-10-27T20:10:00+08:00"
    assert new_york["nodes"][0]["atLocal"] == "2026-10-27T08:10:00-04:00"
