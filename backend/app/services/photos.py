"""Photos the user attaches in the app chat, as she sees them.

She sees the picture itself, on the message it came with, while that message is recent (``in_view``); after that the
message keeps only the photo's id, and she can open it again with ``look_at_photo`` (app/ai/tools/photos). The stored
photo (services/image_store.py) is never changed: what a model reads is a smaller JPEG copy made here.

Each photo also gets a description, written once in the background (``run_once``, the ``photos`` worker) and kept on its
message (``chat_messages.photo_notes``). It stands in for the picture once that leaves her history, looking back reads
it beside the message (never as the user's words), and transcript search finds the photo by it.
"""
from __future__ import annotations

import base64
import io
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from PIL import Image
from sqlalchemy import cast, delete, func, select
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.db.models import ChatMessage, ChatMessageEmbedding, Conversation
from app.db.session import SessionLocal
from app.services import image_store

log = logging.getLogger(__name__)

# A photo stays a picture for at least this many messages after it was sent.
SHOWN_FOR = 10
# ...and at most this many pictures are carried at once, the newest messages first (a message's photos stay together).
SHOWN_MOST = 12
LONG_EDGE = 1536
QUALITY = 85
MAX_TRIES = 4
RETRY = timedelta(seconds=30)  # doubled each time
DESCRIPTION_CHARS = 800
# Looking back waits this long at most for a photo's description, then goes on without it.
WAIT_FOR = timedelta(hours=1)


@lru_cache(maxsize=48)
def jpeg_b64(user_id: uuid.UUID, image_id: str) -> str:
    """The photo as a model reads it. The same bytes each time, so OpenAI's prompt cache can serve it."""
    data, _ = image_store.read_bytes(user_id, image_id)
    with Image.open(io.BytesIO(data)) as image:
        image = image.convert("RGB")
        image.thumbnail((LONG_EDGE, LONG_EDGE))
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=QUALITY)
    return base64.b64encode(out.getvalue()).decode()


def load(user_id: uuid.UUID, image_ids: Sequence[str]) -> list[dict]:
    """``{"id", "jpeg_b64"}`` per photo that can be read; one that can't is left out."""
    out = []
    for image_id in image_ids:
        try:
            # Checked every time: a deleted photo must not come back from the cache.
            if image_store.exists(user_id, image_id):
                out.append({"id": image_id, "jpeg_b64": jpeg_b64(user_id, image_id)})
        except Exception:  # noqa: BLE001 - a photo that can't be read never fails her turn
            log.exception("photos: could not read %s", image_id)
    return out


def in_view(rows: Sequence[ChatMessage], *, step: int, current: uuid.UUID | None = None) -> set[uuid.UUID]:
    """The messages whose photos she still sees as pictures. The boundary moves every ``step`` messages, not every
    message (as the history window does), so older pictures leave together and the prompt cache holds between."""
    sequences = [m.conversation_sequence for m in rows if m.conversation_sequence is not None]
    base = ((max(sequences) - SHOWN_FOR) // step) * step if sequences else 0
    out: set[uuid.UUID] = set()
    count = 0
    for message in reversed(rows):
        if not message.image_ids:
            continue
        recent = message.conversation_sequence is None or message.conversation_sequence > base
        if message.id == current or (recent and count + len(message.image_ids) <= SHOWN_MOST):
            out.add(message.id)
            count += len(message.image_ids)
        else:
            break
    return out


def label(message: ChatMessage, shown: Sequence[str], user_id: uuid.UUID) -> str:
    """The line a message with photos carries in her history: what each showed, once she no longer sees it."""
    notes = descriptions(message)

    def one(image_id: str) -> str:
        if image_id in shown:
            return f"{image_id}: shown here"
        if not image_store.exists(user_id, image_id):
            return f"{image_id}: deleted"
        return f"{image_id}: {notes[image_id]}" if image_id in notes else image_id

    noun = "Photo" if len(message.image_ids) == 1 else f"{len(message.image_ids)} photos"
    return f"[{noun} attached (id {'; id '.join(one(i) for i in message.image_ids)})]"


# --------------------------------------------------------------------------- #
# What a photo shows, in words
# --------------------------------------------------------------------------- #


def to_describe(image_ids: Sequence[str]) -> dict:
    """``photo_notes`` of a new message: every photo waiting for its description."""
    return {image_id: {"tries": 0} for image_id in image_ids}


def descriptions(message: ChatMessage) -> dict[str, str]:
    return {i: n["text"] for i, n in (message.photo_notes or {}).items() if n.get("text")}


def described(message: ChatMessage) -> str:
    """What the photos on this message show, one after another; empty when there are none or none is described."""
    return " ".join(f"[A photo they sent shows: {text}]" for text in descriptions(message).values())


def has_description():
    """SQL: a message with at least one photo described."""
    return func.jsonb_path_exists(ChatMessage.photo_notes, cast("$.*.text", JSONPATH))


def _waiting():
    return ChatMessage.photo_notes.is_not(None) & func.jsonb_path_exists(
        ChatMessage.photo_notes, cast(f"$.* ? (!exists(@.text) && @.tries < {MAX_TRIES})", JSONPATH))


def still_describing(db: Session, conversation_id: uuid.UUID, after: int, now: datetime) -> bool:
    """A photo in this chat past this message is still waiting for its description, and it's worth waiting for."""
    since = (now - WAIT_FOR).astimezone(timezone.utc).replace(tzinfo=None)  # created_at is kept without a zone
    return db.scalar(select(ChatMessage.id).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.conversation_sequence > after,
        ChatMessage.created_at > since, _waiting()).limit(1)) is not None


