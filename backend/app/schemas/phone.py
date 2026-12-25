"""Pydantic schemas for the phone app: its device (push notifications) and what it reports about itself."""
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DeviceRegister(BaseModel):
    fcm_token: str = Field(min_length=1, max_length=4096)
    device_name: str | None = Field(default=None, max_length=120)


class DeviceUpdate(BaseModel):
    notifications_enabled: bool | None = None
    # On: the push carries her words (trimmed to ~200 chars), which then pass through Google.
    show_text: bool | None = None


class DeviceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    device_name: str | None
    notifications_enabled: bool
    show_text: bool
    last_seen_at: datetime


class MediaState(BaseModel):
    """What's playing on the phone (its active media session)."""

    model_config = ConfigDict(extra="forbid")

    app: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, max_length=200)
    artist: str | None = Field(default=None, max_length=200)
    state: Literal["playing", "paused"]
    # Where in the track it was when observed (the session's playback position) and how long the track is, in ms.
    # Kept beside what's playing, never part of it: a position moving is not a change (services/phone_state.py).
    position_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    duration_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    # What's queued after it ("title — artist"), when the player shares its queue: what a media key is read against.
    next: str | None = Field(default=None, max_length=300)


class NavigationState(BaseModel):
    """A Maps trip under way, read off Google Maps' navigation notification. ``step_repeat``: how many steps in a row
    in these same words came just before this one (left out: none, or an older app): the only thing that tells two
    identical steps apart, from the distance the phone follows."""

    model_config = ConfigDict(extra="forbid")

    next_step: str | None = Field(default=None, max_length=200)
    distance_text: str | None = Field(default=None, max_length=40)
    eta_text: str | None = Field(default=None, max_length=80)
    step_repeat: int | None = Field(default=None, ge=0, le=1000)


class PhoneStateReport(BaseModel):
    """What the phone says about itself (services/phone_state.py). Partial: only the fields sent are reported, an
    explicit null means "no longer known" (motion unknown, location off; a confirmed departure is ``place: "away"``). Descriptive only, like every sense: it shapes
    what she knows, never what she's allowed to do. ``observed_at``: when the phone saw it (a batch sent late from
    the background), clamped by the server."""

    model_config = ConfigDict(extra="forbid")

    screen: Literal["on", "off"] | None = None
    locked: bool | None = None
    battery: int | None = Field(default=None, ge=0, le=100)
    charging: bool | None = None
    headphones: bool | None = None
    network: Literal["wifi", "cellular", "none"] | None = None
    wifi_name: str | None = Field(default=None, max_length=64)
    dnd: bool | None = None
    ringer: Literal["normal", "vibrate", "silent"] | None = None
    motion: Literal["still", "walking", "running", "cycling", "vehicle"] | None = None
    # A named place the user set on the phone ("home", "work"), never coordinates. "away": the phone confirmed
    # they're at none of their named places (left home); null: where they are isn't known (location off).
    place: str | None = Field(default=None, max_length=60)
    # Phase 8. ``media``: now playing (null: nothing). ``navigation``: the next Maps step (null: no trip).
    media: MediaState | None = None
    navigation: NavigationState | None = None
    # The phone's Messages switch (replies and drafts): false = her replies to other people are paused.
    messages_on: bool | None = None
    # Phase 9: the master switch and Phone control together (false = she can't use the screen; her short-term
    # screen memory is wiped at once, services/phone_control.py).
    control_on: bool | None = None
    # Live guidance: this phone app can say the lines she writes for a trip (services/guidance.py). Unreported (an
    # older app) = it can't, and she can't start guiding.
    says_lines: bool | None = None
    # It can also place itself on Google's route by its own GPS and time her lines by that. Unreported = by Maps only.
    follows_routes: bool | None = None
    observed_at: datetime | None = None

    def fields(self) -> dict:
        """The reported fields only (what the phone actually sent), without ``observed_at``."""
        return self.model_dump(exclude_unset=True, exclude={"observed_at"})


class PhoneStateOut(BaseModel):
    changed: list[str]


