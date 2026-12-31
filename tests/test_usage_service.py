"""额度标准化、窗口状态判定与降级。"""

from __future__ import annotations

import pytest

from backend.codex_client import ERR_NETWORK, ERR_PROTOCOL, CodexError
from backend.usage_service import (
    _classify,
    STATE_ACTIVE,
    STATE_EXHAUSTED,
    STATE_EXPIRED,
    STATE_UNKNOWN,
    STATE_UNSTARTED,
    STATUS_LIVE,
    STATUS_STALE,
    STATUS_UNAVAILABLE,
    UsageDataInvalid,
    UsageService,
    normalize_rate_limits,
)
from backend.window_predictor import STATUS_EXPIRED, STATUS_UNCONFIRMED

from .conftest import FakeClient, make_payload, make_snapshot, make_window

NOW = 1_800_000_000.0  # 秒


class Clock:
    def __init__(self, start: float = NOW):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def build_service(client, clock=None, **kwargs) -> UsageService:
    return UsageService(client_factory=lambda: client, clock=clock or Clock(), **kwargs)


def test_normal_payload_maps_5h_and_7d():
    clock = Clock()
    client = FakeClient(
        make_payload(
            make_snapshot(
                primary=make_window(28, int(NOW) + 3600, 300),
                secondary=make_window(57, int(NOW) + 500_000, 10080),
            )
        )
    )
    service = build_service(client, clock)
    usage = service.refresh()

    assert usage["status"] == STATUS_LIVE
    assert usage["valid"] is True
    assert usage["source"] == "app-server"
    assert usage["plan"]["planType"] == "plus"
    assert usage["fiveHour"]["usedPercent"] == 28
    assert usage["fiveHour"]["remainingPercent"] == 72
    assert usage["fiveHour"]["windowDurationMins"] == 300
    assert usage["fiveHour"]["resetsAt"] == int(NOW) + 3600
    assert usage["weekly"]["usedPercent"] == 57
    assert usage["weekly"]["remainingPercent"] == 43
    assert usage["weekly"]["windowDurationMins"] == 10080
    assert usage["dataAgeSeconds"] == 0


def test_primary_and_secondary_positions_can_swap():
    clock = Clock()
    payload = make_payload(
        make_snapshot(
            primary=make_window(57, int(NOW) + 500_000, 10080),
            secondary=make_window(28, int(NOW) + 3600, 300),
        )
    )
    usage = build_service(FakeClient(payload), clock).refresh()
    assert usage["fiveHour"]["windowDurationMins"] == 300
    assert usage["fiveHour"]["usedPercent"] == 28
    assert usage["weekly"]["windowDurationMins"] == 10080
    assert usage["weekly"]["usedPercent"] == 57


def test_multiple_buckets_prefer_codex():
    clock = Clock()
    codex = make_snapshot(primary=make_window(10, int(NOW) + 3600, 300))
    other = make_snapshot(primary=make_window(90, int(NOW) + 3600, 300), limit_id="other")
    payload = make_payload(buckets={"other": other, "codex": codex})
    usage = build_service(FakeClient(payload), clock).refresh()
    assert usage["fiveHour"]["usedPercent"] == 10


def test_bucket_without_codex_key_uses_five_hour_window():
    clock = Clock()
    weekly_only = make_snapshot(primary=make_window(90, int(NOW) + 500_000, 10080), limit_id="alpha")
    five_hour = make_snapshot(primary=make_window(10, int(NOW) + 3600, 300), limit_id="beta")
    payload = make_payload(buckets={"alpha": weekly_only, "beta": five_hour})
    usage = build_service(FakeClient(payload), clock).refresh()
    assert usage["fiveHour"]["usedPercent"] == 10


def test_missing_resets_at_is_unknown_not_invented():
    clock = Clock()
    payload = make_payload(make_snapshot(primary=make_window(28, None, 300), secondary=None))
    usage = build_service(FakeClient(payload), clock).refresh()
    assert usage["fiveHour"]["resetsAt"] is None
    assert usage["fiveHour"]["state"] == STATE_UNKNOWN
    assert usage["weekly"]["resetsAt"] is None
    assert usage["weekly"]["state"] == STATE_UNKNOWN


def test_missing_duration_falls_back_to_legacy_slots():
    clock = Clock()
    payload = make_payload(
        make_snapshot(primary=make_window(28, int(NOW) + 3600, None), secondary=make_window(57, int(NOW) + 500_000, 10080))
    )
    usage = build_service(FakeClient(payload), clock).refresh()
    assert usage["fiveHour"]["durationInferred"] is True
    assert usage["weekly"]["windowDurationMins"] == 10080


def test_invalid_payload_raises():
    with pytest.raises(UsageDataInvalid):
        normalize_rate_limits({}, int(NOW * 1000))


def test_protocol_error_degrades_to_unavailable():
    clock = Clock()
    service = build_service(FakeClient(error=CodexError(ERR_PROTOCOL)), clock)
    usage = service.refresh()
    assert usage["status"] == STATUS_UNAVAILABLE
    assert usage["valid"] is False
    assert usage["error"]["code"] == ERR_PROTOCOL
    assert usage["fiveHour"]["resetsAt"] is None


