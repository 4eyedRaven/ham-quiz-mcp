"""Single-owner OAuth 2.1 authorization server for Claude (ported from bidft-mcp's src/auth.ts).

Claude registers itself with dynamic client registration, then sends the owner's browser to /authorize, which
forwards to /oauth/login where the owner types the passphrase from .env. Codes are PKCE (S256) bound, single use
and short lived; access tokens last an hour and refresh tokens rotate on every use. Only token hashes are stored,
so a leaked store file can't be replayed. Wrong passphrases are throttled per address, per sign-in and globally.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

SCOPE = "hamquiz:study"
ACCESS_TTL_S = 3600
REFRESH_TTL_S = 60 * 24 * 3600
CODE_TTL_S = 5 * 60
PENDING_TTL_S = 10 * 60
MAX_CLIENTS = 100
MAX_PENDING = 200
MAX_STATE_CHARS = 8192
FAIL_WINDOW_S = 15 * 60
FAILS_PER_IP = 5
FAILS_PER_REQUEST = 3
FAILS_GLOBAL = 100

# Claude's hosted callbacks, plus local loopback redirects for Claude Code / MCP Inspector.
ALLOWED_REDIRECTS = [
    re.compile(r"^https://claude\.ai/api/mcp/auth_callback$"),
    re.compile(r"^https://claude\.com/api/mcp/auth_callback$"),
    re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?(/auth)?/callback$"),
]
CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}=?$")


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


@dataclass
class Pending:
    client_id: str
    params: AuthorizationParams
    expires: float
    fails: int = 0


class OwnerAuthProvider:
    def __init__(self, data_dir: Path, base_url: str, passphrase: str, db: sqlite3.Connection):
        self.store_path = Path(data_dir) / "auth-store.json"
        self.base_url = base_url.rstrip("/")
        self.resource_url = self.base_url + "/mcp"
        self._passphrase_hash = sha256(passphrase)
        self.db = db  # wrong-passphrase counts survive restarts
        self.lock = threading.Lock()
        self.store = self._load()
        self.pending: dict[str, Pending] = {}
        self.codes: dict[str, dict] = {}

    # ----- store -----
    def _load(self) -> dict:
        empty = {"clients": {}, "access": {}, "refresh": {}}
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            return {k: dict(data.get(k, {})) for k in empty}
        except FileNotFoundError:
            return empty
        except (ValueError, OSError):  # corrupt: move aside, everyone signs in again
            self.store_path.replace(self.store_path.with_suffix(f".corrupt-{int(time.time())}"))
            return empty

    def _save(self) -> None:
        t = time.time()
        for m in (self.store["access"], self.store["refresh"]):
            for k in [k for k, v in m.items() if v["expires_at"] < t]:
                del m[k]
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.store), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.store_path)

    # ----- clients (DCR) -----
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        c = self.store["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or not all(any(r.match(u) for r in ALLOWED_REDIRECTS) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "This server only accepts Claude's redirect URIs.")
        with self.lock:
            clients = self.store["clients"]
            if len(clients) >= MAX_CLIENTS:  # drop the least recently used
                for cid in sorted(clients, key=lambda k: clients[k].get("last_used", 0))[: len(clients) - MAX_CLIENTS + 1]:
                    del clients[cid]
            d = client_info.model_dump(mode="json", exclude_none=True)
            d["last_used"] = int(time.time())
            clients[client_info.client_id] = d
            self._save()

    # ----- authorize: hand the browser to our sign-in page -----
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if len(params.state or "") > MAX_STATE_CHARS or not CHALLENGE_RE.match(params.code_challenge or ""):
            raise AuthorizeError("invalid_request", "Invalid sign-in request.")
        self._sweep()
        while len(self.pending) >= MAX_PENDING:
            self.pending.pop(next(iter(self.pending)))
        rid = new_token()
        self.pending[rid] = Pending(client.client_id, params, time.time() + PENDING_TTL_S)
        return f"{self.base_url}/oauth/login?request={rid}"

    def login_page(self, rid: str, client_id: str, redirect_uri: str, error: str | None = None) -> str:
        c = self.store["clients"].get(client_id, {})
        name = html.escape(c.get("client_name") or "An MCP client")
        host = html.escape(re.sub(r"^https?://([^/]+).*$", r"\1", redirect_uri))
        issued = c.get("client_id_issued_at")
        reg = datetime.fromtimestamp(issued, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if issued else "unknown"
        local = re.match(r"^(localhost|127\.0\.0\.1)", host)
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ham quiz sign-in</title><style>
:root{{color-scheme:light dark}}body{{font:16px system-ui,sans-serif;max-width:420px;margin:12vh auto;padding:0 16px}}
input,button{{font:inherit;width:100%;box-sizing:border-box;padding:12px;margin:6px 0;border-radius:8px;border:1px solid #8886}}
button{{cursor:pointer}}button.primary{{background:#2563eb;color:#fff;border:0}}.err{{color:#dc2626}}.muted{{opacity:.7;font-size:14px}}.warn{{font-size:14px}}
</style></head><body>
<h1>Ham quiz</h1>
<p><b>{name}</b> wants to <b>read and update your ham exam study progress</b>.</p>
<p class="muted">You'll be sent back to <b>{host}</b>. Client {html.escape(client_id[:8])}…, registered {html.escape(reg)}.</p>
<p class="warn"><b>Only continue if you just clicked Connect yourself</b>{" in Claude Code on this computer" if local else " in Claude"}. If someone sent you this link, choose Deny.</p>
{err}
<form method="post" action="/oauth/login">
<input type="hidden" name="request" value="{html.escape(rid)}">
<input type="password" name="passphrase" placeholder="Passphrase" autocomplete="current-password" autofocus required>
<button class="primary" name="decision" value="allow">Allow</button>
<button name="decision" value="deny" formnovalidate>Deny</button>
</form></body></html>"""

    async def login_get(self, request: Request) -> Response:
        rid = request.query_params.get("request", "")
        p = self.pending.get(rid)
        if not p or p.expires < time.time():
            return PlainTextResponse("This sign-in link expired. Start the connection again from Claude.", 400,
                                     headers={"Cache-Control": "no-store"})
        return HTMLResponse(self.login_page(rid, p.client_id, str(p.params.redirect_uri)), headers={"Cache-Control": "no-store"})

    async def login_post(self, request: Request) -> Response:
        nostore = {"Cache-Control": "no-store"}
        body = await request.body()
        if len(body) > 4096:
            return PlainTextResponse("Request too large.", 413, headers=nostore)
        form = await request.form()
        rid = str(form.get("request") or "")
        p = self.pending.get(rid)
        if not p or p.expires < time.time():
            return PlainTextResponse("This sign-in link expired. Start the connection again from Claude.", 400, headers=nostore)
        redirect_uri = str(p.params.redirect_uri)

        if form.get("decision") == "deny":
            self.pending.pop(rid, None)
            return RedirectResponse(construct_redirect_uri(redirect_uri, error="access_denied", state=p.params.state), 302)

        ip_key = f"ip:{request.client.host if request.client else 'unknown'}"
        if self._too_many(ip_key, FAILS_PER_IP) or self._too_many("global", FAILS_GLOBAL):
            return HTMLResponse(self.login_page(rid, p.client_id, redirect_uri, "Too many wrong attempts. Wait 15 minutes."),
                                429, headers=nostore)
        if not hmac.compare_digest(sha256(str(form.get("passphrase") or "")), self._passphrase_hash):
            self._hit(ip_key)
            self._hit("global")
            p.fails += 1
            if p.fails >= FAILS_PER_REQUEST:
                self.pending.pop(rid, None)
                return PlainTextResponse("Too many wrong passphrases for this sign-in. Start the connection again from Claude.",
                                         401, headers=nostore)
            return HTMLResponse(self.login_page(rid, p.client_id, redirect_uri, "Wrong passphrase."), 401, headers=nostore)

        self.pending.pop(rid, None)
        code = new_token()
        self.codes[code] = {"client_id": p.client_id, "params": p.params, "expires": time.time() + CODE_TTL_S,
                            "challenged": False}
        return RedirectResponse(construct_redirect_uri(redirect_uri, code=code, state=p.params.state), 302)

    def _too_many(self, key: str, limit: int) -> bool:
        since = time.time() - FAIL_WINDOW_S
        n = self.db.execute("SELECT COUNT(*) FROM auth_fails WHERE key=? AND at>?", (key, since)).fetchone()[0]
        return n >= limit

    def _hit(self, key: str) -> None:
        self.db.execute("DELETE FROM auth_fails WHERE at < ?", (time.time() - FAIL_WINDOW_S,))
        self.db.execute("INSERT INTO auth_fails(key, at) VALUES(?, ?)", (key, time.time()))
        self.db.commit()

    # ----- codes and tokens -----
    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        c = self.codes.get(authorization_code)
        if not c or c["client_id"] != client.client_id or c["expires"] < time.time():
            return None
        if c["challenged"]:  # one PKCE attempt per code; a second try burns it
            self.codes.pop(authorization_code, None)
            return None
        c["challenged"] = True
        params: AuthorizationParams = c["params"]
        return AuthorizationCode(
            code=authorization_code, scopes=[SCOPE], expires_at=c["expires"], client_id=c["client_id"],
            # Some clients pad the S256 challenge with "="; padding never changes the value.
            code_challenge=params.code_challenge.rstrip("="), redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=self.resource_url,
        )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        self.codes.pop(authorization_code.code, None)  # single use
        return self._issue(client.client_id)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        rec = self.store["refresh"].get(sha256(refresh_token))
        if not rec or rec["client_id"] != client.client_id or rec["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=rec["client_id"], scopes=rec["scopes"],
                            expires_at=int(rec["expires_at"]), resource=self.resource_url)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        with self.lock:
            self.store["refresh"].pop(sha256(refresh_token.token), None)  # rotate
        return self._issue(client.client_id)

    def _issue(self, client_id: str) -> OAuthToken:
        access, refresh, t = new_token(), new_token(), time.time()
        with self.lock:
            self.store["access"][sha256(access)] = {"client_id": client_id, "scopes": [SCOPE], "expires_at": t + ACCESS_TTL_S}
            self.store["refresh"][sha256(refresh)] = {"client_id": client_id, "scopes": [SCOPE], "expires_at": t + REFRESH_TTL_S}
            if client_id in self.store["clients"]:
                self.store["clients"][client_id]["last_used"] = int(t)
            self._save()
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL_S, refresh_token=refresh, scope=SCOPE)

    async def load_access_token(self, token: str) -> AccessToken | None:
        rec = self.store["access"].get(sha256(token))
        if not rec or rec["expires_at"] < time.time():
            return None
        return AccessToken(token=token, client_id=rec["client_id"], scopes=rec["scopes"],
                           expires_at=int(rec["expires_at"]), resource=self.resource_url)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        key = sha256(token.token)
        with self.lock:
            self.store["access"].pop(key, None)
            self.store["refresh"].pop(key, None)
            self._save()

    def _sweep(self) -> None:
        t = time.time()
        for k in [k for k, v in self.pending.items() if v.expires < t]:
            del self.pending[k]
        for k in [k for k, v in self.codes.items() if v["expires"] < t]:
            del self.codes[k]