class PhoneActionData(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    lat: float = Field(ge=-90, le=90, strict=True, repr=False)
    lng: float = Field(ge=-180, le=180, strict=True, repr=False)
    accuracy_m: float | None = Field(default=None, ge=0, repr=False)
    fix_at: datetime | None = Field(default=None, repr=False)
    # ``get_position`` only (PLAN_HEADING.md): where the phone points, true north, from its direction of travel
    # (``course``) or its compass; sealed with the point, never stored. Older phones send none.
    heading_deg: float | None = Field(default=None, ge=0, le=360, repr=False)
    heading_source: Literal["course", "compass"] | None = Field(default=None, repr=False)
    heading_accuracy: Literal["ok", "unreliable"] | None = Field(default=None, repr=False)


class PhoneActionOpened(BaseModel):
    """``open_app``: the label of the app that opened."""

    model_config = ConfigDict(extra="forbid")

    opened: str = Field(min_length=1, max_length=80)


class PhoneActionDraft(BaseModel):
    """``whatsapp_draft``: whether the draft went to a contact's chat or to WhatsApp's chat picker."""

    model_config = ConfigDict(extra="forbid")

    target: Literal["contact", "picker"]


# Phase 9 (frontend-phone/PLAN_PHASE_9.md, "The contract"): the screen after a control action settled. Never stored
# in the database: it reaches the waiting worker encrypted (services/phone_actions.py), her turn as a picture and
# text, and her short-term screen memory as text only (services/phone_control.py).
SCREEN_MAX_ITEMS = 250
SCREEN_IMAGE_CHARS = 1_400_000  # ~1 MB of JPEG as base64 (720 px wide, quality 70 is usually 100-200 KB)


class ScreenItem(BaseModel):
    """One item on the screen, in reading order. ``n``: it can be acted on (by that number, on that screen only).
    ``box``: [x, y, w, h] in screenshot pixels. Unknown fields a newer phone adds are ignored."""

    model_config = ConfigDict(extra="ignore")

    n: int | None = Field(default=None, ge=1, le=10_000)
    role: str = Field(default="item", max_length=40)
    text: str | None = Field(default=None, max_length=4000)
    label: str | None = Field(default=None, max_length=1000)
    hint: str | None = Field(default=None, max_length=1000)
    focused: bool | None = None
    checked: bool | None = None
    selected: bool | None = None
    disabled: bool | None = None
    password: bool | None = None
    box: list[int] | None = Field(default=None, min_length=4, max_length=4)


class ScreenImage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jpeg_base64: str = Field(min_length=1, max_length=SCREEN_IMAGE_CHARS, repr=False)
    width: int = Field(ge=1, le=10_000)
    height: int = Field(ge=1, le=20_000)
    # A coordinate grid drawn on her copy: a line every this many pixels (phone app, when little is numbered).
    grid: int | None = Field(default=None, ge=1, le=10_000)


class PhoneScreen(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=40)
    app: str | None = Field(default=None, max_length=120)
    package: str | None = Field(default=None, max_length=200)
    keyboard: bool = False
    image: ScreenImage | None = Field(default=None, repr=False)
    image_missing: Literal["secure", "not_supported", "failed"] | None = None
    items: list[ScreenItem] = Field(default_factory=list, max_length=SCREEN_MAX_ITEMS, repr=False)
    truncated: bool = False


class PhoneActionScreen(BaseModel):
    """A control action's ``done`` (every one but ``end_control``): the screen after it."""

    model_config = ConfigDict(extra="forbid")

    screen: PhoneScreen = Field(repr=False)


class PhoneActionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["done", "notified", "refused", "expired", "failed"]
    reason: str | None = Field(default=None, max_length=80, repr=False)
    data: PhoneActionData | PhoneActionOpened | PhoneActionDraft | PhoneActionScreen | None = Field(
        default=None, repr=False)


class PhoneActionResultFrame(PhoneActionResult):
    type: Literal["phone_action_result"]
    action_id: uuid.UUID


class GuidanceLine(BaseModel):
    """One line she wrote for a trip (or Maps' own instruction, ``source`` "maps"). ``when``: "soon" waits for a pause,
    "now" cuts in, in ``cut_in_text``'s wording when someone is talking. ``step`` is null while it's for a step still to
    come: it belongs to the one Maps words as ``step_text``. ``route_step``: it's for that step of ``route`` (from 0;
    one past the last is the destination), timed by the phone's own place on it, not by Maps. ``audio``: the wordings
    that can be fetched."""

    id: uuid.UUID
    step: int | None
    step_text: str
    route_step: int | None = None
    source: Literal["her", "maps"]
    when: Literal["soon", "now"]
    distance_m: int
    text: str
    cut_in_text: str | None
    audio: list[Literal["plain", "cut_in"]]
    sample_rate: int | None


class GuidanceRouteStep(BaseModel):
    """One step of Google's route: its instruction, then the line (``[lat, lng]``) walked from that turn to the next.
    ``turn``: Google's name for it (TURN_LEFT). ``metres``: Google's own length of it."""

    words: str
    turn: str | None
    metres: int
    points: list[tuple[float, float]]


class GuidanceRoute(BaseModel):
    """Google's route for the trip, on foot, read from where they stood. ``id``: another one, another route."""

    id: str
    steps: list[GuidanceRouteStep]


class GuidanceTrip(BaseModel):
    id: uuid.UUID
    revision: int
    step: int
    step_text: str | None
    # Which of the steps in a row in those same words it is (``NavigationState.step_repeat``): lines with a ``step``
    # belong to that one only.
    step_repeat: int = 0
    # What her lines go by now: the phone's place on ``route``, or the distance Maps shows. "coming": the route is being
    # read, and nothing is said meanwhile.
    by: Literal["maps", "coming", "route"] = "maps"
    route: GuidanceRoute | None = None
    lines: list[GuidanceLine]


class GuidanceOut(BaseModel):
    """The trip she's guiding, whole (null: none, so nothing is said)."""

    trip: GuidanceTrip | None


class GuidanceWhere(BaseModel):
    """Where along the route they are and which way they go, in metres along its line. ``going``: null, not known.
    ``walked``: the way they last walked (null: they haven't yet, or left the route since). ``still_s``: seen standing
    for this long. ``age_s``: how old the position it's from is. With ``on_route`` false only ``off_m`` says anything."""

    model_config = ConfigDict(extra="forbid")

    to_turn_m: int = Field(ge=0, le=100_000)
    since_turn_m: int = Field(ge=0, le=100_000)
    on_route: bool
    off_m: int = Field(ge=0, le=20_000_000)
    going: Literal["with", "against", "stopped"] | None
    walked: Literal["with", "against"] | None
    still_s: int | None = Field(ge=0, le=86_400)
    accuracy_m: int = Field(ge=0, le=10_000)
    age_s: int = Field(ge=0, le=86_400)


class GuidancePlace(BaseModel):
    """Where the phone's own GPS puts them on the trip's route, by the route's steps, never a position: sent when
    something about it changes, every few seconds besides (every 15 without a call), and when it can't follow the route
    any more (``by`` "maps": lines go by what Maps shows) or can again. ``step``: the one whose turn was made last (0: the
    way out). ``where``: for her to read; null while it can't be told. ``left``: they've left the route, away from its
    line or walking back along it, so another one is read from where they are; sent until they're back on it."""

    model_config = ConfigDict(extra="forbid")

    route: str = Field(min_length=1, max_length=32)
    step: int = Field(ge=0, le=100)
    by: Literal["gps", "maps"]
    where: GuidanceWhere | None = None
    left: Literal["off", "against"] | None = None


class GuidanceOutcome(BaseModel):
    """What became of a line on the phone: said whole, cut off, never said (its moment passed), or shown as a
    notification because no call was on. ``distance_m``: how far from the point they were then."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    status: Literal["played", "cut", "dropped", "notified"]
    version: Literal["plain", "cut_in"] | None = None
    heard_chars: int | None = Field(default=None, ge=0, le=2000)
    cut_in_on: Literal["user", "her"] | None = None
    distance_m: float | None = Field(default=None, ge=0, le=1_000_000)
    at: datetime | None = None


class PhonePlaceOut(BaseModel):
    name: str
    address: str
    lat: float
    lng: float


# --------------------------------------------------------------------------- #
# Notifications on the phone (phase 8): services/phone_notifications.py
# --------------------------------------------------------------------------- #


class NotificationMessage(BaseModel):
    """One message of a chat notification, with who sent it. ``sender_id``: an opaque per-install id (HMAC of
    the contact's lookup key, ``identity: contact``, or of name + app + conversation, ``identity: name``); the phone
    number never leaves the phone. ``event_id``: the same message in two snapshots has one id."""

    model_config = ConfigDict(extra="forbid")

    event_id: str | None = Field(default=None, max_length=128)
    sender: str | None = Field(default=None, max_length=120)
    sender_id: str | None = Field(default=None, max_length=128)
    identity: Literal["contact", "name"] | None = None
    in_contacts: bool | None = None
    text: str = Field(default="", max_length=4000)
    at: datetime | None = None
    # The ``event_id`` of the message this one replies to, when the app shows it (affinity B2: kept as a fact for
    # her reading of who was addressed, never inferred).
    reply_to: str | None = Field(default=None, max_length=128)


class PostedNotification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=256)
    revision: int = Field(default=0, ge=0)
    app: str | None = Field(default=None, max_length=80)
    package: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=300)
    text: str | None = Field(default=None, max_length=4000)
    conversation: str | None = Field(default=None, max_length=300)
    conversation_id: str | None = Field(default=None, max_length=128)
    conversation_identity: Literal["shortcut", "title"] | None = None
    is_group: bool = False
    messages: list[NotificationMessage] = Field(default_factory=list, max_length=5)
    can_reply: bool = False
    posted_at: datetime | None = None


class RemovedNotification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=256)
    reason: str | None = Field(default=None, max_length=40)


class PhoneNotificationsReport(BaseModel):
    """What changed among the phone's notifications: ``posted`` (new or updated, coalesced per key on the phone),
    ``removed`` (gone from the phone), ``all_removed`` (the Notifications sense was switched off, or the phone
    lost notification access: nothing it reported before is still known). Socket frame or
    ``POST /api/phone/notifications``, same body."""

    model_config = ConfigDict(extra="forbid")

    posted: list[PostedNotification] = Field(default_factory=list, max_length=50)
    removed: list[RemovedNotification] = Field(default_factory=list, max_length=200)
    all_removed: bool = False


class PhoneNotificationsFrame(PhoneNotificationsReport):
    type: Literal["phone_notifications"]


class PhoneNotificationsOut(BaseModel):
    posted: int
    removed: int
