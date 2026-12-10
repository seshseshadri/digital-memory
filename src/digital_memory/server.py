"""The MCP server. Agents read memory and write to their own inbox.

Two ways to run it:
    dm-server --agent claude-desktop          local, over stdio, one process per client
    dm-server http --public-url https://...   remote, over HTTP with OAuth (see oauth.py)

Locally the agent name is fixed when the server starts. Remotely it comes
from the OAuth token. Either way, no tool takes an agent name, so an agent
cannot write to another agent's inbox.
"""

from __future__ import annotations

import argparse
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from typing import Literal

import mcp_types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .consolidate import Consolidator
from .oauth import MemoryAuthProvider
from .store import AGENT_NAME, Store, StoreError

DEFAULT_DATA_DIR = "~/digital-memory-data"

# Sent to the agent when it connects; clients add it to the model's system prompt.
# Written to Google's Connected Apps guidance: a short, high-level hint about what
# the server holds and when it helps. No tool names, no commands, no CAPITALS.
# (Claude and ChatGPT are pushed by the user's own instructions in each app.)
INSTRUCTIONS = """\
Act as the user's personal memory, shared by all their AI assistants (Claude, ChatGPT, Gemini). \
It holds what the user has told any of them about themselves: food and diet, fitness and sports, \
gear and favorite brands, travel and trips, shopping, work, health habits, schedule, and current plans. \
It is the place to look before personalized advice or recommendations, and the place to record lasting \
preferences, habits and plans the user mentions, even in passing. New entries wait in an inbox until they are \
merged into memory; entries marked "inbox (not merged yet)" are likely true but not yet checked against the rest. \
A fact marked "disputed" holds two statements that disagree; when the difference matters for a request, \
the user can settle it in the conversation, and the answer belongs in memory as an update. \
Access covers only this user's own memory, and each assistant writes only to its own inbox.
"""


def client_details(ctx: Context | None) -> dict:
    """Everything the connecting app told us about itself, as plain JSON.

    - info: the app's name, version and title from the MCP handshake. The app
      sets these, not the model, so a model cannot fake them on a local server.
    - protocol: the MCP protocol version.
    - capabilities: what the app supports (sampling, roots, elicitation, ...).
    - request_meta: the "_meta" block the app sent with this one request.
    """
    if ctx is None:
        return {}
    details: dict = {}
    try:
        session = ctx.session
        params = session.client_params
        if params is not None:
            details["info"] = params.client_info.model_dump(mode="json", exclude_none=True)
        details["protocol"] = session.protocol_version
        caps = session.client_capabilities
        if caps is not None:
            details["capabilities"] = caps.model_dump(mode="json", exclude_none=True)
        meta = ctx.request_context.meta
        if meta:
            details["request_meta"] = meta if isinstance(meta, dict) else meta.model_dump(mode="json", exclude_none=True)
    except Exception as exc:  # never fail a tool call because of logging
        details["error"] = f"{type(exc).__name__}: {exc}"
    return details


class CallLog:
    """One line per tool call in <data>/logs/calls.jsonl: who called what, and the outcome.

    The adoption test needs this: Claude Desktop's own log does not show tool calls.
    """

    def __init__(self, store: Store, agent: str | None):
        self.agent = agent  # None on the remote server: the token decides
        self.path = store.root / "logs" / "calls.jsonl"
        self.path.parent.mkdir(exist_ok=True)

    @contextmanager
    def call(self, tool: str, ctx: Context | None = None, **args):
        """Log the call, and turn a store refusal into an error the agent can read."""
        token = get_access_token()
        record = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "agent": self.agent or (token.subject if token else None),
            "tool": tool,
            "args": args,
            "client": client_details(ctx),
        }
        try:
            if not record["agent"]:
                raise StoreError("Not signed in.")
            yield record
            record.setdefault("outcome", "ok")
        except StoreError as exc:
            record["outcome"] = f"refused: {exc}"
            raise ToolError(str(exc)) from exc
        except Exception as exc:
            record["outcome"] = f"crashed: {type(exc).__name__}"
            raise
        finally:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")


