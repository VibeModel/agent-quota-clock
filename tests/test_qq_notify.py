"""QQ 内嵌推送、网关收消息与命令处理测试（保留本地，不纳入 git）。"""

from __future__ import annotations

import json
import threading
import time

from .conftest import PairedClient as TestClient

from backend.heartbeat import HeartbeatScheduler, HeartbeatStore
from backend.main import create_app
from backend.qq_api import QQApiError, QQBotClient
from backend.qq_gateway import INTENT_GROUP_AND_C2C, QQGateway
from backend.qq_notify import QQNotifier, format_schedule, format_status, format_usage
from backend.settings import Settings
from backend.usage_service import UsageService

NOW = 1_800_000_000.0


class FakeService:
    def __init__(self):
        self.snapshot_data = {
            "status": "live",
            "observedAt": "2030-06-23T12:00:00+08:00",
            "fiveHour": {
                "state": "active",
                "usedPercent": 9,
                "remainingPercent": 91,
                "resetsAtMs": int((NOW + 3600) * 1000),
            },
            "weekly": {"usedPercent": 64, "remainingPercent": 36, "resetsAtMs": int((NOW + 500000) * 1000)},
        }
        self.schedule_data = {
            "status": "live",
            "windowState": "active",
            "nodes": [
                {"index": 1, "atMs": int((NOW + 3600) * 1000), "kind": "actual"},
                {"index": 2, "atMs": int((NOW + 3600 + 18000) * 1000), "kind": "predicted"},
            ],
        }
        self.refresh_calls = 0

    def snapshot(self):
        return self.snapshot_data

    def schedule(self, count=4):
        return self.schedule_data

    def refresh(self):
        self.refresh_calls += 1
        return self.snapshot_data


class FakeHeartbeat:
    def __init__(self):
        self.status_data = {
            "enabled": True,
            "phase": "waiting",
            "phaseText": "等待到期",
            "fusedReason": None,
            "fusedAt": None,
            "fusedUntil": None,
            "lastSuccessAt": "2030-06-23T14:07:05+08:00",
            "stale": False,
            "todayCount": 1,
            "maxPerDay": 12,
            "dryRun": False,
            "nextActionAt": "2030-06-24T00:09:12+08:00",
            "lastResult": {"ok": True},
        }

    def status(self):
        return self.status_data


class FakeClient:
    def __init__(self, fail_send=0, fail_passive=0):
        self.calls = []
        self.fail_send = fail_send
        self.fail_passive = fail_passive

    def send_message(self, target_type, target_id, content, msg_id=None):
        self.calls.append((target_type, target_id, content, msg_id))
        if msg_id is not None and self.fail_passive > 0:
            self.fail_passive -= 1
            raise QQApiError("http_400", status=400)
        if self.fail_send > 0:
            self.fail_send -= 1
            raise QQApiError("network")
        return {"id": "msg"}


def write_config(tmp_path, **overrides):
    cfg = {
        "enabled": True,
        "appId": "app-1",
        "targetType": "c2c",
        "targetId": "user-1",
        "pushAllowlist": {"c2c": ["user-1"]},
        "commandAllowlist": {"c2c": ["user-1"], "group": ["group-1"]},
        "events": {
            "windowRefreshed": True,
            "heartbeatFused": True,
            "heartbeatRecovered": True,
            "heartbeatStale": True,
            "beforeRefreshMin": 0,
        },
    }
    for key, value in overrides.items():
        if key == "events":
            cfg["events"].update(value)
        else:
            cfg[key] = value
    path = tmp_path / "qq_notify.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def make_notifier(tmp_path, service=None, heartbeat=None, client=None, **overrides):
    service = service or FakeService()
    heartbeat = heartbeat or FakeHeartbeat()
    cfg = write_config(tmp_path, **overrides)
    client = client or FakeClient()
    notifier = QQNotifier(
        service,
        heartbeat,
        cfg,
        tmp_path / "qq_notify_state.json",
        clock=lambda: NOW,
        client_factory=lambda _cfg: client,
    )
    return notifier, service, heartbeat, client


