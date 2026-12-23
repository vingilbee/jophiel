"""Photos in the app chat (services/photos.py): she sees the picture on recent messages, then opens it by id."""
from __future__ import annotations

import asyncio
import io
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from PIL import Image
from pydantic import ValidationError
from sqlalchemy.orm.attributes import flag_modified

from app.ai import memory_writer as W
from app.ai.messages import to_lc_messages
from app.ai.tools.desktop_control.tools import PHOTO_ARTIFACT_KEY, screenshot_hook
from app.ai.tools.photos import build_photo_tools
from app.schemas.chat import ChatRunRequest
from app.db.models import MemoryWrite
from app.services import chat as chat_service
from app.services import chat_look_back, image_store, memory_writer, photos, transcript_search
from db_support import create_conversation, create_user, database, db_env  # noqa: F401


@pytest.fixture
def chat(db_env):
    with db_env.db() as db:
        user = create_user(db)
        conversation = create_conversation(db, user)
        conversation.title = None
        db.commit()

        def photo(size=(3000, 2000)) -> str:
            out = io.BytesIO()
            Image.new("RGB", size, "green").save(out, format="JPEG")
            return image_store.save_bytes(user.id, out.getvalue(), content_type="image/jpeg").image_id

        def say(content="", image_ids=(), role="user"):
            return chat_service.add_message(db, conversation=conversation, role=role, content=content,
                                            image_ids=list(image_ids), turn_id=uuid.uuid4())

        def history(**kw):
            return chat_service.get_history(db, conversation=conversation, records=True, zone="UTC", **kw)

        yield type("Chat", (), {"db": db, "user": user, "conversation": conversation, "photo": staticmethod(photo),
                                "say": staticmethod(say), "history": staticmethod(history)})


def with_pictures(history):
    return [t for t in history if t.get("photos")]


def test_a_photo_with_no_words_is_a_message_and_she_sees_the_picture(chat):
    first = chat.photo()
    message = chat.say(image_ids=[first])
    [turn] = chat.history(current_message_id=message.id)
    assert turn["content"] == f"[Photo attached (id {first}: shown here)]"
    [human] = [m for m in to_lc_messages([turn]) if isinstance(m, HumanMessage)]
    pictures = [b for b in human.content if b["type"] == "image_url"]
    assert len(pictures) == 1 and pictures[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(__import__("base64").b64decode(turn["photos"][0]["jpeg_b64"]))) as seen:
        assert max(seen.size) == photos.LONG_EDGE
    assert chat.conversation.title is None  # words name a conversation, not an empty message


def test_a_picture_stays_for_the_next_messages_then_leaves_its_id(chat):
    first = chat.photo()
    chat.say("look", [first])
    for i in range(photos.SHOWN_FOR - 1):
        chat.say(f"line {i}", role="assistant" if i % 2 == 0 else "user")
        assert with_pictures(chat.history()), i
    for i in range(chat_service.HISTORY_STEP + 1):
        chat.say(f"more {i}", role="assistant" if i % 2 == 0 else "user")
    history = chat.history()
    assert not with_pictures(history)
    assert history[0]["content"] == f"look\n\n[Photo attached (id {first})]"


def test_what_was_sent_reads_the_same_from_one_turn_to_the_next(chat):
    chat.say("look", [chat.photo()])
    chat.say("nice", role="assistant")
    before = chat.history()
    chat.say("and?")
    assert [(t["content"], t.get("photos")) for t in chat.history()[:2]] == \
        [(t["content"], t.get("photos")) for t in before]


def test_only_so_many_pictures_at_once_newest_first(chat):
    for _ in range(3):
        chat.say("batch", [chat.photo((40, 40)) for _ in range(6)])
    shown = [bool(t.get("photos")) for t in chat.history()]
    assert shown == [False, True, True]


def test_a_deleted_photo_is_said_to_be(chat):
    first = chat.photo()
    chat.say("look", [first])
    assert with_pictures(chat.history())
    image_store.delete_image(chat.user.id, first)
    [turn] = chat.history()
    assert "photos" not in turn and "deleted" in turn["content"]


def test_other_readers_of_a_history_get_text_only(chat):
    chat.say("look", [chat.photo()])
    [turn] = chat_service.get_history(chat.db, conversation=chat.conversation)
    assert "photos" not in turn


def test_she_opens_an_older_photo_and_only_ones_they_sent(chat, db_env):
    first = chat.photo()
    chat.say("my cat", [first])
    stored_only = chat.photo()
    [look] = build_photo_tools(chat.user.id, zone="Europe/London")

    def call(photo_id=""):
        return asyncio.run(look.ainvoke({"name": "look_at_photo", "args": {"photo_id": photo_id}, "id": "c1",
                                         "type": "tool_call"}))

    listed = call()
    assert first in listed.content and "my cat" in listed.content and stored_only not in listed.content
    assert "sent no photo" in call(stored_only).content and "sent no photo" in call("../x").content
    opened = call(first)
    assert opened.artifact[PHOTO_ARTIFACT_KEY]["jpeg_b64"]
    out = screenshot_hook({"messages": [HumanMessage("hi"), AIMessage(""), opened]})["llm_input_messages"]
    assert isinstance(out[-1], HumanMessage) and "Photos the user sent you" in out[-1].content[0]["text"]
    assert out[-1].content[-1]["type"] == "image_url"


