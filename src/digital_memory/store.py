"""The file store. All reading and writing of memory files happens here.

Layout of the data folder:
    memory/preferences/<name>.md   main memory: one fact per file
    memory/activities/<name>.md
    inbox/<agent>/<name>.md        one file per agent write, never edited
    consolidation/ledger.jsonl     inbox entries already handled (see consolidate.py)

Every file is markdown with a YAML frontmatter block at the top.
An item's id is its path inside the data folder, without ".md",
for example "inbox/claude-desktop/20261204T120000Z-1a2b".
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

FACT_FOLDERS = {"preference": "memory/preferences", "activity": "memory/activities"}
INBOX_KINDS = ("new", "update")
MAX_TEXT_CHARS = 4000
LEDGER = "consolidation/ledger.jsonl"
AGENT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


class StoreError(ValueError):
    """A request the store refuses, with a message an agent can read."""


@dataclass
class Item:
    id: str
    meta: dict
    body: str

    @property
    def is_inbox(self) -> bool:
        return self.id.startswith("inbox/")

    def to_dict(self, full: bool = False) -> dict:
        """What an agent sees. Search and list give a short form; read_memory the full one."""
        meta = {k: _plain(v) for k, v in self.meta.items() if k != "id"}
        if not self.is_inbox and not full:
            sources = meta.pop("sources", None) or []
            meta.pop("changes", None)
            meta["saved_by"] = sorted({s.get("agent") for s in sources if s.get("agent")})
        if meta.get("disputed"):
            meta["disputed"] = {k: _plain(v) for k, v in meta["disputed"].items()}
            meta["disputed"]["note"] = (
                "Two statements disagree; the text is the newer one. When the difference "
                "matters for the request, the user can say which is right, and their answer "
                "is worth saving as an update."
            )
        return {
            "id": self.id,
            "source": "inbox (not merged yet)" if self.is_inbox else "memory",
            **meta,
            "text": self.body,
        }


def _plain(value):
    # YAML turns ISO timestamps into datetime objects; give agents strings.
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse(text: str) -> tuple[dict, str]:
    """Split a file into (frontmatter, body)."""
    if not text.startswith("---\n"):
        return {}, text.strip()
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text.strip()
    meta = yaml.safe_load(text[4:end]) or {}
    return meta, text[end + 5 :].strip()


class _NoAliases(yaml.SafeDumper):
    """Write repeated values out in full, never as &id001 / *id001 references."""

    def ignore_aliases(self, data):
        return True


def render(meta: dict, body: str) -> str:
    front = yaml.dump(meta, Dumper=_NoAliases, sort_keys=False, allow_unicode=True)
    return f"---\n{front}---\n{body.strip()}\n"


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()
        for folder in (*FACT_FOLDERS.values(), "inbox"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)

    # ---- reading ----

    def _path_for(self, item_id: str) -> Path:
        path = (self.root / f"{item_id}.md").resolve()
        # Refuse ids like "../../etc/passwd": the path must stay inside the store.
        if self.root not in path.parents:
            raise StoreError(f"Not a valid id: {item_id!r}")
        return path

    def _load(self, path: Path) -> Item:
        meta, body = parse(path.read_text(encoding="utf-8"))
        item_id = path.relative_to(self.root).with_suffix("").as_posix()
        return Item(id=item_id, meta=meta, body=body)

    def read(self, item_id: str) -> Item:
        path = self._path_for(item_id)
        if not path.is_file():
            raise StoreError(f"No item with id {item_id!r}")
        return self._load(path)

    def handled_inbox_ids(self) -> set[str]:
        """Inbox entries that consolidation has handled (applied, ignored or rejected)."""
        path = self.root / LEDGER
        if not path.exists():
            return set()
        lines = path.read_text(encoding="utf-8").splitlines()
        return {json.loads(x)["inbox_id"] for x in lines if x.strip()}

    def items(self, kind: str = "all") -> list[Item]:
        """kind: preference | activity | inbox | all. Newest first.

        Handled inbox entries are left out: their content is in main memory now,
        or the user rejected it. read() still returns them by id.
        """
        if kind == "all":
            folders = [*FACT_FOLDERS.values(), "inbox"]
        elif kind == "inbox":
            folders = ["inbox"]
        elif kind in FACT_FOLDERS:
            folders = [FACT_FOLDERS[kind]]
        else:
            raise StoreError(f"Unknown type {kind!r}. Use preference, activity, inbox or all.")
        found = [self._load(p) for f in folders for p in (self.root / f).rglob("*.md")]
        if "inbox" in folders:
            handled = self.handled_inbox_ids()
            found = [it for it in found if it.id not in handled]
        found.sort(key=lambda it: str(it.meta.get("updated") or it.meta.get("created") or ""), reverse=True)
        return found

    def search(self, query: str, limit: int = 10) -> list[Item]:
        """Plain text search. Score = how many query words appear in the item.

        Main memory ranks above inbox entries with the same score.
        """
        words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1]
        if not words:
            raise StoreError("The query is empty.")
        scored = []
        for item in self.items("all"):
            haystack = f"{item.meta.get('topic', '')} {item.body}".lower()
            score = sum(1 for w in words if w in haystack)
            if score:
                scored.append((score, not item.is_inbox, item))
        # Stable sort keeps "newest first" among equal scores.
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        return [item for _, _, item in scored[:limit]]

    # ---- writing (inbox only) ----

    def write_inbox(
        self, agent: str, text: str, kind: str = "new", topic: str | None = None, client: dict | None = None
    ) -> Item:
        if not AGENT_NAME.match(agent):
            raise StoreError(f"Bad agent name {agent!r}")
        text = (text or "").strip()
        if not text:
            raise StoreError("The text is empty.")
        if len(text) > MAX_TEXT_CHARS:
            raise StoreError(f"The text is longer than {MAX_TEXT_CHARS} characters.")
        if kind not in INBOX_KINDS:
            raise StoreError(f"Unknown kind {kind!r}. Use one of: {', '.join(INBOX_KINDS)}.")

        now = _now()
        name = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"
        folder = self.root / "inbox" / agent
        folder.mkdir(parents=True, exist_ok=True)
        meta = {"agent": agent, "kind": kind, "created": now}
        if topic:
            meta["topic"] = topic.strip()
        if client:
            # What the connecting app said about itself (set by the app, not the model).
            meta["client"] = client
        # Mode "x" fails if the file exists, so an entry is never overwritten.
        with open(folder / f"{name}.md", "x", encoding="utf-8") as f:
            f.write(render(meta, text))
        return self.read(f"inbox/{agent}/{name}")