def test_expired_window_reports_no_new_schedule():
    clock = Clock()
    payload = make_payload(make_snapshot(primary=make_window(72, int(NOW) - 60, 300)))
    service = build_service(FakeClient(payload), clock)
    usage = service.refresh()
    assert usage["fiveHour"]["state"] == STATE_EXPIRED
    schedule = service.schedule(4)
    assert schedule["status"] == STATUS_EXPIRED
    assert schedule["nodes"] == []


def test_new_window_recalibrates_immediately():
    clock = Clock()
    client = FakeClient(make_payload(make_snapshot(primary=make_window(97, int(NOW) + 600, 300))))
    service = build_service(client, clock)
    first = service.refresh()
    first_reset = first["fiveHour"]["resetsAt"]

    clock.advance(700)  # 旧窗口到期
    client.payload = make_payload(make_snapshot(primary=make_window(0, int(clock.now) + 18_000, 300)))
    usage = service.refresh()

    assert usage["fiveHour"]["state"] == STATE_ACTIVE
    assert usage["fiveHour"]["resetsAt"] != first_reset
    schedule = service.schedule(4)
    assert schedule["status"] == "live"
    assert schedule["nodes"][0]["at"] == usage["fiveHour"]["resetsAt"]


def test_sliding_window_is_detected_as_not_started():
    clock = Clock()

    class SlidingClient:
        running = True

        def read_rate_limits(self):
            return make_payload(make_snapshot(primary=make_window(0, int(clock.now) + 18_000, 300)))

        def close(self):
            pass

    service = build_service(SlidingClient(), clock)
    service.refresh()
    clock.advance(60)
    usage = service.refresh()

    assert usage["fiveHour"]["state"] == STATE_UNSTARTED
    schedule = service.schedule(4)
    assert schedule["status"] == STATUS_UNCONFIRMED
    assert schedule["nodes"][0]["kind"] == "estimated"


def test_short_interval_sliding_observations_are_not_started():
    """回归：心跳强制重读常紧跟轮询（间隔 <5s），旧绝对阈值会误判成 active。"""
    now = 1_800_000_000_000
    for gap in (1000, 3000, 5000, 10_000, 30_000):
        obs = [
            {"observedAtMs": now - gap, "resetsAt": now - gap + 18_000_000, "used": 0},
            {"observedAtMs": now, "resetsAt": now + 18_000_000, "used": 0},
        ]
        state, confidence, _ = _classify(obs, now, 300, False)
        assert state == STATE_UNSTARTED, f"间隔 {gap}ms 被误判为 {state}"

    # 锚定窗口的重置时间固定不动，不能被当成滑动。
    fixed = now + 18_000_000
    obs = [
        {"observedAtMs": now - 30_000, "resetsAt": fixed, "used": 5},
        {"observedAtMs": now, "resetsAt": fixed, "used": 5},
    ]
    assert _classify(obs, now, 300, False)[0] == STATE_ACTIVE


def test_network_failure_keeps_last_good_data():
    clock = Clock()
    client = FakeClient(make_payload())
    service = build_service(client, clock, stale_after=90)
    service.refresh()

    client.error = CodexError(ERR_NETWORK)
    clock.advance(35)
    usage = service.refresh()

    assert usage["status"] == STATUS_STALE
    assert usage["valid"] is False
    assert usage["error"]["code"] == ERR_NETWORK
    assert usage["fiveHour"]["usedPercent"] == 28  # 旧数据仍然展示
    assert usage["dataAgeSeconds"] == 35


def test_data_becomes_stale_when_poller_stops():
    clock = Clock()
    service = build_service(FakeClient(make_payload()), clock, stale_after=90)
    service.refresh()
    clock.advance(120)
    usage = service.snapshot()
    assert usage["status"] == STATUS_STALE
    assert usage["error"]["code"] == "data_expired"


def test_exhausted_window():
    clock = Clock()
    payload = make_payload(make_snapshot(primary=make_window(100, int(NOW) + 60, 300), reached="rate_limit_reached"))
    usage = build_service(FakeClient(payload), clock).refresh()
    assert usage["fiveHour"]["state"] == STATE_EXHAUSTED


def test_poll_interval_is_clamped():
    service = UsageService(client_factory=lambda: FakeClient(make_payload()))
    assert service.set_poll_interval(1) == 5
    assert service.set_poll_interval(9999) == 600
    assert service.set_poll_interval("bad") == 30


def test_schedule_switches_between_four_and_eight_nodes():
    clock = Clock()
    service = build_service(FakeClient(make_payload()), clock)
    service.refresh()
    assert len(service.schedule(4)["nodes"]) == 4
    assert len(service.schedule(8)["nodes"]) == 8
    assert service.schedule(8)["nodes"][7]["index"] == 8


def payload_with_reset_credits(summary):
    payload = make_payload(make_snapshot(primary=make_window(28, int(NOW) + 3600, 300)))
    payload["rateLimitResetCredits"] = summary
    return payload


