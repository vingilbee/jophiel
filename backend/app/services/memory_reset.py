"""Wipe what Jophiel remembers about users, for testing memory and learning.

Never touches ``core_memory`` (her identity, not about any user), user accounts,
logins, integrations, desktop environments, or calorie/weight logs. Deleting a
conversation cascades to everything built on it: messages, chat/memory jobs,
and working memory.
"""
from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.db.models import (
    TrajectoryChunk, TrajectoryStream,
    AgentEventJob, CaptureBlob, CaptureGap, Conversation, DecisionAttempt, DecisionExecution, DesktopSession, EpisodicMemory, GameChallenge, GameExperience, GameLearnedSkill,
    GameLesson, GameProposal, GameReflectionJob, GameSkillAttempt, LearningMemory, MemoryConflict, MemoryContext,
    MemoryCorrection, MemoryEntity, MemoryEntityLink, MemoryLetGoRequest, PersonLink, MemoryEvent, MemoryForget, MemoryForgottenSource, MemoryUpkeepPair,
    MemoryEvidence, MemoryJob, MemoryManagerState, Observation, ObservationBinding, ObservationProcessing,
    ObservationSource, MemoryEventEmbedding, RecallReceipt, RecallReconstruction, RecallReconstructionSource,
    PageLine, RecallReference, SemanticMemory, WorkingItem, PhonePerson,
    ConversationReview, MemoryWrite, PersonWatch, PhoneConversation, PhoneOutbound, PracticeNote,
)


def _kept(model, scope: str | None = None):
    """Which rows a scope deletes (None: all of the user's). The owner's own row and hers are never deleted; the
    memory scope leaves phone people's rows (the phone records need them), the people scope takes them."""
    if model is MemoryEntity:
        mine = (~MemoryEntity.is_owner) & (~MemoryEntity.is_self)
        if scope == "people":
            return mine
        return mine & ~select(PhonePerson.id).where(PhonePerson.entity_id == MemoryEntity.id).exists()
    if model is PageLine:  # what she understands of people goes with them; the basics are the memories themselves
        return PageLine.part == ("understanding" if scope == "people" else "basics")
    if scope == "people" and model is PracticeNote:
        return PracticeNote.surface == "conversation"  # her app and game notes stay: know-how she paid to learn
    if scope == "people" and model is MemoryWrite:
        return MemoryWrite.phone_conversation_id.is_not(None)  # an app conversation's go with it
    return None

# What each scope deletes, in order. Every model here has a ``user_id`` column.
SCOPES: dict[str, tuple[type, ...]] = {
    "consolidation": (GameReflectionJob, GameLesson, GameProposal),
    "conversations": (Conversation,),
    # Corrections go with the consolidation that read them (their memory events, if any, are working memory).
    # Forget requests and their tombstones too: a test reset starts over (a user's forget never does this).
    # Entities (who memories are about) go after the facts and episodes that point at them.
    # The owner's own row and phone people's rows stay (the account and the phone records need them); their links
    # go (services/people.py).
    # Requests to let something go go with the memories (PLAN_PEOPLE_P2.md). The memory writer's claims stay: they
    # say which stretches were already written (they go with their conversations).
    "memory": (MemoryCorrection, MemoryConflict, MemoryForgottenSource, MemoryForget, MemoryUpkeepPair, PageLine, SemanticMemory,
               EpisodicMemory,
               MemoryEntityLink, PersonLink, MemoryLetGoRequest, MemoryEntity, LearningMemory, MemoryJob),
    # The people she knows (PLAN_HER_LIFE.md, the clean start): her looks back over conversations and what she
    # watches for in each person, her talk / person notes (never her app and game notes: kind tool / strategy /
    # thing, and their reviews), the phone's people, conversations and her replies there, the writer's phone claims,
    # and everyone's row in the people table but the owner's and hers.
    # Each person goes through ``people.forget`` (``_forget_people``): what was about them or told by them goes
    # with them, never left pointing at no one (which reads as the owner). Only when asked for by name (DEFAULT).
    "people": (PersonWatch, ConversationReview, PageLine, PracticeNote, MemoryWrite, PhoneOutbound, PhoneConversation,
               PhonePerson, MemoryEntity),
    # Learned moves before attempts: they point at the attempt they came from.
    "game": (AgentEventJob, GameReflectionJob, GameExperience, GameLesson, GameProposal, GameChallenge,
             GameLearnedSkill, GameSkillAttempt),
    # Working memory (docs/COLUMBINA_MEMORY_SESSION1_SPEC.md 4.8): links, events, items, state, then contexts.
    # Game sessions stay; only their goal link is cleared first. Other scopes leave working memory alone:
    # deleting conversations or game experiences removes their evidence links, never the goals.
    "working": (MemoryEvidence, MemoryEvent, WorkingItem, MemoryManagerState, MemoryContext),
    # Observation (docs/COLUMBINA_MEMORY_SESSION2_SPEC.md §12): the stream, its receipts and bindings, and
    # source state; capture then starts again from now, so nothing already seen comes back.
    "observation": (ObservationBinding, ObservationProcessing, Observation, ObservationSource),
    # Recall (docs/COLUMBINA_MEMORY_SESSION3_RECALL_SPEC.md): what replies were given (with the histories
    # rebuilt for them), and event embeddings (rebuilt in the background). Deleting memories or their
    # sources elsewhere already removes their references.
    "recall": (RecallReconstructionSource, RecallReconstruction, RecallReference, RecallReceipt, MemoryEventEmbedding),
    # Learning capture (docs/learning-system/01-implementation.md): raw decision captures and their gaps, and her
    # trajectory (docs/learning-system/POST-AUDIT-01-implementation.md).
    "capture": (DecisionExecution, DecisionAttempt, CaptureGap, CaptureBlob, TrajectoryChunk, TrajectoryStream),
}

