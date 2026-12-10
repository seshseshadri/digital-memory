"""Consolidation: Claude decides, code checks and applies, the user can look back and undo."""

import asyncio
import json
import subprocess

import pytest
from mcp.client import Client

from digital_memory.cli import show_log, status
from digital_memory.consolidate import Consolidator, run_log, undo
from digital_memory.oauth import MemoryAuthProvider
from digital_memory.server import build_server
from digital_memory.store import Store, StoreError, render


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


def add_fact(store, name, topic, text, kind="preference"):
    folder = {"preference": "memory/preferences", "activity": "memory/activities"}[kind]
    meta = {"type": kind, "topic": topic, "status": "active", "created": "2026-12-01", "updated": "2026-12-01"}
    (store.root / folder / f"{name}.md").write_text(render(meta, text))
    return f"{folder}/{name}"


def git(store, *args):
    return subprocess.run(["git", "-C", str(store.root), *args], capture_output=True, text=True).stdout


def real_inbox(store):
    """The three cases from the real inbox on 2026-12-05."""
    e = {}
    e["veg"] = store.write_inbox("chatgpt", "Is pescatarian.", topic="food/diet").id
    e["plant-based"] = store.write_inbox("gemini", "Is pescatarian and exploring a plant-based diet.", kind="update", topic="food/diet").id
    e["cr1"] = store.write_inbox("gemini", "Planning a trip to Iceland in 2027", topic="travel/plans").id
    e["cr2"] = store.write_inbox("gemini", "Plans to visit Iceland in 2027", topic="travel/plans").id
    e["pe1"] = store.write_inbox("chatgpt", "Prefers premium economy on flights longer than six hours.", topic="travel/flight cabin").id
    e["pe2"] = store.write_inbox("claude-web", "Prefers premium economy on flights longer than 6 hours", topic="travel/cabin").id
    return e


def test_full_run_over_mcp(store):
    """Claude Desktop: batch -> apply. Memory changes at once, with who, when and why."""
    e = real_inbox(store)

    async def claude():
        async with Client(build_server(store, "claude-desktop")) as c:
            batch = json.loads((await c.call_tool("get_consolidation_batch", {})).content[0].text)
            assert {x["id"] for x in batch["pending"]} == set(e.values())
            assert "conflict" in batch["how_to_apply"]
            items = [
                {"op": "add", "type": "preference", "topic": "food/diet", "text": "Is pescatarian; exploring a plant-based diet",
                 "sources": [e["veg"], e["plant-based"]], "reason": "The later entry adds to the earlier one."},
                {"op": "add", "type": "activity", "topic": "Travel/Trips", "text": "Planning a trip to Iceland in 2027",
                 "sources": [e["cr1"], e["cr2"]], "reason": "Two saves of the same plan."},
                {"op": "add", "type": "preference", "topic": "travel/flight cabin",
                 "text": "Prefers premium economy on flights longer than six hours",
                 "sources": [e["pe1"], e["pe2"]], "reason": "ChatGPT and Claude saved the same preference."},
            ]
            r = await c.call_tool("apply_consolidation", {"items": items})
            result = json.loads(r.content[0].text)
            found = json.loads((await c.call_tool("search_memory", {"query": "premium economy"})).content[0].text)["results"][0]
            full = json.loads((await c.call_tool("read_memory", {"id": found["id"]})).content[0].text)
            return result, found, full

    result, found, full = asyncio.run(claude())
    assert len(result["changes"]) == 3 and not result["refused"] and "still_pending" not in result
    cons = Consolidator(store)
    assert cons.pending() == [] and store.items("inbox") == []
    # Search: the fact, short form, with who saved it.
    assert found["source"] == "memory" and found["saved_by"] == ["chatgpt", "claude-web"]
    assert "changes" not in found and "sources" not in found
    # Read: the full history, with the original texts and the reason.
    assert [s["text"] for s in full["sources"]] == ["Prefers premium economy on flights longer than six hours.",
                                                    "Prefers premium economy on flights longer than 6 hours"]
    assert full["changes"][0]["reason"] == "ChatGPT and Claude saved the same preference."
    # One commit for the run (after one for the inbox entries), listing every change.
    subjects = git(store, "log", "--format=%s").splitlines()
    assert subjects[0].startswith("Consolidation ") and subjects[0].endswith(": 3 changes")
    assert "Iceland" in git(store, "log", "-1", "--format=%b")
    tracked = git(store, "ls-files")
    assert "auth/" not in tracked and "logs/" not in tracked
    assert "&id" not in (store.root / f"{found['id']}.md").read_text()


