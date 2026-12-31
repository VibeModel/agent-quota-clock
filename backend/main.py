"""本地 Web 服务：只监听 127.0.0.1，向前端暴露标准化额度与预测接口。

配对后默认 provider 为 Codex；Antigravity 通过 provider=antigravity
与 group=gemini|claude-gpt 访问。配置见 data/antigravity.json（gitignored）。
"""

from __future__ import annotations

import argparse
import sys
import os
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .access import install_access
from .antigravity_client import AntigravityClient
from .antigravity_config import (
    GROUP_ORDER,
    load_antigravity_config,
    merge_antigravity_config,
    update_antigravity_config,
)
from .antigravity_heartbeat import DEFAULT_PROMPT, AntigravityRunner
from .antigravity_service import GROUP_LABEL_BY_ID, AntigravityService
from .codex_client import cli_info
from .heartbeat import DEFAULT_GRACE_SECONDS, HeartbeatRunner, HeartbeatScheduler, HeartbeatStore
from .qq_notify import QQNotifier
from .settings import Settings
from .usage_service import MAX_POLL_SECONDS, MIN_POLL_SECONDS, UsageService

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT / "frontend"
DATA_DIR = Path(os.environ.get("AQC_DATA_DIR", ROOT / "data")).resolve()
SETTINGS_PATH = DATA_DIR / "settings.json"
HEARTBEAT_PATH = DATA_DIR / "heartbeat.json"
HEARTBEAT_AUDIT = DATA_DIR / "heartbeat-v2.jsonl"
QQ_CONFIG_PATH = DATA_DIR / "qq_notify.json"
QQ_STATE_PATH = DATA_DIR / "qq_notify_state.json"
ANTIGRAVITY_CONFIG_PATH = DATA_DIR / "antigravity.json"

APP_VERSION = "0.6.1"
DEFAULT_PORT = 8765
DEFAULT_AG_MODELS = {"gemini": "gemini-4-neon-low", "claude-gpt": "claude-sonnet-5-5-low"}


class ConfigPatch(BaseModel, extra="forbid", strict=True):
    pollIntervalSec: float = Field(..., ge=MIN_POLL_SECONDS, le=MAX_POLL_SECONDS)


class HeartbeatPatch(BaseModel, extra="forbid", strict=True):
    enabled: bool | None = None
    graceSeconds: int | None = Field(default=None, ge=0, le=600)
    maxPerDay: int | None = Field(default=None, ge=1, le=48)
    dryRun: bool | None = None


def _antigravity_disabled_by_env() -> bool:
    """测试 / 开发隔离开关：设置后不启动 Antigravity 轮询与心跳。"""
    return os.environ.get("CODEX_CLOCK_DISABLE_ANTIGRAVITY", "").strip().lower() in {"1", "true", "yes", "on"}


def _heartbeat_summary(hb: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": hb.get("phase"),
        "enabled": bool(hb.get("enabled")),
        "fusedReason": hb.get("fusedReason"),
        "lastSuccessAt": hb.get("lastSuccessAt"),
        "stale": bool(hb.get("stale")),
    }


def _disabled_heartbeat_status(group: str) -> dict[str, Any]:
    return {
        "provider": "antigravity",
        "group": group,
        "enabled": False,
        "phase": "disabled",
        "phaseText": "已关闭",
        "detail": "Antigravity 心跳未启用",
        "dryRun": False,
        "graceSeconds": DEFAULT_GRACE_SECONDS,
        "maxPerDay": 0,
        "todayCount": 0,
        "boundaryAt": None,
        "nextActionAt": None,
        "lastFireAt": None,
        "lastResult": None,
        "attempts": 0,
        "handledCount": 0,
        "fusedReason": None,
        "fusedAt": None,
        "fusedUntil": None,
        "lastSuccessAt": None,
        "stale": False,
    }