# What a reset with no scope named deletes: everything but the people she knows (the clean start, run once with the
# owner's go-ahead, PLAN_HER_LIFE.md).
DEFAULT: tuple[str, ...] = tuple(s for s in SCOPES if s != "people")


def _forget_people(db: Session, ids: list[uuid.UUID] | None) -> int:
    """Everyone in the people table but the owner and her, each forgotten whole (``people.forget``)."""
    from app.services import people

    query = select(MemoryEntity.user_id, MemoryEntity.id).where(_kept(MemoryEntity, "people"))
    if ids is not None:
        query = query.where(MemoryEntity.user_id.in_(ids))
    rows = db.execute(query).all()
    return sum(1 for user_id, entity_id in rows if people.forget(db, user_id, entity_id))


def reset(db: Session, *, user_ids: Iterable[uuid.UUID] | None = None,
          scopes: Iterable[str] = DEFAULT) -> dict[str, int]:
    """Delete the chosen scopes for these users (all users when ``None``).

    Returns rows deleted per table (cascaded rows aren't counted). Commits.
    """
    ids = None if user_ids is None else list(user_ids)
    chosen = list(scopes)
    unknown = set(chosen) - set(SCOPES)
    if unknown:
        raise ValueError(f"unknown scope(s): {', '.join(sorted(unknown))}")
    counts: dict[str, int] = {}
    if "consolidation" in chosen:
        episode_delete = delete(EpisodicMemory).where(EpisodicMemory.context["source"].astext == "game")
        if ids is not None:
            episode_delete = episode_delete.where(EpisodicMemory.user_id.in_(ids))
        counts["game_episodes"] = db.execute(episode_delete).rowcount or 0
    for scope in chosen:
        if scope == "working":
            unlink = update(DesktopSession).where(DesktopSession.goal_item_id.is_not(None)).values(goal_item_id=None)
            if ids is not None:
                unlink = unlink.where(DesktopSession.owner_user_id.in_(ids))
            db.execute(unlink)
            _forget_observation_contexts(db, ids)
        for model in SCOPES[scope]:
            if scope == "people" and model is MemoryEntity:
                counts[model.__tablename__] = _forget_people(db, ids)
                continue
            statement = delete(model)
            if ids is not None:
                statement = statement.where(model.user_id.in_(ids))
            if _kept(model, scope) is not None:
                statement = statement.where(_kept(model, scope))
            counts[model.__tablename__] = db.execute(statement).rowcount or 0
    if "observation" in chosen:
        from app.services import observation

        observation.reset_restart(db, ids)
    db.commit()
    if "people" in chosen:
        # Chats on the phone waiting to be looked back over (Redis): gone with the people in them.
        from app.db.models import User
        from app.services import phone_review

        for user_id in ids if ids is not None else db.scalars(select(User.id)).all():
            phone_review.wipe(user_id)
    return counts


def _forget_observation_contexts(db: Session, ids: list[uuid.UUID] | None) -> None:
    """Before working memory's contexts go: observations keep their reports but lose the contexts (the one
    change an observation allows), and what memory hadn't taken in yet is skipped, so a reset never
    replays old reports into the cleared memory."""
    def mine(statement, model):
        return statement if ids is None else statement.where(model.user_id.in_(ids))

    db.execute(mine(delete(ObservationBinding), ObservationBinding))
    db.execute(mine(update(Observation).where(Observation.context_id.is_not(None)).values(context_id=None),
                    Observation))
    db.execute(mine(update(ObservationProcessing).where(
        ObservationProcessing.consumer == "memory", ObservationProcessing.status.in_(("pending", "retry")),
    ).values(status="skipped", processed_at=func.now(), reason="working memory was reset"), ObservationProcessing))


def preview(db: Session, *, user_ids: Iterable[uuid.UUID] | None = None,
            scopes: Iterable[str] = DEFAULT) -> dict[str, int]:
    """Rows ``reset`` would delete, without deleting anything."""
    ids = None if user_ids is None else list(user_ids)
    counts: dict[str, int] = {}
    scopes = list(scopes)
    for scope in scopes:
        for model in SCOPES[scope]:
            query = select(func.count()).select_from(model)
            if ids is not None:
                query = query.where(model.user_id.in_(ids))
            if _kept(model, scope) is not None:
                query = query.where(_kept(model, scope))
            counts[model.__tablename__] = db.scalar(query) or 0
    if "consolidation" in scopes:
        query = select(func.count()).select_from(EpisodicMemory).where(EpisodicMemory.context["source"].astext == "game")
        if ids is not None:
            query = query.where(EpisodicMemory.user_id.in_(ids))
        counts["game_episodes"] = db.scalar(query) or 0
    return counts
