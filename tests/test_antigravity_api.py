"""多 provider API、健康检查与配置装配测试（保留本地，不纳入 git）。"""

from __future__ import annotations

from .conftest import PairedClient as TestClient

from backend.antigravity_config import merge_antigravity_config
from backend.heartbeat import HeartbeatScheduler, HeartbeatStore
from backend.main import build_antigravity, create_app
from backend.settings import Settings
from backend.usage_service import UsageService

from .conftest import FakeClient, make_payload, make_snapshot, make_window

NOW = 1_800_000_000


class FakeAgService:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.available = True
        self.poll_interval = 60.0
        self.started = 0
        self.stopped = 0
        self.refresh_calls: list[str] = []

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def status(self):
        return {
            "enabled": self.enabled,
            "status": "live" if self.enabled else "disabled",
            "available": self.available,
            "command": "C:/fake/agy.exe" if self.available else None,
            "lastError": None if self.enabled else {"code": "disabled", "message": "closed"},
            "pollIntervalSeconds": self.poll_interval,
            "groups": [],
        }

    def snapshot(self, group=None):
        gid = group or "gemini"
        label = {"gemini": "Gemini Models", "claude-gpt": "Claude and GPT models"}.get(gid, gid)
        if not self.enabled:
            return {
                "source": "agy",
                "provider": "antigravity",
                "group": gid,
                "groupLabel": label,
                "status": "unavailable",
                "valid": False,
                "stale": False,
                "enabled": False,
                "observedAt": None,
                "observedAtMs": None,
                "fiveHour": {"state": "unknown", "usedPercent": None, "remainingPercent": None, "resetsAtMs": None},
                "weekly": {"state": "unknown", "usedPercent": None, "remainingPercent": None, "resetsAtMs": None},
                "resetCredits": None,
                "error": {"code": "disabled", "message": "Antigravity 已在配置中关闭"},
                "plan": {"planType": "antigravity", "limitId": gid, "limitName": label},
                "pollIntervalSeconds": self.poll_interval,
            }
        return {
            "source": "agy",
            "provider": "antigravity",
            "group": gid,
            "groupLabel": label,
            "status": "live",
            "valid": True,
            "stale": False,
            "enabled": True,
            "observedAt": "2030-06-28T12:00:00Z",
            "observedAtMs": int(NOW * 1000),
            "fiveHour": {
                "state": "active",
                "usedPercent": 20.0,
                "remainingPercent": 80.0,
                "resetsAtMs": int((NOW + 3600) * 1000),
            },
            "weekly": {
                "state": "active",
                "usedPercent": 5.0,
                "remainingPercent": 95.0,
                "resetsAtMs": int((NOW + 500000) * 1000),
            },
            "resetCredits": None,
            "error": None,
            "plan": {"planType": "antigravity", "limitId": gid, "limitName": label},
            "pollIntervalSeconds": self.poll_interval,
        }

    def schedule(self, group=None, count=4):
        gid = group or "gemini"
        snap = self.snapshot(gid)
        nodes = [
            {
                "index": i + 1,
                "atMs": int((NOW + 3600 + i * 5 * 3600) * 1000),
                "kind": "actual" if i == 0 else "predicted",
            }
            for i in range(count)
        ] if self.enabled else []
        return {
            "status": "live" if self.enabled else "unavailable",
            "nodes": nodes,
            "windowState": "active" if self.enabled else "unknown",
            "provider": "antigravity",
            "group": gid,
            "groupLabel": snap.get("groupLabel"),
        }

    def refresh(self, group=None):
        gid = group or "gemini"
        self.refresh_calls.append(gid)
        return self.snapshot(gid)

    def set_poll_interval(self, value):
        self.poll_interval = max(15.0, min(600.0, float(value)))
        return self.poll_interval


class FakeAgHeartbeat:
    def __init__(self, enabled: bool = True):
        self.started = 0
        self.stopped = 0
        self.configured = []
        self.data = {
            "enabled": enabled,
            "phase": "waiting" if enabled else "disabled",
            "phaseText": "等待到期" if enabled else "已关闭",
            "fusedReason": None,
            "fusedAt": None,
            "fusedUntil": None,
            "lastSuccessAt": None,
            "stale": False,
            "todayCount": 0,
            "maxPerDay": 6,
            "dryRun": False,
            "nextActionAt": None,
            "lastResult": None,
            "detail": "窗口进行中",
        }

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def status(self):
        return dict(self.data)

    def configure(self, patch):
        self.configured.append(patch)
        if "enabled" in patch:
            self.data["enabled"] = patch["enabled"]
            if patch["enabled"]:
                self.data["fusedReason"] = None
                self.data["phase"] = "idle"
                self.data["phaseText"] = "待命"
            else:
                self.data["phase"] = "disabled"
                self.data["phaseText"] = "已关闭"
        return dict(self.data)