def test_reset_credit_reports_remaining_expiry_and_counts_down():
    clock = Clock()
    payload = payload_with_reset_credits(
        {
            "availableCount": 1,
            "credits": [
                {
                    "id": "credit-1",
                    "title": "5H 重置卡",
                    "description": "重置一次 5 小时窗口",
                    "status": "available",
                    "resetType": "codexRateLimits",
                    "grantedAt": int(NOW) - 3600,
                    "expiresAt": int(NOW) + 7200,
                }
            ],
        }
    )
    service = build_service(FakeClient(payload), clock)
    usage = service.refresh()

    credits = usage["resetCredits"]
    assert credits["availableCount"] == 1
    assert credits["detailsAvailable"] is True
    assert credits["listTruncated"] is False
    assert credits["expiresUnknownCount"] == 0
    assert len(credits["credits"]) == 1
    card = credits["credits"][0]
    assert card["id"] == "credit-1"
    assert card["title"] == "5H 重置卡"
    assert card["description"] == "重置一次 5 小时窗口"
    assert card["status"] == "available"
    assert card["resetType"] == "codexRateLimits"
    assert card["expiresAt"] == int(NOW) + 7200
    assert card["expiresAtMs"] == (int(NOW) + 7200) * 1000
    assert card["remainingSeconds"] == 7200
    assert card["expired"] is False
    assert credits["earliestExpiresAtMs"] == (int(NOW) + 7200) * 1000

    # 只读快照不重新请求上游，但剩余期限必须随本地时钟递减。
    clock.advance(3600)
    later = service.snapshot()["resetCredits"]["credits"][0]
    assert later["remainingSeconds"] == 3600
    assert later["expired"] is False


def test_reset_credit_count_without_details_does_not_invent_expiry():
    clock = Clock()
    payload = payload_with_reset_credits({"availableCount": 2, "credits": None})
    usage = build_service(FakeClient(payload), clock).refresh()

    credits = usage["resetCredits"]
    assert credits["availableCount"] == 2
    assert credits["detailsAvailable"] is False
    assert credits["credits"] == []
    assert credits["earliestExpiresAtMs"] is None
    assert credits["listTruncated"] is False


def test_reset_credit_truncated_details_are_marked():
    clock = Clock()
    payload = payload_with_reset_credits(
        {
            "availableCount": 3,
            "credits": [{"id": "one", "status": "available", "expiresAt": int(NOW) + 60}],
        }
    )
    usage = build_service(FakeClient(payload), clock).refresh()
    credits = usage["resetCredits"]
    assert credits["listTruncated"] is True
    assert len(credits["credits"]) == 1
    assert credits["earliestExpiresAtMs"] == (int(NOW) + 60) * 1000


def test_reset_credit_without_expiry_is_open_ended():
    clock = Clock()
    payload = payload_with_reset_credits(
        {"availableCount": 1, "credits": [{"id": "forever", "status": "available", "expiresAt": None}]}
    )
    usage = build_service(FakeClient(payload), clock).refresh()
    card = usage["resetCredits"]["credits"][0]
    assert card["expiresAtMs"] is None
    assert card["remainingSeconds"] is None
    assert card["expired"] is False
    assert usage["resetCredits"]["expiresUnknownCount"] == 1


def test_reset_credit_past_expiry_is_marked_expired():
    clock = Clock()
    payload = payload_with_reset_credits(
        {"availableCount": 1, "credits": [{"id": "old", "status": "available", "expiresAt": int(NOW) - 60}]}
    )
    usage = build_service(FakeClient(payload), clock).refresh()
    card = usage["resetCredits"]["credits"][0]
    assert card["remainingSeconds"] == -60
    assert card["expired"] is True


def test_no_reset_credits_returns_empty_summary():
    clock = Clock()
    usage = build_service(FakeClient(make_payload()), clock).refresh()
    credits = usage["resetCredits"]
    assert credits["availableCount"] == 0
    assert credits["credits"] == []
    assert credits["earliestExpiresAtMs"] is None


def test_window_switch_reading_is_low_confidence_until_confirmed():
    """到期后第一口读数若与旧窗口历史跨窗，只能给低置信，避免 QQ/心跳误判。"""
    now = 1_800_000_000_000
    five_h = 300 * 60_000
    old = {"observedAtMs": now - 120_000, "resetsAt": now - 60_000, "used": 100}
    first = {"observedAtMs": now, "resetsAt": now + five_h, "used": 0}
    state, confidence, _ = _classify([old, first], now, 300, False)
    assert (state, confidence) == (STATE_ACTIVE, "low")

    second = {"observedAtMs": now + 5_000, "resetsAt": now + five_h + 5_000, "used": 0}
    assert _classify([old, first, second], now + 5_000, 300, False)[:2] == (STATE_UNSTARTED, "high")

    fixed = {"observedAtMs": now + 5_000, "resetsAt": now + five_h, "used": 0}
    assert _classify([old, first, fixed], now + 5_000, 300, False)[:2] == (STATE_ACTIVE, "high")
