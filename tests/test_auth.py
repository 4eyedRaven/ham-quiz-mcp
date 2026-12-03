"""OAuth 2.1 + PKCE + dynamic client registration, and that /mcp needs a token while /healthz doesn't."""
import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from hamquiz.server import Config, build_app

BASE = "http://localhost:8830"
PASS = "correct horse battery staple"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


@pytest.fixture
def client(tmp_path, clock):
    cfg = Config(public_base_url=BASE, oauth_passphrase=PASS, allowed_hosts=["localhost:8830"],
                 tz="America/New_York", data_dir=tmp_path)
    with TestClient(build_app(cfg, clock), base_url=BASE, follow_redirects=False) as c:
        yield c


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def register(client, uris=(CALLBACK,)):
    return client.post("/register", json={"client_name": "Claude", "redirect_uris": list(uris),
                                          "grant_types": ["authorization_code", "refresh_token"],
                                          "response_types": ["code"], "token_endpoint_auth_method": "none"})


def start_login(client, client_id, challenge, state="st-123"):
    r = client.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
                                         "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
                                         "resource": BASE + "/mcp"})
    assert r.status_code == 302, r.text
    loc = urlparse(r.headers["location"])
    assert loc.path == "/oauth/login"
    return parse_qs(loc.query)["request"][0]


def sign_in(client, request_id, passphrase=PASS):
    return client.post("/oauth/login", data={"request": request_id, "passphrase": passphrase, "decision": "allow"})


def full_flow(client):
    cid = register(client).json()["client_id"]
    verifier, challenge = pkce()
    rid = start_login(client, cid, challenge)
    assert "Passphrase" in client.get("/oauth/login", params={"request": rid}).text
    r = sign_in(client, rid)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["st-123"]
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "client_id": cid,
                                      "code_verifier": verifier, "redirect_uri": CALLBACK, "resource": BASE + "/mcp"})
    assert tok.status_code == 200, tok.text
    return cid, tok.json()


def test_healthz_is_open(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_mcp_without_token_is_401(client):
    r = client.post("/mcp", json=INIT, headers=MCP_HEADERS)
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")
    assert client.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": "Bearer nope"}).status_code == 401


def test_metadata_published(client):
    assert client.get("/.well-known/oauth-authorization-server").json()["registration_endpoint"].endswith("/register")
    assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 200


def test_registration_only_accepts_claude_callbacks(client):
    assert register(client, ["https://evil.example/callback"]).status_code == 400
    assert register(client).status_code == 201
    assert register(client, ["http://localhost:6274/callback"]).status_code == 201


def test_full_flow_then_mcp_works(client):
    _cid, tok = full_flow(client)
    auth = {**MCP_HEADERS, "Authorization": f"Bearer {tok['access_token']}"}
    r = client.post("/mcp", json=INIT, headers=auth)
    assert r.status_code == 200, r.text
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=auth)
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert names == {"daily_quiz", "answer_question", "start_mock_exam", "grade_mock_exam", "progress",
                     "get_figure", "list_pools"}
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "get_figure", "arguments": {"name": "T-1"}}}, headers=auth)
    assert r.json()["result"]["content"][0]["mimeType"] == "image/png"


def test_wrong_host_rejected(client):
    _cid, tok = full_flow(client)
    r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {tok['access_token']}",
                                                "Host": "evil.example"})
    assert r.status_code in (400, 403, 421)


def test_wrong_verifier_burns_code(client):
    cid = register(client).json()["client_id"]
    verifier, challenge = pkce()
    rid = start_login(client, cid, challenge)
    code = parse_qs(urlparse(sign_in(client, rid).headers["location"]).query)["code"][0]
    data = {"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": CALLBACK}
    assert client.post("/token", data={**data, "code_verifier": "x" * 50}).status_code == 400
    assert client.post("/token", data={**data, "code_verifier": verifier}).status_code == 400


def test_pkce_required(client):
    cid = register(client).json()["client_id"]
    r = client.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": CALLBACK, "state": "s"})
    assert r.status_code in (302, 400)
    if r.status_code == 302:
        assert "error=" in r.headers["location"]


def test_wrong_passphrase_and_throttle(client):
    cid = register(client).json()["client_id"]
    _v, challenge = pkce()
    rid = start_login(client, cid, challenge)
    assert sign_in(client, rid, "nope nope nope").status_code == 401
    assert sign_in(client, rid, "nope nope nope").status_code == 401
    assert "Start the connection again" in sign_in(client, rid, "nope nope nope").text  # 3rd burns the request
    rid2 = start_login(client, cid, challenge)
    assert sign_in(client, rid2, "nope nope nope").status_code == 401
    assert sign_in(client, rid2, "nope nope nope").status_code == 401
    rid3 = start_login(client, cid, challenge)
    assert sign_in(client, rid3, PASS).status_code == 429  # 5 failures from this address in 15 minutes


def test_deny_returns_access_denied(client):
    cid = register(client).json()["client_id"]
    _v, challenge = pkce()
    rid = start_login(client, cid, challenge)
    r = client.post("/oauth/login", data={"request": rid, "decision": "deny"})
    assert r.status_code == 302 and "error=access_denied" in r.headers["location"]


def test_refresh_rotates(client):
    cid, tok = full_flow(client)
    r = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["access_token"] != tok["access_token"]
    again = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
    assert again.status_code == 400
    auth = {**MCP_HEADERS, "Authorization": f"Bearer {new['access_token']}"}
    assert client.post("/mcp", json=INIT, headers=auth).status_code == 200


def test_store_keeps_only_hashes(client, tmp_path):
    _cid, tok = full_flow(client)
    stored = (tmp_path / "auth-store.json").read_text()
    assert tok["access_token"] not in stored and tok["refresh_token"] not in stored
    assert re.search(r"[0-9a-f]{64}", stored)