def build_antigravity(
    config: dict[str, Any],
    data_dir: Path = DATA_DIR,
) -> tuple[AntigravityService, dict[str, HeartbeatScheduler]]:
    """按配置构造 AntigravityService 与各组心跳调度器（不启动线程）。"""
    enabled = bool(config.get("enabled"))
    proxy = str(config.get("proxy") or "").strip()
    env = {"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy} if proxy else None
    client = AntigravityClient(command=str(config.get("command") or "").strip() or None, env=env)
    service = AntigravityService(
        client,
        poll_interval=float(config.get("pollIntervalSec") or 60),
        enabled=enabled,
    )
    heartbeats: dict[str, HeartbeatScheduler] = {}
    if not enabled:
        return service, heartbeats
    groups_cfg = config.get("groups") or {}
    for gid in GROUP_ORDER:
        gcfg = groups_cfg.get(gid) or {}
        if not bool(gcfg.get("enabled", True)):
            continue
        hb_cfg = gcfg.get("heartbeat") or {}
        store_path = data_dir / f"antigravity_heartbeat_{gid}.json"
        audit_path = data_dir / f"antigravity_heartbeat_{gid}-v2.jsonl"
        existed = store_path.exists()
        store = HeartbeatStore(store_path)
        if not existed:
            store.update(
                {
                    "enabled": bool(hb_cfg.get("enabled", False)),
                    "graceSeconds": int(hb_cfg.get("graceSeconds", DEFAULT_GRACE_SECONDS)),
                    "maxPerDay": int(hb_cfg.get("maxPerDay", 6)),
                    "dryRun": bool(hb_cfg.get("dryRun", False)),
                }
            )
        elif hb_cfg.get("enabled") is False and store.snapshot()["enabled"]:
            # 配置里显式关闭心跳时，重启后强制执行关闭（页面重新开启仍可生效）。
            store.update({"enabled": False})
        snapshot = store.snapshot()
        model = str(hb_cfg.get("model") or "").strip() or DEFAULT_AG_MODELS.get(gid, "gemini-4-neon-low")
        prompt = str(hb_cfg.get("prompt") or "").strip() or DEFAULT_PROMPT
        runner = AntigravityRunner(
            client,
            model=model,
            prompt=prompt,
            dry_run=bool(snapshot.get("dryRun")),
        )
        heartbeats[gid] = HeartbeatScheduler(
            service.for_group(gid),
            runner=runner,
            store=store,
            audit_path=audit_path,
            name=f"heartbeat-antigravity-{gid}",
        )
    return service, heartbeats


def create_app(
    service: UsageService | None = None,
    settings: Settings | None = None,
    heartbeat: HeartbeatScheduler | None = None,
    qq_notify: QQNotifier | None = None,
    *,
    antigravity: Any | None = None,
    antigravity_heartbeats: dict[str, Any] | None = None,
    antigravity_config: dict[str, Any] | None = None,
) -> FastAPI:
    settings = settings or Settings(SETTINGS_PATH)
    service = service or UsageService(poll_interval=settings.get("pollIntervalSec", 30))
    if heartbeat is None:
        store = HeartbeatStore(HEARTBEAT_PATH)
        heartbeat = HeartbeatScheduler(
            service,
            runner=HeartbeatRunner(dry_run=bool(store.snapshot().get("dryRun"))),
            store=store,
            audit_path=HEARTBEAT_AUDIT,
        )

    if antigravity_config is None:
        ag_config = load_antigravity_config(ANTIGRAVITY_CONFIG_PATH)
    else:
        ag_config = merge_antigravity_config(antigravity_config)

    ag_managed = antigravity is None
    if antigravity is None:
        effective = dict(ag_config)
        effective["enabled"] = bool(ag_config.get("enabled")) and not _antigravity_disabled_by_env()
        ag_service, built_heartbeats = build_antigravity(effective)
        ag_enabled = bool(effective.get("enabled"))
        if antigravity_heartbeats is None:
            ag_heartbeats: dict[str, Any] = dict(built_heartbeats)
        else:
            ag_heartbeats = dict(antigravity_heartbeats)
    else:
        ag_service = antigravity
        ag_enabled = bool(getattr(ag_service, "enabled", True))
        ag_heartbeats = dict(antigravity_heartbeats or {})

    all_groups = list(GROUP_ORDER)
    configured_enabled_groups = [
        gid for gid in all_groups if bool((ag_config.get("groups") or {}).get(gid, {}).get("enabled", True))
    ]
    def default_ag_group() -> str:
        if configured_enabled_groups:
            return configured_enabled_groups[0]
        return all_groups[0]

    def resolve_ag_group(group: str | None) -> str:
        if isinstance(group, str) and group.strip():
            if group.strip() not in all_groups:
                raise HTTPException(400, "Unknown group")
            return group.strip()
        return default_ag_group()

    def resolve_provider(provider: str | None) -> str:
        name = (provider or "codex").strip().lower()
        if name not in ("codex", "antigravity"):
            raise HTTPException(status_code=400, detail="Unknown provider")
        return name

    if qq_notify is None:
        qq_notify = QQNotifier(
            service,
            heartbeat,
            QQ_CONFIG_PATH,
            QQ_STATE_PATH,
            antigravity=ag_service,
            antigravity_groups=all_groups,
            antigravity_heartbeats=ag_heartbeats,
        )

    def antigravity_health() -> dict[str, Any]:
        if ag_service is None:
            return {
                "enabled": False,
                "available": False,
                "status": "disabled",
                "lastError": None,
                "pollIntervalSeconds": 60,
                "groups": [],
            }
        status_fn = getattr(ag_service, "status", None)
        st = status_fn() if callable(status_fn) else {"status": "unknown"}
        if not isinstance(st, dict):
            st = {"status": "unknown"}
        enabled_value = bool(st.get("enabled", ag_enabled))
        groups = []
        groups_cfg = ag_config.get("groups") or {}
        for gid in all_groups:
            snap = ag_service.snapshot(gid)
            hb = ag_heartbeats.get(gid)
            hb_summary = (
                _heartbeat_summary(hb.status())
                if hb is not None and hasattr(hb, "status")
                else {
                    "phase": "disabled",
                    "enabled": False,
                    "fusedReason": None,
                    "lastSuccessAt": None,
                    "stale": False,
                }
            )
            groups.append(
                {
                    "id": gid,
                    "label": snap.get("groupLabel") or GROUP_LABEL_BY_ID.get(gid, gid),
                    "enabled": bool(groups_cfg.get(gid, {}).get("enabled", True)) and enabled_value,
                    "status": snap.get("status"),
                    "observedAt": snap.get("observedAt"),
                    "heartbeat": hb_summary,
                }
            )
        return {
            "enabled": enabled_value,
            "available": bool(st.get("available")),
            "status": st.get("status"),
            "lastError": "unavailable" if st.get("lastError") else None,
            "pollIntervalSeconds": st.get("pollIntervalSeconds"),
            "groups": groups,
        }

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        service.start()
        if ag_service is not None and hasattr(ag_service, "start"):
            ag_service.start()
        heartbeat.start()
        for hb in ag_heartbeats.values():
            if hasattr(hb, "start"):
                hb.start()
        qq_notify.start()
        try:
            yield
        finally:
            qq_notify.stop()
            for hb in ag_heartbeats.values():
                if hasattr(hb, "stop"):
                    hb.stop()
            heartbeat.stop()
            if ag_service is not None and hasattr(ag_service, "stop"):
                ag_service.stop()
            service.stop()

    app = FastAPI(title="Agent Quota Clock", version=APP_VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    install_access(app)
    app.state.service = service
    app.state.settings = settings
    app.state.heartbeat = heartbeat
    app.state.qq_notify = qq_notify
    app.state.antigravity = ag_service
    app.state.antigravity_heartbeats = ag_heartbeats
    app.state.antigravity_config = ag_config

    @app.get("/api/health")
    def health() -> dict:
        hb = heartbeat.status()
        return {
            "status": "ok",
            "version": APP_VERSION,
            "codex": {"found": cli_info()["found"]},
            "appServer": {
                "running": service.client_running,
                "pollIntervalSeconds": service.poll_interval,
            },
            "heartbeat": {
                "phase": hb["phase"],
                "enabled": hb["enabled"],
                "fusedReason": hb["fusedReason"],
                "lastSuccessAt": hb["lastSuccessAt"],
                "stale": hb["stale"],
            },
            "antigravity": antigravity_health(),
            "qq": qq_notify.status(),
        }

    @app.get("/api/providers")
    def providers() -> dict:
        hb = heartbeat.status()
        ag = antigravity_health()
        return {
            "providers": [
                {
                    "id": "codex",
                    "label": "Codex",
                    "enabled": True,
                    "available": True,
                    "status": service.snapshot().get("status"),
                    "pollIntervalSeconds": service.poll_interval,
                    "groups": [
                        {
                            "id": "default",
                            "label": "Codex",
                            "enabled": True,
                            "status": service.snapshot().get("status"),
                            "heartbeat": _heartbeat_summary(hb),
                        }
                    ],
                },
                {
                    "id": "antigravity",
                    "label": "Antigravity",
                    "enabled": ag["enabled"],
                    "available": ag["available"],
                    "status": ag["status"],
                    "lastError": ag.get("lastError"),
                    "pollIntervalSeconds": ag.get("pollIntervalSeconds"),
                    "groups": [
                        {
                            "id": item["id"],
                            "label": item["label"],
                            "enabled": item["enabled"],
                            "status": item["status"],
                            "heartbeat": item["heartbeat"],
                        }
                        for item in ag.get("groups") or []
                    ],
                },
            ]
        }

    def public_usage(snapshot):
        result = {k: snapshot[k] for k in (
            "source", "provider", "group", "groupLabel", "enabled", "status", "valid", "stale",
            "observedAt", "observedAtMs", "lastAttemptAt", "dataAgeSeconds", "fiveHour", "weekly",
            "resetCredits", "pollIntervalSeconds", "serverTime"
        ) if k in snapshot}
        plan = (snapshot.get("plan") or {}).get("planType")
        result["plan"] = {"planType": plan if plan in (
            "free", "go", "plus", "pro", "team", "business", "enterprise", "edu", "antigravity"
        ) else None}
        error = snapshot.get("error") or {}
        code = error.get("code")
        if code not in ("disabled", "auth", "network", "cli_missing", "not_logged_in", "timeout",
                        "no_data", "group_missing", "data_expired", "rate_limited"):
            code = "unavailable"
        result["error"] = {"code": code, "message": "额度暂不可用"} if error else None
        for key in ("fiveHour", "weekly"):
            window = result.get(key)
            if isinstance(window, dict):
                result[key] = {k: v for k, v in window.items() if k in (
                    "label", "state", "confidence", "evidence", "usedPercent", "remainingPercent",
                    "resetsAt", "resetsAtMs", "resetsAtIso", "windowDurationMins", "durationInferred"
                )}
        credits = result.get("resetCredits")
        if credits:
            result["resetCredits"] = {**credits, "credits": [
                {k: v for k, v in card.items() if k not in ("id", "title", "description")} for card in credits.get("credits", [])
            ]}
        return result

    @app.get("/api/usage")
    def usage(provider: str = Query("codex"), group: str | None = Query(None)) -> dict:
        name = resolve_provider(provider)
        if name == "antigravity":
            return public_usage(ag_service.snapshot(resolve_ag_group(group)))
        return public_usage(service.snapshot())

    @app.get("/api/schedule")
    def schedule(
        count: int = Query(4, ge=1, le=8),
        provider: str = Query("codex"),
        group: str | None = Query(None),
    ) -> dict:
        name = resolve_provider(provider)
        if name == "antigravity":
            return ag_service.schedule(resolve_ag_group(group), count)
        return service.schedule(count)

    @app.post("/api/refresh")
    def refresh(provider: str = Query("codex"), group: str | None = Query(None)) -> dict:
        name = resolve_provider(provider)
        if name == "antigravity":
            return public_usage(ag_service.refresh(resolve_ag_group(group)))
        return public_usage(service.refresh())

    @app.get("/api/config")
    def read_config(provider: str = Query("codex")) -> dict:
        name = resolve_provider(provider)
        if name == "antigravity":
            return {
                "pollIntervalSec": ag_service.poll_interval,
                "enabled": bool(getattr(ag_service, "enabled", ag_enabled)),
                "groups": all_groups,
            }
        return {"pollIntervalSec": service.poll_interval}

    @app.post("/api/config")
    def write_config(patch: ConfigPatch, provider: str = Query("codex")) -> dict:
        name = resolve_provider(provider)
        if name == "antigravity":
            setter = getattr(ag_service, "set_poll_interval", None)
            if callable(setter):
                interval = float(setter(patch.pollIntervalSec))
            else:
                interval = float(patch.pollIntervalSec)
            if ag_managed:
                update_antigravity_config(ANTIGRAVITY_CONFIG_PATH, {"pollIntervalSec": interval})
            return {"pollIntervalSec": interval}
        interval = service.set_poll_interval(patch.pollIntervalSec)
        settings.update({"pollIntervalSec": interval})
        return {"pollIntervalSec": interval}

    @app.get("/api/heartbeat")
    def read_heartbeat(provider: str = Query("codex"), group: str | None = Query(None)) -> dict:
        name = resolve_provider(provider)
        if name == "antigravity":
            gid = resolve_ag_group(group)
            hb = ag_heartbeats.get(gid)
            if hb is None:
                return _disabled_heartbeat_status(gid)
            status = hb.status()
            if isinstance(status, dict):
                config = ag_config["groups"][gid]["heartbeat"]
                model = config["model"]
                return {**status, "provider": "antigravity", "group": gid,
                        "modelLabel": model if model in DEFAULT_AG_MODELS.values() else "自定义模型",
                        "customPrompt": config["prompt"] != DEFAULT_PROMPT}
            return status
        return heartbeat.status()

    @app.post("/api/heartbeat")
    def write_heartbeat(
        patch: HeartbeatPatch,
        provider: str = Query("codex"),
        group: str | None = Query(None),
    ) -> dict:
        name = resolve_provider(provider)
        if name == "antigravity":
            gid = resolve_ag_group(group)
            hb = ag_heartbeats.get(gid)
            if hb is None:
                raise HTTPException(status_code=409, detail=f"Antigravity 分组 {gid} 的心跳未启用")
            status = hb.configure(patch.model_dump(exclude_none=True))
            if isinstance(status, dict):
                config = ag_config["groups"][gid]["heartbeat"]
                model = config["model"]
                return {**status, "provider": "antigravity", "group": gid,
                        "modelLabel": model if model in DEFAULT_AG_MODELS.values() else "自定义模型",
                        "customPrompt": config["prompt"] != DEFAULT_PROMPT}
            return status
        return heartbeat.configure(patch.model_dump(exclude_none=True))

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(FRONTEND_DIR / "index.html")

    if FRONTEND_DIR.is_dir():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

    return app


app = create_app()


def _open_browser_later(url: str, delay: float = 1.5) -> None:
    def worker() -> None:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    timer = threading.Timer(delay, worker)
    timer.daemon = True
    timer.start()


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Agent Quota Clock 本地服务")
    parser.add_argument("--port", type=int, default=int(os.environ.get("CODEX_CLOCK_PORT", DEFAULT_PORT)))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if not 1 <= args.port <= 65535:
        parser.error("Invalid port")
    if not sys.stdout or not sys.stdout.isatty() or not sys.stdin or not sys.stdin.isatty():
        parser.error("Use an interactive terminal for pairing.")
    app.state.access.port = args.port
    url = f"http://127.0.0.1:{args.port}/"
    # Bind first so a port conflict cannot open another service or start background jobs.
    import socket
    listener = socket.socket()
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        listener.bind(("127.0.0.1", args.port))
    except OSError:
        listener.close()
        parser.error("Port unavailable. Close the previous instance or use --port.")
    print("Agent Quota Clock", url, flush=True)
    app.state.access.show()
    threading.Thread(target=app.state.access.console, daemon=True).start()
    if not args.no_browser:
        _open_browser_later(url)
    # 只绑定回环地址，不对局域网开放。
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning",
                            access_log=False, proxy_headers=False, ws="none")
    with listener:
        uvicorn.Server(config).run(sockets=[listener])


if __name__ == "__main__":
    main()
