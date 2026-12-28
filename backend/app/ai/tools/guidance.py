"""Her tools for guiding a Maps trip (services/guidance.py): turning it on and off (``guide_trip``) and keeping one
line for a step before it's due (``say_at``: for a step of Google's route when the phone follows that by its GPS, else
for a Maps step). How to use them is in their own descriptions; nothing else tells her
how to navigate, what to say or when.

On the owner's reply turns ``guide_trip`` is always there and ``say_at`` while a trip is on; the line-writing beside
them (workers/guidance.py) has only these two."""
from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from langchain_core.tools import BaseTool, tool

from app.ai.delivery import words_only
from app.services import guidance


def build_guidance_tools(user_id: uuid.UUID, conversation_id: uuid.UUID, *, zone: str | None = None,
                         step: int | None = None, route: str | None = None) -> list[BaseTool]:
    """``step``: the trip's step she has in front of her (``Evaluation.trip_step``); None: she isn't guiding.
    ``route``: the route whose steps she has in front of her (``Evaluation.trip_route``)."""
    seen = step

    @tool
    async def guide_trip(turn: Literal["on", "off"]) -> str:
        """Guide them on their Google Maps trip yourself, aloud, in your own words: instead of Maps' voice, you tell
        them each turn as they come to it. For a trip under way in Maps, whoever started it, or one just being
        started; a new destination carries it over. While it's on, you're woken by itself to write its lines (say_at),
        beside whatever you two are talking about: once for the whole way when they're walking somewhere you sent Maps
        to (and again, with new directions, if they leave it), else at every new step of the trip. No come_back_to is needed for that.

        turn: "on" when they want you to guide them; "off" when they don't any more. It also ends by itself when Maps
        shows no trip: they arrived or closed it. Turning it off leaves Maps running.
        """
        if turn == "off":
            return await asyncio.to_thread(guidance.stop, user_id)
        return await asyncio.to_thread(guidance.start, user_id, conversation_id, zone)

    @tool
    async def say_at(text: str, metres_before: int, kind: Literal["heads_up", "turn"], cutting_in: str | None = None,
                     step: str | None = None) -> str:
        """Keep a line for a step of the trip you're guiding, to be said when they get there: their phone follows
        the distance Maps shows and says it, in your voice, once, at the distance you give. You aren't there at that
        moment, so it has to be right then, whatever you two are talking about by that time. If they're already
        closer than that, it's said as soon as its audio is made, a second or two from now. They hear it and may not be
        looking at Maps. When no call is on, it
        reaches them as a notification with a buzz instead.

        text: what you say, as it should be heard.
        metres_before: how far before the step's point (the turn, the stop) they are when it starts. They keep moving
        while you speak: on foot about 1.4 metres a second.
        kind: "heads_up" waits while either of you is talking and isn't said at all if the step passes first; "turn"
        is the step itself: it's said on time even over one of you, and your own reply pauses for it and then goes on.
        cutting_in: for "turn", the same line worded for landing in the middle of what one of you is saying; the
        phone picks the wording by who is talking right then.
        step: leave it out for the step they're on. For one still to come, that step in Maps' own words: it's kept
        until Maps shows a step in exactly those words, and not said if none comes.

        A step holds one line of each kind: another one takes the place of the one still waiting. Until your turn
        line is ready, Maps' own instruction stands in for it, read in your voice at 15 metres.
        """
        return await asyncio.to_thread(
            guidance.say_at, user_id, words=words_only(text),
            cutting_in=cutting_in and words_only(cutting_in), metres=metres_before,
            moment="soon" if kind == "heads_up" else "now", step=step, seen=seen)

    @tool("say_at")
    async def say_on_route(step: int, text: str, metres_before: int, kind: Literal["heads_up", "turn"],
                           cutting_in: str | None = None) -> str:
        """Keep a line for a step of the way you're guiding them on, to be said when they get there: their phone
        follows Google's directions by its own GPS and says it, in your voice, once, at the distance you give. You
        aren't there at that moment, so it has to be right then, whatever you two are talking about by that time. If
        they're already closer than that, it's said as soon as its audio is made, a second or two from now; once the
        step is behind them, it isn't said at all. They hear it and may not be looking at Maps. When no call is on, it
        reaches them as a notification with a buzz instead.

        step: its number in the directions under Now; the last number is the destination itself. Step 1 is the way out
        from where they stood: its line is said at once, whichever way they're going by then.
        text: what you say, as it should be heard.
        metres_before: how far before the step's point (where the turn is) they are when it starts. They keep moving
        while you speak: on foot about 1.4 metres a second. GPS places them to within some metres, so nearer than 10
        counts as 10. The metres after a step in the directions are how far it is
        to the next one; however far you give, a line isn't said before the step ahead of its own is done.
        kind: "heads_up" waits while either of you is talking and isn't said at all if the step passes first; "turn"
        is the step itself: it's said on time even over one of you, and your own reply pauses for it and then goes on.
        cutting_in: for "turn", the same line worded for landing in the middle of what one of you is saying; the
        phone picks the wording by who is talking right then.

        A step holds one line of each kind: another one takes the place of the one still waiting. Nothing of Maps'
        stands in on this trip: a step without a line of yours passes in silence. Several lines can be given in one
        answer; they're kept when that answer ends.
        """
        return await asyncio.to_thread(
            guidance.say_on_route, user_id, words=words_only(text),
            cutting_in=cutting_in and words_only(cutting_in), metres=metres_before,
            moment="soon" if kind == "heads_up" else "now", step=step, route=route)

    if step is None:
        return [guide_trip]
    return [guide_trip, say_on_route if route is not None else say_at]