def test_refresh_detected_once_and_survives_restart(tmp_path):
    notifier, service, _, client = make_notifier(tmp_path)
    assert notifier.tick(NOW) == []  # 首次观测只建基线
    assert client.calls == []

    service.snapshot_data["fiveHour"]["resetsAtMs"] = int((NOW + 5 * 3600) * 1000)
    assert notifier.tick(NOW + 5) == ["window_refreshed"]
    assert len(client.calls) == 1
    assert "5H 窗口已刷新" in client.calls[0][2]
    assert client.calls[0][0] == "c2c" and client.calls[0][1] == "user-1"
    assert client.calls[0][3] is None

    assert notifier.tick(NOW + 10) == []
    # 重启后不重复
    notifier2 = QQNotifier(
        service,
        FakeHeartbeat(),
        tmp_path / "qq_notify.json",
        tmp_path / "qq_notify_state.json",
        clock=lambda: NOW + 20,
        client_factory=lambda _cfg: client,
    )
    assert notifier2.tick(NOW + 20) == []
    assert len(client.calls) == 1


def test_sliding_window_changes_do_not_trigger_refresh(tmp_path):
    notifier, service, _, client = make_notifier(tmp_path)
    service.snapshot_data["fiveHour"]["state"] = "unstarted"
    service.snapshot_data["fiveHour"]["usedPercent"] = 0
    service.snapshot_data["fiveHour"]["resetsAtMs"] = int((NOW + 5 * 3600) * 1000)
    assert notifier.tick(NOW) == []
    service.snapshot_data["fiveHour"]["resetsAtMs"] = int((NOW + 5 * 3600 + 30) * 1000)
    assert notifier.tick(NOW + 30) == []
    assert client.calls == []

    # 之后被锚定为 active，应记为一次刷新
    service.snapshot_data["fiveHour"]["state"] = "active"
    service.snapshot_data["fiveHour"]["usedPercent"] = 1
    service.snapshot_data["fiveHour"]["resetsAtMs"] = int((NOW + 5 * 3600 + 40) * 1000)
    assert notifier.tick(NOW + 40) == ["window_refreshed"]
    assert len(client.calls) == 1


def test_fused_and_recovered_notifications(tmp_path):
    notifier, _, hb, client = make_notifier(tmp_path)
    assert notifier.tick(NOW) == []
    hb.status_data.update(
        {
            "phase": "fused",
            "phaseText": "已熔断",
            "fusedReason": "auth",
            "fusedAt": "2030-06-23T15:00:00+08:00",
            "fusedUntil": "2030-06-23T15:30:00+08:00",
        }
    )
    assert notifier.tick(NOW + 5) == ["heartbeat_fused"]
    assert "auth" in client.calls[0][2]
    assert notifier.tick(NOW + 10) == []
    hb.status_data.update(
        {"phase": "waiting", "phaseText": "等待到期", "fusedReason": None, "fusedAt": None, "fusedUntil": None}
    )
    assert notifier.tick(NOW + 15) == ["heartbeat_recovered"]
    assert notifier.tick(NOW + 20) == []
    assert len(client.calls) == 2


def test_stale_alert_once(tmp_path):
    notifier, _, hb, client = make_notifier(tmp_path)
    hb.status_data["stale"] = True
    assert notifier.tick(NOW) == ["heartbeat_stale"]
    assert notifier.tick(NOW + 5) == []
    assert len(client.calls) == 1


def test_failed_push_retries_with_backoff(tmp_path):
    client = FakeClient(fail_send=99)
    notifier, service, _, _ = make_notifier(tmp_path, client=client)
    assert notifier.tick(NOW) == []
    service.snapshot_data["fiveHour"]["resetsAtMs"] = int((NOW + 5 * 3600) * 1000)
    assert notifier.tick(NOW + 5) == []
    assert len(client.calls) == 3  # 1 次 + 重试 2 次
    state = json.loads((tmp_path / "qq_notify_state.json").read_text(encoding="utf-8"))
    key = next(iter(state["pending"]))
    assert state["pending"][key]["attempts"] == 1
    # 冷却期内不重试
    assert notifier.tick(NOW + 10) == []
    assert len(client.calls) == 3


def test_disabled_does_not_send_or_write_state(tmp_path):
    client = FakeClient()
    notifier, service, _, _ = make_notifier(tmp_path, enabled=False, client=client)
    service.snapshot_data["fiveHour"]["resetsAtMs"] = int((NOW + 5 * 3600) * 1000)
    assert notifier.tick(NOW) == []
    notifier.handle_inbound("c2c", "user-1", "msg-1", "额度")
    assert client.calls == []
    assert not notifier._state_path.exists()


