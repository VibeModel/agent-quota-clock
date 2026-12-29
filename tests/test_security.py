"""Offline regression tests. No CLI credentials, live inference or outbound messages."""
import json
import sys
import time

import pytest
from fastapi.testclient import TestClient

from backend import credentials
from backend.antigravity_config import merge_antigravity_config
from backend.heartbeat import HeartbeatStore
from backend.main import build_antigravity
from backend.processes import capture, child_env, trusted_path
from backend.qq_api import NoRedirect, QQApiError, QQBotClient
from backend.qq_gateway import QQGateway
from backend.qq_notify import _merge_config
from .test_api import make_client
from .test_heartbeat import Clock, FakeService, build, snapshot
from .test_qq_notify import FakeClient, NOW, make_notifier, write_config

ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def browser(tmp_path):
    app = make_client(tmp_path)[0].app
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        yield client


def pair(client):
    code = client.app.state.access.issue()
    response = client.post("/api/pair", json={"code": code})
    assert response.status_code == 200
    client.headers["Authorization"] = "Bearer " + response.json()["token"]
    return code


@pytest.mark.parametrize("route", ["health", "usage", "schedule", "config", "heartbeat", "providers"])
def test_private_routes(browser, route):
    assert browser.get("/api/" + route).status_code == 401
    pair(browser)
    result = browser.get("/api/" + route)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert all(k not in result.text for k in (
        "commandPreview", "stderrTail", "codexHome", "conversationId", "clientSecret", "command\""
    ))


def test_only_ui_is_public(browser):
    code = browser.app.state.access.issue()
    for url in ("/", "/app.js", "/style.css", "/icon.svg"):
        r = browser.get(url)
        assert r.status_code == 200 and code not in r.text
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    for url in ("/openapi.json", "/docs", "/data/settings.json", "/backend/main.py"):
        assert browser.get(url).status_code == 404


def test_pair_expiry_replay_logout_and_session_timeout(browser):
    auth = browser.app.state.access
    expired = auth.issue()
    auth.until = 0
    assert browser.post("/api/pair", json={"code": expired}).status_code == 401
    used = pair(browser)
    assert browser.post("/api/pair", json={"code": used}).status_code == 401
    assert browser.post("/api/logout", json={}).status_code == 200
    assert browser.get("/api/usage").status_code == 401
    pair(browser)
    auth.sessions[browser.headers["Authorization"]] = 0
    assert browser.get("/api/health").status_code == 401


def test_throttle_pairing(browser):
    for _ in range(5):
        assert browser.post("/api/pair", json={"code": "invalid"}).status_code == 401
    assert browser.post("/api/pair", json={"code": "invalid"}).status_code == 429


def test_writes_require_origin_session_and_typed_json(browser):
    path = "/api/heartbeat"
    body = {"enabled": True}
    assert browser.post(path, json=body).status_code == 401
    pair(browser)
    assert browser.post(path, headers={"Origin": "https://example.invalid"}, json=body).status_code == 403
    assert browser.post(path, headers={"Host": "localhost"}, json=body).status_code == 403
    assert browser.post(path, content="{}").status_code == 415
    assert browser.post(path, json={"unexpected": "x" * 5000}).status_code == 413
    for payload in ({"enabled": "true"}, {"maxPerDay": 49}, {"extra": "private-sample"}):
        r = browser.post(path, json=payload)
        assert r.status_code == 422 and "private-sample" not in r.text
    del browser.headers["origin"]
    assert browser.post(path, json=body).status_code == 403
    assert browser.get(path).json()["enabled"] is False


def test_first_run_read_only_and_independent_consent(tmp_path):
    config = merge_antigravity_config({"enabled": True})
    _, hb = build_antigravity(config, data_dir=tmp_path)
    for group in hb.values():
        assert group.status()["enabled"] is False
        assert group.tick() == "disabled"
    hb["gemini"].configure({"enabled": True})
    _, restarted = build_antigravity(config, data_dir=tmp_path)
    assert restarted["gemini"].status()["enabled"]
    assert not restarted["claude-gpt"].status()["enabled"]


@pytest.mark.parametrize("raw", ["{", "null", '{"enabled":true}', '{"enabled":"false","consentVersion":1}'])
def test_unconfirmed_state_never_fires(tmp_path, raw):
    path = tmp_path / "state.json"
    path.write_text(raw)
    assert HeartbeatStore(path).snapshot()["enabled"] is False


def test_redact_old_result_and_limit_audit(tmp_path):
    secret = "synthetic-sensitive-value"
    path = tmp_path / "old.json"
    result = {"ok": False, "error": secret, "stderrTail": secret, "conversationId": secret,
              "detail": {"token": secret}}
    path.write_text(json.dumps({"lastResult": result, "fusedReason": secret}))
    store = HeartbeatStore(path)
    assert secret not in repr(store.snapshot())
    store.record_fire(time.time(), result)
    assert secret not in path.read_text(encoding="utf-8")
    audit = tmp_path / "events.jsonl"
    hb, _, _ = build(FakeService(snapshot(resets_ms=0)), Clock(), tmp_path, audit_path=audit)
    hb._audit("ping", NOW - 8 * 86400, result)
    hb._audit("ping", NOW, result)
    text = audit.read_text(encoding="utf-8")
    assert secret not in text and len(text.splitlines()) == 1


def test_exhausted_before_reset(tmp_path):
    clock = Clock()
    service = FakeService(snapshot(resets_ms=int(clock() * 1000) + 600_000, state="exhausted", used=100))
    hb, runner, _ = build(service, clock, tmp_path)
    hb.tick()
    assert hb.status()["detail"] == "等待窗口重置" and runner.calls == 0
    clock.advance(601)
    hb.tick()
    assert "缓冲" in hb.status()["detail"] and runner.calls == 0


