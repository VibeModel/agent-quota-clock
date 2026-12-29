"""Per-process loopback pairing. No passwords in URLs, cookies or disk storage."""
import asyncio
import secrets
import sys
import threading
import time
from collections import deque

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

STATIC = {"/", "/app.js", "/style.css", "/icon.svg", "/index.html"}


class Access:
    def __init__(self, port=8765):
        self.port = port
        self.lock = threading.Lock()
        self.sessions = {}
        self.attempts = deque()
        self.code = ""
        self.until = 0
        self.refreshing = asyncio.Lock()

    def issue(self):
        with self.lock:
            self.code = f"{secrets.randbelow(100_000_000):08d}"
            self.until = time.monotonic() + 300
            return self.code

    def show(self):
        if sys.stdout and sys.stdout.isatty():
            print("Pairing code (5 min):", self.issue(), "| Press Enter for a new code.", flush=True)

    def console(self):
        if not sys.stdin or not sys.stdin.isatty():
            return
        if sys.platform == "win32":
            import msvcrt
            while True:
                if msvcrt.kbhit() and msvcrt.getwch() == "\r":
                    self.show()
                time.sleep(0.1)
        while True:
            try:
                input()
            except (EOFError, OSError):
                return
            self.show()

    def pair(self, code):
        with self.lock:
            now = time.monotonic()
            while self.attempts and now - self.attempts[0] >= 60:
                self.attempts.popleft()
            if len(self.attempts) >= 5:
                return JSONResponse({"error": "wait"}, 429)
            self.attempts.append(now)
            if not (self.code and now < self.until and code.isascii()
                    and secrets.compare_digest(code, self.code)):
                return JSONResponse({"error": "invalid"}, 401)
            self.code = ""
            self.attempts.clear()
            self.sessions = {k: v for k, v in self.sessions.items() if v > now}
            if len(self.sessions) >= 8:
                self.sessions.pop(next(iter(self.sessions)))
            token = secrets.token_urlsafe(32)
            self.sessions["Bearer " + token] = now + 12 * 3600
            return JSONResponse({"token": token})

    async def dispatch(self, req, next_handler):
        host = f"127.0.0.1:{self.port}" if self.port != 80 else "127.0.0.1"
        headers = req.headers
        if headers.getlist("host") != [host]:
            return JSONResponse({"error": "host"}, 403)
        path = req.url.path
        if req.method not in {"GET", "POST"}:
            return JSONResponse({"error": "method"}, 405)
        if req.method == "GET" and path in STATIC:
            return await next_handler(req)
        if not path.startswith("/api/"):
            return JSONResponse({"error": "missing"}, 404)
        if req.method == "POST":
            if headers.getlist("origin") != ["http://" + host]:
                return JSONResponse({"error": "origin"}, 403)
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return JSONResponse({"error": "json"}, 415)
            size = headers.get("content-length", "")
            if not size.isdecimal() or len(size) > 4 or int(size) > 4096:
                return JSONResponse({"error": "size"}, 413)
            try:
                body = await req.json()
            except (ValueError, RecursionError):
                body = None
            if not isinstance(body, dict):
                return JSONResponse({"error": "body"}, 422)
            if path == "/api/pair":
                return self.pair(str(body.get("code", "")))
        token = headers.get("authorization", "")
        if self.sessions.get(token, 0) <= time.monotonic():
            return JSONResponse({"error": "pair"}, 401)
        if path == "/api/logout" and req.method == "POST":
            self.sessions.pop(token, None)
            return JSONResponse({"ok": True})
        if path == "/api/refresh" and req.method == "POST":
            if self.refreshing.locked():
                return JSONResponse({"error": "busy"}, 429)
            async with self.refreshing:
                return await next_handler(req)
        return await next_handler(req)


def install_access(app):
    access = app.state.access = Access()

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"error": "invalid_input"}, 422)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        try:
            response = await access.dispatch(request, call_next)
        except Exception:
            response = JSONResponse({"error": "internal"}, 500)
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                       "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'",
        })
        return response