def run_once(describe=None) -> bool:
    """Describe one photo that's waiting (the ``photos`` worker). True when there was one to do."""
    from app.ai.vision import describe_photo

    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        rows = db.execute(select(ChatMessage, Conversation.user_id).join(
            Conversation, Conversation.id == ChatMessage.conversation_id).where(_waiting())
            .order_by(ChatMessage.created_at.desc()).limit(50)).all()
        due = next(((m.id, user_id, image_id) for m, user_id in rows for image_id, note in m.photo_notes.items()
                    if not note.get("text") and note.get("tries", 0) < MAX_TRIES
                    and note.get("next", 0) <= now.timestamp()), None)
    if due is None:
        return False
    message_id, user_id, image_id = due
    text = None
    try:
        picture = jpeg_b64(user_id, image_id)
        text = " ".join((describe or describe_photo)(picture).split())[:DESCRIPTION_CHARS] or None
    except image_store.ImageNotFoundError:
        pass  # deleted meanwhile: its note goes below
    except Exception as exc:  # noqa: BLE001 - tried again later; the message stands without it
        log.warning("photos: describing %s failed: %s", image_id, type(exc).__name__)
    with SessionLocal() as db:
        message = db.get(ChatMessage, message_id, with_for_update=True)
        if message is None or image_id not in (message.photo_notes or {}):
            return True
        if not image_store.exists(user_id, image_id):
            _drop(db, message, image_id)
        elif text:
            message.photo_notes[image_id] = {"text": text}
            _changed(db, message)
        else:
            tries = message.photo_notes[image_id].get("tries", 0) + 1
            message.photo_notes[image_id] = {
                "tries": tries, "next": (now + RETRY * 2 ** (tries - 1)).timestamp()}
            flag_modified(message, "photo_notes")
        db.commit()
    return True


def deleted(db: Session, user_id: uuid.UUID, image_id: str) -> None:
    """The user deleted a photo: what it showed goes too. (What she remembers of it by then is hers, as with
    anything they told her.)"""
    jpeg_b64.cache_clear()
    for message in db.scalars(_with_photos(user_id).where(
            ChatMessage.image_ids.contains([image_id])).with_for_update(of=ChatMessage)):
        if image_id in (message.photo_notes or {}):
            _drop(db, message, image_id)
    db.commit()


def _drop(db: Session, message: ChatMessage, image_id: str) -> None:
    message.photo_notes.pop(image_id)
    _changed(db, message)


def _changed(db: Session, message: ChatMessage) -> None:
    """The message reads differently now: search by meaning embeds it again (transcript_search.embed_run_once)."""
    flag_modified(message, "photo_notes")
    db.execute(delete(ChatMessageEmbedding).where(ChatMessageEmbedding.message_id == message.id))


@dataclass(frozen=True, slots=True)
class Sent:
    image_id: str
    at: datetime
    words: str
    shows: str | None = None


def any_sent(db: Session, user_id: uuid.UUID) -> bool:
    return db.scalar(_with_photos(user_id).limit(1)) is not None


def newest(db: Session, user_id: uuid.UUID, limit: int) -> list[Sent]:
    """The photos the user sent, newest first, with the words they came with."""
    rows = db.scalars(_with_photos(user_id).order_by(
        ChatMessage.created_at.desc(), ChatMessage.conversation_sequence.desc()).limit(limit))
    out = [_sent(m, image_id)
           for m in rows for image_id in m.image_ids if image_store.exists(user_id, image_id)]
    return out[:limit]


def sent(db: Session, user_id: uuid.UUID, image_id: str) -> Sent | None:
    """This photo, if it's one the user sent in their chat (never a screen frame or another stored image)."""
    m = db.scalar(_with_photos(user_id).where(ChatMessage.image_ids.contains([image_id])).limit(1))
    return _sent(m, image_id) if m is not None else None


def _sent(m: ChatMessage, image_id: str) -> Sent:
    return Sent(image_id, m.created_at, " ".join((m.content or "").split()), descriptions(m).get(image_id))


def _with_photos(user_id: uuid.UUID):
    return (select(ChatMessage).join(Conversation, Conversation.id == ChatMessage.conversation_id)
            .where(Conversation.user_id == user_id, ChatMessage.role == "user",
                   func.jsonb_typeof(ChatMessage.image_ids) == "array"))
