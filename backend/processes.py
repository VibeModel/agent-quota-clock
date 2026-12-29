"""Small, explicit CLI environment and bounded output capture."""
import functools
import os
from pathlib import Path
import subprocess
import tempfile
import threading

_ALLOWED = set("""
SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATHEXT PATH USERPROFILE HOME APPDATA LOCALAPPDATA
HOMEDRIVE HOMEPATH TEMP TMP LANG LC_ALL USERNAME PROCESSOR_ARCHITECTURE PROGRAMDATA
PROGRAMFILES PROGRAMFILES(X86) HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY SSL_CERT_FILE
SSL_CERT_DIR REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS
""".split())


def child_env(*, codex=False, overrides=None):
    allowed = _ALLOWED | ({"CODEX_HOME"} if codex else set())
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    for key, value in (overrides or {}).items():
        if key in ("HTTP_PROXY", "HTTPS_PROXY") and value:
            env[key] = value
    return env


def trusted_path(candidate):
    if not candidate:
        return None
    path = Path(candidate).expanduser()
    if not path.is_absolute() or not path.is_file():
        return None
    resolved = path.resolve()
    if resolved.is_relative_to(Path(__file__).resolve().parents[1]):
        return None
    if resolved.suffix.lower() in (".cmd", ".bat") or (os.name == "nt" and resolved.suffix.lower() != ".exe"):
        return None
    return str(resolved)


@functools.lru_cache(maxsize=4)
def _directory(role):
    return tempfile.TemporaryDirectory(prefix="aqc-" + role + "-", ignore_cleanup_errors=True)


def workdir(role):
    return Path(_directory(role).name)


def capture(argv, timeout, env, cwd, limit=2**20):
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=cwd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    exceeded = threading.Event()
    buffers = [bytearray(), bytearray()]

    def read(stream, buffer):
        with stream:
            while block := stream.read(16384):
                if len(buffer) + len(block) > limit:
                    exceeded.set()
                    proc.kill()
                    return
                buffer.extend(block)

    threads = [threading.Thread(target=read, args=pair, daemon=True)
               for pair in zip((proc.stdout, proc.stderr), buffers)]
    for worker in threads:
        worker.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        raise
    for worker in threads:
        worker.join(timeout=2)
    if exceeded.is_set() or any(t.is_alive() for t in threads):
        raise OSError("output_limit")
    return subprocess.CompletedProcess(argv, proc.returncode,
                                       *(b.decode("utf-8", "replace") for b in buffers))
