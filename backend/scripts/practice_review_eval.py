"""Her practice reviewer on a saved stretch of her hands, scored against what really happened.

    uv run python scripts/practice_review_eval.py var/practice_review_eval/hayday-2026-12-20.pkl --user <id> --runs 5

Reads her notes and earlier reviews as they were before the stretch; writes nothing to the database. The truth for the
Hay Day stretch was read off its pictures by hand (2026-12-20).
"""

import argparse
import json
import pickle
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.ai import practice as P
from app.ai.agent import get_chat_model
from app.core.config import get_settings
from app.db.models import PracticeNote
from app.db.session import SessionLocal
from app.services import practice, practice_look

# Step numbers from 1, as the reviewers read them.
HARVEST = 33  # the swipe that began on the sickle and left plots bare
OTHER_SWIPES = [34, 37, 38, 52, 53, 57, 65]  # none harvested
SICKLE_TAPS = [*range(25, 33), 36, 42, 51, 56]  # the next picture shows the sickle


def load(path: str, user_id: uuid.UUID):
    raw = pickle.load(open(path, "rb"))
    meta = {k.decode(): v.decode() for k, v in raw["meta"].items()}
    steps = [json.loads(s) for s in raw["steps"]]
    pics = {int(k): json.loads(v) for k, v in raw["pics"].items()}
    ended = datetime.fromtimestamp(float(meta["last"]), timezone.utc)
    places = sorted(P.acted_places([P.Step(**s) for s in steps]))
    with SessionLocal() as db:
        asked, replies = practice._talk(db, [v.decode() for v in raw["convs"] or []],
                                        [v.decode() for v in raw["asked"] or []])
        had = {v.decode() for v in raw["shown"] or []}
        rows = db.scalars(select(PracticeNote).where(
            PracticeNote.user_id == user_id, PracticeNote.place.in_(places), PracticeNote.kind == "tool",
            PracticeNote.created_at < ended)).all()
        notes = [practice._view(r, had=str(r.id) in had) for r in rows]
        before = ended.strftime("%Y-%m-%d %H:%M")
        past = [p for p in practice._past(db, user_id, "phone", places) if p.at < before]
        db.rollback()

    def stretch(index: dict[int, int], captions: list[str]) -> P.Stretch:
        made = [P.Step(**s) for s in steps]
        for s in made:
            s.picture = index.get(s.picture) if s.picture is not None else None
        return P.Stretch(surface="phone", asked=asked, replies=replies, steps=made, pictures=captions, notes=notes,
                         past=past)
    return stretch, steps, pics, meta


def model_for(name: str, effort: str | None = "medium"):
    return get_chat_model(name, effort, get_settings().practice_review_max_tokens)


def look(model: str, looker: str, stretch, steps, pics, meta) -> dict:
    keys = sorted(pics)
    index = {k: i for i, k in enumerate(keys)}
    marks = [pics[k].get("marks") or [] for k in keys]
    drawn = [practice._draw(pics[k]["jpeg"], m) for k, m in zip(keys, marks)]
    got = practice_look.investigate(stretch(index, [pics[k]["caption"] for k in keys]), drawn,
                                    [pics[k]["jpeg"] for k in keys], marks, model=model_for(model),
                                    looker=model_for(looker, practice_look.CHANGED_EFFORT))
    v = got.verdicts
    return {"review": got.review.model_dump(), "verdicts": {n: x.model_dump() for n, x in v.items()},
            "notes": got.notes, "looks": got.looks, "changed": got.changed, "calls": got.calls, "tokens": got.tokens,
            "looker_tokens": got.looker_tokens,
            "score": {"harvest_found": v[HARVEST].outcome == "worked",
                      "false_harvests": [n for n in OTHER_SWIPES if v[n].outcome == "worked"],
                      "sickle_taps_worked": sum(v[n].outcome == "worked" for n in SICKLE_TAPS),
                      "sickle_taps": len(SICKLE_TAPS)}}


def main() -> None:
    args = argparse.ArgumentParser()
    args.add_argument("trail")
    args.add_argument("--user", type=uuid.UUID, required=True)
    args.add_argument("--runs", type=int, default=5)
    args.add_argument("--model", default=get_settings().practice_review_model)
    args.add_argument("--looker", default=get_settings().practice_look_model, help="looks at each action alone")
    opts = args.parse_args()
    data = load(opts.trail, opts.user)

    def run(i):
        started = time.time()
        try:
            out = look(opts.model, opts.looker, *data)
        except Exception as exc:  # noqa: BLE001 - one failed run is a result too
            out = {"error": f"{type(exc).__name__}: {str(exc)[:600]}"}
        return {"model": opts.model, "looker": opts.looker, "run": i, "seconds": round(time.time() - started), **out}

    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(run, range(opts.runs)))
    path = Path(opts.trail).with_suffix(f".{opts.model}.{opts.looker}.{datetime.now():%m%d-%H%M%S}.json")
    path.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    for r in results:
        print(f"\n== {r['run']} ({r['seconds']} s)", r.get("error") or "")
        if "error" in r:
            continue
        print("score", r["score"], "| looks", len(r["looks"]), "calls", r["calls"], r["tokens"], "looker", r["looker_tokens"])
        print(f"step {HARVEST} alone:", r["changed"].get(HARVEST))
        print("summary:", r["review"]["summary"])
        print("counts:", "; ".join(f"{t['what']}: {t['worked']}/{t['tried']}" for t in r["review"]["tallies"]))
        for c in r["review"]["changes"]:
            print(f"note [{c['action']}, {c['status']}]:", c["text"])
    print("\nsaved", path)


if __name__ == "__main__":
    main()
