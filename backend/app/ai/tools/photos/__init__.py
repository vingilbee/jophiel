"""``look_at_photo``: her opening a photo the user sent earlier (services/photos.py). NOT MCP: one tool on the
orchestrator itself, on a turn whose user has sent photos. The picture reaches her through the picture hook
(app/ai/tools/desktop_control ``screenshot_hook``), as her screenshots do."""
from __future__ import annotations

import asyncio
import logging
import uuid
from zoneinfo import ZoneInfo

from langchain_core.tools import BaseTool, tool

from app.ai.tools.desktop_control.tools import PHOTO_ARTIFACT_KEY
from app.db.session import SessionLocal
from app.services import photos

log = logging.getLogger(__name__)

LISTED = 20
LOOKS_PER_REPLY = 6

__all__ = ["build_photo_tools"]


def _line(photo: photos.Sent, zone: str | None) -> str:
    from datetime import timezone

    at = photo.at if photo.at.tzinfo else photo.at.replace(tzinfo=timezone.utc)
    when = f"{at.astimezone(ZoneInfo(zone or 'UTC')):%a %d %b %Y, %H:%M}"
    words = f'with "{photo.words[:120]}"' if photo.words else "with no words"
    return f"{photo.image_id}: sent {when}, {words}" + (f"; it shows: {photo.shows[:240]}" if photo.shows else "")


def build_photo_tools(user_id: uuid.UUID, *, zone: str | None = None) -> list[BaseTool]:
    left = LOOKS_PER_REPLY

    def open_photo(image_id: str) -> tuple[str, dict | None]:
        with SessionLocal() as db:
            if not image_id:
                found = photos.newest(db, user_id, LISTED)
                if not found:
                    return "There are no photos from the user that can still be opened.", None
                return "Photos the user sent, newest first:\n" + "\n".join(_line(p, zone) for p in found), None
            photo = photos.sent(db, user_id, image_id)
        if photo is None:
            return f"The user sent no photo with id {image_id!r}. Call look_at_photo() to list them.", None
        loaded = photos.load(user_id, [image_id])
        if not loaded:
            return "That photo can't be opened any more (it may have been deleted).", None
        line = _line(photo, zone)
        return f"Opened photo {line}. The picture follows.", {
            PHOTO_ARTIFACT_KEY: {**loaded[0], "label": f"Photo {line}"}}

    @tool(response_format="content_and_artifact")
    async def look_at_photo(photo_id: str = "") -> tuple[str, dict | None]:
        """Open a photo the user sent you earlier, to see it again. Photos on recent messages are already in front
        of you; this is for older ones.

        ``photo_id``: the id shown on the message it came with. Without one: lists the newest photos they sent, with
        when and the words they came with.
        """
        nonlocal left
        photo_id = photo_id.strip()
        if photo_id:
            if left <= 0:
                return "You've opened as many photos as one reply can hold. Answer from what you've seen.", None
            left -= 1
        try:
            return await asyncio.to_thread(open_photo, photo_id)
        except Exception:  # noqa: BLE001
            log.exception("look_at_photo failed")
            return "Failed: opening that photo didn't work just now.", None

    return [look_at_photo]