def test_before_refresh_notification(tmp_path):
    notifier, service, _, client = make_notifier(tmp_path, events={"beforeRefreshMin": 10})
    resets = int((NOW + 600) * 1000)  # 10 分钟后
    service.snapshot_data["fiveHour"]["resetsAtMs"] = resets
    notifier._state.update({"initialized": True, "lastFiveResetsMs": resets})
    assert notifier.tick(NOW) == ["before_refresh"]
    assert "分钟后刷新" in client.calls[0][2]
    assert notifier.tick(NOW + 5) == []


def test_allowlist_and_wildcard(tmp_path):
    notifier, _, _, _ = make_notifier(tmp_path)
    assert notifier.is_allowed("c2c", "user-1") is True
    assert notifier.is_allowed("c2c", "user-2") is False
    assert notifier.is_allowed("group", "group-1") is True
    assert notifier.is_allowed("group", "user-1") is False

    wildcard, _, _, _ = make_notifier(tmp_path / "wild", commandAllowlist={"c2c": ["*"], "group": []})
    assert wildcard.is_allowed("c2c", "anyone") is False
    assert wildcard.is_allowed("group", "group-1") is False


def test_commands_format_and_refresh(tmp_path):
    notifier, service, _, _ = make_notifier(tmp_path)
    out = notifier.handle_command("额度", "c2c", "user-1")
    assert out["handled"] and "5H：" in out["reply"] and "已用 9%" in out["reply"]
    out = notifier.handle_command("/codex status", "c2c", "user-1")
    assert "等待到期" in out["reply"]
    out = notifier.handle_command("@bot 帮助", "group", "group-1")
    assert "额度" in out["reply"] and "帮助" in out["reply"]
    out = notifier.handle_command("日程 2", "group", "group-1")
    assert "实际" in out["reply"] and "预测" in out["reply"]
    out = notifier.handle_command("刷新", "c2c", "user-1")
    assert service.refresh_calls == 1 and "已只读刷新" in out["reply"]
    out = notifier.handle_command("乱七八糟", "c2c", "user-1")
    assert "未知指令" in out["reply"]
    assert notifier.handle_command("额度", "c2c", "stranger") == {"handled": False, "reply": ""}


def test_query_target_learning_and_reply(tmp_path):
    notifier, service, _, client = make_notifier(tmp_path, targetId="", learnTarget=True)
    notifier.handle_inbound("c2c", "user-1", "msg-1", "额度")
    assert len(client.calls) == 1
    assert client.calls[0][0] == "c2c" and client.calls[0][1] == "user-1"
    assert client.calls[0][3] == "msg-1"
    assert "5H：" in client.calls[0][2]
    state = json.loads((tmp_path / "qq_notify_state.json").read_text(encoding="utf-8"))
    assert state["lastTarget"] == {"type": "c2c", "id": "user-1"}

    assert notifier.tick(NOW) == []
    service.snapshot_data["fiveHour"]["resetsAtMs"] = int((NOW + 5 * 3600) * 1000)
    assert notifier.tick(NOW + 5) == ["window_refreshed"]
    assert client.calls[-1][0] == "c2c" and client.calls[-1][1] == "user-1"
    assert client.calls[-1][3] is None

    reloaded = QQNotifier(
        service,
        FakeHeartbeat(),
        tmp_path / "qq_notify.json",
        tmp_path / "qq_notify_state.json",
        clock=lambda: NOW + 10,
        client_factory=lambda _cfg: client,
    )
    assert reloaded._resolve_target(reloaded.config()) == ("c2c", "user-1")


def test_inbound_from_stranger_is_ignored(tmp_path):
    notifier, _, _, client = make_notifier(tmp_path, targetId="", learnTarget=True)
    notifier.handle_inbound("c2c", "stranger", "msg-2", "额度")
    assert client.calls == []
    assert notifier._state.get("lastTarget") is None


def test_passive_reply_falls_back_to_active(tmp_path):
    client = FakeClient(fail_passive=1)
    notifier, _, _, _ = make_notifier(tmp_path, client=client)
    notifier.handle_inbound("c2c", "user-1", "msg-9", "帮助")
    assert len(client.calls) == 2
    assert client.calls[0][3] == "msg-9"
    assert client.calls[1][3] is None


