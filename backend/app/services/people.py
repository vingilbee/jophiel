"""The people she knows, as one table (PLAN_PEOPLE.md, phase 1: PLAN_PEOPLE_P1.md).

``memory_entities`` is the people table. The owner has a row of their own (``owner_entity``: id = user_id, so a
fact about them is ``entity_id == user_id``); every person she can tell apart on the phone has one
(``phone_people.entity_id``, made with them); people the owner talks about have theirs (services/memory_entities.py).

**Links** (``person_links``): when she finds two rows to be one person ("that was my sister texting", "it's me, new
number"), ``link`` records it; ``unlink`` undoes it. Whether two are one is her judgement (her tools, and phase 2's
memory writer), never code's: nothing here compares names to decide it. A link moves nothing: ``linked`` follows
live links (transitively) when a person is read, so an undo leaves each side exactly what it had. Each link keeps
whose word it rests on (``basis``: ``owner``, ``seen``, ``claimed``), shown wherever it's read. Linking someone to
the owner has no stricter rule here; the owner's word counts only from their own message in the app.

**Phone-scoped reads** (``owner_side=False``, ``phone_scope``) remain for the readers that ask for them (a phone
note's reviewer never reads the owner's side). Her phone wakes read people openly (PLAN_PEOPLE_P3.md: information
open); a link she makes there stays that conversation's record. A link to the owner never makes anyone's words count
as the owner's: nobody uses the owner's phone through her (control closed).

**Forgetting** (``forget``): one call takes a person: their row, their facts, notes and phone records, and their
links (a person they were linked to stays). Since phase 2 (PLAN_PEOPLE_P2.md) it takes everything that came from
them too: facts and episodes about them or told by them ("Dan quit", told by Theo, goes with Theo), their requests
to let something go, and their lines in the memory writer's trace. The owner's privacy switch, never hers.

**How she knows someone** (``known_how``): ``talked`` (the owner, someone on the phone) or ``heard`` (only talked
about), read from what points at the row: no column of its own.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    EpisodicMemory, MemoryEntity, PersonLink, PhoneConversation, PhoneConversationMember, PageLine, PhonePerson,
    PracticeNote, SemanticMemory, ensure_owner_row, ensure_self_row, self_id,
)

BASES = ("owner", "seen", "claimed")
ENTITY_PREFIX = "entity:"
OWNER_WORDS = {"the user", "user", "the owner", "owner", "your owner"}
SHOWN = 8  # matches listed when a name fits several


class PeopleError(Exception):
    """A link or a forget that can't be done, said in words she can relay."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# --------------------------------------------------------------------------- #
# The owner
# --------------------------------------------------------------------------- #


def owner_entity(db: Session, user_id: uuid.UUID) -> MemoryEntity:
    """The owner's row (made if it isn't there yet)."""
    ensure_owner_row(db.connection(), user_id)
    entity = db.get(MemoryEntity, user_id)
    assert entity is not None and entity.is_owner
    return entity


def self_entity(db: Session, user_id: uuid.UUID) -> MemoryEntity:
    """Her own row (PLAN_HER_LIFE.md), made if it isn't there yet. Never one of the people she knows: nothing that
    lists people shows it, nothing erases it; what she keeps about herself points at it."""
    ensure_self_row(db.connection(), user_id)
    entity = db.get(MemoryEntity, self_id(user_id))
    assert entity is not None and entity.is_self
    return entity


def is_self(user_id: uuid.UUID, entity_id: uuid.UUID | None) -> bool:
    return entity_id is not None and entity_id == self_id(user_id)


def is_owner(user_id: uuid.UUID, entity_id: uuid.UUID | None) -> bool:
    return entity_id is not None and entity_id == user_id


def subject(fact: SemanticMemory) -> uuid.UUID | None:
    """Who a fact is about besides the owner: None for the owner's own (or a fact from before the owner had a row),
    as every reader took a fact with no entity before phase 1."""
    return None if fact.entity_id is None or fact.entity_id == fact.user_id else fact.entity_id