def test_merge_replace_and_dispute(store):
    seat = add_fact(store, "travel-seat-0001", "travel/seat", "Prefers aisle seats")
    milk = add_fact(store, "food-milk-0001", "food/milk", "Drinks dairy milk")
    hotel = add_fact(store, "travel-hotel-0001", "travel/hotel", "Prefers boutique hotels")
    a = store.write_inbox("chatgpt", "Likes an aisle seat", topic="travel/seat").id
    b = store.write_inbox("gemini", "Switched to oat milk", kind="update", topic="food/milk").id
    c = store.write_inbox("claude-web", "Prefers big chain hotels for points", topic="travel/hotel").id
    cons = Consolidator(store)
    assert {f["id"] for f in cons.batch()["related_facts"]} == {seat, milk, hotel}
    r = cons.apply([
        {"op": "merge", "target": seat, "sources": [a], "reason": "Same preference."},
        {"op": "replace", "target": milk, "text": "Drinks oat milk", "sources": [b], "reason": "User switched."},
        {"op": "conflict", "target": hotel, "text": "Prefers big chain hotels for points",
         "other": "Prefers boutique hotels", "sources": [c], "reason": "Boutique vs chain hotels."},
    ], by="claude-desktop")
    assert len(r["changes"]) == 3
    assert store.read(seat).body == "Prefers aisle seats"
    assert store.read(seat).meta["sources"][0]["agent"] == "chatgpt"
    assert store.read(milk).body == "Drinks oat milk"
    assert store.read(milk).meta["changes"][0]["before"] == "Drinks dairy milk"
    disputed = store.read(hotel)
    assert disputed.body == "Prefers big chain hotels for points"
    assert disputed.meta["disputed"]["other"] == "Prefers boutique hotels"
    # Agents see the dispute in search, with a note that the user can settle it.
    hit = store.search("hotels")[0].to_dict()
    assert hit["disputed"]["other"] == "Prefers boutique hotels" and "user" in hit["disputed"]["note"]
    out = []
    status(cons, out=out.append)
    assert any("Disputed (1)" in line for line in out)

    # The user answers in a chat; the agent saves it; the next run settles the dispute.
    d = store.write_inbox("claude-desktop", "Prefers boutique hotels, except on work trips", kind="update",
                          topic="travel/hotel").id
    batch = cons.batch()
    assert any(f.get("disputed") for f in batch["related_facts"])
    r = cons.apply([{"op": "replace", "target": hotel, "text": "Prefers boutique hotels, except on work trips",
                     "sources": [d], "reason": "The user settled the dispute."}], by="claude-desktop")
    assert r["changes"][0].endswith("(dispute settled)")
    assert "disputed" not in store.read(hotel).meta


def test_dispute_between_two_new_entries(store):
    a = store.write_inbox("chatgpt", "Is pescatarian", topic="food/diet").id
    b = store.write_inbox("gemini", "Eats red meat", topic="food/diet").id
    r = Consolidator(store).apply([
        {"op": "conflict", "type": "preference", "topic": "food/diet", "text": "Eats red meat",
         "other": "Is pescatarian", "sources": [a, b], "reason": "Pescatarian vs eats red meat."},
    ], by="claude-desktop")
    fact = store.read(r["changes"][0].split()[1].rstrip(":"))
    assert fact.body == "Eats red meat" and fact.meta["disputed"]["other"] == "Is pescatarian"


