"""One page per person (PLAN_MEMORY_SIMPLE.md, step 2): services/pages.py, how a line is written, changed, disputed,
let go and erased. Real PostgreSQL (``TEST_DATABASE_URL``); no models."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.db.models import MemoryEntity, PageLine
from app.schemas.long_term_memory import MemoryCandidate, TimeReading
from app.services import pages, people
from tests.db_support import create_user, database  # noqa: F401

NOW = datetime(2026, 12, 3, 18, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr(pages, "_embed", lambda text: None)


@pytest.fixture
def world(database):  # noqa: F811
    """The owner, Nora, Ana and Theo."""
    with database() as db:
        user = create_user(db)
        people.owner_entity(db, user.id)
        made = [MemoryEntity(user_id=user.id, kind="person", name=name) for name in ("Nora", "Ana", "Theo")]
        db.add_all(made)
        db.commit()
        yield db, user.id, *(e.id for e in made)


def _phone(n: int) -> dict:
    return {"phone": "c", "event": str(n)}


def _keep(db, user, about, content, *, by, at=NOW, existing=None, corrects=False, kind="fact", importance=0.5,
          key="place:home", n=1, time=None, text=""):
    return pages.keep(
        db, user, MemoryCandidate(kind=kind, normalized_key=key, content=content, importance=importance,
                                  confidence=0.9, time=time),
        entity_id=about, existing=existing, told_by=by, basis=None, sources=[pages.cited(_phone(n), by)],
        user_text=text, said_at=at, corrects=corrects)


def _side(who, says, at, n, **more):
    return pages.side(who, says, by=who, at=at, source=pages.cited(_phone(n), who), **more)


def _disputed(db, user, nora, ana, theo) -> PageLine:
    line = _keep(db, user, nora, "Nora lives in Lisbon.", by=ana).line
    wrote = pages.dispute(db, line, [_side(theo, "Nora lives in Porto.", NOW + timedelta(days=1), 2)])
    assert wrote.how == "disputed"
    return line


def test_a_disagreement_is_one_line_with_both_sides_until_something_settles_it(world) -> None:
    db, user, nora, ana, theo = world
    line = _disputed(db, user, nora, ana, theo)
    assert line.content == "Ana says Nora lives in Lisbon; Theo says Nora lives in Porto. I don't know which."
    # The newest claim never wins for being newest.
    later = NOW + timedelta(days=3)
    assert _keep(db, user, nora, "Nora lives in Porto.", by=theo, at=later, existing=line, corrects=True).how == "open"
    assert len(line.sides) == 2
    wrote = pages.settle(db, line, "Nora lives in Porto.", told_by=nora, sources=[pages.cited(_phone(3), nora)],
                         said_at=later)
    db.commit()
    assert wrote.how == "changed" and line.sides is None and line.content == "Nora lives in Porto."
    assert (line.told_by_entity_id, line.basis) == (nora, "said")
    assert len(line.history[0]["sides"]) == 2  # the old sides are behind it
    assert db.scalar(select(PageLine.id).where(PageLine.entity_id == nora)) == line.id


def test_someone_elses_different_words_never_replace_a_line_without_saying_it_changed(world) -> None:
    db, user, nora, ana, theo = world
    line = _keep(db, user, nora, "Nora lives in Lisbon.", by=ana).line
    assert _keep(db, user, nora, "Nora lives in Porto.", by=theo, at=NOW + timedelta(days=1), existing=line,
                 n=2).how == "disputed"
    other = _keep(db, user, nora, "Nora has a dog.", by=ana, key="pet:dog").line
    # More of the same isn't a disagreement, and the same person updating what they said just changes it.
    assert _keep(db, user, nora, "Nora has a dog called Pixel.", by=theo, at=NOW + timedelta(days=1), existing=other,
                 n=3).how == "changed"
    assert _keep(db, user, nora, "Nora has two dogs.", by=theo, at=NOW + timedelta(days=2), existing=other,
                 n=4).how == "changed"
    assert [h["content"] for h in other.history] == ["Nora has a dog called Pixel.", "Nora has a dog."]


def test_the_same_person_saying_two_things_keeps_both_with_their_dates(world) -> None:
    db, user, nora, ana, theo = world
    line = _keep(db, user, nora, "Nora lives in Porto.", by=theo).line
    pages.dispute(db, line, [_side(theo, "Nora lives in Lisbon.", NOW + timedelta(days=4), 2)])
    assert line.content == ("Theo said on 03 Dec 2026 Nora lives in Porto; Theo said on 07 Dec 2026 Nora lives in "
                            "Lisbon. I don't know which.")
    pages.dispute(db, line, [_side(ana, "Nora lives in Braga.", NOW + timedelta(days=5), 3)])
    pages.dispute(db, line, [_side(ana, "Nora lives in Faro.", NOW + timedelta(days=6), 4, instead=True)])
    assert [s["says"] for s in line.sides] == ["Nora lives in Porto.", "Nora lives in Lisbon.", "Nora lives in Faro."]


def test_older_words_never_overwrite_newer_ones(world) -> None:
    db, user, nora, *_ = world
    line = _keep(db, user, nora, "Nora lives in Lisbon.", by=user).line
    pages.settle(db, line, "Nora lives in Porto.", told_by=user, sources=[], said_at=NOW + timedelta(hours=2),
                 reason="correction", was="Lisbon", now="Porto")
    assert _keep(db, user, nora, "Nora lives in Lisbon.", by=user, at=NOW + timedelta(hours=1), existing=line,
                 corrects=True).how == "older"
    assert line.content == "Nora lives in Porto." and line.history[0]["was"] == "Lisbon"


def test_the_same_thing_three_times_is_one_line_with_three_sources(world) -> None:
    db, user, nora, *_ = world
    line = _keep(db, user, nora, "Nora lives in Porto.", by=user).line
    for n in (2, 3):
        assert _keep(db, user, nora, "Nora lives in Porto", by=user, at=NOW + timedelta(days=n), existing=line,
                     n=n).how == "same"
    assert len(line.sources) == 3 and line.revision == 1 and not line.history


def test_a_pinned_line_never_changes_and_an_edited_one_does_on_the_owners_new_words(world) -> None:
    db, user, nora, ana, theo = world
    later = datetime.now(timezone.utc) + timedelta(days=1)
    line = _keep(db, user, nora, "Nora lives in Lisbon.", by=user).line
    assert pages.edit(db, line, "Nora lives in Porto.") and line.source == "user"
    assert _keep(db, user, nora, "Nora lives in Faro.", by=theo, at=later, existing=line, corrects=True,
                 n=2).how == "disputed"  # someone else never overwrites what the owner wrote
    pages.edit(db, line, "Nora lives in Porto.")
    assert _keep(db, user, nora, "Nora lives in Braga.", by=user, at=later, existing=line, n=3).how == "changed"
    pages.pin(db, line, True)
    much = later + timedelta(days=9)
    assert _keep(db, user, nora, "Nora lives in Rome.", by=user, at=much, existing=line, corrects=True).how == "pinned"
    assert pages.settle(db, line, "Nora lives in Rome.", told_by=user, sources=[], said_at=much).how == "pinned"
    assert pages.dispute(db, line, [_side(theo, "Nora lives in Rome.", much, 5)]).how == "pinned"
    assert line.content == "Nora lives in Braga."


def test_her_own_page_is_erased_from_never_rewritten(world) -> None:
    db, user, *_ = world
    me = people.self_entity(db, user).id
    line = _keep(db, user, me, "I love that song.", by=me, kind="preference").line
    assert not pages.edit(db, line, "I hate that song.") and not pages.pin(db, line, True)
    assert line.content == "I love that song." and not line.pinned


def test_erasing_someone_takes_their_page_and_their_side(world) -> None:
    db, user, nora, ana, theo = world
    shared = _disputed(db, user, nora, ana, theo)
    _keep(db, user, ana, "Ana is a nurse.", by=user, key="job")
    only = _keep(db, user, nora, "Nora quit her job.", by=ana, key="job").line
    both = _keep(db, user, nora, "Nora has a cat.", by=ana, key="pet:cat").line
    _keep(db, user, nora, "Nora has a cat.", by=theo, at=NOW + timedelta(days=1), existing=both, n=7)
    moved = _keep(db, user, theo, "Theo lives in Rome.", by=theo, key="home").line
    _keep(db, user, theo, "Theo lives in Milan.", by=ana, at=NOW + timedelta(days=1), existing=moved, corrects=True, n=8)
    only_id = only.id
    assert pages.erase_person(db, user, ana) == 2
    db.commit()
    assert db.get(PageLine, only_id) is None
    assert not db.scalars(select(PageLine).where(PageLine.entity_id == ana)).all()
    assert shared.content == "Nora lives in Porto." and shared.sides is None and shared.told_by_entity_id == theo
    assert both.content == "Nora has a cat." and both.told_by_entity_id == theo
    assert moved.content == "Theo lives in Rome."  # what Ana said of him went; what he said himself is back
    for line in db.scalars(select(PageLine)):
        assert str(ana) not in f"{line.history}{line.sources}{line.sides}" and "Milan" not in str(line.history)
        assert "Lisbon" not in str(line.history)


def test_letting_go_covers_only_what_they_told_her_and_keeps_it(world) -> None:
    db, user, nora, ana, theo = world
    line = _disputed(db, user, nora, ana, theo)
    apart = pages.let_go(db, line, by=ana, source=_phone(9), group={ana})
    assert apart is not None and apart.id != line.id and apart.let_go_at and "Lisbon" in apart.content
    assert line.content == "Nora lives in Porto." and line.let_go_at is None and "Lisbon" not in str(line.history)
    assert pages.let_go(db, line, by=ana, source=_phone(9), group={ana}) is None  # Theo told her that
    assert pages.let_go(db, line, by=user, source=_phone(9), group=None) is line  # the owner's covers anything
    assert _keep(db, user, nora, "Nora moved.", by=theo, at=NOW + timedelta(days=9), existing=line).how == "let_go"
    assert pages.basics(db, user, {nora}) == []


def test_a_long_page_shows_twenty_with_what_must_be_respected_first(world) -> None:
    db, user, nora, *_ = world
    for n in range(200):
        _keep(db, user, nora, f"Nora fact {n}.", by=user, key=f"fact:{n}", importance=0.9)
    _keep(db, user, nora, "Nora is allergic to nuts.", by=user, key="allergy", kind="constraint", importance=0.1)
    shown = pages.basics(db, user, {nora})
    assert len(shown) == pages.SHOWN and shown[0].content == "Nora is allergic to nuts."
    assert [r.id for r in shown] == [r.id for r in pages.basics(db, user, {nora})]
    assert pages.count(db, user, {nora}) == 201


def test_two_people_with_one_name_never_mix(world) -> None:
    db, user, nora, *_ = world
    other = MemoryEntity(user_id=user, kind="person", name="Nora", relation="coworker")
    db.add(other)
    db.flush()
    _keep(db, user, nora, "Nora lives in Porto.", by=user)
    assert pages.find(db, user, other.id, "place:home") is None
    _keep(db, user, other.id, "Nora lives in Rome.", by=user)
    assert [r.content for r in pages.basics(db, user, {nora})] == ["Nora lives in Porto."]


def test_a_corrected_line_loses_the_time_of_its_old_words(world) -> None:
    db, user, nora, *_ = world
    when = TimeReading(words="in December", start="2026-12-01", end="2026-12-31", precision="month")
    line = _keep(db, user, nora, "Nora moves in December.", by=user, time=when, text="she moves in December").line
    assert line.time_words == "in December" and "in December" in pages.text(db, line)
    _keep(db, user, nora, "Nora isn't moving.", by=user, at=NOW + timedelta(days=1), existing=line, corrects=True)
    db.commit()
    assert line.time_words is None and line.time_inferred is False


def test_the_owners_and_pinned_notes_are_never_rewritten(world) -> None:
    db, user, *_ = world
    note = pages.add_note(db, user, entity_id=user, kind="person", status="to_try", text="Goes quiet when stressed.",
                          evidence="m2", sources=[], said_at=NOW)
    assert pages.rewrite_note(db, note, status="known", text="Goes quiet under pressure.", evidence="m4", sources=[],
                              said_at=NOW)
    assert note.status == "known" and note.history[0]["content"] == "Goes quiet when stressed."
    pages.pin(db, note, True)
    assert not pages.rewrite_note(db, note, status="known", text="x", evidence=None, sources=[], said_at=NOW)
    assert not pages.remove_note(db, note)


def test_a_line_goes_with_its_person(world) -> None:
    db, user, nora, *_ = world
    line_id = _keep(db, user, nora, "Nora lives in Porto.", by=user).line.id
    db.delete(db.get(MemoryEntity, nora))
    db.commit()
    db.expire_all()
    assert db.get(PageLine, line_id) is None and isinstance(line_id, uuid.UUID)
