"""The remote server: OAuth sign-in, then MCP calls over HTTP with a token.

Runs a real HTTP server on a free local port and walks through the same
steps Claude web, ChatGPT or Gemini take.
"""

import asyncio
import base64
import hashlib
import json
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import uvicorn
from mcp.server.transport_security import TransportSecuritySettings

from digital_memory.oauth import MemoryAuthProvider, agent_for_redirect, set_passphrase
from digital_memory.server import build_server
from digital_memory.store import Store

PASSPHRASE = "correct horse battery staple"
REDIRECT = "http://localhost:9999/callback"  # the "app"; mapped to agent test-app below


@pytest.fixture
def server(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    passfile = tmp_path / "passphrase.json"
    set_passphrase(PASSPHRASE, passfile)
    store = Store(tmp_path / "data")
    auth = MemoryAuthProvider(store.root, base, passphrase_file=passfile, extra_apps={"localhost": "test-app"})
    app = build_server(store, auth=auth).streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield base, store, auth
    srv.should_exit = True
    thread.join(5)


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def sign_in(base, passphrase=PASSPHRASE):
    """Register, log in, trade the code for tokens. Returns (client, tokens)."""
    http = httpx.Client(base_url=base)
    client = http.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "Test app"}).json()
    verifier, challenge = pkce()
    r = http.get("/authorize", params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
    })
    assert r.status_code == 302, r.text
    login = urlparse(r.headers["location"])
    assert login.path == "/login"
    login_id = parse_qs(login.query)["id"][0]
    assert "Passphrase" in http.get(f"/login?id={login_id}").text
    r = http.post("/login", data={"id": login_id, "passphrase": passphrase, "action": "allow"})
    if r.status_code != 302:
        return client, r
    back = urlparse(r.headers["location"])
    q = parse_qs(back.query)
    assert back.netloc == "localhost:9999" and q["state"] == ["xyz"]
    tokens = http.post("/token", data={
        "grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": REDIRECT,
        "client_id": client["client_id"], "client_secret": client["client_secret"], "code_verifier": verifier,
    }).json()
    return client, tokens


def mcp_call(base, token, tool, args):
    """One MCP tool call over HTTP with a bearer token."""
    import httpx2
    from mcp.client import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx2.AsyncClient(headers=headers) as http:
            async with streamable_http_client(f"{base}/mcp", http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    return await session.call_tool(tool, args)

    return asyncio.run(go())


def test_known_apps_map_to_agents():
    assert agent_for_redirect("https://claude.ai/api/mcp/auth_callback") == "claude-web"
    assert agent_for_redirect("https://chatgpt.com/connector_platform_oauth_redirect") == "chatgpt"
    assert agent_for_redirect("https://gemini.google.com/x") == "gemini"
    assert agent_for_redirect("https://evil.example.com/cb") is None
    assert agent_for_redirect("https://claude.ai.evil.com/cb") is None
    assert agent_for_redirect("http://claude.ai/cb") is None  # https only


def test_unknown_app_cannot_register(server):
    base, _, _ = server
    r = httpx.post(f"{base}/register", json={"redirect_uris": ["https://evil.example.com/cb"]})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


def test_no_token_no_access(server):
    base, _, _ = server
    r = httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_wrong_passphrase_is_refused(server):
    base, _, _ = server
    _, r = sign_in(base, passphrase="wrong guess here")
    assert r.status_code == 401
    assert "Wrong passphrase" in r.text


def test_sign_in_then_write_and_search(server):
    base, store, _ = server
    _, tokens = sign_in(base)
    assert tokens["token_type"].lower() == "bearer"

    r = mcp_call(base, tokens["access_token"], "write_inbox", {"text": "Prefers window seats on short flights"})
    assert not r.is_error, r.content
    saved = json.loads(r.content[0].text)["saved"]
    assert saved.startswith("inbox/test-app/")  # the token decided the agent

    r = mcp_call(base, tokens["access_token"], "search_memory", {"query": "window seat"})
    assert json.loads(r.content[0].text)["results"][0]["agent"] == "test-app"

    log = [json.loads(x) for x in (store.root / "logs" / "calls.jsonl").read_text().splitlines()]
    assert [x["agent"] for x in log] == ["test-app", "test-app"]


def test_tokens_survive_restart_and_refresh_rotates(server, tmp_path):
    base, store, auth = server
    client, tokens = sign_in(base)
    # A new provider reading the same files (as after a restart) still knows the token.
    again = MemoryAuthProvider(store.root, base, passphrase_file=tmp_path / "passphrase.json")
    assert asyncio.run(again.load_access_token(tokens["access_token"])).subject == "test-app"

    form = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
            "client_id": client["client_id"], "client_secret": client["client_secret"]}
    new = httpx.post(f"{base}/token", data=form).json()
    assert new["access_token"] != tokens["access_token"]
    # The old refresh token no longer works.
    assert httpx.post(f"{base}/token", data=form).status_code == 400


def test_read_tools_are_marked_read_only(tmp_path):
    from mcp.client import Client

    async def go():
        async with Client(build_server(Store(tmp_path), "a")) as c:
            return {t.name: t.annotations for t in (await c.list_tools()).tools}

    ann = asyncio.run(go())
    assert ann["search_memory"].read_only_hint and ann["read_memory"].read_only_hint
    assert ann["write_inbox"].read_only_hint is False
