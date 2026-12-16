"""Who may talk to Minutes.

On your own computer (LocalOnly) that is the app's own page and nothing else.
On a server (SignIn) it is people who signed in with Clerk, each with their own recordings.
"""
import hmac
import html
import json
import secrets
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from .accounts import Refused, Unreachable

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


def clerk_headers(host):
    """The sign-in page alone may also load Clerk, and the bot check Clerk uses."""
    robots, guard = "https://challenges.cloudflare.com", "https://*.protect.clerk.com"
    policy = (f"default-src 'self'; script-src 'self' https://{host} {robots} {guard}; connect-src 'self' https://{host} {guard}:*; "
              f"img-src 'self' data: https://img.clerk.com; worker-src 'self' blob:; frame-src {robots} {guard}; "
              "style-src 'self' 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
    return {b"content-security-policy": policy.encode(), b"referrer-policy": b"strict-origin-when-cross-origin"}


def secured(send, *extra):
    async def wrapped(message):
        if message["type"] == "http.response.start":
            own = {k.lower() for k, _ in message["headers"]}
            message["headers"] = [*message["headers"], *(h for h in HEADERS if h[0] not in own), *extra]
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
    """Lets people in who signed in with Clerk, and tells the app who is asking.

    The recorder sends a piece every second, for hours. So that this never waits for Clerk,
    Minutes hands out its own cookie once Clerk has vouched for somebody.
    """

    COOKIE = "__Host-minutes"
    LASTS = 30 * 86400
    OPEN = {"/style.css", "/icon.svg", "/quirq.svg", "/geist.woff2", "/manifest.webmanifest", "/login.js"}

    def __init__(self, app, accounts, data, signed_in=lambda person: None):
        self.app, self.accounts, self.signed_in = app, accounts, signed_in
        secret = Path(data) / "secret"
        if not secret.exists():
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.touch(0o600)
            secret.write_bytes(secrets.token_bytes(32))
        self.key = hmac.digest(secret.read_bytes(), b"signed in with clerk", "sha256")

    def sign(self, person, sid, until):
        said = f"{person}.{sid}.{until}"
        return f"{said}.{hmac.new(self.key, said.encode(), 'sha256').hexdigest()}"

    def cookie(self, person, sid):
        value = self.sign(person, sid, int(time.time()) + self.LASTS)
        return f"{self.COOKIE}={value}; Path=/; Max-Age={self.LASTS}; Secure; HttpOnly; SameSite=Lax"

    def session(self, headers):
        """(person, Clerk's session, seconds left) from a cookie this server made, or None."""
        try:
            value = SimpleCookie(headers.get("cookie", ""))[self.COOKIE].value
            person, sid, until, _ = value.split(".")
            left = int(until) - time.time()
        except (CookieError, KeyError, ValueError):
            return None
        good = left > 0 and hmac.compare_digest(value.encode(), self.sign(person, sid, until).encode())
        return (person, sid, left) if good and person in self.accounts.people else None

    def page(self, text="", status=200):
        host = self.accounts.host
        ready = host and not text
        clerk = "".join(f'<script defer crossorigin="anonymous" src="https://{host}/npm/@clerk/{src}"{key}></script>\n' for src, key in (
            ("ui@1/dist/ui.browser.js", ""),
            ("clerk-js@6/dist/clerk.browser.js", f' data-clerk-publishable-key="{html.escape(self.accounts.key)}"'))) if ready else ""
        body = (WEB / "login.html").read_text("utf-8").replace("{message}", html.escape(text)).replace("{clerk}", clerk)
        own = clerk_headers(host) if ready else {}
        return HTMLResponse(body, status, {k.decode(): v.decode() for k, v in own.items()})

    async def login(self, receive, headers):
        """The page brings a token from Clerk. Check it, then start our own session."""
        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request" or len(body) > 16384:
                return JSONResponse({"error": "That didn’t work. Try again."}, 400)
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        try:
            token = json.loads(body)["token"]
            if not isinstance(token, str):
                raise ValueError
            origin = f"{headers.get('x-forwarded-proto', 'https')}://{headers.get('host', '')}"
            person, sid = await run_in_threadpool(self.accounts.sign_in, token, origin)
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "That didn’t work. Try again."}, 400)
        except Refused as e:
            return JSONResponse({"error": str(e)}, 403)
        except Unreachable as e:
            print(f"sign-in failed: {e}", flush=True)
            return JSONResponse({"error": "Signing in isn’t working right now. Try again in a minute."}, 503)
        await run_in_threadpool(self.signed_in, person)
        return JSONResponse({"ok": True}, headers={"set-cookie": self.cookie(person, sid)})

    async def answer(self, scope, receive, headers, session):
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
        api = path.startswith("/api/")
        if self.accounts.problem:
            return JSONResponse({"error": self.accounts.problem}, 503) if api else self.page(self.accounts.problem, 503)
        if path == "/login":
            return await self.login(receive, headers) if post else self.page()
        if path == "/logout" and post:
            if session:
                await run_in_threadpool(self.accounts.sign_out, session[1])
            gone = f"{self.COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax"
            return RedirectResponse("/login?out", 303, headers={"set-cookie": gone})
        if not session or not await run_in_threadpool(self.accounts.stands, session[1]):
            return JSONResponse({"error": "You’re signed out. Sign in again."}, 401) if api else RedirectResponse("/login", 303)
        # A page left open while someone else signed in must not mix up two people's recordings.
        if api and headers.get("x-minutes-person", session[0]) != session[0]:
            return JSONResponse({"error": "Someone else has signed in to Minutes in this browser."}, 401)
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return
        headers = headers_of(scope)
        extra = [(b"strict-transport-security", b"max-age=31536000"), (b"x-robots-tag", b"noindex")]
        session = self.session(headers)
        reply = await self.answer(scope, receive, headers, session)
        if reply is None and scope["path"] not in self.OPEN:
            scope = {**scope, "person": session[0]}
            if session[2] < self.LASTS - 86400:
                extra.append((b"set-cookie", self.cookie(*session[:2]).encode()))  # in use, so keep it going
        await (reply or self.app)(scope, receive, secured(send, *extra))
