"""Consolidation: turn inbox entries into main memory, without an approval step.

Who does what:
    code (here)   collects the batch, checks every item, applies it, commits to git
    Claude        reads the batch and decides what to do with each entry
    the user      reads the summary when they want to; edits or undoes (dm log, dm undo)

Claude only decides; plain code does all writing. Nothing waits for the user.
Every fact keeps who said it, when, and why it changed. Every run is one git
commit in the data folder, so any run can be undone.

Disagreements are not sent to the user for review. The newest statement becomes
the fact, the other one is kept beside it, and the fact is marked "disputed".
Agents see both, and ask the user in a chat when it matters. The answer comes
back through an inbox as an update, and the next run clears the dispute.

Files in the data folder:
    consolidation/runs/<name>.yaml   what each run did, item by item
    consolidation/ledger.jsonl       one line per inbox entry that has been handled
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
from datetime import datetime
from pathlib import Path

import yaml

from .store import FACT_FOLDERS, LEDGER, MAX_TEXT_CHARS, Item, Store, StoreError, _now, render

BATCH_LIMIT = 50
OPS = ("add", "merge", "replace", "conflict", "ignore")

# Returned with every batch, so "consolidate my Digital Memory inbox" in a chat is enough.
GUIDE = """\
Each pending entry is something an assistant saved about the user. Decide what to do
with every entry and send the items to apply_consolidation. Each entry belongs to
exactly one item. The changes are applied at once (the user can undo them later),
so be careful and specific.

Operations:
- add: a new fact for main memory. Fields: type ("preference" for tastes and habits,
  "activity" for plans, trips, projects), topic (short path like "travel/seat"),
  text (one fact, third person, plain words), sources (the entry ids).
  Several pending entries that say the same thing become one add with all their ids.
- merge: the entry says the same as an existing fact. Fields: target (the fact id),
  sources. The fact's text stays; the entry is recorded as another source.
  If the fact was disputed, a merge confirms its current text and ends the dispute.
- replace: the entry is newer and changes an existing fact ("switched to oat milk",
  kind "update", or the user's answer to a dispute). Fields: target, text (the full
  new fact), sources. Ends any dispute on that fact.
- conflict: two statements disagree and nothing says which is right. Fields: text
  (the newest statement, which becomes the fact), other (the statement it disagrees
  with), sources, reason, and target if the other statement is an existing fact
  (otherwise also type and topic). The fact is marked disputed; assistants will ask
  the user when it matters. A change over time ("used to X, now Y") is a replace,
  not a conflict.
- ignore: not a lasting fact about the user (small talk, a one-off detail, a secret).
  Fields: sources, reason.
