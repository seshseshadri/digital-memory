"""The user's command line: look at what consolidation did, and undo it if needed.

    dm status          what is waiting, how many facts, which are disputed
    dm log [-n 10]     the latest changes: consolidation runs and hand edits
    dm undo <commit>   undo one change (a commit id from dm log)

To edit a fact by hand, edit its file under memory/. The next run (or undo)
commits the edit on its own, apart from consolidation's changes.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Callable

from .consolidate import Consolidator, run_log, undo
from .server import DEFAULT_DATA_DIR
from .store import Store, StoreError


def status(cons: Consolidator, out: Callable[[str], None] = print) -> None:
    facts = cons.facts()
    out(f"Inbox entries waiting for consolidation: {len(cons.pending())}")
    out(f"Facts in memory: {len(facts)}")
    disputed = [f for f in facts if f.meta.get("disputed")]
    if disputed:
        out(f"Disputed ({len(disputed)}): an assistant will ask you when it matters")
        for f in disputed:
            out(f"  {f.id}: \"{f.body}\" vs \"{f.meta['disputed'].get('other')}\"")


def show_log(root: Path, limit: int, out: Callable[[str], None] = print) -> None:
    entries = run_log(root, limit)
    if not entries:
        out("No changes yet.")
    for e in entries:
        out(f"{e['commit']}  {e['date']}  {e['message']}")
        out("")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="dm", description="Look at and undo changes to your digital memory.")
    parser.add_argument("--data-dir", default=os.environ.get("DM_DATA_DIR", DEFAULT_DATA_DIR))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="what is waiting, and which facts are disputed")
    log_p = sub.add_parser("log", help="the latest changes")
    log_p.add_argument("-n", type=int, default=10, help="how many (default 10)")
    undo_p = sub.add_parser("undo", help="undo one change")
    undo_p.add_argument("commit", help="the commit id shown by dm log")
    args = parser.parse_args(argv)

    store = Store(Path(args.data_dir))
    if args.command == "status":
        status(Consolidator(store))
    elif args.command == "log":
        show_log(store.root, args.n)
    else:
        try:
            print(undo(store.root, args.commit))
        except StoreError as exc:
            raise SystemExit(str(exc))


if __name__ == "__main__":
    main()