def test_bad_items_are_refused_and_stay_in_inbox(store):
    a = store.write_inbox("chatgpt", "Is pescatarian.").id
    b = store.write_inbox("gemini", "Likes cycling").id
    r = Consolidator(store).apply([
        {"op": "add", "type": "preference", "topic": "food/diet", "text": "Is pescatarian", "sources": [a], "reason": "ok"},
        {"op": "add", "type": "preference", "topic": "food", "text": "x", "sources": [a], "reason": "used twice"},
        {"op": "merge", "target": "memory/preferences/nope", "sources": [b], "reason": "no such fact"},
        {"op": "add", "type": "wish", "topic": "x", "text": "x", "sources": [b], "reason": "bad type"},
        {"op": "add", "type": "preference", "topic": "x", "text": "x", "sources": ["inbox/x/../../etc"], "reason": "bad id"},
        {"op": "delete", "sources": [b], "reason": "not an op"},
        {"op": "ignore", "sources": [b]},
        {"op": "conflict", "type": "preference", "topic": "x", "text": "x", "sources": [b], "reason": "no other"},
    ], by="claude-desktop")
    assert len(r["changes"]) == 1
    assert [x["item"] for x in r["refused"]] == [2, 3, 4, 5, 6, 7, 8]
    assert r["still_pending"] == [b]
    assert [i.id for i in store.items("inbox")] == [b]


def test_ignore_hides_the_entry(store):
    a = store.write_inbox("gemini", "Said hello").id
    r = Consolidator(store).apply([{"op": "ignore", "sources": [a], "reason": "Small talk."}], by="claude-desktop")
    assert r["changes"] == ["Ignored 1 inbox entry: Small talk."]
    assert store.items("inbox") == [] and store.read(a).body == "Said hello"


def test_log_hand_edit_and_undo(store):
    e = real_inbox(store)
    cons = Consolidator(store)
    cons.apply([{"op": "add", "type": "activity", "topic": "travel/trips", "text": "Planning a trip to Iceland in 2027",
                 "sources": [e["cr1"], e["cr2"]], "reason": "Same plan twice."}], by="claude-desktop")
    first = run_log(store.root)[0]
    assert first["message"].startswith("Consolidation ")
    trip = cons.facts()[0]
    cons.apply([{"op": "add", "type": "preference", "topic": "food/diet", "text": "Is pescatarian",
                 "sources": [e["veg"]], "reason": "Diet."}], by="claude-desktop")
    second = run_log(store.root)[0]
    diet = [f for f in cons.facts() if f.id != trip.id][0]

    # A hand edit is committed apart from the next run's changes, and blocks undoing what it touched.
    path = store.root / f"{diet.id}.md"
    path.write_text(path.read_text().replace("Is pescatarian", "Is pescatarian, eats eggs"))
    cons.apply([{"op": "ignore", "sources": [e["plant-based"]], "reason": "Test."}], by="claude-desktop")
    assert [x["message"].splitlines()[0] for x in run_log(store.root)][1] == "Inbox entries and hand edits before consolidation"
    with pytest.raises(StoreError, match="changed again later"):
        undo(store.root, second["commit"])
    assert path.exists()

    # Undo the first run, although later runs added to the ledger: the fact goes,
    # its entries stay handled (not offered again), the other facts stay.
    assert undo(store.root, first["commit"]).startswith("Undone: Consolidation")
    assert not (store.root / f"{trip.id}.md").exists() and path.exists()
    pending = {i.id for i in cons.pending()}
    assert e["cr1"] not in pending and e["cr2"] not in pending and e["pe1"] in pending
    with pytest.raises(StoreError):
        undo(store.root, "nope")
    # Undoing a hand-edit commit leaves the agents' inbox entries alone.
    store.write_inbox("gemini", "Likes hiking")
    path.write_text(path.read_text().replace("eats eggs", "eats eggs and cheese"))
    cons.apply([{"op": "ignore", "sources": [e["pe1"]], "reason": "Test."}], by="claude-desktop")
    hand = run_log(store.root)[1]
    undo(store.root, hand["commit"])
    assert "eats eggs and cheese" not in path.read_text() and "eats eggs" in path.read_text()
    assert any(i.body == "Likes hiking" for i in cons.pending())
    out = []
    show_log(store.root, 3, out=out.append)
    assert out[0].split()[3] == "Undo:" and "hand edits" in out[0]


def test_remote_apps_cannot_consolidate(store, tmp_path):
    auth = MemoryAuthProvider(store.root, "https://example.test", passphrase_file=tmp_path / "p.json")

    async def go():
        return {t.name for t in await build_server(store, auth=auth).list_tools()}

    assert asyncio.run(go()) == {"search_memory", "read_memory", "list_memory", "write_inbox"}
