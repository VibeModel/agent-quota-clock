"""共用测试夹具：构造接近真实形状的额度响应。"""

from __future__ import annotations

import os

import pytest

# 测试默认不启动真实 Antigravity 轮询/心跳（避免调用 agy 或写 data 文件）。
import tempfile
_test_data = tempfile.TemporaryDirectory(prefix="aqc-tests-", ignore_cleanup_errors=True)
os.environ["AQC_DATA_DIR"] = _test_data.name
os.environ["CODEX_CLOCK_DISABLE_ANTIGRAVITY"] = "1"


def make_window(used_percent, resets_at=None, duration_mins=300):
    window = {"usedPercent": used_percent}
    if resets_at is not None:
        window["resetsAt"] = resets_at
    if duration_mins is not None:
        window["windowDurationMins"] = duration_mins
    return window


def make_snapshot(primary=None, secondary=None, *, plan="plus", limit_id="codex", reached=None):
    snapshot = {
        "limitId": limit_id,
        "limitName": None,
        "planType": plan,
        "primary": primary,
        "secondary": secondary,
        "credits": {"hasCredits": True, "unlimited": False, "balance": "12.50"},
    }
    if reached is not None:
        snapshot["rateLimitReachedType"] = reached
    return snapshot


def make_payload(snapshot=None, buckets=None):
    snapshot = snapshot or make_snapshot(
        primary=make_window(28, 1_800_003_600, 300),
        secondary=make_window(57, 1_800_500_000, 10080),
    )
    payload = {"rateLimits": snapshot, "rateLimitsByLimitId": buckets if buckets is not None else {"codex": snapshot}}
    return payload


@pytest.fixture
def base_payload():
    return make_payload()


class FakeClient:
    """可编程的 app-server 替身：返回预设响应或抛出 CodexError。"""

    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = 0
        self.closed = False
        self.running = True

    def read_rate_limits(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload

    def close(self):
        self.closed = True
        self.running = False


from fastapi.testclient import TestClient


class PairedClient(TestClient):
    def __init__(self, app):
        origin = "http://127.0.0.1:8765"
        super().__init__(app, base_url=origin, headers={"origin": origin})

    def __enter__(self):
        super().__enter__()
        token = self.post("/api/pair", json={"code": self.app.state.access.issue()}).json()["token"]
        self.headers["authorization"] = "Bearer " + token
        return self


@pytest.fixture(autouse=True)
def isolate_secrets(monkeypatch):
    monkeypatch.delenv("QQ_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("QQ_APP_ID", raising=False)
    monkeypatch.setattr("backend.qq_notify.qq_secret", lambda key: "demo" if key == "app-1" else "")
