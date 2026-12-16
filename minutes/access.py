"""Who may talk to Minutes.

On your own computer (LocalOnly) that is the app's own page and nothing else.
On a server (SignIn) it is whoever knows the password.
"""
import hashlib
import hmac
import html
import secrets
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

WEB = Path(__file__).parent / "web"
HEADERS = [
    (b"content-security-policy",
     b"default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
     b"style-src 'self' 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"),
    (b"cross-origin-resource-policy", b"same-origin"),
    (b"referrer-policy", b"same-origin"),
    (b"x-content-type-options", b"nosniff")]


def headers_of(scope):
    return {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}


def from_elsewhere(headers, path, pages=("/",)):
    """Another website made the browser send this. Following a link to a page is fine."""
    origin = headers.get("origin")
    return ((origin is not None and urlsplit(origin).netloc != headers.get("host", ""))
            or (headers.get("sec-fetch-site") == "cross-site" and path not in pages))


def secured(send, *extra):
    async def wrapped(message):
        if message["type"] == "http.response.start":
            message["headers"] = [*message["headers"], *HEADERS, *extra]
            if not any(k.lower() == b"cache-control" for k, _ in message["headers"]):
                message["headers"].append((b"cache-control", b"no-cache"))
        await send(message)
    return wrapped


class LocalOnly:
    """Refuse anything that isn't this app's own page.

    Other websites can make a browser send requests to localhost; checking Host
    (DNS rebinding), Origin and Sec-Fetch-Site keeps them away from recordings.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = headers_of(scope)
        host = urlsplit("//" + headers.get("host", "")).hostname
        if host not in ("localhost", "127.0.0.1", "::1") or from_elsewhere(headers, scope["path"]):
            refusal = PlainTextResponse("Minutes only answers its own page on this computer.", 403)
            return await refusal(scope, receive, send)
        await self.app(scope, receive, secured(send))


class SignIn:
    """One password in front of everything. Without a password set, nothing opens at all."""

    COOKIE = "__Host-minutes"
    LASTS = 30 * 86400
    SHORTEST = 10
    TRIES = 10  # wrong passwords a minute, from everyone together
    OPEN = {"/style.css", "/icon.svg", "/quirq.svg", "/geist.woff2", "/manifest.webmanifest"}

    def __init__(self, app, password, data):
        self.app = app
        self.password = password
        self.wrong = []
        salt = Path(data) / "secret"
        if not salt.exists():
            salt.parent.mkdir(parents=True, exist_ok=True)
            salt.touch(0o600)
            salt.write_bytes(secrets.token_bytes(32))
        # Built from the password, so changing it signs every browser out.
        self.key = hashlib.scrypt(password.encode(), salt=salt.read_bytes(), n=2 ** 14, r=8, p=1)

    @property
    def locked(self):
        if not self.password:
            return "Minutes has no password yet. Add MINUTES_PASSWORD on the app’s Environment tab, then reload this page."
        if len(self.password) < self.SHORTEST:
            return f"The password is too short. Give MINUTES_PASSWORD at least {self.SHORTEST} characters."
        return None

    def sign(self, until):
        return f"{until}.{hmac.new(self.key, str(until).encode(), 'sha256').hexdigest()}"

    def cookie(self):
        token = self.sign(int(time.time()) + self.LASTS)
        return f"{self.COOKIE}={token}; Path=/; Max-Age={self.LASTS}; Secure; HttpOnly; SameSite=Lax".encode()

    def days_left(self, headers):
        """None when not signed in."""
        try:
            token = SimpleCookie(headers.get("cookie", ""))[self.COOKIE].value
            until = int(token.split(".")[0])
        except (CookieError, KeyError, ValueError):
            return None
        left = until - time.time()
        return left / 86400 if left > 0 and hmac.compare_digest(token.encode(), self.sign(until).encode()) else None

    def page(self, text="", status=200, form=True):
        body = (WEB / "login.html").read_text("utf-8").replace("{message}", html.escape(text))
        if not form:
            body = body.replace('<form id="login"', '<form id="login" hidden')
        return HTMLResponse(body, status)

    async def login(self, receive):
        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return self.page(status=400)
            body += message.get("body", b"")
            if len(body) > 4096:
                return self.page("That password is too long.", 413)
            if not message.get("more_body"):
                break
        now = time.monotonic()
        self.wrong = [t for t in self.wrong if now - t < 60]
        if len(self.wrong) >= self.TRIES:
            return self.page("Too many wrong passwords. Wait a minute, then try again.", 429)
        given = parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0]
        if not hmac.compare_digest(given.encode(), self.password.encode()):
            self.wrong.append(now)
            return self.page("That password isn’t right.", 401)
        return RedirectResponse("/", 303, headers={"set-cookie": self.cookie().decode()})

    async def answer(self, scope, receive, headers):
        """The reply to someone who isn't signed in, or None to let the request through."""
        path, post = scope["path"], scope["method"] == "POST"
        if path == "/healthz":
            return JSONResponse({"ok": True})
        if headers.get("x-forwarded-proto") == "http":
            return RedirectResponse(f"https://{headers.get('host', '')}/", 308)
        if from_elsewhere(headers, path, ("/", "/login")):
            return PlainTextResponse("Minutes only answers its own page.", 403)
        if path in self.OPEN:
            return None
        if self.locked:
            return JSONResponse({"error": self.locked}, 503) if path.startswith("/api/") else self.page(self.locked, 503, form=False)
        if path == "/login":
            return await self.login(receive) if post else self.page()
        if path == "/logout" and post:
            gone = f"{self.COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax"
            return RedirectResponse("/login", 303, headers={"set-cookie": gone})
        if self.days_left(headers) is None:
            return JSONResponse({"error": "You’re signed out. Sign in again."}, 401) if path.startswith("/api/") else RedirectResponse("/login", 303)
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return
        headers = headers_of(scope)
        extra = [(b"strict-transport-security", b"max-age=31536000"), (b"x-robots-tag", b"noindex")]
        reply = await self.answer(scope, receive, headers)
        if reply is None and scope["path"] not in self.OPEN and self.days_left(headers) < self.LASTS / 86400 - 1:
            extra.append((b"set-cookie", self.cookie()))  # in use, so keep it going
        await (reply or self.app)(scope, receive, secured(send, *extra))