def make_app(tmp_path, ag=None, ag_hbs=None, ag_config=None):
    payload = make_payload(
        make_snapshot(
            primary=make_window(28, NOW + 3600, 300),
            secondary=make_window(57, NOW + 500000, 10080),
        )
    )
    fake = FakeClient(payload)
    service = UsageService(client_factory=lambda: fake, poll_interval=30)
    service._clock = lambda: float(NOW)
    heartbeat = HeartbeatScheduler(service, store=HeartbeatStore(tmp_path / "heartbeat.json"))
    ag = ag or FakeAgService()
    if ag_hbs is None:
        ag_hbs = {"gemini": FakeAgHeartbeat(), "claude-gpt": FakeAgHeartbeat(enabled=False)}
    app = create_app(
        service=service,
        settings=Settings(tmp_path / "settings.json"),
        heartbeat=heartbeat,
        antigravity=ag,
        antigravity_heartbeats=ag_hbs,
        antigravity_config=ag_config or merge_antigravity_config({"enabled": True}),
    )
    return app, fake, ag, ag_hbs


def test_providers_and_health_include_antigravity(tmp_path):
    app, _, ag, ag_hbs = make_app(tmp_path)
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        providers = client.get("/api/providers").json()
    assert health["status"] == "ok"
    assert "codex" in health and "appServer" in health and "heartbeat" in health and "qq" in health
    ag_health = health["antigravity"]
    assert ag_health["enabled"] is True
    assert ag_health["available"] is True
    assert ag_health["status"] == "live"
    assert [group["id"] for group in ag_health["groups"]] == ["gemini", "claude-gpt"]
    assert ag_health["groups"][0]["label"] == "Gemini Models"
    assert ag_health["groups"][0]["heartbeat"]["enabled"] is True
    assert ag_health["groups"][1]["heartbeat"]["enabled"] is False
    ids = [item["id"] for item in providers["providers"]]
    assert ids == ["codex", "antigravity"]
    ag_provider = providers["providers"][1]
    assert ag_provider["groups"][0]["id"] == "gemini"
    assert ag_provider["groups"][1]["label"] == "Claude and GPT models"
    assert "command" not in ag_provider
    assert ag_hbs["gemini"].started == 1 and ag_hbs["gemini"].stopped == 1
    assert ag_hbs["claude-gpt"].started == 1 and ag_hbs["claude-gpt"].stopped == 1
    assert ag.started == 1 and ag.stopped == 1


def test_default_routes_remain_codex(tmp_path):
    app, fake, ag, _ = make_app(tmp_path)
    with TestClient(app) as client:
        usage = client.get("/api/usage").json()
        sched = client.get("/api/schedule?count=4").json()
        before = fake.calls
        refreshed = client.post("/api/refresh", json={}).json()
        hb = client.get("/api/heartbeat").json()
    assert usage["source"] == "app-server"
    assert len(sched["nodes"]) == 4
    assert fake.calls == before + 1
    assert refreshed["fiveHour"]["usedPercent"] == 28
    assert "provider" not in hb
    assert ag.refresh_calls == []


def test_antigravity_usage_schedule_refresh_and_config_routes(tmp_path):
    app, fake, ag, _ = make_app(tmp_path)
    with TestClient(app) as client:
        codex_calls_before = fake.calls
        gemini = client.get("/api/usage?provider=antigravity&group=gemini").json()
        default_group = client.get("/api/usage?provider=antigravity").json()
        claude = client.get("/api/usage?provider=antigravity&group=claude-gpt").json()
        sched = client.get("/api/schedule?provider=antigravity&group=claude-gpt&count=2").json()
        refreshed = client.post("/api/refresh?provider=antigravity&group=claude-gpt", json={}).json()
        cfg = client.get("/api/config?provider=antigravity").json()
        updated = client.post("/api/config?provider=antigravity", json={"pollIntervalSec": 45}).json()
        bad = client.get("/api/usage?provider=nope")
    assert gemini["provider"] == "antigravity" and gemini["group"] == "gemini"
    assert default_group["group"] == "gemini"
    assert claude["groupLabel"] == "Claude and GPT models"
    assert sched["provider"] == "antigravity" and sched["group"] == "claude-gpt" and len(sched["nodes"]) == 2
    assert refreshed["group"] == "claude-gpt"
    assert ag.refresh_calls == ["claude-gpt"]
    assert fake.calls == codex_calls_before  # Antigravity 刷新不影响 Codex
    assert cfg["pollIntervalSec"] == 60.0 and cfg["enabled"] is True
    assert updated["pollIntervalSec"] == 45.0
    assert ag.poll_interval == 45.0
    assert bad.status_code == 400