Every item has a reason: one short sentence the user may read later.
Dates matter: an entry saying "next week" was written on its "created" date;
write the actual month and year into the fact text.
"""

TOPIC = re.compile(r"^[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)*$")


def clean_topic(topic: str) -> str:
    """'Travel/Flight cabin' -> 'travel/flight-cabin'."""
    parts = [re.sub(r"[^a-z0-9]+", "-", p.strip().lower()).strip("-") for p in str(topic).split("/")]
    return "/".join(p for p in parts if p)


class Consolidator:
    def __init__(self, store: Store):
        self.store = store
        self.root = store.root
        self.runs = self.root / "consolidation" / "runs"
        self.ledger_path = self.root / LEDGER

    # ---- state ----

    def pending(self) -> list[Item]:
        """Inbox entries not yet handled, oldest first (the store hides handled ones)."""
        entries = self.store.items("inbox")
        entries.sort(key=lambda it: str(it.meta.get("created", "")))
        return entries

    def facts(self) -> list[Item]:
        return [it for kind in FACT_FOLDERS for it in self.store.items(kind) if it.meta.get("status", "active") == "active"]

    # ---- step 1: the batch for Claude ----

    def batch(self) -> dict:
        all_pending = self.pending()
        entries = all_pending[:BATCH_LIMIT]
        facts = self.facts()
        related: dict[str, dict] = {}
        for entry in entries:
            top = clean_topic(entry.meta.get("topic", "")).split("/")[0]
            words = {w for w in re.findall(r"\w+", entry.body.lower()) if len(w) > 3}
            for fact in facts:
                same_area = top and clean_topic(fact.meta.get("topic", "")).split("/")[0] == top
                overlap = len(words & set(re.findall(r"\w+", fact.body.lower())))
                if same_area or overlap >= 2 or fact.meta.get("disputed"):
                    related[fact.id] = _fact_view(fact)
        return {
            "pending": [_entry_view(e) for e in entries],
            "more_pending": len(all_pending) - len(entries),
            "related_facts": list(related.values()),
            "how_to_apply": GUIDE,
        }

    # ---- step 2: Claude's items, checked and applied by code ----

    def apply(self, items: list[dict], by: str) -> dict:
        """Check each item, apply the valid ones, record the run, commit once."""
        commit(self.root, "Inbox entries and hand edits before consolidation")  # keep the run's commit clean
        pending = {e.id: e for e in self.pending()}
        facts = {f.id for f in self.facts()}
        used: set[str] = set()
        name = f"{_now().strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"
        done, refused = [], []
        for n, raw in enumerate(items, 1):
            try:
                item = _check_item(raw, pending, facts, used)
                fact_id, line = self._apply(item, name)
            except StoreError as exc:
                refused.append({"item": n, "why": str(exc)})
                continue
            used.update(item["sources"])
            item.update(fact=fact_id, result=line)
            done.append(item)
            self._ledger(item, name)
        summary = [d["result"] for d in done]
        result = {"run": name, "changes": summary, "refused": refused}
        left = [e for e in pending if e not in used]
        if left:
            result["still_pending"] = left
        if done:
            self.runs.mkdir(parents=True, exist_ok=True)
            doc = {"time": _now().isoformat(), "by": by, "items": done, "refused": refused}
            (self.runs / f"{name}.yaml").write_text(_dump(doc), encoding="utf-8")
            disputed = sum(1 for d in done if d["op"] == "conflict")
            head = f"Consolidation {name}: {len(done)} changes" + (f", {disputed} disputed" if disputed else "")
            commit(self.root, head + "\n\n" + "\n".join(f"- {s}" for s in summary))
        return result

    def _ledger(self, item: dict, run: str) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        now = _now().isoformat()
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            for s in item["sources"]:
                f.write(json.dumps({"inbox_id": s, "op": item["op"], "fact": item.get("fact"),
                                    "run": run, "time": now}) + "\n")

    def _apply(self, item: dict, run: str) -> tuple[str | None, str]:
        op = item["op"]
        sources = [_source_ref(self.store.read(s)) for s in item["sources"]]
        now = _now()
        change = {"time": now, "op": op, "reason": item["reason"], "run": run}
        if op == "ignore":
            n = len(sources)
            return None, f"Ignored {n} inbox entr{'y' if n == 1 else 'ies'}: {item['reason']}"

        if op in ("add", "conflict") and not item.get("target"):
            folder = FACT_FOLDERS[item["type"]]
            name = f"{item['topic'].replace('/', '-')}-{secrets.token_hex(2)}"
            meta = {
                "type": item["type"],
                "topic": item["topic"],
                "status": "active",
                "created": min(s["created"] for s in sources),
                "updated": now,
                "sources": sources,
                "changes": [change],
            }
            if op == "conflict":
                meta["disputed"] = {"other": item["other"], "since": now, "reason": item["reason"]}
            with open(self.root / folder / f"{name}.md", "x", encoding="utf-8") as f:
                f.write(render(meta, item["text"]))
            fact_id = f"{folder}/{name}"
            if op == "conflict":
                return fact_id, f"Disputed {fact_id}: \"{item['text']}\" vs \"{item['other']}\""
            return fact_id, f"Added {fact_id}: {item['text']}"

        fact = self.store.read(item["target"])
        meta = dict(fact.meta)
        meta["sources"] = list(meta.get("sources") or []) + sources
        meta["changes"] = list(meta.get("changes") or []) + [change]
        meta["updated"] = now
        was_disputed = meta.pop("disputed", None)
        if op == "merge":
            body = fact.body
            line = f"Merged into {fact.id}: {len(sources)} more source(s)"
        elif op == "replace":
            change["before"] = fact.body
            body = item["text"]
            line = f"Replaced {fact.id}: \"{fact.body}\" -> \"{body}\""
        else:  # conflict with an existing fact: the newer statement becomes the fact
            change["before"] = fact.body
            body = item["text"]
            meta["disputed"] = {"other": item["other"], "since": now, "reason": item["reason"]}
            line = f"Disputed {fact.id}: \"{body}\" vs \"{item['other']}\""
            was_disputed = None
        if was_disputed:
            line += " (dispute settled)"
        (self.root / f"{fact.id}.md").write_text(render(meta, body), encoding="utf-8")
        return fact.id, line


# ---- looking back and undoing ----


def run_log(root: Path, limit: int = 10) -> list[dict]:
    """Recent commits in the data folder: consolidation runs and hand edits."""
    if not (root / ".git").exists():
        return []
    out = _git(root, "log", f"-{limit}", "--format=%h%x1f%ad%x1f%B%x1e", "--date=format:%Y-%m-%d %H:%M").stdout
    entries = []
    for rec in out.split("\x1e"):
        if rec.strip():
            sha, date, body = rec.strip().split("\x1f", 2)
            entries.append({"commit": sha, "date": date, "message": body.strip()})
    return entries


def undo(root: Path, ref: str) -> str:
    """Undo one change (a run, or a hand edit) with a new commit. History keeps both.

    Each file the change touched goes back to how it was before. If a file was
    changed again later (say, edited by hand), nothing is undone, so that later
    change is not lost. The ledger is append-only and is never rolled back:
    undoing a run marks its inbox entries "undone", so the next run does not
    simply make the same changes again.
    """
    commit(root, "Inbox entries and hand edits before undo")
    try:
        subject = _git(root, "log", "-1", "--format=%s", ref).stdout.strip()
        parent = _git(root, "rev-parse", "--verify", "-q", f"{ref}^").stdout.strip() or None
        paths = _git(root, "show", "--name-only", "--format=", ref).stdout.split()
    except subprocess.CalledProcessError:
        raise StoreError(f"No change called {ref!r}. See dm log.")
    # Only facts are undone. Inbox entries, the ledger and run records are history.
    paths = [p for p in paths if p.startswith("memory/")]
    if not paths:
        raise StoreError(f"{ref} changed no facts, so there is nothing to undo.")
    later = [p for p in paths if _git(root, "diff", "--quiet", ref, "--", p, check=False).returncode]
    if later:
        raise StoreError(f"Could not undo {ref}: changed again later: {', '.join(later)}. Undo the later change first.")
    for p in paths:
        existed = parent and _git(root, "cat-file", "-e", f"{parent}:{p}", check=False).returncode == 0
        if existed:
            _git(root, "checkout", parent, "--", p)
        else:
            (root / p).unlink(missing_ok=True)
    match = re.match(r"Consolidation (\S+):", subject)
    ledger = root / LEDGER
    if match and ledger.exists():
        lines = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x.strip()]
        ids = [e["inbox_id"] for e in lines if e.get("run") == match[1]]
        now = _now().isoformat()
        with open(ledger, "a", encoding="utf-8") as f:
            for i in ids:
                f.write(json.dumps({"inbox_id": i, "op": "undone", "fact": None, "run": match[1], "time": now}) + "\n")
    commit(root, f"Undo: {subject}")
    return f"Undone: {subject}"


# ---- helpers ----


def _entry_view(e: Item) -> dict:
    return {"id": e.id, "agent": e.meta.get("agent"), "kind": e.meta.get("kind"), "topic": e.meta.get("topic"),
            "created": str(e.meta.get("created")), "text": e.body}


def _fact_view(f: Item) -> dict:
    view = {"id": f.id, "type": f.meta.get("type"), "topic": f.meta.get("topic"),
            "updated": str(f.meta.get("updated")), "text": f.body}
    if f.meta.get("disputed"):
        view["disputed"] = {"other": f.meta["disputed"].get("other")}
    return view


def _source_ref(e: Item) -> dict:
    created = e.meta.get("created")
    return {"id": e.id, "agent": e.meta.get("agent"),
            "created": created if isinstance(created, datetime) else str(created), "text": e.body}


def _check_item(raw: dict, pending: dict, facts: set, used: set) -> dict:
    if not isinstance(raw, dict):
        raise StoreError("An item must be an object.")
    op = raw.get("op")
    if op not in OPS:
        raise StoreError(f"Unknown op {op!r}. Use one of: {', '.join(OPS)}.")
    sources = raw.get("sources")
    if not isinstance(sources, list) or not sources:
        raise StoreError("sources must list at least one inbox entry id.")
    for s in sources:
        if s not in pending:
            raise StoreError(f"{s!r} is not a pending inbox entry.")
        if s in used or sources.count(s) > 1:
            raise StoreError(f"{s!r} is already in another item.")
    reason = str(raw.get("reason") or "").strip()
    if not reason:
        raise StoreError("Every item needs a reason.")
    item = {"op": op, "sources": sources, "reason": reason}

    if op in ("merge", "replace") or (op == "conflict" and raw.get("target")):
        if raw.get("target") not in facts:
            raise StoreError(f"target {raw.get('target')!r} is not an active fact in main memory.")
        item["target"] = raw["target"]
    if op in ("add", "replace", "conflict"):
        item["text"] = _one_fact(raw.get("text"), "text")
    if op == "conflict":
        item["other"] = _one_fact(raw.get("other"), "other")
    if op == "add" or (op == "conflict" and "target" not in item):
        if raw.get("type") not in FACT_FOLDERS:
            raise StoreError("type must be preference or activity.")
        topic = clean_topic(raw.get("topic") or "")
        if not TOPIC.match(topic):
            raise StoreError("topic must be a short path like travel/seat.")
        item["type"], item["topic"] = raw["type"], topic
    return item


def _one_fact(value, field: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > MAX_TEXT_CHARS:
        raise StoreError(f"{field} must be one fact, not empty.")
    return text


def _dump(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100)


GITIGNORE = "# Secrets and logs stay out of history.\nauth/\nlogs/\n"


def _git(root: Path, *args, check: bool = True):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=digital-memory",
                           "-c", "user.email=digital-memory@localhost", *args],
                          capture_output=True, text=True, check=check)


def commit(root: Path, message: str) -> None:
    """Commit everything in the data folder, if anything changed. Local only: no remote."""
    if not (root / ".git").exists():
        _git(root, "init", "-q")
        (root / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
    _git(root, "add", "-A")
    if _git(root, "status", "--porcelain").stdout.strip():
        _git(root, "commit", "-q", "-m", message)
