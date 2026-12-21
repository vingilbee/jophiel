"""Photos the user attaches in the app chat, as she sees them.

She sees the picture itself, on the message it came with, while that message is recent (``in_view``); after that the
message keeps only the photo's id, and she can open it again with ``look_at_photo`` (app/ai/tools/photos). The stored
photo (services/image_store.py) is never changed: what a model reads is a smaller JPEG copy made here.
"""
from __future__ import annotations

import base64
import io
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import ChatMessage, Conversation
from app.services import image_store

log = logging.getLogger(__name__)

# A photo stays a picture for at least this many messages after it was sent.
SHOWN_FOR = 10
# ...and at most this many pictures are carried at once, the newest messages first (a message's photos stay together).
SHOWN_MOST = 12
LONG_EDGE = 1536
QUALITY = 85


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


def label(image_ids: Sequence[str], shown: Sequence[str], user_id: uuid.UUID) -> str:
    """The line a message with photos carries in her history."""
    def one(image_id: str) -> str:
        if image_id in shown:
            return f"{image_id}: shown here"
        return image_id if image_store.exists(user_id, image_id) else f"{image_id}: deleted"

    noun = "Photo" if len(image_ids) == 1 else f"{len(image_ids)} photos"
    return f"[{noun} attached (id {', '.join(one(i) for i in image_ids)})]"


@dataclass(frozen=True, slots=True)
class Sent:
    image_id: str
    at: datetime
    words: str


def any_sent(db: Session, user_id: uuid.UUID) -> bool:
    return db.scalar(_with_photos(user_id).limit(1)) is not None


def newest(db: Session, user_id: uuid.UUID, limit: int) -> list[Sent]:
    """The photos the user sent, newest first, with the words they came with."""
    rows = db.scalars(_with_photos(user_id).order_by(
        ChatMessage.created_at.desc(), ChatMessage.conversation_sequence.desc()).limit(limit))
    out = [Sent(image_id, m.created_at, " ".join((m.content or "").split()))
           for m in rows for image_id in m.image_ids if image_store.exists(user_id, image_id)]
    return out[:limit]


def sent(db: Session, user_id: uuid.UUID, image_id: str) -> Sent | None:
    """This photo, if it's one the user sent in their chat (never a screen frame or another stored image)."""
    m = db.scalar(_with_photos(user_id).where(ChatMessage.image_ids.contains([image_id])).limit(1))
    return Sent(image_id, m.created_at, " ".join((m.content or "").split())) if m is not None else None


def _with_photos(user_id: uuid.UUID):
    return (select(ChatMessage).join(Conversation, Conversation.id == ChatMessage.conversation_id)
            .where(Conversation.user_id == user_id, ChatMessage.role == "user",
                   func.jsonb_typeof(ChatMessage.image_ids) == "array"))