def known_how(db: Session, user_id: uuid.UUID, entity_ids) -> dict[uuid.UUID, str]:
    """How she knows each of these people (PLAN_PEOPLE_P2.md): ``talked`` (the owner, or someone she sees writing on
    the phone) or ``heard`` (someone only talked about). Derived from what points at the row."""
    ids = {e for e in entity_ids if e is not None}
    if not ids:
        return {}
    phone = set(db.scalars(select(PhonePerson.entity_id).where(PhonePerson.user_id == user_id,
                                                               PhonePerson.entity_id.in_(ids))))
    return {e: "talked" if is_owner(user_id, e) or e in phone else "heard" for e in ids}


# --------------------------------------------------------------------------- #
# Who someone is, in words
# --------------------------------------------------------------------------- #


def handle(entity_id: uuid.UUID | str) -> str:
    """A short handle for a person not on the phone ("entity:3fa2c1d0"); phone people keep theirs ("person:…")."""
    return ENTITY_PREFIX + hashlib.sha256(str(entity_id).encode()).hexdigest()[:8]


@dataclass(frozen=True)
class Who:
    entity: MemoryEntity
    phone: PhonePerson | None

    @property
    def id(self) -> uuid.UUID:
        return self.entity.id

    def text(self) -> str:
        """How she reads them in a tool's answer."""
        from app.services import memory_entities, phone_people

        if self.entity.is_owner:
            return "the user"
        if self.entity.is_self:
            return "you"
        if self.phone is not None:
            name = phone_people._clean(self.phone.display_name, 40) or "someone"
            return f'"{name}" on their phone [{phone_people.handle(self.phone.id)}]'
        return f"{memory_entities.label(self.entity)} [{handle(self.entity.id)}]"


def _who(db: Session, entities: list[MemoryEntity]) -> list[Who]:
    ids = [e.id for e in entities]
    phones = {p.entity_id: p for p in db.scalars(select(PhonePerson).where(PhonePerson.entity_id.in_(ids)))} \
        if ids else {}
    return [Who(e, phones.get(e.id)) for e in entities]


def who(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID) -> Who | None:
    entity = db.get(MemoryEntity, entity_id)
    if entity is None or entity.user_id != user_id:
        return None
    return _who(db, [entity])[0]


def _people(db: Session, user_id: uuid.UUID) -> list[MemoryEntity]:
    """The people she knows (the owner among them); never her own row."""
    return list(db.scalars(select(MemoryEntity).where(
        MemoryEntity.user_id == user_id, MemoryEntity.kind == "person", MemoryEntity.status == "active",
        ~MemoryEntity.is_self)
        .order_by(MemoryEntity.updated_at.desc())))


def _scoped_phone(db: Session, user_id: uuid.UUID, conversation_id: str) -> list[PhonePerson]:
    """The people who have written in one phone conversation (the opaque id)."""
    return list(db.scalars(select(PhonePerson).join(
        PhoneConversationMember, PhoneConversationMember.person_id == PhonePerson.id).join(
        PhoneConversation, PhoneConversation.id == PhoneConversationMember.conversation_id).where(
        PhonePerson.user_id == user_id, PhonePerson.status == "active",
        PhoneConversation.user_id == user_id, PhoneConversation.conversation_id == conversation_id)))


