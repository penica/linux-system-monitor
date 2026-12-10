"""One administrator account for the managed HTTPS dashboard."""

from collections import deque
from contextlib import closing
from dataclasses import dataclass
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from fido2.server import Fido2Server
from fido2.utils import websafe_encode
from fido2.webauthn import AttestedCredentialData, AuthenticationResponse, RegistrationResponse

from monitor_access_common import setup_code

SESSION_COOKIE = "__Secure-lsm-session"
CEREMONY_COOKIE = "__Secure-lsm-ceremony"
SESSION_SECONDS = 12 * 3600
CHALLENGE_SECONDS = 120
RECENT_SECONDS = 300


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def check(ok, status, message):
    if not ok:
        raise AuthError(status, message)


def token_hash(token):
    return hashlib.sha256(token.encode()).digest()


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=2, maxmem=64 * 1024**2)


def text_field(data, key, limit):
    value = data.get(key, "")
    check(isinstance(value, str) and len(value) <= limit, 400, f"Invalid {key}.")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise AuthError(400, f"Invalid {key}.") from exc
    return value


@dataclass
class Session:
    origin: str
    issued: float
    method: str


class Account:
    def __init__(self, directory):
        self.database = Path(directory) / "account.sqlite3"
        self.lock = threading.RLock()
        self.sessions = {}
        self.challenges = {}
        self.attempts = deque()
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS account (
                    id INTEGER PRIMARY KEY CHECK(id=1), handle BLOB NOT NULL,
                    salt BLOB, verifier BLOB
                );
                CREATE TABLE IF NOT EXISTS api_token (
                    id TEXT PRIMARY KEY, label TEXT NOT NULL, digest BLOB UNIQUE NOT NULL
                );
                CREATE TABLE IF NOT EXISTS passkey (
                    id TEXT PRIMARY KEY, rp TEXT NOT NULL, name TEXT NOT NULL,
                    credential BLOB NOT NULL, counter INTEGER NOT NULL
                );
            """)

    def session(self, token, origin):
        with self.lock:
            entry = self.sessions.get(token_hash(token))
            if (
                entry
                and entry.origin == origin
                and time.monotonic() - entry.issued < SESSION_SECONDS
            ):
                return entry
            return None

    def api_reader(self, header):
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{1,113}", header):
            return False
        with closing(sqlite3.connect(self.database)) as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM api_token WHERE digest=?", (token_hash(header[7:]),)
                ).fetchone()
            )

    def issue(self, origin, method):
        if len(self.sessions) >= 128:
            del self.sessions[next(iter(self.sessions))]
        token = secrets.token_urlsafe(32)
        self.sessions[token_hash(token)] = Session(origin, time.monotonic(), method)
        return token

    def state(self, db, row, rp, session):
        keys = db.execute("SELECT id,name FROM passkey WHERE rp=? ORDER BY rowid", (rp,)).fetchall()
        result = {
            "setup": row is None,
            "password": bool(row and row["verifier"]),
            "hasPasskey": bool(keys),
            "signedIn": bool(session),
        }
        if session:
            result["keys"] = [dict(key) for key in keys]
            result["tokens"] = [
                dict(r) for r in db.execute("SELECT id,label FROM api_token ORDER BY rowid")
            ]
        return result

    def limit(self):
        now = time.monotonic()
        while self.attempts and self.attempts[0] < now - 60:
            self.attempts.popleft()
        check(len(self.attempts) < 12, 429, "Too many attempts. Try again in a minute.")
        self.attempts.append(now)

    def set_password(self, db, value):
        check(12 <= len(value) <= 256, 400, "Choose a password with 12 to 256 characters.")
        salt = secrets.token_bytes(16)
        db.execute("UPDATE account SET salt=?,verifier=? WHERE id=1", (salt, derive(value, salt)))

    def begin(self, db, row, rp, action, bind):
        now = time.monotonic()
        self.challenges = {k: v for k, v in self.challenges.items() if v[0] > now}
        check(
            len(self.challenges) < 256, 429, "Too many pending passkey requests. Try again shortly."
        )
        credentials = [
            AttestedCredentialData(r[0])
            for r in db.execute("SELECT credential FROM passkey WHERE rp=?", (rp,))
        ]
        server = self.server(rp)
        if action == "register":
            check(len(credentials) < 32, 400, "Remove an unused passkey before adding another.")
            options, state = server.register_begin(
                {"id": row["handle"], "name": "monitor", "displayName": "Monitor administrator"},
                credentials,
                resident_key_requirement="preferred",
                user_verification="required",
            )
        else:
            check(credentials, 400, "No passkey is registered for this hostname.")
            options, state = server.authenticate_begin(credentials, user_verification="required")
        token = secrets.token_urlsafe(32)
        self.challenges[token_hash(token)] = (now + CHALLENGE_SECONDS, rp, action, bind, state)
        return dict(options), token

    @staticmethod
    def server(rp):
        return Fido2Server(
            {"id": rp, "name": "System monitor"},
            verify_origin=lambda origin: origin == "https://" + rp,
        )

    def finish(self, db, row, rp, action, bind, ceremony, data):
        item = self.challenges.pop(token_hash(ceremony), None)
        check(
            item and item[0] > time.monotonic() and item[1:4] == (rp, action, bind),
            400,
            "This passkey request expired. Please try again.",
        )
        server = self.server(rp)
        try:
            if action == "register":
                parsed = RegistrationResponse.from_dict(data["credential"])
                auth_data = server.register_complete(item[4], parsed)
                credential = auth_data.credential_data
                if not credential or parsed.raw_id != credential.credential_id:
                    raise ValueError("credential ID mismatch")
            else:
                parsed = AuthenticationResponse.from_dict(data["credential"])
                stored = db.execute(
                    "SELECT * FROM passkey WHERE id=? AND rp=?", (websafe_encode(parsed.raw_id), rp)
                ).fetchone()
                if not stored or parsed.response.user_handle not in (None, row["handle"]):
                    raise ValueError("unknown credential")
                server.authenticate_complete(
                    item[4], [AttestedCredentialData(stored["credential"])], parsed
                )
                auth_data = parsed.response.authenticator_data
                if (stored["counter"] or auth_data.counter) and auth_data.counter <= stored[
                    "counter"
                ]:
                    raise ValueError("counter did not advance")
            if parsed.response.client_data.cross_origin:
                raise ValueError("cross-origin ceremony")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
            raise AuthError(400, "Passkey verification failed. Please try again.") from exc
        if action == "register":
            name = text_field(data, "name", 80).strip() or "Passkey"
            try:
                db.execute(
                    "INSERT INTO passkey VALUES (?,?,?,?,?)",
                    (
                        websafe_encode(credential.credential_id),
                        rp,
                        name,
                        bytes(credential),
                        auth_data.counter,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise AuthError(409, "This passkey is already registered.") from exc
        else:
            db.execute("UPDATE passkey SET counter=? WHERE id=?", (auth_data.counter, stored["id"]))
            return stored["id"]

    def request(self, action, data, rp, token, ceremony, secret):
        """Return response JSON, optional replacement session token and ceremony cookie."""
        origin = "https://" + rp
        with self.lock, closing(sqlite3.connect(self.database)) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM account WHERE id=1").fetchone()
            session = self.session(token, origin)
            if action == "state":
                return self.state(db, row, rp, session), None, None
            if action == "logout":
                self.sessions.pop(token_hash(token), None)
                return {}, "", ""
            if action == "setup":
                check(row is None, 409, "The administrator account has already been set up.")
                self.limit()
                code = text_field(data, "code", 256)
                check(
                    secret and hmac.compare_digest(code.encode(), setup_code(secret).encode()),
                    403,
                    "Incorrect setup code.",
                )
                db.execute("INSERT INTO account(id,handle) VALUES(1,?)", (secrets.token_bytes(32),))
                self.set_password(db, text_field(data, "password", 256))
                self.attempts.clear()
                return {}, self.issue(origin, "password"), ""
            check(row is not None, 409, "Set up the administrator account first.")
            if action == "login":
                self.limit()
                value = text_field(data, "password", 256)
                check(
                    row["salt"]
                    and hmac.compare_digest(derive(value, row["salt"]), row["verifier"]),
                    401,
                    "Incorrect password.",
                )
                self.attempts.clear()
                return {}, self.issue(origin, "password"), ""
            if action == "login-begin":
                options, new_ceremony = self.begin(db, row, rp, "login", None)
                return options, None, new_ceremony
            if action == "login-finish":
                key = self.finish(db, row, rp, "login", None, ceremony, data)
                return {}, self.issue(origin, "passkey:" + key), ""
            check(session, 401, "Sign in to manage your account.")
            check(
                time.monotonic() - session.issued <= RECENT_SECONDS,
                403,
                "For account changes, sign out and sign back in, then try again.",
            )
            if action == "register-begin":
                options, new_ceremony = self.begin(db, row, rp, "register", token_hash(token))
                return options, None, new_ceremony
            if action == "register-finish":
                self.finish(db, row, rp, "register", token_hash(token), ceremony, data)
                return {}, None, ""
            if action == "token-create":
                label = text_field(data, "name", 80).strip()
                check(label, 400, "Give the token a name.")
                check(
                    db.execute("SELECT COUNT(*) FROM api_token").fetchone()[0] < 32,
                    400,
                    "Remove an unused token first.",
                )
                value = "lsm_" + secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO api_token VALUES(?,?,?)",
                    (secrets.token_hex(8), label, token_hash(value)),
                )
                return {"token": value}, None, None
            if action == "token-revoke":
                check(
                    db.execute(
                        "DELETE FROM api_token WHERE id=?", (text_field(data, "id", 80),)
                    ).rowcount,
                    404,
                    "Token not found.",
                )
                return {}, None, None
            if action == "password":
                self.set_password(db, text_field(data, "password", 256))
            elif action == "password-off":
                check(
                    session.method.startswith("passkey:")
                    and db.execute(
                        "SELECT 1 FROM passkey WHERE id=? AND rp=?", (session.method[8:], rp)
                    ).fetchone(),
                    403,
                    "Sign in with a passkey before turning off password sign-in.",
                )
                db.execute("UPDATE account SET salt=NULL,verifier=NULL WHERE id=1")
            elif action == "remove-key":
                key = text_field(data, "id", 2048)
                check(
                    row["verifier"]
                    or db.execute(
                        "SELECT 1 FROM passkey WHERE rp=? AND id<>?", (rp, key)
                    ).fetchone(),
                    409,
                    "Keep a password or another passkey for this hostname.",
                )
                check(
                    db.execute("DELETE FROM passkey WHERE id=? AND rp=?", (key, rp)).rowcount,
                    404,
                    "Passkey not found.",
                )
            else:
                raise AuthError(404, "Unknown account action.")
            self.sessions.clear()
            self.challenges.clear()
            return {}, self.issue(origin, session.method), ""
