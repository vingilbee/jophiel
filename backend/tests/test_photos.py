"""Photos in the app chat (services/photos.py): she sees the picture on recent messages, then opens it by id."""
from __future__ import annotations

import asyncio
import io
import uuid

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from PIL import Image
from pydantic import ValidationError

from app.ai.messages import to_lc_messages
from app.ai.tools.desktop_control.tools import PHOTO_ARTIFACT_KEY, screenshot_hook
from app.ai.tools.photos import build_photo_tools
from app.schemas.chat import ChatRunRequest
from app.services import chat as chat_service
from app.services import image_store, photos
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