def test_cli_environment_and_bounds(tmp_path, monkeypatch):
    for name in ("QQ_CLIENT_SECRET", "QQ_APP_ID", "OPENAI_API_KEY", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "synthetic-sensitive-value")
    for codex in (True, False):
        env = child_env(codex=codex, overrides={"QQ_CLIENT_SECRET": "synthetic-sensitive-value"})
        assert "synthetic-sensitive-value" not in env.values()
    assert trusted_path("relative.exe") is None
    with pytest.raises(OSError):
        capture([sys.executable, "-I", "-c", "print('x'*3000)"], 8, env, tmp_path, limit=1024)


def test_credential_is_scoped_to_app(monkeypatch):
    assert not credentials.qq_secret("bad/name")
    monkeypatch.setenv("QQ_APP_ID", "sample")
    monkeypatch.setenv("QQ_CLIENT_SECRET", "simulated")
    monkeypatch.setattr(credentials, "os", type("Platform", (), {"name": "mock", "environ": dict(
        QQ_APP_ID="sample", QQ_CLIENT_SECRET="simulated")}))
    assert credentials.qq_secret("sample") == "simulated"
    assert not credentials.qq_secret("other")
    assert not _merge_config({"enabled": True, "clientSecret": "plaintext", "appId": "other"})["clientSecret"]


def test_no_learning_or_wildcard_by_default(tmp_path):
    notifier, _, _, _ = make_notifier(tmp_path, targetId="", pushAllowlist={"c2c": ["*"]})
    notifier.handle_inbound("c2c", "user-1", "msg-7", "帮助")
    assert notifier._state["lastTarget"] is None
    assert notifier._resolve_target(notifier.config())[1] == ""


@pytest.mark.parametrize("replacement", ["", "user-2"])
def test_pending_push_never_moves_to_another_recipient(tmp_path, replacement):
    notifier, service, _, client = make_notifier(tmp_path, client=FakeClient(fail_send=4))
    notifier.tick(NOW)
    service.snapshot_data["fiveHour"]["resetsAtMs"] = (NOW + 18000) * 1000
    notifier.tick(NOW + 5)
    assert notifier._state["pending"]
    count = len(client.calls)
    write_config(tmp_path, targetId=replacement, pushAllowlist={"c2c": [replacement]})
    notifier.tick(NOW + 100)
    assert not notifier._state["pending"] and len(client.calls) == count


def test_recheck_permission_on_retry(tmp_path):
    notifier, _, _, client = make_notifier(tmp_path)
    def revoke(*args):
        client.calls.append(args)
        write_config(tmp_path, pushAllowlist={})
        raise QQApiError("test")
    client.send_message = revoke
    with pytest.raises(QQApiError, match="revoked"):
        notifier._send_with_retries(notifier.config(), "example")
    assert len(client.calls) == 1


def test_reject_custom_qq_endpoints():
    with pytest.raises(QQApiError):
        QQBotClient("example", "demo", api_base="https://example.invalid")
    with pytest.raises(QQApiError):
        NoRedirect().redirect_request()
    class Dummy:
        def access_token(self):
            return "demo"
        def gateway_url(self):
            return "wss://example.invalid/"
    with pytest.raises(ValueError, match="untrusted_gateway"):
        QQGateway(lambda: None, lambda *a: None)._run_session(Dummy())


def test_response_omits_upstream_labels_and_identifiers(browser, monkeypatch):
    pair(browser)
    value = "private-upstream-sample"
    monkeypatch.setattr(browser.app.state.service, "snapshot", lambda: {
        "plan": {"limitName": value, "planType": value},
        "fiveHour": {"bucketId": value},
        "resetCredits": {"credits": [{"id": value, "title": value, "description": value}]},
        "error": {"code": value, "message": value},
    })
    response = browser.get("/api/usage")
    assert response.status_code == 200 and value not in response.text


def test_new_client_cannot_reuse_a_previous_server_token(browser, tmp_path):
    pair(browser)
    other = make_client(tmp_path)[0].app
    with TestClient(other, base_url=ORIGIN) as client:
        headers = {"Authorization": browser.headers["Authorization"]}
        assert client.get("/api/usage", headers=headers).status_code == 401


def test_examples_default_to_inactive():
    from pathlib import Path
    examples = Path(__file__).resolve().parents[1] / "examples"
    for path in examples.glob("*.json"):
        cfg = json.loads(path.read_text(encoding="utf-8"))
        assert cfg["enabled"] is False
        assert "clientSecret" not in cfg


def test_parse_windows_generic_credential(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    blob = ctypes.create_string_buffer("simulated".encode("utf-16-le"))
    record = credentials.Credential()
    record.UserName = "sample"
    record.CredentialBlob = ctypes.addressof(blob)
    record.CredentialBlobSize = len(blob.raw) - 1
    freed = []

    def read(target, kind, flags, pointer):
        assert target == "AgentQuotaClock/QQ/sample"
        ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(credentials.Credential)))[0] = ctypes.pointer(record)
        return 1

    def free(ptr):
        freed.append(True)

    fake = SimpleNamespace(CredReadW=read, CredFree=free)
    monkeypatch.setattr(credentials, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: fake, raising=False)
    assert credentials.qq_secret("sample") == "simulated" and freed


def test_targets_cannot_learn_without_push_consent(tmp_path):
    notifier, _, _, _ = make_notifier(tmp_path, learnTarget=True, targetId="", pushAllowlist={})
    notifier.handle_inbound("c2c", "user-1", "msg", "帮助")
    assert notifier._state["lastTarget"] is None