READ_ONLY = mcp_types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = mcp_types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def build_server(store: Store, agent: str | None = None, auth: MemoryAuthProvider | None = None) -> MCPServer:
    """agent: fixed agent name (local). auth: OAuth provider (remote); then the token names the agent."""
    if (agent is None) == (auth is None):
        raise ValueError("Give either a fixed agent name or an auth provider.")
    if agent is not None and not AGENT_NAME.match(agent):
        raise SystemExit(f"Bad agent name {agent!r}: use lowercase letters, digits and dashes.")
    auth_settings = None
    if auth is not None:
        auth_settings = AuthSettings(
            issuer_url=auth.public_url,
            resource_server_url=f"{auth.public_url}/mcp",
            validate_token_resource=False,  # our tokens are only valid on this server anyway
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
    mcp = MCPServer(
        name="digital-memory",
        # Apps like Gemini decide per prompt which connected apps to use, and
        # may only look at the app's name and description. Make them say when.
        title="Digital Memory",
        description=(
            "The user's preferences, habits and plans, shared across their AI assistants: "
            "food and diet, fitness and sports, gear and brands, travel, shopping, work and schedule."
        ),
        instructions=INSTRUCTIONS,
        auth_server_provider=auth,
        auth=auth_settings,
    )
    if auth is not None:
        mcp.custom_route("/login", methods=["GET", "POST"])(auth.login_page)
    log = CallLog(store, agent)

    @mcp.tool(annotations=READ_ONLY)
    def search_memory(query: str, ctx: Context) -> dict:
        """Finds what the user has said about their preferences, habits and plans, so that advice fits them.

        Useful for any personal request: travel and packing, food and restaurants,
        shopping and brands, gifts, fitness and sports, health habits, work, schedule.
        Takes a few plain keywords, for example "cycling helmet brand" or "road trip driving".
        Returns up to 10 items, best match first. Each item has the text, a topic,
        the assistants that saved it, and whether it is merged into memory yet.
        """
        with log.call("search_memory", ctx, query=query) as rec:
            found = [item.to_dict() for item in store.search(query)]
            rec["outcome"] = f"{len(found)} results: " + ", ".join(i["id"] for i in found)
            # One object, not a bare list: a list goes out as one content block per
            # item, and Gemini read only the last block (2026-12-06).
            return {"count": len(found), "results": found}

    @mcp.tool(annotations=READ_ONLY)
    def read_memory(id: str, ctx: Context) -> dict:
        """Returns one memory item by its id, as given in a search or list result,
        with its full history: who saved it, when, and why it changed."""
        with log.call("read_memory", ctx, id=id):
            return store.read(id).to_dict(full=True)

    @mcp.tool(annotations=READ_ONLY)
    def list_memory(ctx: Context, type: Literal["preference", "activity", "inbox", "all"] = "all") -> dict:
        """Lists memory items of one type, newest first.

        Type "inbox" lists entries that assistants saved and that are not merged into memory yet.
        """
        with log.call("list_memory", ctx, type=type) as rec:
            found = [item.to_dict() for item in store.items(type)]
            rec["outcome"] = f"{len(found)} items"
            return {"count": len(found), "items": found}

    @mcp.tool(annotations=WRITE)
    def write_inbox(
        text: str, ctx: Context, kind: Literal["new", "update"] = "new", topic: str | None = None
    ) -> dict:
        """Saves one lasting fact about the user, so all their assistants know it.

        Useful whenever the user mentions a preference ("prefers Brand A cycling helmets
        over Brand B"), a habit, or a current plan ("driving to Denver next week"), even
        in passing. The fact goes to an inbox and is merged into memory later;
        this does not change memory directly. Only lasting facts about the user belong here: not passwords,
        ID or card numbers, or small talk.
        - text: one fact in plain words, third person, e.g. "Prefers aisle seats on long flights".
        - kind: "update" when it replaces something the user said before ("switched to oat milk"), otherwise "new".
        - topic: optional short path such as "travel/seat" or "food/milk".
        """
        with log.call("write_inbox", ctx, text=text, kind=kind, topic=topic) as rec:
            client = {k: v for k, v in rec["client"].items() if k in ("info", "protocol")}
            item = store.write_inbox(rec["agent"], text, kind=kind, topic=topic, client=client)
            rec["outcome"] = f"saved {item.id}"
        return {"saved": item.id, "note": "Saved to the inbox. It is merged into memory at the next consolidation."}

    if agent is not None:
        # Consolidation tools exist only on the local server (Claude Desktop, Claude Code).
        # Remote apps cannot propose changes to main memory.
        add_consolidation_tools(mcp, store, log)
    return mcp


def add_consolidation_tools(mcp: MCPServer, store: Store, log: CallLog) -> None:
    cons = Consolidator(store)

    @mcp.tool(annotations=READ_ONLY)
    def get_consolidation_batch(ctx: Context) -> dict:
        """Starts consolidation of the Digital Memory inbox: the facts that Claude, ChatGPT
        and Gemini saved about the user and that are not merged into memory yet.

        Useful when the user asks to consolidate, tidy or process their Digital Memory
        inbox. This is not Claude's own memory folder. Returns the waiting entries,
        the facts in memory that may relate to them, and how to decide what to do with each.
        """
        with log.call("get_consolidation_batch", ctx) as rec:
            batch = cons.batch()
            rec["outcome"] = f"{len(batch['pending'])} pending, {len(batch['related_facts'])} related facts"
            return batch

    @mcp.tool(annotations=WRITE)
    def apply_consolidation(items: list[dict], ctx: Context) -> dict:
        """Applies what to do with the entries from get_consolidation_batch.

        items: one object per operation, as described in the batch's how_to_apply.
        Code checks each item and applies the valid ones at once; the user can undo
        any run later. Items that fail the checks come back under "refused", with the
        reason, and their entries stay in the inbox.
        """
        with log.call("apply_consolidation", ctx, items=items) as rec:
            result = cons.apply(items, by=rec["agent"])
            rec["outcome"] = f"{len(result['changes'])} applied, {len(result['refused'])} refused"
            return result


def _data_dir_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("DM_DATA_DIR", DEFAULT_DATA_DIR),
        help=f"folder that holds the memory files (default: {DEFAULT_DATA_DIR})",
    )


