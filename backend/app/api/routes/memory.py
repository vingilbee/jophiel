"""Her working memory (``services/memory_manager``), for inspection: read only.

    GET /api/memory/working       contexts, items (open first), recent events, the manager's state and the
                                  latest corrections (what each changed and left alone)
    GET /api/memory/observations  what sources reported: source health, pending work, lag, recent
                                  reports and what memory did with each (and why), failures
    GET /api/memory/recall        shared recall: event-embedding progress and her latest replies' receipts
                                  (search outcome, what each was given and what its words referred to)
    GET /api/memory/people        people she can tell apart on the phone, a page at a time (limit, offset, q =
                                  a name): her notes on them, shared conversations, what she sent them
                                  (services/phone_people.py)
    DELETE /api/memory/people/{id}  erase one (a phone person's id, or a people-table id for someone only heard
                                  of): what they told her and what's about them, keys, memberships, her notes on
                                  them, requests for space, authorizations; her sent text stays; never the owner
    GET /api/memory/people/{id}/review  everything held about one person on the phone: her notes, what they asked
    GET /api/memory/everyone  everyone she knows besides the owner, with how and how much (erase one above)
    GET /api/memory/people/{id}/memories  everything she remembers about one person or that they told her
    GET /api/memory/people/{id}/looking-back  what she's still trying to understand about them, and her looks back
                                  that covered them (app and phone; the owner's id for the owner)
    GET /api/memory/person-links  the people she found to be one person (services/people.py), newest first
    POST /api/memory/person-links/{id}/undo  undo one: each side keeps exactly what it had
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_owner
from app.db.models import PhonePerson, User
from app.db.session import get_db
from app.schemas.memory import (
    ManagerStateOut, MemoryContextOut, MemoryCorrectionOut, MemoryEventOut, ObservationAdapterOut, ObservationOut, ObservationsOut,
    KnownPersonOut, ObservationSourceOut, PersonLinkOut, PersonLinkUndoIn, PersonLookingBackOut, PersonMemoryOut,
    PersonReviewOut, PhonePeopleOut, PhonePersonOut,
    PhonePersonReviewOut,
    RecallOut, RecallReceiptOut, WorkingItemOut, WorkingMemoryOut,
)
from app.services import (
    memory_corrections, memory_dependencies, memory_manager, observation, phone_people, phone_relationships,
    recall_references,
)
from app.services import people as people_service

# The owner only (deps.require_owner): her insides are not for other users.
router = APIRouter(prefix="/memory", tags=["memory"], dependencies=[Depends(require_owner)])


@router.get("/working", response_model=WorkingMemoryOut)
def working_memory(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> WorkingMemoryOut:
    found = memory_manager.inspect(db, user.id)
    pending = set(found["pending"])
    return WorkingMemoryOut(
        state=ManagerStateOut(**found["state"]),
        contexts=[MemoryContextOut.model_validate(c) for c in found["contexts"]],
        items=[WorkingItemOut.model_validate(i).model_copy(update={
            "has_source": i.id in found["sourced"], "needs_look": i.id in pending}) for i in found["items"]],
        events=[MemoryEventOut.model_validate(e) for e in found["events"]],
        corrections=[MemoryCorrectionOut.model_validate(c) for c in memory_corrections.recent(db, user.id)],
        dependencies=memory_dependencies.inspect(db, user.id),
    )


def _observation_out(row, receipt, context_id, bound_by) -> ObservationOut:
    return ObservationOut(
        id=row.id, source=row.source, source_instance=row.source_instance, kind=row.kind, actor=row.actor,
        epistemic=row.epistemic, content_origin=row.content_origin, salience=row.salience, summary=row.summary,
        occurred_at=row.occurred_at, received_at=row.received_at, context_id=context_id, bound_by=bound_by,
        memory_status=receipt.status, memory_reason=receipt.reason, attempts=receipt.attempts,
        next_attempt_at=receipt.next_attempt_at)


@router.get("/observations", response_model=ObservationsOut)
def observations(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> ObservationsOut:
    found = observation.inspect(db, user.id)
    return ObservationsOut(
        counts=found["counts"], lag_seconds=found["lag_seconds"],
        sources=[ObservationSourceOut.model_validate(s) for s in found["sources"]],
        recent=[_observation_out(*entry) for entry in found["recent"]],
        failures=[_observation_out(o, p, o.context_id, None) for o, p in found["failures"]],
        adapters=[ObservationAdapterOut.model_validate(a) for a in found["adapters"]],
    )


@router.get("/recall", response_model=RecallOut)
def recall_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> RecallOut:
    found = recall_references.inspect(db, user.id)
    return RecallOut(embeddings=found["embeddings"],
                     receipts=[RecallReceiptOut.model_validate(r).model_copy(update=refs)
                               for r, refs in found["receipts"]])


@router.get("/people", response_model=PhonePeopleOut)
def people(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
           q: str | None = Query(None, max_length=120),
           user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> PhonePeopleOut:
    """One page of people (``limit`` / ``offset``; ``q``: a name, shown now or before); ``next_offset`` is null on
    the last page."""
    rows, total = phone_people.inspect(db, user.id, limit=limit, offset=offset, name=q)
    after = offset + len(rows)
    return PhonePeopleOut(people=[PhonePersonOut.model_validate(p) for p in rows], total=total,
                          next_offset=after if after < total else None)


@router.delete("/people/{person_id}", status_code=status.HTTP_204_NO_CONTENT)
def forget_person(person_id: uuid.UUID, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> Response:
    try:
        # A phone person by their id, or anyone in the people table by theirs (someone only heard of too).
        gone = phone_people.delete_person(db, user.id, person_id) or people_service.forget(db, user.id, person_id)
    except people_service.PeopleError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.message) from exc
    if not gone:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/people/{person_id}/review", response_model=PhonePersonReviewOut)
def review_person(person_id: uuid.UUID, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> PhonePersonReviewOut:
    found = phone_relationships.review(db, user.id, person_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return PhonePersonReviewOut.model_validate(found)


@router.get("/everyone", response_model=list[KnownPersonOut])
def everyone(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[KnownPersonOut]:
    return [KnownPersonOut.model_validate(row) for row in people_service.everyone(db, user.id)]


@router.get("/people/{person_id}/memories", response_model=list[PersonMemoryOut])
def person_memories(person_id: uuid.UUID, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)) -> list[PersonMemoryOut]:
    """Everything she remembers about one person or that they told her (a people-table id, or a phone person's)."""
    entity_id = person_id
    phone = db.get(PhonePerson, person_id)
    if phone is not None and phone.user_id == user.id:
        entity_id = phone.entity_id
    found = people_service.memories_of(db, user.id, entity_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return [PersonMemoryOut.model_validate(row) for row in found]


@router.delete("/people/{person_id}/memories/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
def erase_her_memory(person_id: uuid.UUID, memory_id: uuid.UUID, user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)) -> Response:
    """Erase one memory she keeps about herself (her own row only; PLAN_HER_LIFE.md): never rewritten, only erased."""
    if not people_service.is_self(user.id, person_id) or not people_service.erase_own_memory(db, user.id, memory_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/people/{person_id}/looking-back", response_model=PersonLookingBackOut)
def person_looking_back(person_id: uuid.UUID, user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)) -> PersonLookingBackOut:
    """What she's still trying to understand about one person (the owner too: their user id), and her looks back
    that covered them, app and phone."""
    from app.services import conversation_review

    entity_id = person_id
    phone = db.get(PhonePerson, person_id)
    if phone is not None and phone.user_id == user.id:
        entity_id = phone.entity_id
    if people_service.who(db, user.id, entity_id) is None and entity_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return PersonLookingBackOut(
        watch=conversation_review.watch_lines(db, user.id, entity_id),
        reviews=[PersonReviewOut.model_validate(r, from_attributes=True)
                 for r in conversation_review.reviews_of(db, user.id, entity_id)])


@router.get("/person-links", response_model=list[PersonLinkOut])
def person_links(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[PersonLinkOut]:
    return [PersonLinkOut.model_validate(row) for row in people_service.inspect(db, user.id)]


@router.post("/person-links/{link_id}/undo", response_model=PersonLinkOut)
def undo_person_link(link_id: uuid.UUID, body: PersonLinkUndoIn | None = None,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> PersonLinkOut:
    row = people_service.undo_link(db, user.id, link_id, reason=(body.reason if body else None) or "")
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    db.commit()
    found = next(r for r in people_service.inspect(db, user.id) if r["id"] == row.id)
    return PersonLinkOut.model_validate(found)