def test_config_defaults_and_env_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("QQ_APP_ID", raising=False)
    notifier = QQNotifier(
        FakeService(),
        FakeHeartbeat(),
        tmp_path / "missing.json",
        tmp_path / "state.json",
        clock=lambda: NOW,
        client_factory=lambda _cfg: FakeClient(),
    )
    cfg = notifier.config()
    assert cfg["enabled"] is False and cfg["appId"] == "" and cfg["targetType"] == "c2c"

    monkeypatch.setenv("QQ_APP_ID", "env-app")
    from backend.qq_notify import load_qq_config

    assert load_qq_config(tmp_path / "missing.json")["appId"] == "env-app"


def test_formatters_are_safe_for_missing_fields():
    assert "unknown" in format_usage({"status": "unavailable", "fiveHour": {}, "weekly": {}})
    assert "无" in format_status({"enabled": False})
    assert "暂无可用时间表" in format_schedule({"status": "expired", "nodes": []})


def test_bot_client_token_cache_send_and_gateway_url():
    calls = []

    def transport(url, method, payload, headers, timeout):
        calls.append((url, method, payload, dict(headers or {}), timeout))
        if url.endswith("/getAppAccessToken"):
            return {"access_token": "tok-1", "expires_in": 7200}
        if url.endswith("/v2/users/user-1/messages"):
            return {"id": "out-1"}
        if url.endswith("/v2/groups/group-1/messages"):
            return {"id": "out-2"}
        if url.endswith("/gateway"):
            return {"url": "wss://example.invalid/ws"}
        raise AssertionError(url)

    client = QQBotClient("app-1", "sec-1", transport=transport)
    assert client.access_token() == "tok-1"
    assert client.access_token() == "tok-1"
    token_calls = [c for c in calls if c[0].endswith("/getAppAccessToken")]
    assert len(token_calls) == 1
    assert token_calls[0][2] == {"appId": "app-1", "clientSecret": "sec-1"}

    client.send_message("c2c", "user-1", "你好", msg_id="m-1")
    send_call = calls[-1]
    assert send_call[0] == "https://api.sgroup.qq.com/v2/users/user-1/messages"
    assert send_call[1] == "POST"
    assert send_call[2] == {"content": "你好", "msg_type": 0, "msg_id": "m-1"}
    assert send_call[3]["Authorization"] == "QQBot tok-1"

    client.send_message("group", "group-1", "推送")
    group_call = calls[-1]
    assert group_call[0] == "https://api.sgroup.qq.com/v2/groups/group-1/messages"
    assert group_call[2] == {"content": "推送", "msg_type": 0}
    assert client.gateway_url() == "wss://example.invalid/ws"


def test_bot_client_retries_once_on_401():
    sends = []

    def transport(url, method, payload, headers, timeout):
        if url.endswith("/getAppAccessToken"):
            return {"access_token": "tok-1", "expires_in": 7200}
        sends.append(dict(headers))
        if len(sends) == 1:
            raise QQApiError("http_401", status=401)
        return {"id": "ok"}

    client = QQBotClient("app-1", "sec-1", transport=transport)
    assert client.send_message("c2c", "user-1", "hi") == {"id": "ok"}
    assert len(sends) == 2


def test_bot_client_validates_inputs():
    client = QQBotClient("app-1", "sec-1", transport=lambda *a: {})
    for args in (("c2c", "", "x"), ("c2c", "u", "  "), ("qq", "u", "x")):
        try:
            client.send_message(*args)
            raise AssertionError("expected QQApiError")
        except QQApiError:
            pass
    missing = QQBotClient("", "", transport=lambda *a: {})
    try:
        missing.access_token()
        raise AssertionError("expected QQApiError")
    except QQApiError as exc:
        assert str(exc) == "credentials_missing"


class FakeWS:
    def __init__(self, frames, recv_sleep=0.0, max_empty=10**9):
        self.frames = list(frames)
        self.sent = []
        self.recv_sleep = recv_sleep
        self.max_empty = max_empty
        self.empty = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def recv(self, timeout=None):
        if self.frames:
            return self.frames.pop(0)
        self.empty += 1
        if self.empty > self.max_empty:
            raise RuntimeError("end")
        if self.recv_sleep:
            time.sleep(min(self.recv_sleep, timeout or self.recv_sleep))
        raise TimeoutError

    def send(self, data):
        self.sent.append(json.loads(data))


class FakeGatewayClient:
    def access_token(self):
        return "tok-1"

    def gateway_url(self):
        return "wss://example.invalid/ws"