def resolve(db: Session, user_id: uuid.UUID, words: str, *, phone_scope: str | None = None) -> list[Who]:
    """The people she means: "the user", a handle she was shown ("person:7c1e2a9b", "entity:3fa2c1d0"), or a
    name or what they are to the user ("Nora", "their sister Nora"): exact first, else a part of it. This only
    finds who she named; it never decides two are one. ``phone_scope``: a phone-scoped wake looks only at the
    people in that conversation (and "the user")."""
    from app.services import memory_entities, phone_people

    wanted = " ".join((words or "").split())
    needle = wanted.casefold()
    if not needle:
        return []
    if needle in OWNER_WORDS:
        return _who(db, [owner_entity(db, user_id)])
    if phone_scope is not None:
        phones = _scoped_phone(db, user_id, phone_scope)
        if needle.startswith(phone_people.HANDLE_PREFIX):
            found = [p for p in phones if phone_people.handle(p.id).startswith(needle)]
        else:
            names = {p.id: [n.casefold() for n in [p.display_name, *(p.names or [])] if n] for p in phones}
            found = [p for p in phones if needle in names[p.id]] or [
                p for p in phones if any(needle in n for n in names[p.id])]
        by_entity = {e.id: e for e in db.scalars(select(MemoryEntity).where(
            MemoryEntity.id.in_([p.entity_id for p in found]), MemoryEntity.status == "active"))} if found else {}
        return [Who(by_entity[p.entity_id], p) for p in found if p.entity_id in by_entity]
    people = _people(db, user_id)
    if needle.startswith(phone_people.HANDLE_PREFIX):
        entity_ids = {p.entity_id for p in phone_people.resolve(db, user_id, wanted)}
        return _who(db, [e for e in people if e.id in entity_ids])
    if needle.startswith(ENTITY_PREFIX):
        return _who(db, [e for e in people if handle(e.id).startswith(needle)])
    whos = _who(db, people)

    def names(w: Who) -> list[str]:
        e = w.entity
        out = [e.name, *((e.metadata_ or {}).get("names") or [])]
        if not e.is_owner:
            out.append(memory_entities.label(e))
            if e.relation and e.name:
                out.append(f"{e.relation} {e.name}")
            if e.relation:
                out.append(f"their {e.relation}")
        if w.phone is not None:
            out += [w.phone.display_name, *(w.phone.names or [])]
        return [" ".join(n.split()).casefold() for n in out if n]

    exact = [w for w in whos if needle in names(w)]
    return exact or [w for w in whos if any(needle in n for n in names(w))]


# --------------------------------------------------------------------------- #
# Links
# --------------------------------------------------------------------------- #


