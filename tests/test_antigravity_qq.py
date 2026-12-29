"""QQ 通知的 Antigravity 事件与 ag 指令测试（保留本地，不纳入 git）。"""

from __future__ import annotations

import json

from backend.qq_notify import QQNotifier, format_antigravity_usage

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
    def __init__(self, enabled=True, today_count=1):
        self.status_data = {
            "enabled": enabled,
            "phase": "waiting" if enabled else "disabled",
            "phaseText": "等待到期" if enabled else "已关闭",
            "fusedReason": None,
            "fusedAt": None,
            "fusedUntil": None,
            "lastSuccessAt": "2030-06-23T14:07:05+08:00",
            "stale": False,
            "todayCount": today_count,
            "maxPerDay": 6,
            "dryRun": False,
            "nextActionAt": "2030-06-24T00:09:12+08:00",
            "lastResult": {"ok": True},
        }

    def status(self):
        return self.status_data


class FakeAg:
    def __init__(self):
        self.snaps = {
            "gemini": self._snap(
                "gemini",
                "Gemini Models",
                five_state="active",
                five_resets=int((NOW + 3600) * 1000),
                used=20.6,
                remain=79.4,
                week_resets=int((NOW + 500000) * 1000),
                week_used=5.4,
                week_remain=94.6,
            ),
            "claude-gpt": self._snap(
                "claude-gpt",
                "Claude and GPT models",
                five_state="unstarted",
                five_resets=None,
                used=0.0,
                remain=100.0,
                week_resets=None,
                week_used=0.0,
                week_remain=100.0,
            ),
        }
        self.refresh_calls = []

    @staticmethod
    def _snap(group, label, *, five_state, five_resets, used, remain, week_resets, week_used, week_remain):
        return {
            "source": "agy",
            "provider": "antigravity",
            "group": group,
            "groupLabel": label,
            "status": "live",
            "valid": True,
            "stale": False,
            "enabled": True,
            "observedAt": "2030-06-28T12:00:00+08:00",
            "observedAtMs": int(NOW * 1000),
            "fiveHour": {
                "state": five_state,
                "usedPercent": used,
                "remainingPercent": remain,
                "resetsAtMs": five_resets,
            },
            "weekly": {
                "state": "active" if week_resets else "unstarted",
                "usedPercent": week_used,
                "remainingPercent": week_remain,
                "resetsAtMs": week_resets,
            },
            "resetCredits": None,
            "error": None,
        }

    def snapshot(self, group=None):
        return self.snaps[group or "gemini"]

    def refresh(self, group=None):
        self.refresh_calls.append(group)
        return self.snapshot(group)

    def schedule(self, group=None, count=4):
        gid = group or "gemini"
        nodes = [
            {
                "index": i + 1,
                "atMs": int((NOW + 3600 + i * 5 * 3600) * 1000),
                "kind": "actual" if i == 0 else "predicted",
            }
            for i in range(count)
        ]
        return {"status": "live", "windowState": "active", "nodes": nodes, "provider": "antigravity", "group": gid}


class FakeClient:
    def __init__(self):
        self.calls = []

    def send_message(self, target_type, target_id, content, msg_id=None):
        self.calls.append((target_type, target_id, content, msg_id))
        return {"id": "msg"}


def write_config(tmp_path):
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
    path = tmp_path / "qq_notify.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def make_notifier(tmp_path, ag=None, hbs=None, client=None):
    service = FakeService()
    heartbeat = FakeHeartbeat()
    cfg = write_config(tmp_path)
    client = client or FakeClient()
    ag = ag or FakeAg()
    hbs = hbs if hbs is not None else {
        "gemini": FakeHeartbeat(enabled=True, today_count=1),
        "claude-gpt": FakeHeartbeat(enabled=False, today_count=0),
    }
    notifier = QQNotifier(
        service,
        heartbeat,
        cfg,
        tmp_path / "qq_notify_state.json",
        clock=lambda: NOW,
        client_factory=lambda _cfg: client,
        antigravity=ag,
        antigravity_groups=["gemini", "claude-gpt"],
        antigravity_heartbeats=hbs,
    )
    return notifier, service, heartbeat, ag, hbs, client


