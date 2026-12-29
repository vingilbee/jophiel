"""Looking back, the shared shell (PLAN_MEMORY_SIMPLE.md, step 1): one claim for a stretch of something she lived,
carried out in steps. What a stretch is, when one is due and what each step does belong to its ``Kind`` (a chat:
services/chat_look_back.py); nothing here knows about any of them.

- **One claim** (``memory_writes``): inserted to take the stretch; a conversation has one open at a time, so stretches
  are looked back on in order and two workers never take the same one.
- **Each step commits its own result**, in the same transaction that records it as done: a step that fails is retried
  alone (a lease, attempts and a backoff of its own), so what an earlier one kept is never kept twice.
- **Never lost**: a step that fails ``MAX_ATTEMPTS`` times (or can't ever succeed: ``Gone``) ends ``failed`` with its
  error, and the next one still runs. The claim ends ``failed`` when any step did, and the System page shows it.
- **No credit isn't a failure**: while the account behind the models is empty, a step waits and is asked again; none of
  its attempts are spent (2026-12-24: two talks were lost that way in an hour).
- **Private stretches** (``Kind.private``): only the kind of error is kept or logged, never its text: a model's
  validation error repeats the input it was given.
"""
from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import MemoryWrite
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5  # per step
LEASE = timedelta(minutes=15)  # one attempt at one step
NO_CREDIT = timedelta(minutes=15)  # the account is out of credit: asked again this often, for as long as it takes


class Gone(Exception):
    """What the stretch was made of isn't there any more: no retry can bring it back."""


class Changed(Exception):
    """What a step read changed while it was thinking (something let go, corrected or erased): read it again."""


@dataclass
class Done:
    """What one step came to. Its changes are in the session, not committed: the shell commits them with the claim."""

    status: str = "written"  # or "nothing"
    result: dict = field(default_factory=dict)  # counts and ids, never text: kept in the claim's ``steps``
    trace: Callable[[], None] | None = None  # called once it's committed
    last: bool = False  # nothing is left for the steps after it


@dataclass(frozen=True)
class Step:
    name: str
    run: Callable[[Session, MemoryWrite, datetime], Done]
    # The trace line of an attempt that failed: (row, how it ended, the error).
    failed: Callable[[MemoryWrite, str, str], None] | None = None


@dataclass(frozen=True)
class Kind:
    due: Callable[[Session, datetime], list[MemoryWrite]]  # claims ready to be inserted
    steps: tuple[Step, ...]
    private: Callable[[MemoryWrite], bool] = lambda row: False
    finished: Callable[[MemoryWrite], None] = lambda row: None  # every step is done or has failed for good


def _now() -> datetime:
    return datetime.now(timezone.utc)


def claim(db: Session, row: MemoryWrite, now: datetime) -> uuid.UUID | None:
    """Take a stretch by inserting its claim; None when another worker has it."""
    row.next_attempt_at = now
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row.id


def _waiting(db: Session, now: datetime, skip: set[uuid.UUID]) -> uuid.UUID | None:
    """A claim whose next attempt is due, or whose worker died in the middle of a step."""
    return db.scalar(select(MemoryWrite.id).where(MemoryWrite.id.not_in(list(skip)), or_(
        (MemoryWrite.status == "pending") & (MemoryWrite.next_attempt_at <= now),
        (MemoryWrite.status == "running") & (MemoryWrite.lease_expires_at <= now),
    )).order_by(MemoryWrite.next_attempt_at).limit(1))


