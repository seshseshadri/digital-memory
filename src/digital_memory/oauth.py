"""A small OAuth server for one user: me.

Remote apps (Claude web, ChatGPT, Gemini) connect with OAuth, the only
sign-in method all three support. The flow:

1. The app registers itself (dynamic client registration). We accept it only
   if its redirect URLs are on a known host. That host decides the agent name:
   claude.ai -> claude-web, chatgpt.com -> chatgpt, google.com -> gemini.
2. The app sends my browser to /authorize. We show a login page that asks
   for my passphrase. Only a hash of the passphrase is stored.
3. With the right passphrase, the app gets a short-lived code, then trades it
   for an access token (1 hour) and a refresh token (90 days).
4. Every MCP request carries the access token. The token's subject is the
   agent name, so an app can only write to its own inbox.

Tokens are stored as SHA-256 hashes in <data>/auth/state.json, so the apps
stay connected across restarts. Deleting that file disconnects every app.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

# Redirect host (or a parent domain of it) -> agent name.
KNOWN_APPS = {
    "claude.ai": "claude-web",
    "claude.com": "claude-web",
    "chatgpt.com": "chatgpt",
    "openai.com": "chatgpt",
    "gemini.google.com": "gemini",
    "google.com": "gemini",
    "googleusercontent.com": "gemini",
}

ACCESS_TTL = 60 * 60  # 1 hour
REFRESH_TTL = 90 * 24 * 60 * 60  # 90 days
CODE_TTL = 5 * 60
LOGIN_TTL = 10 * 60
MAX_FAILURES = 5  # wrong passphrases allowed per FAILURE_WINDOW
FAILURE_WINDOW = 15 * 60

PASSPHRASE_FILE = Path("~/.config/digital-memory/passphrase.json").expanduser()


# ---------- passphrase ----------


def _scrypt(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


def set_passphrase(passphrase: str, path: Path = PASSPHRASE_FILE) -> None:
    if len(passphrase) < 12:
        raise ValueError("Use at least 12 characters.")
    salt = secrets.token_bytes(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"salt": salt.hex(), "hash": _scrypt(passphrase, salt).hex()}
    path.write_text(json.dumps(data))
    os.chmod(path, 0o600)


def check_passphrase(passphrase: str, path: Path = PASSPHRASE_FILE) -> bool:
    data = json.loads(path.read_text())
    return hmac.compare_digest(_scrypt(passphrase, bytes.fromhex(data["salt"])).hex(), data["hash"])


# ---------- helpers ----------


def agent_for_redirect(uri: str, extra: dict[str, str] | None = None) -> str | None:
    """The agent name for a redirect URL, or None if the host is not a known app."""
    parsed = urlparse(str(uri))
    host = (parsed.hostname or "").lower()
    apps = {**KNOWN_APPS, **(extra or {})}
    if parsed.scheme != "https" and host not in (extra or {}):
        return None
    for domain, agent in apps.items():
        if host == domain or host.endswith("." + domain):
            return agent
    return None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class MemoryAuthProvider:
    """Implements the MCP SDK's OAuthAuthorizationServerProvider protocol."""

    def __init__(
        self,
        data_dir: Path,
        public_url: str,
        passphrase_file: Path = PASSPHRASE_FILE,
        extra_apps: dict[str, str] | None = None,
    ):
        self.public_url = public_url.rstrip("/")
        self.passphrase_file = passphrase_file
        self.extra_apps = extra_apps or {}
        self.state_path = data_dir / "auth" / "state.json"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path = data_dir / "logs" / "auth.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._state = self._load()
        self._logins: dict[str, dict] = {}  # login id -> pending /authorize request
        self._codes: dict[str, AuthorizationCode] = {}
        self._failures: deque[float] = deque()

    # ---- persistence and logging ----

    def _load(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {"clients": {}, "access": {}, "refresh": {}}

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(self.state_path)

    def log(self, event: str, **fields) -> None:
        record = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields}
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def agent_of(self, client_id: str) -> str | None:
        entry = self._state["clients"].get(client_id)
        return entry["agent"] if entry else None

    # ---- registration ----

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        entry = self._state["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(entry["info"]) if entry else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        agents = {agent_for_redirect(u, self.extra_apps) for u in uris}
        if not uris or None in agents or len(agents) != 1:
            self.log("register_refused", client_name=client_info.client_name, redirect_uris=uris)
            raise RegistrationError(
                "invalid_redirect_uri", "This server only accepts known apps (Claude, ChatGPT, Gemini)."
            )
        agent = agents.pop()
        with self._lock:
            self._state["clients"][client_info.client_id] = {
                "agent": agent,
                "info": client_info.model_dump(mode="json", exclude_none=True),
            }
            self._save()
        self.log("registered", agent=agent, client_name=client_info.client_name, redirect_uris=uris)

    # ---- authorize: send the browser to our login page ----

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        agent = self.agent_of(client.client_id)
        if agent is None:
            raise AuthorizeError("unauthorized_client", "Unknown client.")
        login_id = secrets.token_urlsafe(24)
        self._logins[login_id] = {
            "client_id": client.client_id,
            "agent": agent,
            "params": params,
            "expires": time.time() + LOGIN_TTL,
        }
        return f"{self.public_url}/login?id={login_id}"

    def _too_many_failures(self) -> bool:
        now = time.time()
        while self._failures and self._failures[0] < now - FAILURE_WINDOW:
            self._failures.popleft()
        return len(self._failures) >= MAX_FAILURES

    async def login_page(self, request: Request) -> Response:
        """GET shows the form. POST checks the passphrase and sends the browser back to the app."""
        if request.method == "GET":
            login_id = request.query_params.get("id", "")
            login = self._logins.get(login_id)
            if not login or login["expires"] < time.time():
                return HTMLResponse(_page("This login link has expired. Start again from the app."), 400)
            return HTMLResponse(_login_form(login_id, login["agent"]))

        form = await request.form()
        login_id = str(form.get("id", ""))
        login = self._logins.get(login_id)
        if not login or login["expires"] < time.time():
            return HTMLResponse(_page("This login link has expired. Start again from the app."), 400)
        params: AuthorizationParams = login["params"]

        if form.get("action") == "deny":
            self._logins.pop(login_id, None)
            self.log("login_denied", agent=login["agent"])
            return RedirectResponse(
                construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state), 302
            )
        if self._too_many_failures():
            self.log("login_locked", agent=login["agent"])
            return HTMLResponse(_page("Too many wrong passphrases. Wait 15 minutes."), 429)
        if not check_passphrase(str(form.get("passphrase", "")), self.passphrase_file):
            self._failures.append(time.time())
            self.log("login_failed", agent=login["agent"])
            return HTMLResponse(_login_form(login_id, login["agent"], error="Wrong passphrase."), 401)

        self._logins.pop(login_id, None)
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + CODE_TTL,
            client_id=login["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=login["agent"],
        )
        self.log("login_ok", agent=login["agent"])
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)

    # ---- tokens ----

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        code = self._codes.get(authorization_code)
        if not code or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    def _issue(self, client_id: str, agent: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        common = {"client_id": client_id, "agent": agent, "scopes": scopes, "resource": resource}
        with self._lock:
            self._state["access"][_hash(access)] = {**common, "expires_at": now + ACCESS_TTL}
            self._state["refresh"][_hash(refresh)] = {**common, "expires_at": now + REFRESH_TTL}
            # Drop expired tokens so the file does not grow forever.
            for kind in ("access", "refresh"):
                self._state[kind] = {k: v for k, v in self._state[kind].items() if v["expires_at"] > now}
            self._save()
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes) if scopes else None,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "Code already used or unknown.")
        self.log("token_issued", agent=authorization_code.subject)
        return self._issue(
            client.client_id, authorization_code.subject, authorization_code.scopes, authorization_code.resource
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        entry = self._state["refresh"].get(_hash(refresh_token))
        if not entry or entry["client_id"] != client.client_id or entry["expires_at"] < time.time():
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=entry["client_id"],
            scopes=entry["scopes"],
            expires_at=entry["expires_at"],
            resource=entry["resource"],
            subject=entry["agent"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self._lock:
            # Rotate: the old refresh token stops working.
            if self._state["refresh"].pop(_hash(refresh_token.token), None) is None:
                raise TokenError("invalid_grant", "Refresh token already used or unknown.")
            self._save()
        return self._issue(client.client_id, refresh_token.subject, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        entry = self._state["access"].get(_hash(token))
        if not entry or entry["expires_at"] < time.time():
            return None
        return AccessToken(
            token=token,
            client_id=entry["client_id"],
            scopes=entry["scopes"],
            expires_at=entry["expires_at"],
            resource=entry["resource"],
            subject=entry["agent"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._lock:
            self._state["access"].pop(_hash(token.token), None)
            self._state["refresh"].pop(_hash(token.token), None)
            self._save()


# ---------- pages ----------

APP_NAMES = {"claude-web": "Claude (web)", "chatgpt": "ChatGPT", "gemini": "Gemini"}


def _page(body: str) -> str:
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Digital Memory</title>
<style>
 body{{font-family:-apple-system,system-ui,sans-serif;max-width:26rem;margin:4rem auto;padding:0 1rem;line-height:1.5}}
 input[type=password]{{width:100%;padding:.6rem;font-size:1rem;box-sizing:border-box}}
 button{{padding:.6rem 1rem;font-size:1rem;margin-top:.8rem;margin-right:.5rem}}
 .error{{color:#b00020}}
</style></head><body>{body}</body></html>"""


def _login_form(login_id: str, agent: str, error: str = "") -> str:
    app = html.escape(APP_NAMES.get(agent, agent))
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return _page(f"""<h2>Digital Memory</h2>
<p><b>{app}</b> wants to read your memory and write to its own inbox (agent <code>{html.escape(agent)}</code>).</p>
{err}
<form method="post" action="/login">
 <input type="hidden" name="id" value="{html.escape(login_id)}">
 <label>Passphrase<br><input type="password" name="passphrase" autofocus autocomplete="current-password"></label><br>
 <button name="action" value="allow">Allow</button><button name="action" value="deny">Deny</button>
</form>""")