def test_ag_refresh_events_baseline_namespace_and_restart(tmp_path):
    notifier, _, _, ag, _, client = make_notifier(tmp_path)
    old_anchor = ag.snaps["gemini"]["fiveHour"]["resetsAtMs"]
    assert notifier.tick(NOW) == []  # 首次只建基线
    assert client.calls == []
    assert notifier._state["sources"]["antigravity:gemini"]["lastFiveResetsMs"] == old_anchor

    new_anchor = int((NOW + 5 * 3600) * 1000)
    ag.snaps["gemini"]["fiveHour"]["resetsAtMs"] = new_anchor
    assert notifier.tick(NOW + 5) == ["window_refreshed"]
    assert len(client.calls) == 1
    content = client.calls[0][2]
    assert "[Antigravity·Gemini] 5H 窗口已刷新" in content
    key = f"refresh:antigravity:gemini:{new_anchor}"
    assert key in notifier._state["notified"]
    assert notifier.tick(NOW + 10) == []

    claude_anchor = int((NOW + 6 * 3600) * 1000)
    ag.snaps["claude-gpt"]["fiveHour"].update({"state": "active", "usedPercent": 1.0, "resetsAtMs": claude_anchor})
    assert notifier.tick(NOW + 15) == ["window_refreshed"]
    assert len(client.calls) == 2
    assert "[Antigravity·Claude/GPT] 5H 窗口已刷新" in client.calls[1][2]
    assert f"refresh:antigravity:claude-gpt:{claude_anchor}" in notifier._state["notified"]

    reloaded = QQNotifier(
        FakeService(),
        FakeHeartbeat(),
        tmp_path / "qq_notify.json",
        tmp_path / "qq_notify_state.json",
        clock=lambda: NOW + 20,
        client_factory=lambda _cfg: client,
        antigravity=ag,
        antigravity_groups=["gemini", "claude-gpt"],
        antigravity_heartbeats={
            "gemini": FakeHeartbeat(enabled=True, today_count=1),
            "claude-gpt": FakeHeartbeat(enabled=False, today_count=0),
        },
    )
    assert reloaded.tick(NOW + 20) == []
    assert len(client.calls) == 2


def test_ag_fused_recovered_and_stale_events(tmp_path):
    notifier, _, _, _, hbs, client = make_notifier(tmp_path)
    assert notifier.tick(NOW) == []
    gemini_hb = hbs["gemini"]
    gemini_hb.status_data.update(
        {
            "phase": "fused",
            "phaseText": "已熔断",
            "fusedReason": "auth",
            "fusedAt": "2030-06-23T15:00:00+08:00",
            "fusedUntil": "2030-06-23T15:30:00+08:00",
        }
    )
    assert notifier.tick(NOW + 5) == ["heartbeat_fused"]
    assert len(client.calls) == 1
    content = client.calls[0][2]
    assert "[Antigravity·Gemini] 到期心跳已熔断" in content
    assert "auth" in content and "agy login" in content
    assert any(key.startswith("fused:antigravity:gemini:") for key in notifier._state["notified"])
    assert notifier.tick(NOW + 10) == []

    gemini_hb.status_data.update(
        {"phase": "waiting", "phaseText": "等待到期", "fusedReason": None, "fusedAt": None, "fusedUntil": None}
    )
    assert notifier.tick(NOW + 15) == ["heartbeat_recovered"]
    assert "[Antigravity·Gemini] 到期心跳已解除熔断" in client.calls[1][2]
    assert any(key.startswith("recovered:antigravity:gemini:") for key in notifier._state["notified"])

    gemini_hb.status_data["stale"] = True
    assert notifier.tick(NOW + 20) == ["heartbeat_stale"]
    content = client.calls[2][2]
    assert "[Antigravity·Gemini]" in content and "停摆" in content and "agy login" in content
    assert "stale:antigravity:gemini:2030-06-23T14:07:05+08:00" in notifier._state["notified"]
    assert notifier.tick(NOW + 25) == []


