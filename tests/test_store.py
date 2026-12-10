import pytest

from digital_memory.store import Store, StoreError, render


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


def add_fact(store, kind, name, topic, text, updated="2026-12-01"):
    folder = {"preference": "memory/preferences", "activity": "memory/activities"}[kind]
    meta = {"type": kind, "topic": topic, "status": "active", "created": updated, "updated": updated}
    (store.root / folder / f"{name}.md").write_text(render(meta, text))


def test_write_then_read_inbox(store):
    item = store.write_inbox("claude-desktop", "Prefers aisle seats on long flights", topic="travel/seat")
    assert item.id.startswith("inbox/claude-desktop/")
    again = store.read(item.id)
    assert again.body == "Prefers aisle seats on long flights"
    assert again.meta["agent"] == "claude-desktop"
    assert again.meta["kind"] == "new"
    assert again.meta["topic"] == "travel/seat"
    assert "created" in again.meta


def test_inbox_entries_never_overwrite(store):
    ids = {store.write_inbox("a", f"fact {i}").id for i in range(20)}
    assert len(ids) == 20


def test_write_rejects_bad_input(store):
    with pytest.raises(StoreError):
        store.write_inbox("claude-desktop", "   ")
    with pytest.raises(StoreError):
        store.write_inbox("claude-desktop", "x", kind="forget")
    with pytest.raises(StoreError):
        store.write_inbox("../other", "x")
    with pytest.raises(StoreError):
        store.write_inbox("a", "x" * 5000)


def test_read_refuses_paths_outside_store(store):
    with pytest.raises(StoreError):
        store.read("../../etc/passwd")
    with pytest.raises(StoreError):
        store.read("memory/preferences/missing")


def test_search_finds_memory_and_inbox_memory_first(store):
    add_fact(store, "preference", "seat", "travel/seat", "Prefers aisle seats")
    store.write_inbox("chatgpt", "Wants an aisle seat on the Lisbon flight")
    store.write_inbox("chatgpt", "Likes green tea")
    results = store.search("aisle seat")
    assert [r.is_inbox for r in results] == [False, True]
    assert results[0].to_dict()["source"] == "memory"
    assert results[1].to_dict()["source"] == "inbox (not merged yet)"


def test_search_matches_topic(store):
    add_fact(store, "activity", "portugal", "travel/portugal-trip", "Planning a trip in April")
    assert [r.id for r in store.search("portugal")] == ["memory/activities/portugal"]


def test_list_by_type(store):
    add_fact(store, "preference", "seat", "travel/seat", "Prefers aisle seats")
    add_fact(store, "activity", "portugal", "travel/portugal-trip", "Planning a trip in April")
    store.write_inbox("a", "something")
    assert [i.id for i in store.items("preference")] == ["memory/preferences/seat"]
    assert len(store.items("inbox")) == 1
    assert len(store.items("all")) == 3
    with pytest.raises(StoreError):
        store.items("secrets")


def test_to_dict_gives_strings_for_dates(store):
    item = store.write_inbox("a", "something")
    assert isinstance(item.to_dict()["created"], str)
