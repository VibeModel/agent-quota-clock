"""Antigravity CLI 客户端测试（保留本地，不纳入 git）。"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from backend.antigravity_client import AntigravityClient, AntigravityError, find_agy_command


def proc(stdout: str = "", stderr: str = "", code: int = 0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=code)


def success_payload():
    return {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Gemini group",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.95, "reset_time": "2030-01-08T00:00:00Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.8, "reset_time": "2030-01-01T05:00:00Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "3p group",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                        ],
                    },
                ]
            },
        },
    }


def make_client(tmp_path, result=None, exc=None, env=None):
    exe = tmp_path / "agy.exe"
    exe.write_text("x", encoding="utf-8")
    calls = []

    def runner(argv, timeout, run_env):
        calls.append((argv, timeout, run_env))
        if exc is not None:
            raise exc
        return result

    return AntigravityClient(command=str(exe), runner=runner, env=env), calls


def test_find_command_configured_and_missing(tmp_path):
    exe = tmp_path / "agy.exe"
    exe.write_text("x", encoding="utf-8")
    assert find_agy_command(str(exe)) == str(exe)
    assert find_agy_command(str(tmp_path / "missing.exe")) is None


def test_run_usage_success_and_env_overrides(tmp_path):
    import json

    client, calls = make_client(tmp_path, result=proc(json.dumps(success_payload())), env={"HTTPS_PROXY": "http://proxy.example.invalid:8080"})
    payload = client.run_usage()
    assert payload["status"] == "SUCCESS"
    assert calls[0][0][1:] == ["usage", "--json"]
    assert calls[0][1] == 25.0
    assert calls[0][2]["HTTPS_PROXY"] == "http://proxy.example.invalid:8080"
    assert client.build_env()["HTTPS_PROXY"] == "http://proxy.example.invalid:8080"


def test_cli_missing(tmp_path):
    client = AntigravityClient(command=str(tmp_path / "nope.exe"))
    with pytest.raises(AntigravityError) as info:
        client.run_usage()
    assert info.value.code == "cli_missing"


def test_timeout_and_spawn_failure(tmp_path):
    client, _ = make_client(tmp_path, exc=subprocess.TimeoutExpired(["agy"], 1))
    with pytest.raises(AntigravityError) as info:
        client.run_usage()
    assert info.value.code == "timeout"

    client, _ = make_client(tmp_path, exc=OSError("boom"))
    with pytest.raises(AntigravityError) as info:
        client.run_usage()
    assert info.value.code == "spawn_failed"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("not logged in, please run agy login", "auth"),
        ("429 too many requests", "rate_limited"),
        ("something failed", "exit_nonzero"),
    ],
)
def test_nonzero_exit_classification(tmp_path, text, expected):
    client, _ = make_client(tmp_path, result=proc(stderr=text, code=1))
    with pytest.raises(AntigravityError) as info:
        client.run_usage()
    assert info.value.code == expected


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("Gateway Timeout", "network"),
        ("plain garbage", "protocol"),
        ('{"status":"FAILED","response":"unauthorized 401"}', "auth"),
        ('{"status":"FAILED","response":"eligibility check failed"}', "network"),
    ],
)
def test_non_json_or_failed_status(tmp_path, stdout, expected):
    client, _ = make_client(tmp_path, result=proc(stdout=stdout))
    with pytest.raises(AntigravityError) as info:
        client.run_usage()
    assert info.value.code == expected