def test_ag_commands_and_codex_compat(tmp_path):
    notifier, service, _, ag, _, _ = make_notifier(tmp_path)
    out = notifier.handle_command("额度 ag", "c2c", "user-1")
    assert out["handled"] is True
    reply = out["reply"]
    assert "Antigravity 额度" in reply
    assert "[Antigravity·Gemini]" in reply and "[Antigravity·Claude/GPT]" in reply
    assert "已用 20.6%" in reply and "剩余 100%" in reply
    assert "resetCredits" not in reply

    out = notifier.handle_command("状态 ag", "c2c", "user-1")
    assert "Antigravity 心跳状态" in out["reply"]
    assert "[Antigravity·Gemini]" in out["reply"] and "今日 1/6" in out["reply"]
    assert "[Antigravity·Claude/GPT]" in out["reply"] and "关闭" in out["reply"]

    out = notifier.handle_command("@bot 日程 ag 2", "group", "group-1")
    reply = out["reply"]
    assert "Antigravity 5H 刷新日程" in reply
    assert "[Antigravity·Gemini]" in reply and "[Antigravity·Claude/GPT]" in reply
    assert "实际" in reply and "预测" in reply

    out = notifier.handle_command("刷新 ag", "c2c", "user-1")
    assert ag.refresh_calls == [None]
    assert "已只读刷新 Antigravity 额度" in out["reply"] and "Antigravity 额度" in out["reply"]

    out = notifier.handle_command("帮助 ag", "c2c", "user-1")
    assert "额度 ag" in out["reply"] and "帮助 ag" in out["reply"] and "后缀 ag" in out["reply"]

    out = notifier.handle_command("额度", "c2c", "user-1")
    assert "Codex 额度" in out["reply"] and "Antigravity" not in out["reply"]
    out = notifier.handle_command("状态", "c2c", "user-1")
    assert "Codex 心跳状态" in out["reply"]
    out = notifier.handle_command("日程 2", "c2c", "user-1")
    assert "Codex 5H 刷新日程" in out["reply"]
    out = notifier.handle_command("刷新", "c2c", "user-1")
    assert service.refresh_calls == 1 and "已只读刷新额度" in out["reply"]
    out = notifier.handle_command("帮助", "c2c", "user-1")
    assert "Antigravity：加 ag 后缀" in out["reply"]

    assert notifier.handle_command("额度 ag", "c2c", "stranger") == {"handled": False, "reply": ""}


def test_ag_commands_without_source_or_disabled(tmp_path):
    service = FakeService()
    heartbeat = FakeHeartbeat()
    cfg = write_config(tmp_path)
    client = FakeClient()
    notifier = QQNotifier(
        service,
        heartbeat,
        cfg,
        tmp_path / "qq_notify_state.json",
        clock=lambda: NOW,
        client_factory=lambda _cfg: client,
    )
    out = notifier.handle_command("额度 ag", "c2c", "user-1")
    assert "未启用" in out["reply"]

    ag = FakeAg()
    ag.snaps["gemini"]["status"] = "unavailable"
    ag.snaps["gemini"]["error"] = {"code": "disabled", "message": "Antigravity 已在配置中关闭"}
    text = format_antigravity_usage(ag, ["gemini"])
    assert "Antigravity 已在配置中关闭" in text


def test_ag_schedule_format_is_compact():
    ag = FakeAg()
    from backend.qq_notify import format_antigravity_schedule

    text = format_antigravity_schedule(ag, ["gemini", "claude-gpt"], 8)
    assert len(text) <= 480
    assert text.startswith("Antigravity 5H 刷新日程")
    assert "[Antigravity·Gemini]" in text and "[Antigravity·Claude/GPT]" in text
