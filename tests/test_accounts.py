"""Signing in on a server, and keeping people's recordings apart. Clerk is played by a stand-in that signs real tokens."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import av

from minutes import accounts as module
from minutes import media, server, work
from minutes.accounts import Accounts, Unreachable, host_of
from tests.test_minutes import Case, ask, capture

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
except ImportError:
    jwt = None

SITE = "https://minutes.example"


def publishable(host, kind="test"):
    return f"pk_{kind}_" + base64.b64encode(f"{host}$".encode()).decode().rstrip("=")


class Clerk:
    """One Clerk app: its people, sessions and signing key."""

    def __init__(self, host="calm-otter-1.clerk.accounts.dev", kind="test"):
        self.host, self.kind, self.down = host, kind, False
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.users, self.sessions, self.asked = {}, {}, []

    def keys(self, owner=None):
        return publishable(self.host, self.kind), f"sk_{self.kind}_x", owner

    def person(self, uid, *emails, verified=True, **more):
        self.users[uid] = {"id": uid, "primary_email_address_id": "e0", "first_name": uid.title(), "last_name": None, **more, "email_addresses": [
            {"id": f"e{i}", "email_address": e, "verification": {"status": "verified" if verified else "unverified"}} for i, e in enumerate(emails)]}

    def token(self, uid, sid=None, key=None, algorithm="RS256", **claims):
        sid = sid or f"sess_{uid}{len(self.sessions)}"
        self.sessions.setdefault(sid, {"id": sid, "user_id": uid, "status": "active"})
        now = int(time.time())
        said = {"iss": f"https://{self.host}", "sub": uid, "sid": sid, "iat": now, "nbf": now - 5, "exp": now + 60, "azp": SITE, **claims}
        return jwt.encode({k: v for k, v in said.items() if v is not None}, key or self.private, algorithm=algorithm, headers={"kid": "key1"})

    def ask(self, url, method="GET"):
        self.asked.append((method, url))
        if self.down:
            raise Unreachable("down")
        if url == f"https://{self.host}/.well-known/jwks.json":
            public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.private.public_key()))
            return {"keys": [{**public, "kid": "key1", "alg": "RS256", "use": "sig"}]}
        kind, name, *action = url.removeprefix(module.API + "/").split("/")
        found = {"users": self.users, "sessions": self.sessions}[kind].get(name)
        if found and action == ["revoke"]:
            found["status"] = "revoked"
        return found


@unittest.skipUnless(jwt, "needs requirements-server.txt")
class OnAServer(Case):
    def setUp(self):
        super().setUp()
        self.clerk = Clerk()
        self.addCleanup(setattr, server, "accounts", None)
        self.free = 100 << 30
        patch = mock.patch.object(server.shutil, "disk_usage", lambda _: mock.Mock(total=100 << 30, free=self.free))
        patch.start()
        self.addCleanup(patch.stop)

    def server(self, clerk=None, owner=None, keys=None):
        clerk = clerk or self.clerk
        people = Accounts(*(keys or clerk.keys(owner)), self.tmp.name)
        people.ask = clerk.ask
        return server.create_app(self.tmp.name, people)

    def login(self, app, token, **headers):
        return ask(app, "POST", "/login", json.dumps({"token": token}).encode(), **headers)

    def enter(self, app, uid, clerk=None, **claims):
        """Sign in and return a function that makes requests as this person."""
        status, headers, body = self.login(app, (clerk or self.clerk).token(uid, **claims))
        self.assertEqual(status, 200, body)
        cookie = headers["set-cookie"].split(";")[0]

        def call(method, path, body=None, raw=False, **more):
            data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
            status, headers, reply = ask(app, method, path, data, **{"cookie": cookie, **more})
            return (status, headers, reply) if raw else (status, json.loads(reply) if reply[:1] in (b"{", b"[") else reply)
        call.cookie, call.person = cookie, cookie.split("=")[1].split(".")[0]
        return call


class SigningIn(OnAServer):
    def setUp(self):
        super().setUp()
        self.clerk.person("ann", "ann@example.com")

    def test_nothing_opens_without_signing_in(self):
        app = self.server()
        rid = server.store.create(title="Private", owner="p1")["id"]
        for route in app.app.routes:
            for method in getattr(route, "methods", None) or ():
                path = route.path.replace("{rid}", rid).replace("{which}", "play")
                if path.startswith("/api/"):
                    self.assertEqual(ask(app, method, path, b"{}")[0], 401, (method, path))
        for path in ("/", "/index.html", "/app.js", "/recorder.js", "/login.html", f"/../recordings/{rid}/meta.json"):
            status, headers, _ = ask(app, path=path)
            self.assertEqual((status, headers["location"]), (303, "/login"), path)
        self.assertEqual(ask(app, path="/healthz")[0], 200)

    def test_signing_in_and_out(self):
        app = self.server()
        page = ask(app, path="/login")
        self.assertIn(b'src="https://calm-otter-1.clerk.accounts.dev/npm/@clerk/clerk-js@6/', page[2])
        status, headers, _ = self.login(app, self.clerk.token("ann", "sess_1"))
        self.assertEqual(status, 200)
        for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/;"):
            self.assertIn(flag, headers["set-cookie"])
        cookie = headers["set-cookie"].split(";")[0]
        self.assertEqual(ask(app, path="/api/recordings", cookie=cookie)[0], 200)
        self.assertIn(b'data-label="ann@example.com"', ask(app, path="/", cookie=cookie)[2])
        status, headers, _ = ask(app, "POST", "/logout", cookie=cookie)
        self.assertEqual((status, headers["location"]), (303, "/login?out"))
        self.assertIn("Max-Age=0", headers["set-cookie"])
        self.assertEqual(self.clerk.sessions["sess_1"]["status"], "revoked")
        self.assertEqual(ask(app, path="/api/recordings", cookie=cookie)[0], 401)  # even a copy of the cookie
        self.assertEqual(self.login(app, self.clerk.token("ann", "sess_1"))[0], 403)  # or a token from before
        self.assertEqual(self.login(app, self.clerk.token("ann"))[0], 200)

    def test_tokens_that_dont_count(self):
        app, stranger = self.server(), rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = jwt.algorithms.RSAAlgorithm.to_jwk(self.clerk.private.public_key())
        now, good = int(time.time()), self.clerk.token("ann")
        head, body, signature = good.split(".")
        changed = base64.urlsafe_b64encode(base64.urlsafe_b64decode(body + "==").replace(b'"ann"', b'"bob"')).decode().rstrip("=")
        bad = {"signed by someone else": self.clerk.token("ann", key=stranger), "run out": self.clerk.token("ann", exp=now - 60),
               "another Clerk app": self.clerk.token("ann", iss="https://evil.example"), "another site": self.clerk.token("ann", azp="https://evil.example"),
               "not from a session": jwt.encode({"iss": f"https://{self.clerk.host}", "sub": "ann", "iat": now, "exp": now + 60},
                                                                                                self.clerk.private, algorithm="RS256", headers={"kid": "key1"}),
               "unfinished sign-up": self.clerk.token("ann", sts="pending"), "changed": f"{head}.{changed}.{signature}",
               "signed with the public key": jwt.encode({"sub": "ann"}, "x" * 64 + public[:64], algorithm="HS256", headers={"kid": "key1"}),
               "unsigned": jwt.encode({"sub": "ann"}, None, algorithm="none", headers={"kid": "key1"}), "nonsense": "abc", "empty": ""}
        for why, token in bad.items():
            status, headers, _ = self.login(app, token)
            self.assertEqual(status, 403, why)
            self.assertNotIn("set-cookie", headers, why)
        for body in (b"", b"[]", b"{}", b'{"token": 5}', b"\xff"):
            self.assertEqual(ask(app, "POST", "/login", body)[0], 400, body)
        self.assertEqual(self.login(app, good)[0], 200)

    def test_made_up_cookies_fail_and_good_ones_survive_a_restart(self):
        app = self.server()
        ann = self.enter(app, "ann")
        person, sid, until, signature = ann.cookie.split("=")[1].split(".")
        for bad in (f"{person}.{sid}.{int(until) + 9}.{signature}", f"p0.{sid}.{until}.{signature}", f"{person}.{sid}.{until}.", "x", "a.b.c.d",
                    app.sign(person, sid, 1000), app.sign("p0", sid, until)):
            self.assertEqual(ask(app, path="/api/recordings", cookie=f"{app.COOKIE}={bad}")[0], 401, bad)
        self.assertEqual(ask(self.server(), path="/api/recordings", cookie=ann.cookie)[0], 200)

    def test_clerk_can_end_a_session_but_an_outage_doesnt(self):
        app = self.server()
        ann = self.enter(app, "ann", sid="sess_1")
        self.clerk.asked.clear()
        for _ in range(50):
            ann("GET", "/api/recordings")
        self.assertEqual(self.clerk.asked, [])  # not once a second
        app.accounts.sessions["sess_1"][0] -= 301
        self.clerk.down = True
        self.assertEqual(ann("GET", "/api/recordings")[0], 200)
        self.assertEqual(ask(self.server(), path="/api/recordings", cookie=ann.cookie)[0], 200)  # restarted during the outage
        self.clerk.down = False
        self.clerk.sessions["sess_1"]["status"] = "revoked"  # signed out everywhere, or banned
        app.accounts.sessions["sess_1"][0] -= 301
        end = time.monotonic() + 5
        while ann("GET", "/api/recordings")[0] != 401:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.01)
        self.assertEqual(ask(self.server(), path="/api/recordings", cookie=ann.cookie)[0], 401)

    def test_banned_people_and_mismatched_keys(self):
        app = self.server()
        self.clerk.person("bob", "bob@example.com", banned=True)
        self.assertEqual(self.login(app, self.clerk.token("bob"))[0], 403)
        self.assertEqual(self.login(app, self.clerk.token("nobody"))[0], 503)  # the secret key is another app's
        self.clerk.down = True
        self.assertEqual(self.login(app, self.clerk.token("ann"))[0], 503)

    def test_until_it_is_set_up_it_says_whats_wrong(self):
        key, secret, _ = self.clerk.keys()
        for keys, hint in (((None, None), "CLERK_PUBLISHABLE_KEY and CLERK_SECRET_KEY"), ((key, " "), "Add CLERK_SECRET_KEY"), (("pk_test_!!", secret), "CLERK_PUBLISHABLE_KEY isn"),
                           ((secret, key), "CLERK_PUBLISHABLE_KEY isn"), ((key, "abc"), "CLERK_SECRET_KEY isn"), ((key, "sk_live_x"), "belong together")):
            app = self.server(keys=(*keys, None))
            for path in ("/", "/login"):
                status, headers, body = ask(app, path=path)
                self.assertEqual(status, 503)
                self.assertIn(hint, body.decode())
                self.assertNotIn(b"clerk-js", body)
                self.assertNotIn(b"sk_", body.replace(b"sk_test_ or sk_live_", b""))
            self.assertEqual(ask(app, path="/api/recordings")[0], 503)
            self.assertEqual(ask(app, "POST", "/login", b'{"token":"x"}')[0], 503)
            self.assertEqual(ask(app, path="/healthz")[0], 200)

    def test_a_key_cant_smuggle_anything_into_the_page(self):
        self.assertEqual(host_of(publishable("clerk.quirq.dev", "live")), "clerk.quirq.dev")
        for host in ('x"><script>', "a b.c", "evil.com/path", "evil.com; script-src *", "nodots", ""):
            self.assertIsNone(host_of(publishable(host)), host)

    def test_only_the_sign_in_page_may_load_clerk(self):
        app = self.server()
        ann = self.enter(app, "ann")
        login, home = ask(app, path="/login")[1], ann("GET", "/", raw=True)[1]
        self.assertIn("script-src 'self' https://calm-otter-1.clerk.accounts.dev", login["content-security-policy"])
        self.assertNotIn("clerk", home["content-security-policy"])

    def test_other_sites_cant_act_for_you(self):
        app = self.server()
        ann = self.enter(app, "ann")
        self.assertEqual(ann("POST", "/api/recordings", {"kind": "voice"}, origin="https://evil.example")[0], 403)
        self.assertEqual(ann("GET", "/api/recordings", sec_fetch_site="cross-site")[0], 403)
        self.assertEqual(self.login(app, self.clerk.token("ann"), origin="https://evil.example")[0], 403)
        self.assertEqual(ann("GET", "/", sec_fetch_site="cross-site")[0], 200)  # a link is fine
        self.assertEqual(ask(app, path="/", x_forwarded_proto="http")[1]["location"], "https://minutes.example/")


class Apart(OnAServer):
    def setUp(self):
        super().setUp()
        self.clerk.person("ann", "ann@example.com")
        self.clerk.person("bob", "bob@example.com")

    def recorded(self, call, title):
        rid = call("POST", "/api/recordings", {"kind": "voice", "title": title, "mime": "audio/webm"})[1]["id"]
        server.store.update(rid, status="ready", duration=5, media="media.m4a", play="media.m4a", transcript="ready")
        folder = server.store.folder(rid)
        (folder / "media.m4a").write_bytes(b"sound")
        (folder / "transcript.txt").write_text("secret plan")
        (folder / "transcript.json").write_text(json.dumps({"language": "en", "lines": [{"who": None, "start": 1, "end": 2, "text": f"secret plan of {title}"}]}))
        return rid

    def test_every_address_keeps_people_apart(self):
        app = self.server(owner="bob@example.com")  # not even whoever runs the server
        ann, bob = self.enter(app, "ann"), self.enter(app, "bob")
        rid = self.recorded(ann, "Ann's")
        tried = 0
        for route in app.app.routes:
            if "{rid}" not in route.path:
                continue
            for method in route.methods:
                for which in ("play", "media", "share", "poster", "transcript") if "{which}" in route.path else ("",):
                    path = route.path.replace("{rid}", rid).replace("{which}", which) + ("?offset=0" if "chunk" in route.path else "")
                    self.assertEqual(bob(method, path, {})[0], 404, (method, path))
                    tried += 1
        self.assertGreater(tried, 15)
        self.assertEqual(bob("GET", "/api/recordings")[1]["recordings"], [])
        self.assertEqual(bob("GET", "/api/recordings")[1]["disk"]["used"], 0)
        self.assertEqual(bob("GET", "/api/search?q=secret")[1], {})
        m = ann("GET", f"/api/recordings/{rid}")[1]
        self.assertEqual((m["title"], m["status"]), ("Ann's", "ready"))
        self.assertEqual(list(ann("GET", "/api/search?q=secret")[1]), [rid])
        self.assertEqual(ann("GET", f"/api/recordings/{rid}/file/media")[1], b"sound")

    def test_choices_are_personal(self):
        app = self.server()
        ann, bob = self.enter(app, "ann"), self.enter(app, "bob")
        self.assertEqual(ann("PATCH", "/api/settings", {"language": "hi", "transcribe": False})[0], 200)
        self.assertEqual([x("GET", "/api/settings")[1]["language"] for x in (ann, bob)], ["hi", "auto"])
        self.assertTrue(server.transcripts.settings(bob.person)["transcribe"])
        self.assertEqual(ann("PATCH", "/api/settings", {"model": "turbo"})[0], 400)  # the server's choice, not theirs
        self.assertEqual([m["id"] for m in ann("GET", "/api/settings")[1]["models"]], ["small"])

    def test_a_page_left_open_while_someone_else_signs_in(self):
        app = self.server()
        ann, bob = self.enter(app, "ann"), self.enter(app, "bob")
        self.assertEqual(bob("GET", "/api/recordings", x_minutes_person=bob.person)[0], 200)
        self.assertEqual(bob("GET", "/api/recordings", x_minutes_person=ann.person)[0], 401)  # held, not "deleted"

    def test_old_recordings_go_to_whoever_runs_the_server(self):
        old = self.store.create(title="From before")["id"]
        app = self.server(owner="Bob@Example.com ")
        ann = self.enter(app, "ann")  # first to sign up
        self.assertEqual(ann("GET", "/api/recordings")[1]["recordings"], [])
        self.assertEqual(ann("GET", f"/api/recordings/{old}")[0], 404)
        self.assertEqual([m["id"] for m in self.enter(app, "bob")("GET", "/api/recordings")[1]["recordings"]], [old])

    def test_old_recordings_wait_until_an_owner_is_named(self):
        old = self.store.create(title="From before")["id"]
        bob = self.enter(self.server(), "bob")
        self.assertEqual(bob("GET", "/api/recordings")[1]["recordings"], [])
        app = self.server(owner="bob@example.com")  # named later, and bob is still signed in
        self.assertEqual(json.loads(ask(app, path="/api/recordings", cookie=bob.cookie)[2])["recordings"][0]["id"], old)

    def test_an_unproven_address_gets_nothing(self):
        self.store.create(title="From before")
        self.clerk.person("eve", "bob@example.com", verified=False)
        eve = self.enter(self.server(owner="bob@example.com"), "eve")
        self.assertEqual(eve("GET", "/api/recordings")[1]["recordings"], [])

    def test_moving_from_test_keys_to_live_ones_keeps_everyones_library(self):
        ann = self.enter(self.server(), "ann")
        rid = self.recorded(ann, "Ann's")
        live = Clerk("clerk.minutes.example", "live")
        live.person("user_new", "ann@example.com")
        live.person("user_eve", "ann@example.com", verified=False)
        live.person("user_bob", "bob@example.com")
        app = self.server(live)
        self.assertEqual(ask(app, path="/api/recordings", cookie=ann.cookie)[0], 401)  # the old session is unknown there
        self.assertEqual(self.enter(app, "user_eve", live)("GET", "/api/recordings")[1]["recordings"], [])
        self.assertEqual([m["id"] for m in self.enter(app, "user_new", live)("GET", "/api/recordings")[1]["recordings"]], [rid])

    def test_a_new_account_with_a_freed_address_starts_empty(self):
        app = self.server()
        self.recorded(self.enter(app, "ann"), "Ann's")
        self.clerk.person("ann2", "ann@example.com")  # ann deleted her account; somebody registered the address again
        self.assertEqual(self.enter(app, "ann2")("GET", "/api/recordings")[1]["recordings"], [])


class Sharing(OnAServer):
    """One disk and one processor for everybody."""

    def setUp(self):
        super().setUp()
        self.clerk.person("ann", "ann@example.com")
        self.clerk.person("bob", "bob@example.com")
        os.environ["MINUTES_PERSON_GB"] = "0.001"
        self.addCleanup(os.environ.pop, "MINUTES_PERSON_GB")

    def test_everyone_has_a_limit_except_whoever_runs_it(self):
        app = self.server(owner="bob@example.com")
        ann, bob = self.enter(app, "ann"), self.enter(app, "bob")
        self.assertEqual(ann("POST", "/api/import", {"name": "a.mp3", "size": 2_000_000})[0], 507)
        self.assertEqual(bob("POST", "/api/import", {"name": "a.mp3", "size": 2_000_000})[0], 201)
        m = ann("POST", "/api/import", {"name": "a.mp3", "size": 1_000_000})[1]
        self.assertEqual(ann("PUT", f"/api/recordings/{m['id']}/chunk?offset=0", b"x" * 1_000_001)[0], 400)  # no more than announced
        self.assertEqual(ann("PUT", f"/api/recordings/{m['id']}/chunk?offset=0", b"x" * 1_000_000)[0], 200)
        server.store.update(m["id"], status="ready")
        server.store.create(owner=ann.person, status="ready")
        (server.store.folder(m["id"]) / "media.mp3").write_bytes(b"x" * 100_000)
        status, reply = ann("POST", "/api/recordings", {"kind": "voice"})
        self.assertEqual(status, 507)
        self.assertIn("You’ve used the 0.001 GB", reply["error"])

    def test_a_running_recording_gets_some_extra_and_is_then_stopped(self):
        app = self.server()
        ann = self.enter(app, "ann")
        rid = ann("POST", "/api/recordings", {"kind": "voice", "mime": "audio/webm"})[1]["id"]
        with mock.patch.object(server, "OVERRUN", 3_000_000):
            at = 0
            for expected in (200, 200, 200, 413):
                self.assertEqual(ann("PUT", f"/api/recordings/{rid}/chunk?offset={at}", b"x" * 1_200_000)[0], expected)
                at += 1_200_000

    def test_part_of_the_disk_is_kept_for_whoever_runs_it(self):
        app = self.server(owner="bob@example.com")
        ann, bob = self.enter(app, "ann"), self.enter(app, "bob")
        self.free = 9 << 30
        status, reply = ann("POST", "/api/recordings", {"kind": "voice"})
        self.assertEqual(status, 507)
        self.assertIn("almost full", reply["error"])
        self.assertEqual(bob("POST", "/api/recordings", {"kind": "voice"})[0], 201)

    def test_requests_have_a_size_and_recordings_a_number(self):
        ann = self.enter(self.server(), "ann")
        rid = ann("POST", "/api/recordings", {"kind": "voice", "mime": "audio/webm"})[1]["id"]
        with mock.patch.object(server, "PIECE", 1000):
            self.assertEqual(ann("PUT", f"/api/recordings/{rid}/chunk?offset=0", b"x" * 1001)[0], 413)
        self.assertEqual(ann("PATCH", f"/api/recordings/{rid}", {"notes": "x" * 2_000_000})[0], 413)
        self.assertEqual([ann("POST", "/api/recordings", {"kind": "voice"})[0] for _ in range(5)], [201] * 4 + [429])

    def test_people_take_turns(self):
        line = work.Line()
        for owner, item in (("ann", 1), ("ann", 2), ("ann", 3), ("bob", 4), (None, 5), ("bob", 6)):
            line.put(owner, item)
        self.assertEqual([line.get() for _ in range(6)], [1, 4, 5, 2, 6, 3])


class Uploads(unittest.TestCase):
    """What strangers add is opened by FFmpeg, so it has to be what it says it is."""

    def test_a_playlist_cant_open_other_files(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            mine = Path(tmp) / "mine"
            (mine / "other").mkdir(parents=True)  # FFmpeg itself refuses to go up a folder, but not down
            capture(mine / "other" / "media.webm")
            for ext in (".mp4", ".webm", ".ffconcat", ".m3u8"):
                for text in ("ffconcat version 1.0\nfile other/media.webm\n", "#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXTINF:3,\nother/media.webm\n#EXT-X-ENDLIST\n"):
                    (mine / f"capture{ext}").write_text(text)
                    with self.assertRaises((av.FFmpegError, ValueError), msg=ext):
                        media.finish_import(mine, {"raw": f"capture{ext}"})
                    with self.assertRaises((av.FFmpegError, ValueError), msg=ext):
                        media.finish_capture(mine, {"raw": f"capture{ext}", "split": False})

    def test_helpers_never_see_the_secret_key(self):
        show = "import os, json; print(json.dumps([k for k in os.environ if 'CLERK' in k]))"
        real = subprocess.Popen
        with mock.patch.dict(os.environ, CLERK_SECRET_KEY="sk_test_x"), \
                mock.patch.object(work.subprocess, "Popen", lambda args, **more: real([sys.executable, "-c", show], **more)):
            with work.start("media", "save", "x", log=subprocess.DEVNULL) as p:
                self.assertEqual(json.loads(p.stdout.read()), [])


if __name__ == "__main__":
    unittest.main()