def _pair(a: uuid.UUID, b: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    return (a, b) if str(a) < str(b) else (b, a)


APP = ""  # the place of a link made in the app (no phone conversation)


def _place(query, place: str | None):
    """Only links made in one place: ``APP`` (the app), a phone conversation's opaque id; None: anywhere."""
    if place is None:
        return query
    if place == APP:
        return query.where(PersonLink.phone_conversation_id.is_(None))
    return query.where(PersonLink.phone_conversation_id == place)


def _live(db: Session, user_id: uuid.UUID, conversation: str | None = None) -> list[PersonLink]:
    """Live links; ``conversation``: only those made in that place (``APP`` or a phone conversation)."""
    query = _place(select(PersonLink).where(PersonLink.user_id == user_id, PersonLink.undone_at.is_(None)),
                   conversation)
    return list(db.scalars(query.order_by(PersonLink.created_at)))


def linked(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, *, owner_side: bool = True,
           conversation: str | None = None, bases: tuple[str, ...] | None = None) -> set[uuid.UUID]:
    """Everyone this person is (themselves included), by live links followed transitively. ``owner_side=False``
    (a phone-scoped read): never the owner's row, nor anyone reached only through it. ``bases``: only links resting
    on these (a let-go request reaches an old number only through ``owner`` / ``seen``, never ``claimed``)."""
    edges: dict[uuid.UUID, set[uuid.UUID]] = {}
    for row in _live(db, user_id, conversation):
        if bases is not None and row.basis not in bases:
            continue
        edges.setdefault(row.entity_a, set()).add(row.entity_b)
        edges.setdefault(row.entity_b, set()).add(row.entity_a)
    seen = {entity_id}
    todo = [entity_id]
    while todo:
        current = todo.pop()
        if not owner_side and is_owner(user_id, current):
            continue
        for other in edges.get(current, ()):
            if other in seen or (not owner_side and is_owner(user_id, other)):
                continue
            seen.add(other)
            todo.append(other)
    if not owner_side:
        seen.discard(user_id)
    return seen


def _owners_message(db: Session, user_id: uuid.UUID, message_id: uuid.UUID | None) -> bool:
    """The message is the owner's own, in a conversation of theirs in the app (what ``basis="owner"`` rests on)."""
    from app.db.models import ChatMessage, Conversation

    if message_id is None:
        return False
    message = db.get(ChatMessage, message_id)
    if message is None or message.role != "user":
        return False
    conversation = db.get(Conversation, message.conversation_id)
    return conversation is not None and conversation.user_id == user_id


def _check_person(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID) -> MemoryEntity:
    if is_owner(user_id, entity_id):
        return owner_entity(db, user_id)
    entity = db.get(MemoryEntity, entity_id)
    if entity is None or entity.user_id != user_id or entity.status != "active" or entity.is_self:
        raise PeopleError("that isn't someone you know")
    if entity.kind != "person":
        raise PeopleError(f"{entity.name or entity.relation} isn't a person")
    return entity


def link(db: Session, user_id: uuid.UUID, a: uuid.UUID, b: uuid.UUID, *, basis: str, reason: str,
         message_id: uuid.UUID | None = None, phone_conversation_id: str | None = None,
         scoped: bool = False) -> tuple[PersonLink | None, bool]:
    """Record that two people are one. Returns (the link, made now); (None, False) when they're one already
    (linked through someone else). ``basis``: whose word it rests on; ``owner`` needs the owner's own message.
    ``scoped`` (a phone wake, ``phone_conversation_id`` its conversation): only links made in that conversation
    count, and the link is always its own record (its reason and source kept), even beside one made elsewhere for
    the same pair: what the wake sees, retries and undoes is only ever its own, so nothing tells it another exists.
    Unscoped (the app) likewise counts only links made in the app: the owner's word or what she saw there is kept as
    its own evidence even when a phone claim came first, so undoing the claim on the phone leaves it standing."""
    if basis not in BASES:
        raise PeopleError(f"basis must be one of {', '.join(BASES)}")
    reason = " ".join((reason or "").split())
    if not reason:
        raise PeopleError("say why they're one person")
    if basis == "owner" and not _owners_message(db, user_id, message_id):
        raise PeopleError("the user's word counts only from their own message to you in the app")
    if a == b:
        raise PeopleError("that's the same record already")
    _check_person(db, user_id, a)
    _check_person(db, user_id, b)
    first, second = _pair(a, b)
    if scoped and not phone_conversation_id:
        raise PeopleError("a phone wake's link needs its conversation")
    conversation = phone_conversation_id or APP  # the place this link is made in: one record per pair there

    def live_pair() -> PersonLink | None:
        query = _place(select(PersonLink).where(
            PersonLink.user_id == user_id, PersonLink.entity_a == first, PersonLink.entity_b == second,
            PersonLink.undone_at.is_(None)), conversation)
        return db.scalars(query.order_by(PersonLink.created_at)).first()

    existing = live_pair()
    if existing is not None:
        return existing, False
    if b in linked(db, user_id, a, conversation=conversation):
        return None, False
    row = PersonLink(user_id=user_id, entity_a=first, entity_b=second, basis=basis, reason=reason[:1000],
                     message_id=message_id, phone_conversation_id=phone_conversation_id)
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        # The same pair linked at the same moment from the same place (uq_person_links_live): theirs stands.
        existing = live_pair()
        if existing is None:
            raise
        return existing, False
    return row, True


def unlink(db: Session, user_id: uuid.UUID, a: uuid.UUID, b: uuid.UUID, *, reason: str,
           conversation: str | None = None) -> PersonLink:
    """Undo the link between two people: each keeps exactly what it had. Only a direct link: two joined through
    someone else are told apart by undoing the link that joined them (``links_of`` names it). ``conversation`` (a
    phone wake): only a link made in that conversation can be found or undone there; any other reads as no link.
    Unscoped (the app): every live record of the pair is undone."""
    reason = " ".join((reason or "").split())
    if not reason:
        raise PeopleError("say why they're not one person")
    first, second = _pair(a, b)
    query = select(PersonLink).where(
        PersonLink.user_id == user_id, PersonLink.entity_a == first, PersonLink.entity_b == second,
        PersonLink.undone_at.is_(None))
    if conversation is not None:
        query = query.where(PersonLink.phone_conversation_id == conversation)
    rows = list(db.scalars(query.order_by(PersonLink.created_at).with_for_update()))
    if not rows:
        through = b in linked(db, user_id, a, conversation=conversation)
        raise PeopleError("they're joined only through someone else: undo that link instead" if through else
                          "they aren't linked to each other")
    for row in rows:
        _undo(row, reason)
    return rows[0]


def _undo(row: PersonLink, reason: str) -> PersonLink:
    row.undone_at = datetime.now(timezone.utc)
    row.undone_reason = reason[:1000]
    return row


def undo_link(db: Session, user_id: uuid.UUID, link_id: uuid.UUID, *, reason: str) -> PersonLink | None:
    """The owner undoes one link from the System page."""
    row = db.scalar(select(PersonLink).where(PersonLink.id == link_id, PersonLink.user_id == user_id)
                    .with_for_update())
    if row is None:
        return None
    if row.undone_at is None:
        _undo(row, " ".join((reason or "").split()) or "undone by the user")
    return row


def links_of(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, *, owner_side: bool = True) -> list[PersonLink]:
    """The live links among everyone this person is (for reading: who they're linked to, and on whose word).
    ``owner_side=False``: a link of theirs to the owner is shown as itself, but nothing beyond it."""
    group = linked(db, user_id, entity_id, owner_side=owner_side)
    if not owner_side:
        group = group | {user_id}
    return [r for r in _live(db, user_id) if r.entity_a in group and r.entity_b in group
            and (owner_side or not (is_owner(user_id, r.entity_a) and is_owner(user_id, r.entity_b)))]


BASIS_WORDS = {"owner": "the user said so", "seen": "you saw it yourself", "claimed": "only their own word"}


def link_lines(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, *, owner_side: bool = True,
               conversation: str | None = None) -> list[str]:
    """Who else this person is, as she reads it: each link with whose word it rests on. ``conversation`` (a phone
    wake's prompt, the phone's opaque id): only this person's own links made in that conversation, since a link
    made elsewhere (in the app chat) carries the owner's private labels and her reasons from there."""
    if conversation is not None:
        rows = [r for r in _live(db, user_id) if entity_id in (r.entity_a, r.entity_b)
                and r.phone_conversation_id == conversation]
    else:
        rows = links_of(db, user_id, entity_id, owner_side=owner_side)
    if not rows:
        return []
    ids = {r.entity_a for r in rows} | {r.entity_b for r in rows}
    by_id = {w.id: w for w in _who(db, list(db.scalars(select(MemoryEntity).where(MemoryEntity.id.in_(ids)))))}
    return [f"{by_id[r.entity_a].text()} is {by_id[r.entity_b].text()} ({BASIS_WORDS[r.basis]}: {r.reason})"
            for r in rows]


def everyone(db: Session, user_id: uuid.UUID, *, limit: int = 500) -> list[dict]:
    """Everyone she knows besides the owner, newest first, in words, with how she knows them and how much she keeps
    about them or from them: the System page, where the owner can erase one (``forget``). Her own row first
    (PLAN_HER_LIFE.md: what she keeps about herself, read there and erased one memory at a time, never whole)."""
    from app.services import pages

    rows = [self_entity(db, user_id), *[e for e in _people(db, user_id) if not e.is_owner][:limit]]
    ids = [e.id for e in rows]
    how = known_how(db, user_id, ids)
    counts: dict[uuid.UUID, int] = {i: 0 for i in ids}
    for about, told in db.execute(select(EpisodicMemory.entity_id, EpisodicMemory.told_by_entity_id).where(
            EpisodicMemory.user_id == user_id, EpisodicMemory.status == "active",
            or_(EpisodicMemory.entity_id.in_(ids), EpisodicMemory.told_by_entity_id.in_(ids)))):
        for who_ in {about, told} & set(ids):
            counts[who_] += 1
    for line in db.scalars(select(PageLine).where(PageLine.user_id == user_id, PageLine.part == pages.BASICS)):
        for who_ in ({line.entity_id} | pages.tellers(line)) & set(ids):
            counts[who_] += 1
    return [{"id": w.id, "text": SELF_LABEL if w.entity.is_self else w.text(),
             "how": "self" if w.entity.is_self else how.get(w.id, "heard"), "phone": w.phone is not None,
             "memories": counts[w.id], "is_self": w.entity.is_self} for w in _who(db, rows)]


SELF_LABEL = "Jophiel (herself)"


def memories_of(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, *, limit: int = 300) -> list[dict] | None:
    """Every memory about this person or that they told her, newest first, for the owner to read (PLAN_PEOPLE_P3.md,
    Q4/Q13: the owner reads everything). Let go ones included, marked. None when there's no such person."""
    entity = db.scalar(select(MemoryEntity).where(MemoryEntity.id == entity_id, MemoryEntity.user_id == user_id))
    if entity is None:
        return None
    rows: list[dict] = []
    tellers: set[uuid.UUID] = set()
    from app.services import pages

    lines = [r for r in db.scalars(select(PageLine).where(PageLine.user_id == user_id, PageLine.part == pages.BASICS)
                                   .order_by(PageLine.created_at.desc()))
             if r.entity_id == entity_id or entity_id in pages.tellers(r)][:limit]
    episodes = db.scalars(select(EpisodicMemory).where(
        EpisodicMemory.user_id == user_id, EpisodicMemory.status == "active",
        or_(EpisodicMemory.entity_id == entity_id, EpisodicMemory.told_by_entity_id == entity_id))
        .order_by(EpisodicMemory.created_at.desc()).limit(limit))
    for kind, r, text in [*(("fact", r, r.content) for r in lines), *(("episode", r, r.summary) for r in episodes)]:
        tellers |= {r.entity_id, r.told_by_entity_id} - {None}
        rows.append({"id": r.id, "kind": kind, "text": text, "about": r.entity_id,
                     "told_by": r.told_by_entity_id, "basis": r.basis,
                     "always_shown": bool(getattr(r, "always_shown", False)),
                     "let_go": r.let_go_at is not None, "created_at": r.created_at})
    names = {w.id: "Jophiel" if w.entity.is_self else w.text() for w in _who(db, list(db.scalars(select(MemoryEntity).where(
        MemoryEntity.id.in_(list(tellers))))))} if tellers else {}
    for row in rows:
        row["about"] = names.get(row["about"]) if row["about"] else None
        row["told_by"] = names.get(row["told_by"]) if row["told_by"] else None
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows[:limit]


def erase_own_memory(db: Session, user_id: uuid.UUID, memory_id: uuid.UUID) -> bool:
    """The owner erases one memory she keeps about herself (PLAN_HER_LIFE.md, agreed 8): gone for good, in the
    caller's transaction. Only hers: a memory about anyone else is erased with its person. Never rewritten."""
    mine = self_id(user_id)
    for model in (PageLine, EpisodicMemory):
        row = db.scalar(select(model).where(model.id == memory_id, model.user_id == user_id, model.entity_id == mine))
        if row is not None:
            db.delete(row)
            db.flush()
            return True
    return False


def inspect(db: Session, user_id: uuid.UUID, *, include_undone: bool = True, limit: int = 200) -> list[dict]:
    """Every link, newest first, with both people in words: the System page."""
    query = select(PersonLink).where(PersonLink.user_id == user_id)
    if not include_undone:
        query = query.where(PersonLink.undone_at.is_(None))
    rows = list(db.scalars(query.order_by(PersonLink.created_at.desc()).limit(limit)))
    ids = {r.entity_a for r in rows} | {r.entity_b for r in rows}
    by_id = {w.id: w for w in _who(db, list(db.scalars(select(MemoryEntity).where(MemoryEntity.id.in_(ids)))))} \
        if ids else {}

    def side(entity_id: uuid.UUID) -> dict:
        w = by_id.get(entity_id)
        if w is None:
            return {"id": entity_id, "text": "someone forgotten", "owner": False, "phone": False}
        return {"id": entity_id, "text": w.text(), "owner": w.entity.is_owner, "phone": w.phone is not None}

    return [{"id": r.id, "a": side(r.entity_a), "b": side(r.entity_b), "basis": r.basis, "reason": r.reason,
             "message_id": r.message_id, "phone_conversation_id": r.phone_conversation_id,
             "created_at": r.created_at, "undone_at": r.undone_at, "undone_reason": r.undone_reason} for r in rows]


# --------------------------------------------------------------------------- #
# Notes by person
# --------------------------------------------------------------------------- #


def own_changes(kept: list, rows: dict, own: set[uuid.UUID]) -> tuple[list, list[str]]:
    """A reviewer changes only its own side's notes: a linked person's are read, never rewritten or removed (they
    were written under that side's policy, and an undo must give them back as they were). ``kept``: the checked
    changes; ``rows``: note id -> row; ``own``: the people (entity ids) this review is about."""
    out, dropped = [], []
    for c in kept:
        if c.action in ("rewrite", "remove") and (rows.get(c.note) is None or rows[c.note].entity_id not in own):
            dropped.append(f"{c.action} {c.note}: a linked person's note, read only here")
        else:
            out.append(c)
    return out, dropped


# --------------------------------------------------------------------------- #
# Forgetting
# --------------------------------------------------------------------------- #


def forget(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID) -> bool:
    """Erase one person, in the caller's transaction: everything about them or that came from them (facts and
    episodes about them or told by them, their requests to let something go, by cascade), their notes, their phone
    records (keys, memberships; her sent text stays without them), what's still open with them (promises,
    questions: closed, their wakes dropped; the rows stay, without them: other records point at them), their links, their row, and their lines in the memory writer's trace. Anyone they were linked to stays as
    they were. Works on someone only heard of as on a phone person. Never the owner."""
    from app.services import conversation_review, memory_writer, pages

    if is_owner(user_id, entity_id):
        raise PeopleError("the user can't be forgotten as a person")
    if is_self(user_id, entity_id):
        raise PeopleError("she can't be forgotten as a person: erase what she keeps about herself one memory at a time")
    entity = db.scalar(select(MemoryEntity).where(MemoryEntity.id == entity_id, MemoryEntity.user_id == user_id))
    if entity is None:
        return False
    for phone in db.scalars(select(PhonePerson).where(PhonePerson.entity_id == entity_id)):
        db.delete(phone)
    conversation_review.forget(db, user_id, entity_id)  # out of her looks back; their watch lines go with the row
    pages.erase_person(db, user_id, entity_id)  # a line others told her too keeps their side
    for model in (SemanticMemory, EpisodicMemory):  # the old facts too, until their table goes
        db.execute(delete(model).where(model.user_id == user_id, or_(model.entity_id == entity_id,
                                                                     model.told_by_entity_id == entity_id)))
    db.execute(delete(PracticeNote).where(PracticeNote.user_id == user_id, PracticeNote.person_id == entity_id))
    _close_items(db, user_id, entity_id)
    db.execute(delete(PersonLink).where(PersonLink.user_id == user_id,
                                        or_(PersonLink.entity_a == entity_id, PersonLink.entity_b == entity_id)))
    db.flush()
    db.delete(entity)
    db.flush()
    memory_writer.erase_trace(user_id, entity_id)
    return True


# What closes an open item of someone forgotten, per kind (the last closed status: given up, never "done").
_FORGOTTEN_STATUS = {"goal": "abandoned", "commitment": "cancelled", "intention": "dropped", "question": "dropped"}


def _close_items(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID) -> None:
    """Open working items with someone being forgotten (PLAN_PEOPLE_P3.md: a promise to Theo is Theo's): closed,
    their wakes dropped. The rows stay (evidence and events point at them); the person column empties with the
    row (``ON DELETE SET NULL``)."""
    from app.db.models import WORKING_ITEM_STATUSES, WorkingItem
    from app.services import coordinator

    now = datetime.now(timezone.utc)
    for item in db.scalars(select(WorkingItem).where(WorkingItem.user_id == user_id,
                                                     WorkingItem.person_id == entity_id,
                                                     WorkingItem.closed_at.is_(None)).with_for_update()):
        closed = WORKING_ITEM_STATUSES.get(item.kind, ((), ("dropped",)))[1]
        item.status = _FORGOTTEN_STATUS.get(item.kind) if _FORGOTTEN_STATUS.get(item.kind) in closed else closed[-1]
        item.status_reason, item.closed_at = "the person it was with was forgotten", now
        coordinator.close_item_wakes(db, user_id, item.id)
