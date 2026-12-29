"""HTTP 接口契约。"""

from __future__ import annotations

from .conftest import PairedClient as TestClient

from backend.heartbeat import HeartbeatScheduler, HeartbeatStore
from backend.main import create_app
from backend.settings import Settings
from backend.usage_service import UsageService

from .conftest import FakeClient, make_payload, make_snapshot, make_window

NOW = 1_800_000_000


def make_client(tmp_path, payload=None):
    payload = payload or make_payload(
        make_snapshot(
            primary=make_window(28, NOW + 3600, 300),
            secondary=make_window(57, NOW + 500_000, 10080),
        )
    )
    fake = FakeClient(payload)
    service = UsageService(client_factory=lambda: fake, poll_interval=30)
    service._clock = lambda: float(NOW)
    heartbeat = HeartbeatScheduler(service, store=HeartbeatStore(tmp_path / "heartbeat.json"))
    app = create_app(service=service, settings=Settings(tmp_path / "settings.json"), heartbeat=heartbeat)
    return TestClient(app), fake


def test_health_reports_cli_and_loop(tmp_path):
    client, _ = make_client(tmp_path)
    with client:
        body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert "codex" in body and "found" in body["codex"]
    assert body["appServer"]["pollIntervalSeconds"] == 30


def test_usage_endpoint_returns_normalized_shape(tmp_path):
    client, _ = make_client(tmp_path)
    with client:
        body = client.get("/api/usage").json()
    assert body["source"] == "app-server"
    assert body["status"] == "live"
    assert body["fiveHour"]["remainingPercent"] == 72
    assert body["weekly"]["windowDurationMins"] == 10080
    assert body["resetCredits"]["availableCount"] == 0
    assert body["resetCredits"]["credits"] == []
    assert body["observedAt"].endswith("Z")


def test_usage_endpoint_exposes_reset_credit_expiry(tmp_path):
    snapshot = make_snapshot(
        primary=make_window(28, NOW + 3600, 300),
        secondary=make_window(57, NOW + 500_000, 10080),
    )
    payload = make_payload(snapshot)
    payload["rateLimitResetCredits"] = {
        "availableCount": 1,
        "credits": [{"id": "credit-1", "status": "available", "expiresAt": NOW + 7200}],
    }
    client, _ = make_client(tmp_path, payload)
    with client:
        body = client.get("/api/usage").json()
    card = body["resetCredits"]["credits"][0]
    assert body["resetCredits"]["availableCount"] == 1
    assert card["remainingSeconds"] == 7200
    assert card["expiresAtMs"] == (NOW + 7200) * 1000


def test_schedule_endpoint_supports_four_and_eight(tmp_path):
    client, _ = make_client(tmp_path)
    with client:
        four = client.get("/api/schedule?count=4").json()
        eight = client.get("/api/schedule?count=8").json()
        bad = client.get("/api/schedule?count=99")
    assert len(four["nodes"]) == 4
    assert len(eight["nodes"]) == 8
    assert four["nodes"][0]["kind"] == "actual"
    assert four["nodes"][1]["kind"] == "predicted"
    assert bad.status_code == 422


def test_refresh_endpoint_reads_again(tmp_path):
    client, fake = make_client(tmp_path)
    with client:
        before = fake.calls
        body = client.post("/api/refresh", json={}).json()
    assert fake.calls == before + 1
    assert body["fiveHour"]["usedPercent"] == 28


def test_config_endpoint_persists_poll_interval(tmp_path):
    client, _ = make_client(tmp_path)
    with client:
        body = client.post("/api/config", json={"pollIntervalSec": 15}).json()
        assert body["pollIntervalSec"] == 15
        assert client.get("/api/config").json()["pollIntervalSec"] == 15
        rejected = client.post("/api/config", json={"pollIntervalSec": 1})
    assert rejected.status_code == 422


def test_index_is_served(tmp_path):
    client, _ = make_client(tmp_path)
    with client:
        response = client.get("/")
    assert response.status_code == 200
    assert "<title>订阅额度时钟 · Codex + Antigravity</title>" in response.text
