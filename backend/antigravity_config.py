"""Antigravity 本地配置（data/antigravity.json，已 gitignore）。

配置是默认值与可选项；运行时的单组心跳开关与每日次数持久化在各组独立的
data/antigravity_heartbeat_<group>.json 中，避免重启覆盖用户在页面上的操作。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

GROUP_ORDER = ("gemini", "claude-gpt")

DEFAULT_HEARTBEAT: dict[str, Any] = {
    "enabled": None,  # No initial consent. Do not override a later explicit UI choice.
    "model": "gemini-4-neon-low",
    "prompt": "Reply with the single word: ok",
    "graceSeconds": 60,
    "maxPerDay": 6,
    "dryRun": False,
}

DEFAULT_GROUPS: dict[str, dict[str, Any]] = {
    "gemini": {
        "enabled": True,
        "heartbeat": {**DEFAULT_HEARTBEAT, "model": "gemini-4-neon-low"},
    },
    "claude-gpt": {
        "enabled": True,
        "heartbeat": {**DEFAULT_HEARTBEAT, "model": "claude-sonnet-5-5-low"},
    },
}

# 文件缺失时的安全默认：关闭 provider，需用户显式在 data/antigravity.json 中开启。
DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "command": "",
    "proxy": "",
    "pollIntervalSec": 60,
    "groups": DEFAULT_GROUPS,
}

MIN_POLL_SECONDS = 15
MAX_POLL_SECONDS = 600


def _clean_int(value: Any, low: int, high: int, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, int(value)))


def _clean_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


def _sanitize_group(raw: Any, default: dict[str, Any]) -> dict[str, Any]:
    cfg = copy.deepcopy(default)
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = _clean_bool(raw.get("enabled"), cfg["enabled"])
    hb_raw = raw.get("heartbeat")
    if isinstance(hb_raw, dict):
        hb = cfg["heartbeat"]
        if "enabled" in hb_raw and hb_raw["enabled"] is not None:
            hb["enabled"] = _clean_bool(hb_raw["enabled"], False)
        hb["dryRun"] = _clean_bool(hb_raw.get("dryRun"), hb["dryRun"])
        for key in ("model", "prompt"):
            value = hb_raw.get(key)
            if isinstance(value, str) and value.strip():
                hb[key] = value.strip()
        hb["graceSeconds"] = _clean_int(hb_raw.get("graceSeconds"), 0, 600, hb["graceSeconds"])
        hb["maxPerDay"] = _clean_int(hb_raw.get("maxPerDay"), 1, 48, hb["maxPerDay"])
    return cfg


def merge_antigravity_config(raw: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = _clean_bool(raw.get("enabled"), cfg["enabled"])
    for key in ("command", "proxy"):
        value = raw.get(key)
        if isinstance(value, str):
            cfg[key] = value.strip()
    cfg["pollIntervalSec"] = _clean_int(raw.get("pollIntervalSec"), MIN_POLL_SECONDS, MAX_POLL_SECONDS, cfg["pollIntervalSec"])
    groups_raw = raw.get("groups") if isinstance(raw.get("groups"), dict) else {}
    cfg["groups"] = {
        gid: _sanitize_group(groups_raw.get(gid), DEFAULT_GROUPS[gid]) for gid in GROUP_ORDER
    }
    return cfg


def load_antigravity_config(path: Path) -> dict[str, Any]:
    """读取配置；文件不存在或损坏时返回安全默认（关闭）。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    return merge_antigravity_config(raw)


def save_antigravity_config(path: Path, config: dict[str, Any]) -> dict[str, Any]:
    merged = merge_antigravity_config(config)
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".tmp")
        temp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(target)
    except OSError:
        pass
    return merged


def update_antigravity_config(path: Path, patch: dict[str, Any]) -> dict[str, Any]:
    """更新少量可热改配置（目前用于 pollIntervalSec）并写回文件。"""
    current = load_antigravity_config(path)
    if "pollIntervalSec" in patch:
        current["pollIntervalSec"] = _clean_int(
            patch["pollIntervalSec"], MIN_POLL_SECONDS, MAX_POLL_SECONDS, current["pollIntervalSec"]
        )
    return save_antigravity_config(path, current)
