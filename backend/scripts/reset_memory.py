"""Wipe Columbina's memory of users, to test memory and learning from a blank state.

    uv run python scripts/reset_memory.py --all                      # everyone, every scope but people
    uv run python scripts/reset_memory.py --all --clean-start        # every scope, people too (owner's go-ahead)
    uv run python scripts/reset_memory.py --user me@example.com      # one user
    uv run python scripts/reset_memory.py --user me@example.com --scope game
    uv run python scripts/reset_memory.py --all --dry-run            # counts only

Scopes: conversations (and everything built on them), memory (semantic,
episodic, learning, memory jobs), game (game event jobs, experiences, lessons,
proposals, reflection jobs, her attempts at learning a move, the moves she learned). Game episodes are episodic memory: scope memory.
working (her working memory: contexts, goals, promises, intentions, events; game sessions only lose
their goal link). Deleting conversations alone leaves goals in place, without their source.
observation (what sources reported, its processing and source state; capture restarts from now).
Resetting working alone keeps observations but skips any memory hadn't taken in, so none are replayed.
recall (what replies were given from memory, and memory-event embeddings; rebuilt in the background).
capture (raw decision captures),
people (the people she knows, each forgotten whole with what was about them or told by them: her looks back over
conversations, watch lines, talk / person notes, the phone's people, conversations and her replies there; never the
owner's row or hers, never her app and game notes; only when named, or with --clean-start),
assessment (learning's retrospective assessments, with their revisions, links and uses).
consolidation (shared assessments/lessons/jobs, legacy game products/jobs, trial products,
game episodes and pending learning receipts; preserve capture, game evidence and generated skills).
Stop workers before consolidation reset and restart afterwards to clear in-memory decision contexts.
Never touches core_memory, accounts, integrations or calorie/weight logs.
Asks before deleting unless --yes.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.db.models import User  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import memory_reset  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("--user", action="append", metavar="EMAIL", help="a user's email (repeatable)")
    who.add_argument("--all", action="store_true", help="every user")
    parser.add_argument("--scope", action="append", choices=sorted(memory_reset.SCOPES),
                        help="what to delete (repeatable; default: everything but people)")
    parser.add_argument("--clean-start", action="store_true",
                        help="every scope, the people she knows too (PLAN_HER_LIFE.md: once, with the owner's go-ahead)")
    parser.add_argument("--dry-run", action="store_true", help="print counts, delete nothing")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = parser.parse_args()
    scopes = list(memory_reset.SCOPES) if args.clean_start else (args.scope or list(memory_reset.DEFAULT))

    with SessionLocal() as db:
        user_ids = None
        if args.user:
            users = list(db.scalars(select(User).where(User.email.in_(args.user))))
            missing = set(args.user) - {u.email for u in users}
            if missing:
                print(f"No such user: {', '.join(sorted(missing))}", file=sys.stderr)
                return 1
            user_ids = [u.id for u in users]
        counts = memory_reset.preview(db, user_ids=user_ids, scopes=scopes)
        target = "ALL users" if user_ids is None else ", ".join(args.user)
        print(f"Would delete for {target} (scopes: {', '.join(scopes)}):")
        for table, count in counts.items():
            print(f"  {table:28} {count}")
        if args.dry_run:
            return 0
        if not args.yes and input("Delete? Type 'yes': ").strip().lower() != "yes":
            print("Nothing deleted.")
            return 1
        memory_reset.reset(db, user_ids=user_ids, scopes=scopes)
        print("Deleted. core_memory and accounts were kept.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
