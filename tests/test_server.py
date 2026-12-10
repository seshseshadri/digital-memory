"""Talk to the server the way an agent does: through an MCP client."""

import asyncio
import json
import sys

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from digital_memory.server import build_server
from digital_memory.store import Store


def run(coro):
    return asyncio.run(coro)


def payload(result):
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def test_tools_and_instructions(tmp_path):
    async def go():
        async with Client(build_server(Store(tmp_path), "claude-desktop")) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == {"search_memory", "read_memory", "list_memory", "write_inbox",
                             "get_consolidation_batch", "apply_consolidation"}
            # Google's guidance: server instructions describe what the server holds,
            # without tool names or commands.
            assert "personal memory" in c.instructions
            assert not any(n in c.instructions for n in names)
            assert "MUST" not in c.instructions and "READ FIRST" not in c.instructions

    run(go())


def test_save_then_read_back(tmp_path):
    async def go():
        async with Client(build_server(Store(tmp_path), "claude-desktop")) as c:
            saved = payload(await c.call_tool("write_inbox", {"text": "Prefers aisle seats", "topic": "travel/seat"}))
            assert saved["saved"].startswith("inbox/claude-desktop/")
            found = payload(await c.call_tool("search_memory", {"query": "aisle seat"}))["results"][0]
            assert found["text"] == "Prefers aisle seats"
            assert found["agent"] == "claude-desktop"
            again = payload(await c.call_tool("read_memory", {"id": saved["saved"]}))
            assert again["topic"] == "travel/seat"

    run(go())


def test_errors_reach_the_agent(tmp_path):
    async def go():
        async with Client(build_server(Store(tmp_path), "a")) as c:
            r = await c.call_tool("read_memory", {"id": "../../etc/passwd"})
            assert r.is_error and "Not a valid id" in r.content[0].text
            r = await c.call_tool("write_inbox", {"text": "x", "kind": "forget"})
            assert r.is_error

    run(go())


def test_two_agents_share_one_store_over_stdio(tmp_path):
    """Like Claude Desktop and Claude Code: two server processes, one data folder."""

    def params(agent):
        return StdioServerParameters(
            command=sys.executable,
            args=["-m", "digital_memory.server", "--agent", agent, "--data-dir", str(tmp_path)],
        )

    async def go():
        async with Client(params("claude-desktop")) as desktop:
            payload(await desktop.call_tool("write_inbox", {"text": "Training for a 10K race in May"}))
        async with Client(params("claude-code")) as code:
            found = payload(await code.call_tool("search_memory", {"query": "10K"}))["results"][0]
            assert found["agent"] == "claude-desktop"

    run(go())


def test_every_call_is_logged(tmp_path):
    async def go():
        async with Client(build_server(Store(tmp_path), "claude-desktop")) as c:
            await c.call_tool("write_inbox", {"text": "Prefers aisle seats"})
            await c.call_tool("search_memory", {"query": "aisle"})
            await c.call_tool("read_memory", {"id": "../nope"})

    run(go())
    lines = [json.loads(x) for x in (tmp_path / "logs" / "calls.jsonl").read_text().splitlines()]
    assert [x["tool"] for x in lines] == ["write_inbox", "search_memory", "read_memory"]
    assert all(x["agent"] == "claude-desktop" for x in lines)
    assert lines[0]["outcome"].startswith("saved inbox/claude-desktop/")
    assert lines[1]["outcome"].startswith("1 results")
    assert lines[2]["outcome"].startswith("refused")


def test_client_info_is_recorded(tmp_path):
    async def go():
        async with Client(build_server(Store(tmp_path), "claude-desktop")) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            # ctx is filled in by the server; agents must not see it as an input.
            assert "ctx" not in tools["write_inbox"].input_schema["properties"]
            saved = payload(await c.call_tool("write_inbox", {"text": "Prefers aisle seats"}))
            entry = payload(await c.call_tool("read_memory", {"id": saved["saved"]}))
            assert entry["client"]["info"]["name"] == "mcp"  # the test client's name
            assert entry["client"]["protocol"]

    run(go())
    line = json.loads((tmp_path / "logs" / "calls.jsonl").read_text().splitlines()[0])
    assert line["client"]["info"]["name"] == "mcp"
    assert "capabilities" in line["client"]


def test_lists_come_back_as_one_content_block(tmp_path):
    """Gemini read only the last block when a list went out as one block per item."""

    async def go():
        async with Client(build_server(Store(tmp_path), "claude-desktop")) as c:
            for text in ("Prefers aisle seats", "Prefers premium economy", "Likes window views"):
                await c.call_tool("write_inbox", {"text": text})
            found = await c.call_tool("search_memory", {"query": "prefers"})
            listed = await c.call_tool("list_memory", {"type": "all"})
            return found, listed

    found, listed = run(go())
    assert len(found.content) == 1 and payload(found)["count"] == 2
    assert len(listed.content) == 1 and len(payload(listed)["items"]) == 3
