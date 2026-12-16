"""The people who use a server, and Clerk, which signs them in.

Clerk proves who somebody is once. After that Minutes keeps its own session (see access.py)
and only asks Clerk now and then whether it still stands. A recording therefore carries on
when Clerk can't be reached, and signing out or banning someone in Clerk still works here.
"""
import base64
import binascii
import json
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.clerk.com/v1"
ASK_AGAIN = 300  # seconds a session is taken as good before asking Clerk about it again


class Refused(Exception):
    """This sign-in doesn't count. The text is for the person who tried."""


class Unreachable(Exception):
    """Clerk gave no usable answer."""


def host_of(key):
    """The address inside a publishable key: pk_test_ or pk_live_, then "host$" in base64."""
    found = re.fullmatch(r"pk_(?:test|live)_([A-Za-z0-9+/_-]+)=*", key)
    try:
        host = base64.b64decode(found[1] + "=" * (-len(found[1]) % 4), altchars=b"-_" if set(found[1]) & set("-_") else None).decode()
    except (TypeError, binascii.Error, UnicodeDecodeError):
        return None
    return host[:-1] if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+\$", host) else None


class Accounts:
    def __init__(self, key, secret, owner, data):
        self.key, self.secret, self.owner = (key or "").strip(), (secret or "").strip(), (owner or "").strip().casefold()
        self.host = host_of(self.key)
        self.issuer = f"https://{self.host}"
        self.file = Path(data) / "people.json"
        self.lock = threading.RLock()
        try:
            self.people = json.loads(self.file.read_text("utf-8"))
        except FileNotFoundError:
            self.people = {}  # id -> {"name", "emails", "accounts": {issuer: Clerk's id for them}}
        self.sessions = {}  # Clerk's session id -> [when Clerk was asked, whether it stands]
        self.keys, self.keys_at = {}, -60

    @property
    def problem(self):
        """Why nobody can sign in yet, for whoever is setting the server up."""
        if not self.key or not self.secret:
            missing = " and ".join(n for n, v in (("CLERK_PUBLISHABLE_KEY", self.key), ("CLERK_SECRET_KEY", self.secret)) if not v)
            return f"Minutes isn’t set up yet. Add {missing} on the app’s Environment tab, then reload this page."
        if not self.host:
            return "CLERK_PUBLISHABLE_KEY isn’t right. Copy it again from the API keys page in Clerk: it starts with pk_test_ or pk_live_."
        if not re.match(r"sk_(test|live)_", self.secret):
            return "CLERK_SECRET_KEY isn’t right. Copy it again from the API keys page in Clerk: it starts with sk_test_ or sk_live_."
        if self.key[3:7] != self.secret[3:7]:
            return "The two Clerk keys don’t belong together: one is for testing and the other is live."
        return None

    # -------------------------------------------------------------- Clerk
    def ask(self, url, method="GET"):
        """One question to Clerk. None means it knows nothing by that name."""
        headers = {"User-Agent": "quirq-minutes", "Accept": "application/json"}  # Clerk turns away Python's own name
        if url.startswith(API):
            headers["Authorization"] = f"Bearer {self.secret}"
        try:
            request = urllib.request.Request(url, method=method, headers=headers, data=b"" if method == "POST" else None)
            with urllib.request.urlopen(request, timeout=8, context=ssl.create_default_context()) as r:
                return json.loads(r.read(2_000_000))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise Unreachable(f"Clerk answered {e.code}") from e
        except (OSError, ValueError) as e:
            raise Unreachable(repr(e)) from e

    def _signing_key(self, kid):
        import jwt
        with self.lock:
            if kid not in self.keys and time.monotonic() - self.keys_at > 30:  # so made-up names can't flood Clerk
                self.keys_at = time.monotonic()
                self.keys = {k["kid"]: jwt.PyJWK(k) for k in (self.ask(f"{self.issuer}/.well-known/jwks.json") or {}).get("keys", [])
                             if k.get("kty") == "RSA" and k.get("kid")}
            return self.keys.get(kid)

    def _claims(self, token, origin):
        import jwt  # only servers need it
        again = Refused("That sign-in has run out. Try again.")
        try:
            key = self._signing_key(jwt.get_unverified_header(token).get("kid"))
            if key is None:
                raise again
            claims = jwt.decode(token, key, algorithms=["RS256"], issuer=self.issuer, leeway=10,
                                options={"require": ["exp", "iat", "iss", "sub", "sid"], "verify_aud": False})
        except jwt.PyJWTError:
            raise again from None
        if claims.get("azp") not in (None, origin):  # made for another site that uses the same Clerk app
            raise again
        if claims.get("sts") == "pending":
            raise Refused("Your account isn’t complete yet. Finish signing up first.")
        return claims

    def sign_in(self, token, origin):
        """A token from Clerk's page in the browser -> (person id, session id)."""
        claims = self._claims(token, origin)
        session = self.ask(f"{API}/sessions/{claims['sid']}")  # a token outlives its session by up to a minute
        if session is not None and (session.get("status") != "active" or session.get("user_id") != claims["sub"]):
            raise Refused("That sign-in has run out. Try again.")
        user = self.ask(f"{API}/users/{claims['sub']}")
        if user is None or user.get("id") != claims["sub"]:
            raise Unreachable("the secret key belongs to another Clerk app")
        if user.get("banned") or user.get("locked"):
            raise Refused("This account can’t be used.")
        person = self._recognise(user)
        self.sessions[claims["sid"]] = [time.monotonic(), True]
        return person, claims["sid"]

    def stands(self, sid):
        """Whether Clerk still counts this session. Never signs anyone out just because Clerk can't be reached."""
        known = self.sessions.get(sid)
        if known is None:  # first time since the server started
            self.sessions[sid] = known = [time.monotonic(), True]
            self._check(sid)
        elif time.monotonic() - known[0] > ASK_AGAIN:
            known[0] = time.monotonic()
            threading.Thread(target=self._check, args=(sid,), daemon=True).start()
        return self.sessions.get(sid, known)[1]

    def _check(self, sid):
        try:
            found = self.ask(f"{API}/sessions/{sid}")
            if self.sessions[sid][1]:  # unless they signed out meanwhile
                self.sessions[sid] = [time.monotonic(), bool(found) and found.get("status") == "active"]
        except Unreachable as e:
            print(f"couldn't ask Clerk about a session: {e}", flush=True)
        for old in [s for s, (asked, _) in list(self.sessions.items()) if time.monotonic() - asked > 86400]:
            self.sessions.pop(old, None)

    def sign_out(self, sid):
        self.sessions[sid] = [time.monotonic(), False]
        try:
            self.ask(f"{API}/sessions/{sid}/revoke", "POST")
        except Unreachable as e:
            print(f"couldn't end a session in Clerk: {e}", flush=True)

    # -------------------------------------------------------------- people
    def _recognise(self, user):
        """Our own id for this person. Clerk's id changes when a server moves from test keys to live ones;
        a verified email address then says it's the same person, so nobody loses their recordings."""
        emails = [(e.get("id"), e["email_address"].casefold()) for e in user.get("email_addresses") or []
                  if e.get("email_address") and (e.get("verification") or {}).get("status") == "verified"]
        emails = [address for _, address in sorted(emails, key=lambda e: e[0] != user.get("primary_email_address_id"))]
        name = " ".join(n for n in (user.get("first_name"), user.get("last_name")) if n)
        with self.lock:
            found = next((p for p, x in self.people.items() if x["accounts"].get(self.issuer) == user["id"]), None)
            if not found:
                found = next((p for p, x in self.people.items() if self.issuer not in x["accounts"] and set(x["emails"]) & set(emails)), None)
            if not found:
                found = "p" + secrets.token_hex(8)
                self.people[found] = {"accounts": {}}
            for other, x in self.people.items():  # an address belongs to whoever proved it last
                if other != found:
                    x["emails"] = [e for e in x["emails"] if e not in emails]
            person = self.people[found]
            person.update(name=name or (emails[0] if emails else user.get("username") or "your account"), emails=emails)
            person["accounts"][self.issuer] = user["id"]
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.people, ensure_ascii=False, indent=1), "utf-8")
            tmp.replace(self.file)
            return found

    def runs_it(self, person):
        """Whether this is the person who runs the server, named in MINUTES_OWNER."""
        return bool(self.owner) and self.owner in self.people.get(person, {}).get("emails", ())

    def label(self, person):
        found = self.people.get(person, {})
        return (found.get("emails") or [found.get("name", "")])[0]