def _lease(db: Session, write_id: uuid.UUID, now: datetime) -> tuple[MemoryWrite, str] | None:
    token = secrets.token_urlsafe(32)
    row = db.scalar(select(MemoryWrite).where(
        MemoryWrite.id == write_id,
        or_((MemoryWrite.status == "pending") & (MemoryWrite.next_attempt_at <= now),
            (MemoryWrite.status == "running") & (MemoryWrite.lease_expires_at <= now)),
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if row is None:
        db.rollback()
        return None
    row.status, row.attempts, row.claim_token = "running", row.attempts + 1, token
    row.lease_expires_at = now + LEASE
    db.commit()
    return row, token


def backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(60, 2 ** attempts))


def _no_credit(exc: BaseException | None) -> bool:
    """The provider says the account is out of credit (by its error's own code, whoever wrapped it)."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if {getattr(exc, "code", None), getattr(exc, "type", None)} & {"insufficient_quota", "credit_balance_exhausted"}:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _errors(steps: dict, also: str | None = None) -> str | None:
    """Every step's error that still stands, for the System page."""
    found = [f"{name}: {s['error']}" for name, s in steps.items() if s.get("error")]
    return "; ".join([*found, *([also] if also else [])]) or None


def attempt(db: Session, kind: Kind, write_id: uuid.UUID, now: datetime) -> str | None:
    """One attempt at a claim's current step. ``next``: another step is ready now; ``retry``: this one waits for its
    next attempt; ``finished``: the claim is done; None: another worker has it."""
    leased = _lease(db, write_id, now)
    if leased is None:
        return None
    row, token = leased
    names = [s.name for s in kind.steps]
    step = kind.steps[names.index(row.step)] if row.step in names else kind.steps[0]
    attempts, steps = row.attempts, dict(row.steps or {})
    done, error, final, unpaid = None, None, True, False
    try:
        done = step.run(db, row, now)
    except Exception as exc:  # noqa: BLE001 - retried, then failed and shown
        db.rollback()
        unpaid = _no_credit(exc)
        final = isinstance(exc, Gone) or (attempts >= MAX_ATTEMPTS and not unpaid)
        # ``Gone`` and ``Changed`` are raised here in our own words; anything else may repeat what it was handed.
        own_words = isinstance(exc, (Gone, Changed)) or not kind.private(row)
        error = type(exc).__name__ + (f": {str(exc)[:500]}" if own_words else "")
        log.warning("look back: %s of %s failed (try %d): %s", step.name, write_id, attempts, error,
                    exc_info=own_words and not isinstance(exc, (Gone, Changed)))
    if not final:
        values = {"status": "pending", "step": step.name, "next_attempt_at": now + (NO_CREDIT if unpaid else backoff(attempts)),
                  **({"attempts": attempts - 1} if unpaid else {}),
                  "last_error": _errors(steps, f"{step.name}: {error}")}
        outcome = "retry"
    else:
        steps[step.name] = {"status": done.status if done else "failed", "attempts": attempts,
                            **({"error": error} if error else {}), **({"result": done.result} if done else {})}
        after = kind.steps[kind.steps.index(step) + 1:]
        if after and not (done and done.last):
            values = {"status": "pending", "step": after[0].name, "attempts": 0, "next_attempt_at": now}
            outcome = "next"
        else:
            ended = {s["status"] for s in steps.values()}
            values = {"status": next(s for s in ("failed", "written", "nothing") if s in ended),
                      "finished_at": _now()}
            outcome = "finished"
        values.update(steps=steps, last_error=_errors(steps))
    changed = db.execute(update(MemoryWrite).where(MemoryWrite.id == write_id, MemoryWrite.claim_token == token)
                         .values(claim_token=None, lease_expires_at=None, **values))
    if changed.rowcount != 1:
        db.rollback()
        return None  # its lease ran out and another worker took it: theirs stands
    db.commit()
    if done is not None and done.trace is not None:
        done.trace()
    elif error is not None and step.failed is not None:
        step.failed(row, "failed" if final else "pending", error)
    if outcome == "finished":
        kind.finished(row)
    log.info("look back: %s of %s: %s", step.name, write_id, done.status if done else outcome)
    return outcome


def run_once(kind: Kind, *, now: datetime | None = None) -> bool:
    """Look back on one stretch: one waiting for its next attempt first, else the first one due, claimed now. Its steps
    run one after the other, until one has to wait or the last is done. True when something was attempted."""
    at = now or _now()
    with SessionLocal() as db:
        tried: set[uuid.UUID] = set()
        while (write_id := _waiting(db, at, tried)) is not None:
            tried.add(write_id)
            if _carry_on(db, kind, write_id, now):
                return True
        for row in kind.due(db, at):
            write_id = claim(db, row, at)
            if write_id is not None and _carry_on(db, kind, write_id, now):
                return True
    return False


def failures(db: Session, user_id: uuid.UUID, limit: int = 10) -> list[MemoryWrite]:
    """Stretches with a step that failed for good, or is failing and waiting for its next attempt (the System page)."""
    return list(db.scalars(select(MemoryWrite).where(
        MemoryWrite.user_id == user_id, MemoryWrite.last_error.is_not(None),
        MemoryWrite.status.in_(("failed", "pending"))).order_by(MemoryWrite.created_at.desc()).limit(limit)))


def _carry_on(db: Session, kind: Kind, write_id: uuid.UUID, now: datetime | None) -> bool:
    """A claim's steps from where it is, each leased from its own start."""
    outcome = attempt(db, kind, write_id, now or _now())
    if outcome is None:
        return False
    while outcome == "next":
        outcome = attempt(db, kind, write_id, now or _now())
    return True


__all__ = ["Kind", "Step", "Done", "Gone", "Changed", "claim", "attempt", "run_once", "failures", "backoff",
           "MAX_ATTEMPTS", "LEASE"]