def test_antigravity_heartbeat_routes(tmp_path):
    app, _, ag, ag_hbs = make_app(tmp_path)
    with TestClient(app) as client:
        default = client.get("/api/heartbeat?provider=antigravity").json()
        claude = client.get("/api/heartbeat?provider=antigravity&group=claude-gpt").json()
        toggled = client.post("/api/heartbeat?provider=antigravity&group=gemini", json={"enabled": False}).json()
        patched = client.post("/api/heartbeat?provider=antigravity&group=claude-gpt", json={"maxPerDay": 8}).json()
    assert default["provider"] == "antigravity" and default["group"] == "gemini"
    assert default["enabled"] is True and default["phase"] == "waiting"
    assert claude["group"] == "claude-gpt" and claude["enabled"] is False
    assert toggled["enabled"] is False and toggled["phase"] == "disabled"
    assert ag_hbs["gemini"].configured == [{"enabled": False}]
    assert patched["provider"] == "antigravity" and patched["group"] == "claude-gpt"
    assert ag_hbs["claude-gpt"].configured == [{"maxPerDay": 8}]


def test_disabled_antigravity_heartbeat_stub_and_routes(tmp_path):
    ag = FakeAgService(enabled=False)
    app, _, _, _ = make_app(tmp_path, ag=ag, ag_hbs={}, ag_config=merge_antigravity_config({"enabled": False}))
    with TestClient(app) as client:
        stub = client.get("/api/heartbeat?provider=antigravity&group=gemini")
        post = client.post("/api/heartbeat?provider=antigravity&group=gemini", json={"enabled": True})
        usage = client.get("/api/usage?provider=antigravity&group=gemini").json()
        health = client.get("/api/health").json()
        providers = client.get("/api/providers").json()
    assert stub.status_code == 200
    assert stub.json()["enabled"] is False and stub.json()["phase"] == "disabled"
    assert post.status_code == 409
    assert usage["status"] == "unavailable" and usage["error"]["code"] == "disabled"
    assert health["antigravity"]["enabled"] is False
    assert health["antigravity"]["status"] == "disabled"
    assert providers["providers"][1]["enabled"] is False


def test_build_antigravity_initializes_and_respects_config(tmp_path):
    cfg = merge_antigravity_config(
        {
            "enabled": True,
            "pollIntervalSec": 45,
            "groups": {
                "gemini": {
                    "enabled": True,
                    "heartbeat": {
                        "enabled": True,
                        "maxPerDay": 5,
                        "dryRun": True,
                        "graceSeconds": 30,
                        "model": "m1",
                    },
                }
            },
        }
    )
    data_dir = tmp_path / "data"
    service, hbs = build_antigravity(cfg, data_dir=data_dir)
    assert service.enabled is True
    assert set(hbs) == {"gemini", "claude-gpt"}
    gemini_store = HeartbeatStore(data_dir / "antigravity_heartbeat_gemini.json")
    g_state = gemini_store.snapshot()
    assert g_state["enabled"] is True
    assert g_state["maxPerDay"] == 5
    assert g_state["graceSeconds"] == 30
    assert g_state["dryRun"] is True
    assert hbs["gemini"].status()["dryRun"] is True
    assert hbs["gemini"].status()["maxPerDay"] == 5
    assert hbs["gemini"].status()["graceSeconds"] == 30
    # 用户在页面关闭心跳后，重启不会因为配置 enabled=true 被重新打开
    gemini_store.update({"enabled": False})
    _, hbs2 = build_antigravity(cfg, data_dir=data_dir)
    assert HeartbeatStore(data_dir / "antigravity_heartbeat_gemini.json").snapshot()["enabled"] is False
    # 配置里显式关闭心跳时，重启强制执行关闭
    gemini_store.update({"enabled": True})
    cfg_off = merge_antigravity_config({"enabled": True, "groups": {"gemini": {"heartbeat": {"enabled": False}}}})
    build_antigravity(cfg_off, data_dir=data_dir)
    assert HeartbeatStore(data_dir / "antigravity_heartbeat_gemini.json").snapshot()["enabled"] is False
    # provider 关闭时不创建心跳/文件
    off_dir = tmp_path / "off"
    service_off, hbs_off = build_antigravity(merge_antigravity_config({"enabled": False}), data_dir=off_dir)
    assert service_off.enabled is False
    assert hbs_off == {}
    assert not (off_dir / "antigravity_heartbeat_gemini.json").exists()


def test_create_app_auto_build_disabled_by_test_env(tmp_path):
    payload = make_payload(
        make_snapshot(
            primary=make_window(28, NOW + 3600, 300),
            secondary=make_window(57, NOW + 500000, 10080),
        )
    )
    fake = FakeClient(payload)
    service = UsageService(client_factory=lambda: fake, poll_interval=30)
    service._clock = lambda: float(NOW)
    heartbeat = HeartbeatScheduler(service, store=HeartbeatStore(tmp_path / "heartbeat.json"))
    app = create_app(service=service, settings=Settings(tmp_path / "settings.json"), heartbeat=heartbeat)
    assert app.state.antigravity.enabled is False
    assert app.state.antigravity_heartbeats == {}
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        usage = client.get("/api/usage?provider=antigravity&group=gemini").json()
    assert health["antigravity"]["enabled"] is False
    assert usage["error"]["code"] == "disabled"