def run_http(args: argparse.Namespace) -> None:
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    from .oauth import PASSPHRASE_FILE

    if not PASSPHRASE_FILE.exists():
        raise SystemExit("Set a passphrase first: dm-server set-passphrase")
    public = args.public_url.rstrip("/")
    host = urlparse(public).netloc
    store = Store(Path(args.data_dir))
    auth = MemoryAuthProvider(store.root, public)
    app = build_server(store, auth=auth).streamable_http_app(
        host="127.0.0.1",
        # No server-side sessions: a restart then does not break the apps'
        # open connections (Gemini did not recover from a lost session).
        stateless_http=True,
        # Accept requests that came in through the tunnel's public name.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[public, "http://127.0.0.1:*", "http://localhost:*"],
        ),
    )
    print(f"Digital memory: MCP at {public}/mcp, listening on 127.0.0.1:{args.port}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=True, forwarded_allow_ips="127.0.0.1")


def main(argv: list[str] | None = None) -> None:
    import sys

    argv = sys.argv[1:] if argv is None else argv
    command = argv[0] if argv and argv[0] in ("http", "set-passphrase") else "stdio"
    if command == "set-passphrase":
        from getpass import getpass

        from .oauth import PASSPHRASE_FILE, set_passphrase

        first = getpass("New passphrase (12+ characters): ")
        if first != getpass("Again: "):
            raise SystemExit("They do not match. Nothing changed.")
        set_passphrase(first)
        print(f"Saved a hash of it to {PASSPHRASE_FILE}")
        return
    if command == "http":
        parser = argparse.ArgumentParser(prog="dm-server http", description="Remote server over HTTP with OAuth.")
        parser.add_argument("--public-url", required=True, help="the tunnel's https URL, without /mcp")
        parser.add_argument("--port", type=int, default=8765)
        _data_dir_arg(parser)
        run_http(parser.parse_args(argv[1:]))
        return
    parser = argparse.ArgumentParser(prog="dm-server", description="Local server over stdio.")
    parser.add_argument("--agent", required=True, help="name of the client, e.g. claude-desktop")
    _data_dir_arg(parser)
    args = parser.parse_args(argv)
    build_server(Store(Path(args.data_dir)), args.agent).run("stdio")


if __name__ == "__main__":
    main()
