"""HTTP boundary for the loopback UI and controller."""

import hmac
import secrets
import time
from dataclasses import dataclass, field

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse

LOCAL_HOSTS = {"127.0.0.1:8000", "localhost:8000"}
LOOPBACK_CLIENTS = {"127.0.0.1", "::1"}
SESSION_COOKIE = "lai_local_session"
MAX_SESSIONS = 64
SESSION_TTL = 8 * 60 * 60
MAX_BODY_BYTES = 2 * 1024 * 1024
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self'; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)
SESSION_EXEMPTIONS = {
    ("GET", "/api/ready"),
    ("GET", "/api/local-session"),
    ("POST", "/api/internal/controller/shutdown"),
}


@dataclass
class LocalSession:
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    expires: float = field(default_factory=lambda: time.monotonic() + SESSION_TTL)
    review: object = None


def equal_token(expected, supplied):
    return len(supplied) == 1 and supplied[0].isascii() and hmac.compare_digest(
        expected.encode(), supplied[0].encode()
    )


class LocalBoundary:
    def __init__(self, app):
        self.app = app
        self.sessions = {}

    def get_session(self, request):
        session = self.sessions.get(request.cookies.get(SESSION_COOKIE))
        return session if session and session.expires > time.monotonic() else None

    def issue_session(self, request, response):
        session = self.get_session(request)
        if session is None:
            if len(self.sessions) >= MAX_SESSIONS:
                self.sessions.pop(next(iter(self.sessions)))
            key = secrets.token_urlsafe(32)
            session = self.sessions[key] = LocalSession()
            response.set_cookie(SESSION_COOKIE, key, httponly=True, samesite="strict", path="/api")
        return session

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = scope["path"]
        is_api = path.startswith("/api/")

        async def with_security_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Content-Type-Options"] = "nosniff"
                if is_api:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        async def reject(status, detail):
            await JSONResponse({"detail": detail}, status_code=status)(scope, receive, with_security_headers)

        hosts = request.headers.getlist("host")
        if (not request.client or request.client.host not in LOOPBACK_CLIENTS
                or len(hosts) != 1 or hosts[0].lower() not in LOCAL_HOSTS):
            await reject(403, "Use the local Workbench address.")
            return
        origins = request.headers.getlist("origin")
        if (len(origins) > 1 or (origins and origins[0].lower() != f"http://{hosts[0].lower()}")
                or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}):
            await reject(403, "The request origin is not allowed.")
            return
        if not is_api or (request.method, path) in SESSION_EXEMPTIONS:
            request.state.issue_local_session = self.issue_session
            await self.app(scope, receive, with_security_headers)
            return
        session = self.get_session(request)
        writes = request.method not in {"GET", "HEAD"}
        if (writes and not origins) or not (session and equal_token(session.token, request.headers.getlist("x-csrf-token"))):
            await reject(403, "The local session or origin is missing or invalid.")
            return
        request.state.local_session = session
        if not writes:
            await self.app(scope, receive, with_security_headers)
            return

        chunks = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            block = message.get("body", b"")
            if len(chunks) + len(block) > MAX_BODY_BYTES:
                await reject(413, "The request exceeds the Workbench size limit.")
                return
            chunks.extend(block)
            if not message.get("more_body"):
                break
        pending = True

        async def replay_body():
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": bytes(chunks)}
            return await receive()

        await self.app(scope, replay_body, with_security_headers)