def test_gateway_identifies_dedupes_and_dispatches():
    received = []
    done = threading.Event()

    def on_message(target_type, target_id, msg_id, content):
        received.append((target_type, target_id, msg_id, content))
        if len(received) >= 2:
            done.set()

    c2c = {"id": "m1", "content": "额度", "author": {"user_openid": "user-1"}}
    group = {"id": "m2", "content": " 帮助", "group_openid": "group-1"}
    ws = FakeWS(
        [
            json.dumps({"op": 10, "d": {"heartbeat_interval": 60000}}),
            json.dumps({"op": 0, "s": 1, "t": "READY", "d": {}}),
            json.dumps({"op": 0, "s": 2, "t": "C2C_MESSAGE_CREATE", "d": c2c}),
            json.dumps({"op": 0, "s": 3, "t": "C2C_MESSAGE_CREATE", "d": c2c}),
            json.dumps({"op": 0, "s": 4, "t": "GROUP_AT_MESSAGE_CREATE", "d": group}),
            json.dumps({"op": 7, "d": None}),
        ]
    )
    gateway = QQGateway(
        lambda: FakeGatewayClient(),
        on_message,
        connect_fn=lambda url, **kwargs: ws,
    )
    gateway._run_session(FakeGatewayClient())
    assert done.wait(2)
    assert sorted(received) == sorted(
        [
            ("c2c", "user-1", "m1", "额度"),
            ("group", "group-1", "m2", " 帮助"),
        ]
    )
    identify = [item for item in ws.sent if item["op"] == 2]
    assert len(identify) == 1
    assert identify[0]["d"]["token"] == "QQBot tok-1"
    assert identify[0]["d"]["intents"] == INTENT_GROUP_AND_C2C


def test_gateway_sends_heartbeat():
    ws = FakeWS(
        [json.dumps({"op": 10, "d": {"heartbeat_interval": 50}})],
        recv_sleep=0.02,
        max_empty=8,
    )
    gateway = QQGateway(lambda: FakeGatewayClient(), lambda *a: None, connect_fn=lambda url, **kw: ws)
    try:
        gateway._run_session(FakeGatewayClient())
    except RuntimeError:
        pass
    ops = [item["op"] for item in ws.sent]
    assert 2 in ops and 1 in ops


class DummyNotifier:
    def __init__(self):
        self.started = 0
        self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def status(self):
        return {
            "enabled": True,
            "configured": True,
            "gatewayConnected": False,
            "gatewayReady": False,
            "lastError": None,
        }


def test_health_reports_qq_and_old_bridge_endpoint_removed(tmp_path):
    service = UsageService(client_factory=lambda: None)
    heartbeat = HeartbeatScheduler(service, store=HeartbeatStore(tmp_path / "heartbeat.json"))
    notifier = DummyNotifier()
    app = create_app(
        service=service,
        settings=Settings(tmp_path / "settings.json"),
        heartbeat=heartbeat,
        qq_notify=notifier,
    )
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["qq"]["configured"] is True
        assert health.json()["qq"]["gatewayReady"] is False
        # 路由已移除；静态挂载在 "/" 上，POST 会落到 405 而非 404。
        assert client.post("/api/qq/command", json={}).status_code in (404, 405)
    assert notifier.started == 1 and notifier.stopped == 1


def test_low_confidence_and_tiny_drift_do_not_repeat_refresh(tmp_path):
    notifier, service, _, client = make_notifier(tmp_path)
    assert notifier.tick(NOW) == []  # 基线：旧窗口
    new_anchor = int((NOW + 5 * 3600) * 1000)
    service.snapshot_data["fiveHour"].update(
        {"resetsAtMs": new_anchor, "usedPercent": 0, "confidence": "low"}
    )
    assert notifier.tick(NOW + 5) == []  # 到期瞬间低置信读数不推送
    service.snapshot_data["fiveHour"]["confidence"] = "high"
    assert notifier.tick(NOW + 10) == ["window_refreshed"]
    assert len(client.calls) == 1
    service.snapshot_data["fiveHour"]["resetsAtMs"] = new_anchor + 1000
    assert notifier.tick(NOW + 15) == []  # 同一窗口 1 秒修正：只更新锚点，不重复推送
    assert notifier._state["lastFiveResetsMs"] == new_anchor + 1000
    assert len(client.calls) == 1
