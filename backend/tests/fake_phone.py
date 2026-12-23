"""A fake phone for her hands' tests (PLAN_RELIABLE_HANDS.md step 5): Spotify's media state as a small state machine,
reported through the real phone-state path (services/phone_state.report, real Redis).

Like the real player: Previous restarts the song once it's past its first 3 s, and only a press within those 3 s goes
back a track (so two quick presses go back one); Next skips; the song ending plays what's queued, else the next on
the album; repeat-one plays the same song again. ``clock`` is the phone's own time (seconds), moved by ``play_for``.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from app.services import phone_actions, phone_state

RESTART_AFTER = 3.0


@dataclass
class Song:
    title: str
    artist: str
    seconds: float


@dataclass
class FakeSpotify:
    user_id: uuid.UUID
    album: list[Song]
    index: int = 0
    position: float = 0.0
    playing: bool = True
    repeat_one: bool = False
    queue: list[Song] = field(default_factory=list)
    clock: float = field(default_factory=time.time)
    pressed: list[str] = field(default_factory=list)
    played: list[str] = field(default_factory=list)
    app_open: bool = False  # the Jophiel app in front

    def __post_init__(self) -> None:
        self.played.append(self.now.title)
        self.report()

    @property
    def now(self) -> Song:
        return self.album[self.index]

    def _go(self, index: int) -> None:
        self.index, self.position = index % len(self.album), 0.0
        self.played.append(self.now.title)

    def report(self) -> None:
        media = {"app": "Spotify", "title": self.now.title, "artist": self.now.artist,
                 "state": "playing" if self.playing else "paused",
                 "position_ms": int(self.position * 1000), "duration_ms": int(self.now.seconds * 1000)}
        if self.queue:
            media["next"] = f"{self.queue[0].title} — {self.queue[0].artist}"
        phone_state.report(self.user_id, {"media": media}, now=self.clock)

    def press(self, command: str) -> None:
        self.pressed.append(command)
        if command == "next":
            self._next()
        elif command == "previous":
            if self.position > RESTART_AFTER:
                self.position = 0.0
                self.played.append(self.now.title)
            else:
                self._go(self.index - 1)
        elif command in ("play", "pause"):
            self.playing = command == "play"
        self.clock += 0.5
        self.report()

    def _next(self) -> None:
        if self.queue:
            song = self.queue.pop(0)
            self.album.insert(self.index + 1, song)
        self._go(self.index + 1)

    def play_for(self, seconds: float) -> None:
        """Time passes on the phone: songs end and the next plays (or the same one, on repeat-one)."""
        while seconds > 0 and self.playing:
            left = self.now.seconds - self.position
            if seconds < left:
                self.position += seconds
                self.clock += seconds
                break
            seconds -= left
            self.clock += left
            if self.repeat_one:
                self.position = 0.0
                self.played.append(self.now.title)
            else:
                self._next()
            self.report()
        self.report()


def install(monkeypatch, phone: FakeSpotify) -> list[tuple[str, dict]]:
    """Every action she sends goes to the fake phone (media keys change it; the rest are only recorded), through
    phone_actions.act's own bookkeeping of her own actions. Returns what was sent."""
    from app.services import promise_conditions

    sent: list[tuple[str, dict]] = []

    def act(user_id, conversation_id, action, args, **kwargs):
        sent.append((action, dict(args)))
        promise_conditions.mark_own(user_id, action, at=phone.clock)
        if action == "media_control":
            phone.press(args["command"])
        return phone_actions.Outcome("done", uuid.uuid4(), "Done")

    monkeypatch.setattr(phone_actions, "act", act)
    real_read = phone_state.read

    def read(user_id, **kwargs):
        state = real_read(user_id, **kwargs)
        if state is not None:
            state.app = "open" if phone.app_open else "background"
        return state

    monkeypatch.setattr(phone_state, "read", read)
    return sent