def test_screenshots_keep_their_own_note_beside_an_opened_photo():
    def tool(key, n):
        return ToolMessage("ok", tool_call_id=str(n), artifact={key: {"id": f"s{n}", "jpeg_b64": "x"}})
    out = screenshot_hook({"messages": [tool("desktop_screenshot", 1), tool(PHOTO_ARTIFACT_KEY, 2)]})
    notes = [m.content[0]["text"] for m in out["llm_input_messages"] if isinstance(m, HumanMessage)]
    assert len(notes) == 2 and "your own tools" in notes[0] and "Photos the user sent" in notes[1]


def test_an_empty_message_needs_an_attachment():
    assert ChatRunRequest(type="run", image_ids=["a" * 16]).content == ""
    with pytest.raises(ValidationError):
        ChatRunRequest(type="run", content="")


# What a photo shows, in words


def describe(chat, answer="A grey cat asleep on a laptop."):
    def model(_picture):
        if isinstance(answer, Exception):
            raise answer
        return answer
    worked = photos.run_once(model)
    chat.db.expire_all()
    return worked


def test_a_photo_is_described_once_and_stands_in_for_the_picture(chat):
    first = chat.photo()
    message = chat.say("look", [first])
    assert describe(chat) and not describe(chat)
    assert photos.descriptions(message) == {first: "A grey cat asleep on a laptop."}
    assert "grey cat" not in chat.history()[0]["content"]  # she still sees the picture itself
    for i in range(photos.SHOWN_FOR + chat_service.HISTORY_STEP):
        chat.say(f"more {i}", role="assistant" if i % 2 == 0 else "user")
    assert chat.history()[0]["content"] == f"look\n\n[Photo attached (id {first}: A grey cat asleep on a laptop.)]"


def test_a_failed_description_is_tried_again_later_then_left(chat):
    first = chat.photo()
    message = chat.say("look", [first])
    now = datetime.now(timezone.utc)
    assert photos.still_describing(chat.db, chat.conversation.id, 0, now)
    for _ in range(photos.MAX_TRIES):
        assert describe(chat, RuntimeError("down"))
        assert not describe(chat)  # not again before its time
        message.photo_notes[first]["next"] = 0
        flag_modified(message, "photo_notes")
        chat.db.commit()
    assert not describe(chat)
    assert not photos.still_describing(chat.db, chat.conversation.id, 0, now)


def test_deleting_a_photo_deletes_its_words(chat):
    first = chat.photo()
    message = chat.say("look", [first])
    describe(chat)
    image_store.delete_image(chat.user.id, first)
    photos.deleted(chat.db, chat.user.id, first)
    chat.db.expire_all()
    assert message.photo_notes == {}
    waiting = chat.photo()
    other = chat.say("and this", [waiting])
    image_store.delete_image(chat.user.id, waiting)
    assert describe(chat) and other.photo_notes == {}


def test_a_photo_is_found_by_what_it_shows_and_embedded_again(chat, monkeypatch):
    monkeypatch.setattr("app.services.recall.embed", lambda _q: None)
    first = chat.photo()
    message = chat.say("look at her", [first])
    empty = chat.say("", [chat.photo()])
    now = datetime.now(timezone.utc)
    embedded: list[str] = []

    def embed(texts):
        embedded.extend(texts)
        return [[1.0, 0.0]] * len(texts)

    assert transcript_search.embed_run_once(embed)
    assert embedded == ["look at her"]
    describe(chat, "A bicycle by a canal.")  # the newest first
    describe(chat)
    found = transcript_search.search(chat.db, chat.user.id, "grey cat", now=now)
    assert [r.ref.id for r in found.records] == [str(message.id)]
    assert "[A photo they sent shows: A grey cat" in found.records[0].content
    assert transcript_search.search(chat.db, chat.user.id, "bicycle", now=now).records[0].ref.id == str(empty.id)
    assert transcript_search.embed_run_once(embed) and any("grey cat" in t for t in embedded[1:])


def test_looking_back_reads_a_photo_as_what_it_shows_never_as_their_words(chat):
    message = chat.say("this is my sister", [chat.photo()])
    row = MemoryWrite(user_id=chat.user.id, conversation_id=chat.conversation.id, from_sequence=1,
                      through_sequence=99)
    later = datetime.now(timezone.utc) + timedelta(minutes=30)
    assert chat_look_back.due_app(chat.db, later) == []  # it waits for the description
    describe(chat, "Two people at a beach.")
    assert len(chat_look_back.due_app(chat.db, later)) == 1
    [m] = memory_writer.app_stretch(chat.db, row).messages
    assert m.text == "this is my sister" and "beach" in m.photo and m.source == {"app": str(message.id)}
    assert "this is my sister [A photo they sent shows: Two people at a beach.]" in \
        W.render(memory_writer.app_stretch(chat.db, row))
    assert "beach" in chat_look_back.understanding(chat.db, row).lines[0].text
