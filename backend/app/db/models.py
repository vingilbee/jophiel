"""SQLAlchemy ORM models for MacroVision.

Schema mirrors the draft in CLAUDE.md:
  - users          : account + hashed credentials
  - weight_logs    : per-user weight entries over time (kg)
  - calorie_logs   : per-user confirmed macro intake per day
  - meals          : raw macro predictions from an uploaded food photo
  - conversations  : a chatbot thread belonging to a user
  - chat_messages  : individual turns (user/assistant) within a conversation
  - google_accounts: per-user Google OAuth grant powering the Gmail tools

weight_logs and calorie_logs are intentionally decoupled — a user may log
weight on a day without logging calories, or vice versa. A `meal` is a raw
model output the user may or may not promote into a calorie_log.

Chat history is server-side: the client sends only the new user message plus a
conversation id, and the backend reconstructs history from `chat_messages`.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import DDL, BigInteger, Boolean, LargeBinary, CheckConstraint, Computed, Date, DateTime, FetchedValue, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, event, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin


class CoreMemory(Base, TimestampMixin):
    """Text-only personality, independent of a user. Loaded once per worker process."""

    __tablename__ = "core_memory"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=2, server_default="2")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    profile: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(
        String(320), unique=True, index=True, nullable=False
    )
    # Always a hash (e.g. bcrypt/argon2) — never plaintext.
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)

    weight_logs: Mapped[list["WeightLog"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    calorie_logs: Mapped[list["CalorieLog"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    meals: Mapped[list["Meal"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    sessions: Mapped[list["UserSession"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    conversations: Mapped[list["Conversation"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    semantic_memories: Mapped[list["SemanticMemory"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    episodic_memories: Mapped[list["EpisodicMemory"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    learning_memories: Mapped[list["LearningMemory"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    # At most one connected Google account per user (see GoogleAccount).
    google_account: Mapped["GoogleAccount | None"] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False
    )


class WeightLog(Base):
    __tablename__ = "weight_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    weight: Mapped[float] = mapped_column(Float, nullable=False)  # kilograms
    date: Mapped[date] = mapped_column(Date, nullable=False)

    user: Mapped["User"] = relationship(back_populates="weight_logs")


class CalorieLog(Base):
    __tablename__ = "calorie_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    calories: Mapped[float] = mapped_column(Float, nullable=False)
    fat: Mapped[float] = mapped_column(Float, nullable=False)
    carbs: Mapped[float] = mapped_column(Float, nullable=False)
    protein: Mapped[float] = mapped_column(Float, nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=False)

    user: Mapped["User"] = relationship(back_populates="calorie_logs")


class Meal(Base):
    __tablename__ = "meals"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    image_path: Mapped[str] = mapped_column(Text, nullable=False)
    predicted_calories: Mapped[float] = mapped_column(Float, nullable=False)
    predicted_protein: Mapped[float] = mapped_column(Float, nullable=False)
    predicted_carbs: Mapped[float] = mapped_column(Float, nullable=False)
    predicted_fat: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="meals")


class UserSession(Base):
    """Server-side login session.

    The cookie sent to the client holds a random opaque token; only the
    SHA-256 hash of that token is stored here, so a DB leak can't be used
    to resurrect live sessions.
    """

    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="sessions")


class GoogleAccount(Base, TimestampMixin):
    """A user's connected Google account, backing the Gmail integration.

    Only the refresh token is durable; access tokens are short-lived (~1h) and
    cached here purely to avoid a refresh round-trip on every chat turn. Both
    are stored encrypted (see ``app.core.crypto``) — unlike session tokens they
    can't be hashed, since we need the plaintext to call Google.

    One row per user: reconnecting overwrites the existing row rather than
    accumulating stale grants.
    """

    __tablename__ = "google_accounts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        nullable=False,
    )
    # Google's stable account identifier (the `sub` claim) and the address the
    # grant belongs to — shown in the UI so the user knows what's connected.
    google_sub: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    # Fernet ciphertext, never plaintext.
    encrypted_refresh_token: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Space-separated list of scopes Google actually granted (which may be a
    # subset of what we asked for, if the user unticked boxes on the consent screen).
    scopes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="google_account")

    def granted_scopes(self) -> set[str]:
        return set(self.scopes.split())


class Conversation(Base, TimestampMixin):
    """A chatbot thread. Groups the ordered messages of one conversation.

    History lives here (not on the client): each turn appends a `ChatMessage`,
    and the agent's next reply is built from this conversation's messages.
    """

    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # A short human-readable label, usually derived from the first user message.
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Where this thread was first created. Individual messages retain their own
    # source, since the primary conversation is intentionally omnichannel.
    origin_channel: Mapped[str] = mapped_column(
        String(32), nullable=False, default="web", server_default="web"
    )
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # The last allocated ``chat_messages.conversation_sequence``. Owned by the
    # database trigger that allocates positions under this row's lock; never
    # written by application code. Positions are never reused.
    last_message_sequence: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0", server_onupdate=FetchedValue()
    )

    user: Mapped["User"] = relationship(back_populates="conversations")
    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ChatMessage.created_at",
    )


CHAT_MESSAGE_SEARCH_EXPRESSION = ("to_tsvector('english'::regconfig, CASE WHEN heard_chars IS NULL THEN content "
                                  "ELSE left(content, heard_chars) END)")


class ChatMessage(Base, TimestampMixin):
    """A single turn within a conversation (a user prompt or an assistant reply)."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("turn_id", "role", name="uq_chat_messages_turn_role"),
        UniqueConstraint(
            "conversation_id", "conversation_sequence", name="uq_chat_messages_conversation_sequence"
        ),
        CheckConstraint("conversation_sequence >= 1", name="ck_chat_messages_conversation_sequence"),
        # Interrupted replies, for observation recovery (services/observation_adapters._sweep_heard).
        Index("ix_chat_messages_heard", "created_at", postgresql_where=text("heard_chars IS NOT NULL")),
        Index("ix_chat_messages_speaker", "speaker_entity_id", postgresql_where=text("speaker_entity_id IS NOT NULL")),
        # Transcript search (stage 5, services/transcript_search.py): what was said, as far as it was heard.
        Index("ix_chat_messages_search", "search_tsv", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # Shared by the user prompt and its assistant outcome.
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # Assistant outcomes can be completed, partial, cancelled, or failed.
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="completed", server_default="completed"
    )
    source_channel: Mapped[str] = mapped_column(
        String(32), nullable=False, default="web", server_default="web"
    )
    external_message_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, index=True
    )
    # Ids of images the user attached to this turn (see services/image_store).
    # A column rather than a marker inside `content`, so history stays clean
    # text for the model while the frontend can still render the thumbnails —
    # and so "the photo from earlier" survives into later turns.
    image_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    asset_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # Spoken replies cut off by the user: how many characters of `content` they
    # heard before interrupting (null = all of it, or not a voice reply).
    # `content` keeps the full generated text; history and memory read the
    # heard part via services/heard.py.
    heard_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # What transcript search matches (stage 5): the heard part only, kept by Postgres itself. Its last word may be
    # half heard; services/transcript_search.py checks every hit against the text snapped to a whole word.
    search_tsv: Mapped[str | None] = mapped_column(
        TSVECTOR, Computed(CHAT_MESSAGE_SEARCH_EXPRESSION, persisted=True), nullable=True, deferred=True)
    # The message's durable position in its conversation ledger
    # (dialogue-message-order-v0.1). Allocated by a BEFORE INSERT trigger under
    # the conversation row lock -- never by the application, never reused, and
    # immutable afterwards. Timestamps alone cannot order a conversation.
    conversation_sequence: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=FetchedValue()
    )
    # The phone app's clock when the user hit send (a message can wait on the phone while the backend is
    # unreachable). Client-reported, never in the future; information only, never used for ordering.
    written_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When her chat worker picked this user message up (the second tick). "She started on it", not "she replied".
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Her messages: when she actually said it aloud on a live voice session (then it isn't pushed to the phone).
    spoken_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Who said it (PLAN_PEOPLE_P2.md, migration c2e7a4f9d1b6): the owner's row in the people table for ``role =
    # user``; null for hers. Filled on insert (``_message_speaker``) when the writer didn't say.
    speaker_entity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memory_entities.id", ondelete="SET NULL", name="fk_chat_messages_speaker"), nullable=True)

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class ChatJob(Base, TimestampMixin):
    """Durable chat generation job owned by the external chat worker."""

    __tablename__ = "chat_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    turn_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True, index=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True, nullable=False)
    user_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), index=True, nullable=True
    )
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), index=True, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claim_token: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserChatState(Base):
    """The explicit omnichannel thread selected for a user."""

    __tablename__ = "user_chat_states"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    primary_conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ChannelIdentity(Base, TimestampMixin):
    """A provider identity explicitly linked to an internal account."""

    __tablename__ = "channel_identities"
    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_account_id", "external_subject",
            name="uq_channel_identity_provider_subject",
        ),
        UniqueConstraint("provider", "user_id", name="uq_channel_identity_provider_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ChannelLinkCode(Base, TimestampMixin):
    """Short-lived, single-use proof used to link WhatsApp from the app."""

    __tablename__ = "channel_link_codes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class ChannelInboundMessage(Base, TimestampMixin):
    """Deduplicated provider event awaiting assembly into a chatbot turn."""

    __tablename__ = "channel_inbound_messages"
    __table_args__ = (
        UniqueConstraint(
            "provider_account_id", "provider_message_id",
            name="uq_channel_inbound_provider_message",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    channel_identity_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_identities.id", ondelete="CASCADE"), index=True, nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True, nullable=False
    )
    provider_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending", index=True)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True, nullable=True)
    chat_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )


class ConversationTurnState(Base):
    """Durable debounce clock for pending omnichannel input."""

    __tablename__ = "conversation_turn_states"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    first_pending_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_pending_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    dispatch_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class MessageDelivery(Base, TimestampMixin):
    """Transactional outbox for replies sent to an external channel."""

    __tablename__ = "message_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "assistant_message_id", "channel", "part_index",
            name="uq_delivery_message_channel_part",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    assistant_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    channel_identity_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_identities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    part_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class PhoneDevice(Base, TimestampMixin):
    """A phone app signed in with a bearer session, and where its push notifications go (FCM).

    One per session: it is deleted with its session (sign-out) and when FCM says the token is dead."""

    __tablename__ = "phone_devices"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # services/auth.session_key_hash of the bearer token: the device dies with its session.
    session_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    fcm_token: Mapped[str] = mapped_column(String(4096), unique=True, nullable=False)
    device_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    notifications_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"))
    # Off: the push says only "Jophiel sent you a message". On: her words (trimmed) pass through Google.
    show_text: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # A message notification went out since the last "clear": the next time the user is present, clear it.
    needs_clear: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False)


class PhoneActivity(Base, TimestampMixin):
    """A quiet conversation entry about a phone action."""

    __tablename__ = "phone_activity"
    __table_args__ = (
        Index("ix_phone_activity_mind_pending", "created_at", postgresql_where=text("mind_pending")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    mind_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


# --------------------------------------------------------------------------- #
# People she meets through the phone (phase 8 affinity, docs/PHONE_PHASE_8_AFFINITY_B1.md): names, opaque ids and
# her own sent text only, never anyone else's message text. services/phone_people.py.
# --------------------------------------------------------------------------- #

class PhonePerson(Base):
    """One person she can tell apart on the user's phone: a way to reach someone, who is a ``MemoryEntity``
    (``entity_id``). Never merged automatically: two ids are two people until she links them (``person_links``)."""

    __tablename__ = "phone_people"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'deleted')", name="ck_phone_people_status"),
        ForeignKeyConstraint(["entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_phone_people_entity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)  # the latest shown
    names: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    in_contacts: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Who they are (migration a1d5f8c3e7b9): their own row in the people table, made with them. This row is how
    # she reaches them; forgetting the person (the entity) takes it too.
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, unique=True)


class PhonePersonKey(Base):
    """A phone sender id and the person it is. ``identity: name`` ids are conversation-local already (the phone
    hashes the conversation in); a reinstall makes new ids, so a new person."""

    __tablename__ = "phone_person_keys"
    __table_args__ = (
        UniqueConstraint("user_id", "sender_id", name="uq_phone_person_keys_sender"),
        CheckConstraint("identity IN ('contact', 'name')", name="ck_phone_person_keys_identity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    sender_id: Mapped[str] = mapped_column(String(128), nullable=False)
    identity: Mapped[str] = mapped_column(String(16), nullable=False)
    person_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("phone_people.id", ondelete="CASCADE"), index=True, nullable=False)


class PhoneConversation(Base):
    """A conversation on the phone, by the phone's opaque id. ``title`` identity is weak."""

    __tablename__ = "phone_conversations"
    __table_args__ = (
        UniqueConstraint("user_id", "conversation_id", name="uq_phone_conversations_conversation"),
        CheckConstraint("conversation_identity IS NULL OR conversation_identity IN ('shortcut', 'title')",
                        name="ck_phone_conversations_identity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    conversation_identity: Mapped[str | None] = mapped_column(String(16), nullable=True)
    package: Mapped[str | None] = mapped_column(String(200), nullable=True)
    app: Mapped[str | None] = mapped_column(String(80), nullable=True)
    is_group: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    title: Mapped[str | None] = mapped_column(String(300), nullable=True)  # the latest
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PhoneConversationMember(Base):
    """Who has written in which conversation."""

    __tablename__ = "phone_conversation_members"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("phone_conversations.id", ondelete="CASCADE"), primary_key=True)
    person_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("phone_people.id", ondelete="CASCADE"), primary_key=True, index=True)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PhoneOutbound(Base):
    """Every ``reply_notification`` sent (the user's ask, or hers from B3), by action id: what she said to whom.
    ``conversation_id`` is the phone's opaque conversation id (it still identifies the audience when the person
    is deleted); ``person_id`` only for a direct chat."""

    __tablename__ = "phone_outbound"
    __table_args__ = (
        CheckConstraint("asked_by IN ('user', 'her')", name="ck_phone_outbound_asked_by"),
        CheckConstraint("status IN ('sending', 'sent', 'failed', 'unknown')", name="ck_phone_outbound_status"),
        Index("ix_phone_outbound_conversation", "user_id", "conversation_id", "created_at"),
        Index("uq_phone_outbound_echo", "user_id", "echo_event_id", unique=True,
              postgresql_where=text("echo_event_id IS NOT NULL")),
        # Affinity B3: one row per attempt of hers (the exchange she answers, or a follow-up's due occurrence):
        # a replayed wake, a retry or a concurrent wake never publishes the same reply twice.
        Index("uq_phone_outbound_attempt", "user_id", "attempt_key", unique=True,
              postgresql_where=text("attempt_key IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)  # the action id
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("phone_people.id", ondelete="SET NULL"), index=True, nullable=True)
    notification_key: Mapped[str] = mapped_column(String(256), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    asked_by: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="sending", server_default="sending")
    echo_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt_key: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # The person a reply of hers answered (the one the wake was bound to), in a group too: the promises its
    # delivery can keep are theirs in this conversation (services/person_promises.py).
    recipient_person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("phone_people.id", ondelete="SET NULL", name="fk_phone_outbound_recipient"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PushDelivery(Base, TimestampMixin):
    """Transactional outbox for phone pushes (services/push.py, workers/push.py).

    ``message``: one of her messages, for one device; sent only if, when it is due, the user isn't present
    anywhere and she didn't say it aloud. ``clear``: tell a device to take its notifications down."""

    __tablename__ = "push_deliveries"
    __table_args__ = (
        UniqueConstraint("assistant_message_id", "device_id", name="uq_push_delivery_message_device"),
        Index("ix_push_deliveries_due", "next_attempt_at", postgresql_where=text("status IN ('pending', 'sending')")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # message | clear
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("phone_devices.id", ondelete="CASCADE"), index=True, nullable=False
    )
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), index=True, nullable=True
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # pending -> sending -> sent | dropped (not needed: present, spoken, switched off) | failed (gave up)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now())
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


# --------------------------------------------------------------------------- #
# Time a memory is about (docs/COLUMBINA_MEMORY_SYSTEM_IMPLEMENTATION_PLAN.md §4): the user's own words, kept,
# and the interval code read them as, on the user's calendar when it was said. A fact's time is when it
# became true ("moved last month"), an episode's when it happened, a plan's when it's meant to happen.
# --------------------------------------------------------------------------- #

# day: one day; days: a few named days ("this weekend"); unknown: the words couldn't be placed (no bounds);
# repeating: a schedule ("Thursdays at 7pm", in time_repeats).
TIME_PRECISIONS = ("day", "days", "week", "month", "season", "year", "unknown", "repeating")


class TimeFieldsMixin:
    # The time words exactly as the user said them ("in December", "last month"): never dropped.
    time_words: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Half-open [start, end), local midnights of the user's zone; null when it couldn't be placed.
    time_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    time_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    time_precision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Part of the date wasn't said and was chosen (usually the year of "in December").
    time_inferred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # The zone it was read in; null when the client never said (read as UTC, and shown as unknown).
    time_zone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # A schedule: {"repeats": "weekly", "weekdays": ["thu"], "local_time": "19:00"}.
    time_repeats: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # When the words were said (their message's time): what "last month" was read from, never a later recall.
    time_said_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def _time_checks(table: str) -> tuple:
    precisions = ", ".join(f"'{p}'" for p in TIME_PRECISIONS)
    return (
        CheckConstraint("(time_start IS NULL) = (time_end IS NULL) AND (time_start IS NULL OR time_start < time_end)",
                        name=f"ck_{table}_time_bounds"),
        CheckConstraint(f"time_precision IS NULL OR time_precision IN ({precisions})",
                        name=f"ck_{table}_time_precision"),
        # Any reading keeps its words; one with bounds says how precise they are.
        CheckConstraint("(time_words IS NULL) = (time_precision IS NULL) AND (time_words IS NULL) = (time_said_at IS NULL) "
                        "AND (time_words IS NULL OR btrim(time_words) <> '')",
                        name=f"ck_{table}_time_words"),
        CheckConstraint("time_start IS NULL OR time_precision <> 'unknown'", name=f"ck_{table}_time_unknown"),
        CheckConstraint("(time_repeats IS NOT NULL) = (time_precision IS NOT DISTINCT FROM 'repeating')",
                        name=f"ck_{table}_time_repeats"),
    )


MEMORY_ENTITY_KINDS = ("person", "pet", "place", "organization", "activity", "thing", "other")
# How she came to know a memory (PLAN_PEOPLE_P2.md): ``said`` (the person it's about told her), ``told`` (someone
# else told her), ``saw`` (she was there, or it passed between them).
MEMORY_BASES = ("said", "told", "saw")


class LetGoMixin:
    """Letting go (PLAN_PEOPLE_P2.md: "forget that" is letting go, never deletion): kept, not brought up, not passed
    on. When, by whom (a row of the people table), and the message or phone event it was asked in
    (``{"app": id}`` / ``{"phone": conversation, "event": id}``)."""

    let_go_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    let_go_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    let_go_source: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)


class ToldMixin(LetGoMixin):
    """Who a memory came from (PLAN_PEOPLE_P2.md): ``told_by_entity_id`` (null: she saw it herself), ``basis``
    (``MEMORY_BASES``), ``sources`` (every message it cites: ``{"app": message id}`` or ``{"phone": conversation,
    "event": event id}``; never text)."""

    told_by_entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    basis: Mapped[str] = mapped_column(String(8), nullable=False)
    sources: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))


def _told_checks(table: str) -> tuple:
    return (
        CheckConstraint("basis IN ({})".format(", ".join(f"'{b}'" for b in MEMORY_BASES)), name=f"ck_{table}_basis"),
        ForeignKeyConstraint(["told_by_entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="SET NULL (told_by_entity_id)", name=f"fk_{table}_told_by"),
        ForeignKeyConstraint(["let_go_by", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="SET NULL (let_go_by)", name=f"fk_{table}_let_go_by"),
        Index(f"ix_{table}_told_by", "told_by_entity_id", postgresql_where=text("told_by_entity_id IS NOT NULL")),
    )


class MemoryEntity(Base):
    """Someone or something the user's memories are about: their sister, their dog, a pottery class. Claims
    point at it (``semantic_memories.entity_id``), plans and episodes link to it (``memory_entity_links``), so
    "my sister" finds what's known about her and a renamed dog keeps everything else said about it. A new
    mention is a new entity unless the message makes clear it's the same one: two of the same name stay two
    (recall says it's ambiguous), and nothing merges them on similar wording. ``name`` follows its current
    name claim; earlier names stay in ``metadata.names``.

    The people table (PLAN_PEOPLE_P1.md, migration a1d5f8c3e7b9): the owner has a row of their own (``is_owner``,
    its id is the user's id, so a fact's ``entity_id == user_id`` reads "about the owner" with no lookup), every
    person she can tell apart on the phone has one (``phone_people.entity_id``), and ``person_links`` joins two
    rows she found to be one person without moving anything. ``user_id`` is whose world it is, never who she's
    talking with."""

    __tablename__ = "memory_entities"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What it is to the user, in their words: "sister", "dog", "childhood cat", "partner".
    relation: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, default=dict,
                                            server_default=text("'{}'::jsonb"))
    # The owner's own row: one per user, kind person, id = user_id (services/people.py ``owner_entity``).
    is_owner: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Her own row (PLAN_HER_LIFE.md, migration b4f8d2e6a9c1): one per user, kind person, id ``self_id(user_id)``.
    # What she keeps about herself points at it; nothing that lists the people she knows shows it as one of them.
    is_self: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("kind IN ({})".format(", ".join(f"'{k}'" for k in MEMORY_ENTITY_KINDS)),
                        name="ck_memory_entities_kind"),
        CheckConstraint("NOT is_owner OR (id = user_id AND kind = 'person')", name="ck_memory_entities_owner"),
        Index("uq_memory_entities_owner", "user_id", unique=True, postgresql_where=text("is_owner")),
        CheckConstraint("NOT is_self OR (kind = 'person' AND NOT is_owner)", name="ck_memory_entities_self"),
        Index("uq_memory_entities_self", "user_id", unique=True, postgresql_where=text("is_self")),
        CheckConstraint("status IN ('active', 'deleted')", name="ck_memory_entities_status"),
        CheckConstraint("coalesce(btrim(name), '') <> '' OR coalesce(btrim(relation), '') <> ''",
                        name="ck_memory_entities_named"),
        UniqueConstraint("id", "user_id", name="uq_memory_entities_id_user"),
        Index("ix_memory_entities_user", "user_id", "status"),
    )


class SemanticMemory(Base, TimestampMixin, TimeFieldsMixin, ToldMixin):
    """A durable user fact or generalized belief consolidated from experience.

    ``embedding`` is deliberately JSONB for the first version: memory sets are
    small per user and can be ranked in application code without requiring a
    database extension. It can be migrated to pgvector without changing the
    rest of the memory contract when scale warrants an ANN index.
    """

    __tablename__ = "semantic_memories"
    __table_args__ = (
        # Keyed by person (PLAN_PEOPLE_P2.md, migration c2e7a4f9d1b6): Theo's and Maya's mom are two memories.
        UniqueConstraint("user_id", "entity_id", "normalized_key", name="uq_semantic_memory_person_key",
                         postgresql_nulls_not_distinct=True),
        CheckConstraint("importance BETWEEN 0 AND 1", name="ck_semantic_memory_importance"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_semantic_memory_confidence"),
        CheckConstraint("status IN ('active', 'superseded', 'deleted')", name="ck_semantic_memory_status"),
        # Recall references check the owner in the key (docs/COLUMBINA_MEMORY_SESSION3_RECALL_SPEC.md §10).
        UniqueConstraint("id", "user_id", name="uq_semantic_memories_id_user"),
        ForeignKeyConstraint(["entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="SET NULL (entity_id)", name="fk_semantic_memories_entity"),
        Index("ix_semantic_memories_entity", "entity_id", postgresql_where=text("entity_id IS NOT NULL")),
        CheckConstraint("attribute IS NULL OR btrim(attribute) <> ''", name="ck_semantic_memory_attribute"),
        *_time_checks("semantic_memory"),
        *_told_checks("semantic_memories"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    normalized_key: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    importance: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    source_conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    last_confirmed_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )
    last_accessed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    access_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(nullable=True)
    supporting_episode_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    contradicting_episode_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    # How often the user said it (each restatement counts); never a change of what it says.
    evidence_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # The content version: it moves only when what the fact says changes (wording, value, entity, time), so a
    # restatement is never a changed premise for what depends on it.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSONB, nullable=True)
    # A claim (stage 3): one assertion about one entity's attribute. Older facts have none of these and may hold
    # several claims in one sentence; they're split into claims only when the user next changes them.
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    attribute: Mapped[str | None] = mapped_column(String(120), nullable=True)  # "name", "lives_in", "dislikes"
    value: Mapped[str | None] = mapped_column(Text, nullable=True)  # "Pretzel", "Porto", "rain"
    qualifier: Mapped[str | None] = mapped_column(Text, nullable=True)  # "as a child", "at work"
    # It tells how things were, not how they are ("lived in Lisbon for six years"): true, but not current.
    historical: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Shown whenever she's with the person it's about, not left to recall (PLAN_PEOPLE_P3.md, migration
    # d9f3b6a1e4c7): a request for space, in their own words (services/phone_relationships.py).
    always_shown: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    user: Mapped["User"] = relationship(back_populates="semantic_memories")


PAGE_PARTS = ("basics", "understanding")
PAGE_KINDS = {"basics": ("fact", "preference", "goal", "constraint"), "understanding": ("talk", "person")}


class PageLine(Base, TimeFieldsMixin, ToldMixin):
    """One line of what she knows about one person (PLAN_MEMORY_SIMPLE.md, step 2; migration f3b8d6a1c9e4;
    services/pages.py is the only writer). A person's page is their lines, in two parts:

    - ``basics``: what she was told or saw ("Nora lives in Porto."), written by looking back's first call and by the
      owner's corrections.
    - ``understanding``: what she has come to know of them and of how to be with them (``talk`` / ``person``,
      ``to_try`` / ``known``, with the ``evidence`` behind it), written by the second call.

    Each line changes on its own, its earlier wordings kept behind it (``history``, newest first). ``sources``: the
    messages its wording rests on, each with who sent it (``by``). ``said_at``: when the newest of them was said:
    older words never overwrite newer ones. ``sides``: two or more when people (or one person, twice) say different
    things and nothing settles it: ``[{"who", "by", "says", "at", "source"}]``; ``content`` is then built from them by
    code, so letting go or erasing can take one side out."""

    __tablename__ = "page_lines"
    __table_args__ = (
        CheckConstraint("(part = 'basics' AND kind IN ({})) OR (part = 'understanding' AND kind IN ({}))".format(
            *(", ".join(f"'{k}'" for k in PAGE_KINDS[p]) for p in PAGE_PARTS)), name="ck_page_lines_kind"),
        CheckConstraint("status IN ('known', 'to_try')", name="ck_page_lines_status"),
        CheckConstraint("source IN ('hers', 'user')", name="ck_page_lines_source"),
        CheckConstraint("importance BETWEEN 0 AND 1", name="ck_page_lines_importance"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_page_lines_confidence"),
        CheckConstraint("btrim(content) <> ''", name="ck_page_lines_content"),
        CheckConstraint("sides IS NULL OR jsonb_array_length(sides) >= 2", name="ck_page_lines_sides"),
        # Recall references and evidence check the owner in the key.
        UniqueConstraint("id", "user_id", name="uq_page_lines_id_user"),
        # A line is nothing without its person: it goes with them.
        ForeignKeyConstraint(["entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_page_lines_entity"),
        Index("ix_page_lines_page", "user_id", "entity_id", "part"),
        Index("ix_page_lines_key", "user_id", "entity_id", "normalized_key",
              postgresql_where=text("normalized_key IS NOT NULL")),
        *_time_checks("page_lines"),
        *_told_checks("page_lines"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)  # whose page it's on
    part: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # The writer's own name for this one thing about this person: the same thing said again finds its line even when
    # its ref wasn't given. None on understanding.
    normalized_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    importance: Mapped[float] = mapped_column(Float, nullable=False, default=0.5, server_default="0.5")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0, server_default="1")
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="known", server_default="known")
    # ``user``: the owner wrote or edited it on the System page (an understanding line of theirs is never rewritten by
    # a look back; a basics line still changes when they tell her something new). ``pinned``: never changes.
    source: Mapped[str] = mapped_column(String(8), nullable=False, default="hers", server_default="hers")
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    sides: Mapped[list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    # Moves only when what the line says changes.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    said_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # How things were, not how they are ("lived in Lisbon for six years").
    historical: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Shown whenever she's with them (a request for space, services/phone_relationships.py).
    always_shown: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())


class EpisodicMemory(Base, TimestampMixin, TimeFieldsMixin, ToldMixin):
    """A time- and context-bound experience retained with its provenance. ``event_at`` is when it happened as
    far as code knows (a game stretch's end; for a told episode, the start of its time reading, else when it
    was told); the ``time_*`` fields keep what the user said about when."""

    __tablename__ = "episodic_memories"
    __table_args__ = (
        CheckConstraint("emotional_significance BETWEEN 0 AND 1", name="ck_episodic_memory_emotion"),
        CheckConstraint("importance BETWEEN 0 AND 1", name="ck_episodic_memory_importance"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_episodic_memory_confidence"),
        CheckConstraint("status IN ('active', 'consolidated', 'superseded', 'deleted')", name="ck_episodic_memory_status"),
        UniqueConstraint("id", "user_id", name="uq_episodic_memories_id_user"),
        *_time_checks("episodic_memory"),
        *_told_checks("episodic_memories"),
        ForeignKeyConstraint(["entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="SET NULL (entity_id)", name="fk_episodic_memories_entity"),
        Index("ix_episodic_memories_entity", "entity_id", postgresql_where=text("entity_id IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True, nullable=True
    )
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    participants: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    context: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    source_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    embedding: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    emotional_significance: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    importance: Mapped[float] = mapped_column(Float, nullable=False, default=0.5, server_default="0.5")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0, server_default="1")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    access_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    consolidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSONB, nullable=True)
    # Who it's about (PLAN_PEOPLE_P2.md): the owner's row when no one else. Filled on insert (``_memory_person``).
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    user: Mapped["User"] = relationship(back_populates="episodic_memories")


class LearningMemory(Base, TimestampMixin):
    """A supervised cognitive trace used to improve later predictions.

    Predictions and feedback are kept separately so an AI-generated guess can
    never silently become ground truth.
    """

    __tablename__ = "learning_memories"
    __table_args__ = (
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_learning_memory_confidence"),
        CheckConstraint("reward IS NULL OR reward BETWEEN -1 AND 1", name="ck_learning_memory_reward"),
        CheckConstraint("feedback_source IS NULL OR feedback_source IN ('human', 'ai', 'system', 'outcome')", name="ck_learning_memory_feedback_source"),
        CheckConstraint("status IN ('pending', 'reviewed', 'applied', 'rejected')", name="ck_learning_memory_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True, nullable=True
    )
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    core_memory_name: Mapped[str | None] = mapped_column(
        ForeignKey("core_memory.name", ondelete="SET NULL"), nullable=True
    )
    core_memory_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    situation: Mapped[dict] = mapped_column(JSONB, nullable=False)
    perceived_cues: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    predicted_interpretation: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    selected_action: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    generated_response: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    feedback: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    feedback_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reward: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.5, server_default="0.5")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending", index=True)
    model_version: Mapped[str | None] = mapped_column(String(120), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSONB, nullable=True)

    user: Mapped["User"] = relationship(back_populates="learning_memories")


class FileDeletionJob(Base, TimestampMixin):
    """Durable cleanup outbox; deliberately survives deletion of its user."""

    __tablename__ = "file_deletion_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MemoryJob(Base, TimestampMixin):
    """Durable outbox item consumed by the separate memory worker."""

    __tablename__ = "memory_jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    assistant_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), index=True, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(nullable=True)


# ---------------------------------------------------------------------------
# Conversation ledger position (dialogue-message-order-v0.1)
# ---------------------------------------------------------------------------

# Every append locks the owned conversation row (the UPDATE takes it), bumps
# its counter, and stamps the message in the same statement, so concurrent
# appends serialize and a position is never duplicated or reused. FOR NO KEY
# UPDATE semantics (a plain UPDATE of a non-key column) cannot deadlock with
# the KEY SHARE locks foreign-key inserts take on the same row.
CHAT_MESSAGE_SEQUENCE_DDL = """
CREATE OR REPLACE FUNCTION chat_messages_assign_sequence() RETURNS trigger AS $$
DECLARE
    allocated BIGINT;
BEGIN
    IF NEW.conversation_sequence IS NOT NULL THEN
        RAISE EXCEPTION 'conversation_sequence is allocated by the database' USING ERRCODE = 'check_violation';
    END IF;
    UPDATE conversations SET last_message_sequence = last_message_sequence + 1
        WHERE id = NEW.conversation_id
        RETURNING last_message_sequence INTO allocated;
    IF allocated IS NULL THEN
        RAISE EXCEPTION 'chat message conversation does not exist' USING ERRCODE = 'foreign_key_violation';
    END IF;
    NEW.conversation_sequence := allocated;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE OR REPLACE FUNCTION chat_messages_position_guard() RETURNS trigger AS $$
BEGIN
    IF NEW.conversation_sequence IS DISTINCT FROM OLD.conversation_sequence
       OR NEW.conversation_id IS DISTINCT FROM OLD.conversation_id THEN
        RAISE EXCEPTION 'a chat message keeps its conversation position' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER chat_messages_sequence BEFORE INSERT ON chat_messages
    FOR EACH ROW EXECUTE FUNCTION chat_messages_assign_sequence();
CREATE TRIGGER chat_messages_position_immutable BEFORE UPDATE ON chat_messages
    FOR EACH ROW EXECUTE FUNCTION chat_messages_position_guard();
"""

event.listen(ChatMessage.__table__, "after_create", DDL(CHAT_MESSAGE_SEQUENCE_DDL).execute_if(dialect="postgresql"))


# --- Desktop agent (docs/DESKTOP_AGENT_IMPLEMENTATION_PLAN.md §6, §17) -------

DESKTOP_SESSION_STATES = ("starting", "running", "paused", "manual", "disconnected", "ended", "failed")
DESKTOP_TERMINAL_STATES = ("ended", "failed")


class DesktopEnvironment(Base):
    """A controlled desktop (v1: the game VM) owned by one user.

    Connection health and session state are separate: an environment can be
    online with no session. Stage B adds the controller's device credential and
    pairing; until then environments are registered directly by their owner.
    """

    __tablename__ = "desktop_environments"

    @property
    def capture_confirmed(self) -> bool:
        """The connected controller has acknowledged the current capture setting."""
        return self.status == "online" and self.capture_confirmed_epoch == self.capture_epoch

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    hosting_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="local_vm", server_default="local_vm")
    guest_os: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Trusted policy: the profile ids this environment may run. Never model-supplied.
    allowed_profile_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    policy_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="offline", server_default="offline")
    controller_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Device credential from pairing: only its SHA-256 is stored. Re-pairing
    # replaces it, which locks the previous controller out.
    controller_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    paired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    controller_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Screen capture (plan §10, §23): off until the owner allows it. Every
    # change bumps ``capture_epoch``; frames carry the epoch they were taken
    # under, and the controller reports the epoch it is obeying
    # (``capture_confirmed_epoch``), so "off" can be shown as confirmed.
    capture_gate: Mapped[str] = mapped_column(String(16), nullable=False, default="blocked", server_default="blocked")
    capture_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    capture_confirmed_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # "desktop" (the VM's whole screen) or "game_window" (the profile's game only).
    capture_scope: Mapped[str] = mapped_column(String(16), nullable=False, default="desktop", server_default="desktop")
    # The controller's last reason for having or not having a picture.
    target_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The game's input mode the controller last reported ("playing", "menu", ...).
    input_context: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Security monitoring (services/security_activity.py): the owner's own switch, apart from capture and input.
    # Each switch-on bumps ``security_epoch``: the VM then starts reading at its logs' end, so nothing from the
    # time it was off is ever collected. ``security_changed_at``: when it was last switched either way.
    security_monitoring: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                      server_default=text("false"))
    security_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    security_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Her mind's progress through this machine's security observations (services/mind_security.py).
    security_seen_through: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    security_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The owner's "Allow Jophiel to start sessions" switch (docs/VM_CONNECTION_PLAN.md, step 3): off for every
    # pairing until the owner turns it on. Starts the owner makes never need it; reconnecting starts nothing.
    auto_start_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                     server_default=text("false"))
    auto_start_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # What the controller last reported about its machine (desktop_controller.link.ControllerStatus: name, OS,
    # capture / input availability and why not, start at login). Shown, never trusted for anything.
    controller_status: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    controller_status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        # game_pack: a game pack service on this machine (stage G), not a VM.
        CheckConstraint(
            "hosting_kind IN ('local_vm', 'cloud_vm', 'game_pack')", name="ck_desktop_environments_hosting_kind"
        ),
        CheckConstraint("status IN ('offline', 'online')", name="ck_desktop_environments_status"),
        CheckConstraint(
            "capture_gate IN ('allowed', 'blocked', 'manual_auth')", name="ck_desktop_environments_capture_gate"
        ),
        CheckConstraint(
            "capture_scope IN ('desktop', 'game_window')", name="ck_desktop_environments_capture_scope"
        ),
    )


SECURITY_COVERAGE_STATUSES = ("covered", "gap", "reset", "unavailable", "off")
SECURITY_INVESTIGATION_STATUSES = ("open", "concluded", "closed")


class SecurityCoverage(Base):
    """What the security collector could vouch for, per channel and interval (the VM's clock, UTC):
    ``covered`` (every record then was read), ``gap`` (overwritten before it was read), ``reset`` (the log was
    cleared), ``unavailable`` (the channel couldn't be read), ``off`` (monitoring was switched off; channel ``*``,
    open-ended until switched on). Adjacent intervals of the same status are merged, so rows grow with changes,
    not with reads. Time no row covers is unverified (the collector was away, or hasn't reported yet)."""

    __tablename__ = "security_coverage"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    environment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("desktop_environments.id", ondelete="CASCADE"), nullable=False)
    channel: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    stream: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    first_record: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_record: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"status IN ({', '.join(repr(s) for s in SECURITY_COVERAGE_STATUSES)})",
                        name="ck_security_coverage_status"),
        CheckConstraint("end_at IS NULL OR end_at >= start_at", name="ck_security_coverage_order"),
        Index("ix_security_coverage_env_channel_start", "environment_id", "channel", "start_at"),
    )


class SecurityInvestigation(Base):
    """One question her mind is looking into about one machine and time window (services/mind_security.py):
    signals from the source, her periodic look, and coverage gaps that bear on it are grouped here. A change
    worth another look (new evidence, a gap) bumps ``revision``; ``considered_revision`` is the one her last
    thought read. Open while she has an unresolved question; ``concluded`` once she has thought it through
    (reopened by relevant new evidence); ``closed`` when nothing changes for a day."""

    __tablename__ = "security_investigations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    environment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("desktop_environments.id", ondelete="CASCADE"), nullable=False)
    # Where she'd say what she found: the owner's latest conversation when it opened (owned, never guessed later).
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", server_default="open")
    opened_by: Mapped[str] = mapped_column(String(16), nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    considered_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # What brought it here, in order: [{"kind": signal|periodic|gap|evidence, "at", "text", "refs": [obs ids]}].
    signals: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    # Observation ids that started or changed it (the timeline itself is read from observation by window).
    evidence: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    last_thought_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    last_thought_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conclusion_kind: Mapped[str | None] = mapped_column(String(12), nullable=True)
    conclusion: Mapped[str | None] = mapped_column(Text, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"status IN ({', '.join(repr(s) for s in SECURITY_INVESTIGATION_STATUSES)})",
                        name="ck_security_investigations_status"),
        CheckConstraint("window_end >= window_start", name="ck_security_investigations_window"),
        Index("ix_security_investigations_env_status", "environment_id", "status"),
        Index("ix_security_investigations_conversation", "conversation_id"),
    )


class DesktopPairing(Base):
    """A one-time pairing code for an environment (plan §10: expiring,
    single-use, bound to the user who created it).

    The relay needs the code itself to check the controller's proof, so it is
    stored until the pairing is used or dies, then cleared. ``code_lookup`` is
    how the relay finds the row without the controller ever sending the code.
    """

    __tablename__ = "desktop_pairings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    environment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("desktop_environments.id", ondelete="CASCADE"), index=True, nullable=False
    )
    code_lookup: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class DesktopSession(Base):
    """One gameplay session: lifecycle, input ownership, and the current plan.

    ``state_revision`` is the compare-and-swap counter for lifecycle changes;
    ``execution_generation`` fences input (bumped by anything that stops it);
    ``plan_revision`` is bumped only by a plan replace, never by an append.
    """

    __tablename__ = "desktop_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    environment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("desktop_environments.id", ondelete="CASCADE"), index=True, nullable=False
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    profile_id: Mapped[str] = mapped_column(String(32), nullable=False)
    profile_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    state_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    reason_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    control_owner: Mapped[str] = mapped_column(String(16), nullable=False, default="none", server_default="none")
    execution_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    plan: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    plan_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_step_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    current_step_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    driver_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    commentary_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="occasional", server_default="occasional"
    )
    # When a goal is done: "continue" = Columbina picks the next goal herself;
    # "stop" = she says so and the session pauses.
    autonomy: Mapped[str] = mapped_column(String(16), nullable=False, default="continue", server_default="continue")
    # Explore and learn (stage H3, services/game_challenges.py): after a goal she picks her
    # own next challenge, and the cap on goals she picks herself doesn't apply.
    explore: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    # The goal in her working memory this session's plan serves (services/memory_manager.py). Replacing
    # the plan never changes the goal; closing or suspending the goal pauses the session. ``plan["goal_id"]``
    # is a copy for readers that only see the plan.
    goal_item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    max_duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    # Who started it: "user" (the dashboard / API) or "jophiel" (her own start). None: before this was recorded.
    started_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Retried start requests (e.g. a repeated tool call) return the same session.
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "state IN ('starting', 'running', 'paused', 'manual', 'disconnected', 'ended', 'failed')",
            name="ck_desktop_sessions_state",
        ),
        CheckConstraint("control_owner IN ('none', 'gameplay', 'manual')", name="ck_desktop_sessions_control_owner"),
        CheckConstraint(
            "commentary_mode IN ('quiet', 'occasional', 'commentary')", name="ck_desktop_sessions_commentary_mode"
        ),
        CheckConstraint("autonomy IN ('continue', 'stop')", name="ck_desktop_sessions_autonomy"),
        CheckConstraint("started_by IN ('user', 'jophiel')", name="ck_desktop_sessions_started_by"),
        ForeignKeyConstraint(["goal_item_id", "owner_user_id"], ["working_items.id", "working_items.user_id"],
                             ondelete="SET NULL (goal_item_id)", name="fk_desktop_sessions_goal_item"),
        Index("ix_desktop_sessions_goal_item", "goal_item_id", postgresql_where=text("goal_item_id IS NOT NULL")),
        # One live session per environment: concurrent starts cannot both win.
        Index(
            "uq_desktop_sessions_active_environment",
            "environment_id",
            unique=True,
            postgresql_where=text("state NOT IN ('ended', 'failed')"),
        ),
        Index(
            "uq_desktop_sessions_owner_idempotency",
            "owner_user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )


class AgentEventJob(Base):
    """Something that should wake Jophiel without a user message (plan §8.2).

    One *pending* job per ``(source, dedupe_key)`` (e.g. per desktop session):
    new events append their reason to it instead of queueing a second turn. A
    worker claims it with a lease, runs one background turn, and marks it
    done. Postgres is authoritative; Redis only wakes the worker.
    """

    __tablename__ = "agent_event_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    reasons: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'done', 'failed')", name="ck_agent_event_jobs_status"
        ),
        Index(
            "uq_agent_event_jobs_pending", "source", "dedupe_key",
            unique=True, postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_agent_event_jobs_claim", "status", "not_before"),
    )


class DesktopSessionEvent(Base):
    """Bounded, persisted lifecycle/plan history. High-rate decision events
    never land here (plan §17 Events)."""

    __tablename__ = "desktop_session_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(48), nullable=False)
    state_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("ix_desktop_session_events_session_id", "session_id", "id"),)


# --------------------------------------------------------------------------- #
# Game learning: experience -> reflection -> lessons / proposals
# --------------------------------------------------------------------------- #


class MindThought(Base):
    """One thought of her mind (docs/COLUMBINA_MIND_DESIGN.md): a react, light or
    hard thought about a moment of play, and what she said because of it. Not
    chat history (that stays what was said) and not memory (a thought can be
    wrong). Kept a few days; shown in its own panel on the chat page."""

    __tablename__ = "mind_thoughts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="SET NULL"), nullable=True
    )
    level: Mapped[str] = mapped_column(String(8), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    said: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="done", server_default="done")
    topic: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # The kind of thinking (why, next, you, judgement, feeling, memory; think.KINDS). Null for hard thoughts.
    kind: Mapped[str | None] = mapped_column(String(12), nullable=True)
    # Hard thoughts (app/ai/mind/hard.py): what started it (failing, surprise, big, handoff, quiet), the kind
    # of conclusion (decision, guess, question, intention, feeling), her private reasoning (panel only), a tip
    # for her hands, a question for the user, and why it was dropped (status "dropped").
    trigger: Mapped[str | None] = mapped_column(String(12), nullable=True)
    conclusion_kind: Mapped[str | None] = mapped_column(String(12), nullable=True)
    thinking: Mapped[str | None] = mapped_column(Text, nullable=True)
    for_hands: Mapped[str | None] = mapped_column(Text, nullable=True)
    question: Mapped[str | None] = mapped_column(Text, nullable=True)
    dropped_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Which source and activity it is about ("minecraft" + a session id, "conversation" + a conversation id).
    # No foreign key: the activity is a different table per source. session_id stays for game thoughts.
    source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    activity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # The earlier conclusion it says it carries out (a short id from her effort timeline), as the model said
    # it; code never infers it (docs/learning-system/AUDIT-2026-11-04-learning-from-experience.md).
    follows: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Her judgment of the effort when she had one to judge: progress (yes/no/unclear), and when it isn't, the
    # cause she favours, a check, what it would support and what it would leave unknown (stage 2).
    assessment: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("level IN ('react', 'light', 'quiet', 'hard')", name="ck_mind_thoughts_level"),
        CheckConstraint("status IN ('done', 'stale', 'unfinished', 'dropped')", name="ck_mind_thoughts_status"),
        Index("ix_mind_thoughts_user_created", "user_id", "created_at"),
        Index("ix_mind_thoughts_activity_created", "user_id", "activity_id", "created_at"),
    )


class GameExperience(Base):
    """One thing that happened in a game session, recorded by code, never by a
    model: a skill's outcome, something the pack noticed, the lessons in her
    hands' prompt when a run started. Append-only; the raw material reflection
    learns from, and what measuring learning counts."""

    __tablename__ = "game_experiences"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="CASCADE"), nullable=False
    )
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    event_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('skill_outcome', 'notice', 'lessons_applied')", name="ck_game_experiences_kind"
        ),
        UniqueConstraint("user_id", "event_key", name="uq_game_experiences_event"),
        Index("ix_game_experiences_session", "session_id", "id"),
        Index("ix_game_experiences_user_game", "user_id", "game", "id"),
    )


class GamePlayerLink(Base):
    """Which player in a game is the user ("tearDrop12" in Minecraft), so she knows who "me" is
    whoever else is online, and remembers play with the user by name. Set when the user says so."""

    __tablename__ = "game_player_links"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    player_name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (UniqueConstraint("user_id", "game", name="uq_game_player_links_user_game"),)


class GameLesson(Base):
    """Something she learned about playing a game: when <situation>, <advice>.

    Level 1 learning, applied automatically: a ``skill`` lesson (how an action
    behaves) goes to her hands' prompt; a ``plan`` lesson (what to do, in what
    order, when) goes to Jophiel's game summary, where she sets goals. A lesson
    starts as ``trial`` and earns trust from evidence: each reflection that
    finds a later session supporting it adds support, contradicting it adds
    contradiction. Every count is backed by experience ids, so a model's guess
    never becomes a lesson on its own."""

    __tablename__ = "game_lessons"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    normalized_key: Mapped[str] = mapped_column(String(96), nullable=False)
    situation: Mapped[str] = mapped_column(Text, nullable=False)
    advice: Mapped[str] = mapped_column(Text, nullable=False)
    level: Mapped[str] = mapped_column(String(8), nullable=False, default="skill", server_default="skill")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="trial", server_default="trial")
    support_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    contradict_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # [{"session_id", "verdict": "new"|"supports"|"contradicts", "experience_ids": [...], "at"}]
    evidence: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("status IN ('trial', 'confirmed', 'retired')", name="ck_game_lessons_status"),
        CheckConstraint("level IN ('skill', 'plan')", name="ck_game_lessons_level"),
        UniqueConstraint("user_id", "game", "normalized_key", name="uq_game_lessons_key"),
    )


class GameProposal(Base):
    """Level 3 learning: a change to the game code she suggests (a skill that
    fails for reasons she can't fix by choosing differently, a missing skill).
    Never applied by the app: the user reviews it and hands it to a coding
    agent. Repeats add evidence to the same proposal instead of a new one."""

    __tablename__ = "game_proposals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    normalized_key: Mapped[str] = mapped_column(String(96), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    area: Mapped[str] = mapped_column(String(64), nullable=False)
    problem: Mapped[str] = mapped_column(Text, nullable=False)
    suggestion: Mapped[str] = mapped_column(Text, nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # [{"session_id", "experience_ids": [...], "examples": [outcome lines], "at"}]
    evidence: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", server_default="open")
    user_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'accepted', 'implemented', 'rejected')", name="ck_game_proposals_status"
        ),
        UniqueConstraint("user_id", "game", "normalized_key", name="uq_game_proposals_key"),
    )


class GameSkillAttempt(Base):
    """One time she tried to teach herself a move (stage H1, services/game_practice.py):
    the task, every program she wrote for it with what it did and the critic's
    verdict, and how it ended. Started only from a turn where the user spoke
    (she may offer; only the user says go). Kept until the user wipes game data;
    the programs that worked are what the skill library (H2) will build on."""

    __tablename__ = "game_skill_attempts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="SET NULL"), nullable=True
    )
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    # "offer": she offered and the user said yes; "user": the user asked for it; "trial": the execution of an
    # experiment of the retired learner's (none run any more).
    origin: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="queued", server_default="queued")
    # [{"n", "approach", "code", "program": {status, reason, value, calls, log, seconds},
    #   "facts": {inventory, moved_m, ...}, "verdict": {"success", "reason"}}]
    tries: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    code: Mapped[str | None] = mapped_column(Text, nullable=True)  # the program that worked
    stop_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'learned', 'failed', 'stopped')",
                        name="ck_game_skill_attempts_status"),
        # self: she started it herself (exploring, or a step no skill does; stage H3)
        CheckConstraint("origin IN ('offer', 'user', 'self', 'trial')", name="ck_game_skill_attempts_origin"),
        # One attempt at a time per session: her body can only learn one thing at once.
        Index("uq_game_skill_attempts_active_session", "session_id", unique=True,
              postgresql_where=text("status IN ('queued', 'running')")),
        Index("ix_game_skill_attempts_user_created", "user_id", "created_at"),
    )


class GameChallenge(Base):
    """A challenge she set herself while exploring (stage H3, services/game_challenges.py):
    proposed when a goal is done, active once she makes it her goal, then done, given up
    (she set another goal), replaced (the user gave one) or expired (the session ended)."""

    __tablename__ = "game_challenges"
    __table_args__ = (
        CheckConstraint("status IN ('proposed','active','done','given_up','replaced','expired')",
                        name="ck_game_challenges_status"),
        Index("ix_game_challenges_user_game", "user_id", "game", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="SET NULL"), nullable=True
    )
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    challenge: Mapped[str] = mapped_column(Text, nullable=False)
    why: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    aim: Mapped[str] = mapped_column(String(16), nullable=False)  # discover | for_us
    check: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # a StepCheck, when one fits
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="proposed", server_default="proposed")
    plan_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)  # the plan that is this challenge
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    learned: Mapped[list | None] = mapped_column(JSONB, nullable=True)  # names of moves learned on the way
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GameLearnedSkill(Base):
    """A move she taught herself (stage H2): the program from an attempt that worked,
    kept per user so her hands can use it in any later session (services/game_skills.py).
    Usable as soon as it's learned; the user can switch it off or delete it on the
    Learning page. Learning the same move again replaces the program. Three misses in
    a row switch it off by themselves; a learned program is tidied once, and the tidied
    copy goes back to ``original_code`` if it misses before it ever worked."""

    __tablename__ = "game_learned_skills"
    __table_args__ = (UniqueConstraint("user_id", "game", "name", name="uq_game_learned_skills_user_game_name"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)  # the skill her hands pick: learned_<words>
    task: Mapped[str] = mapped_column(Text, nullable=False)
    code: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("game_skill_attempts.id", ondelete="SET NULL"), nullable=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    uses: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    successes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    misses_in_row: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    off_reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # why it switched itself off
    original_code: Mapped[str | None] = mapped_column(Text, nullable=True)  # as learned, when ``code`` is tidied
    tidy_note: Mapped[str | None] = mapped_column(Text, nullable=True)  # what the tidy changed, or why it was undone
    tidy_proven: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class GameReflectionJob(Base):
    """One reflection per stretch of play: the experiences after
    ``from_experience_id`` up to ``up_to_experience_id``. Queued in the
    transaction that takes the session out of play (paused, offline, ended),
    since a session is rarely ended outright. Leased like the other job
    tables; Postgres is authoritative."""

    __tablename__ = "game_reflection_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="CASCADE"), nullable=False
    )
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    # The stretch reflected on: experiences with from < id <= up_to (from 0 = the session's start).
    from_experience_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    up_to_experience_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    claim_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What the reflection did: counts and ids, for the learning page and reports.
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'skipped', 'failed')", name="ck_game_reflection_jobs_status"
        ),
        Index("ix_game_reflection_jobs_claim", "status", "created_at"),
        UniqueConstraint("session_id", "up_to_experience_id", name="uq_game_reflection_jobs_segment"),
    )


# --------------------------------------------------------------------------- #
# Working memory (docs/COLUMBINA_MEMORY_SESSION1_SPEC.md §4; services/memory_manager.py):
# contexts, goals that outlive their steps, commitments, intentions, questions, recent events,
# and where each came from. General: a game is one source of contexts and events among others.
# Rows reference each other through composite keys that carry user_id (or context_id), so nothing
# can point across users or contexts; those references are NO ACTION, so only the account cascade
# and the reset remove a referenced row.
# --------------------------------------------------------------------------- #

# The column named "text" shadows sqlalchemy.text inside these class bodies.
sa_text = text

MEMORY_CONTEXT_KINDS = ("general", "activity", "project", "world")
MEMORY_CONTEXT_STATUSES = ("active", "paused", "closed")
WORKING_ITEM_KINDS = ("goal", "intention", "commitment", "question", "hypothesis", "decision", "plan", "constraint")
# What may point at the goal it serves (parent_id): a sub-goal, and her own items and the user's rules for it
# (docs/learning-system/AUDIT-2026-11-04-learning-from-experience.md: an outcome gathers the approaches taken for it).
WORKING_ITEM_SERVES = ("goal", "decision", "intention", "hypothesis", "question", "constraint")
# Per kind: (open statuses, closed statuses).
WORKING_ITEM_STATUSES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "goal": (("active", "suspended"), ("completed", "abandoned")),
    "commitment": (("open", "needs_review"), ("fulfilled", "cancelled")),
    "intention": (("active",), ("done", "dropped", "lapsed")),
    # Open: "open" (not asked yet, for hers; waiting on her, for theirs), "asked" (hers, asked and waiting on their
    # answer: the asking message is its "asked" evidence). Closed: answered, dropped, or "stale" (no longer matters).
    "question": (("open", "asked"), ("answered", "dropped", "stale")),
    # Hers, from her own thinking (docs/COLUMBINA_THOUGHT_MEMORY_SPEC.md): a suspicion, and what she decided.
    "hypothesis": (("open",), ("supported", "disproved", "unresolved")),
    "decision": (("active",), ("superseded", "withdrawn")),
    # Something the user means to do at a time ("visit Nora in December"): its time passing without word of
    # it makes it needs_review, never happened.
    "plan": (("planned", "needs_review"), ("happened", "cancelled")),
    # A rule the user gave for an outcome, in their words ("this is your task, don't follow me"): in force until
    # lifted. Which layer a correction changes is her mind's call; this is where a lasting rule goes.
    "constraint": (("active",), ("lifted",)),
}
WORKING_ITEM_CLOSED = tuple(sorted({s for _, closed in WORKING_ITEM_STATUSES.values() for s in closed}))
# basis: what she read when she thought it; restated: she reached it again. Neither is support.
# asked: the message of hers that asked an open question of hers.
MEMORY_EVIDENCE_ROLES = ("origin", "support", "resolution", "correction", "basis", "restated", "asked")


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


_WORKING_ITEM_STATUS_CHECK = " OR ".join(
    f"(kind = '{kind}' AND status IN ({_in(opened + closed)}))"
    for kind, (opened, closed) in WORKING_ITEM_STATUSES.items()
)


class MemoryContext(Base):
    """Where a memory belongs: a world, an activity, a project, or the user's general life (the default,
    one per user). Normal use only closes a context; deleting one fails while anything references it."""

    __tablename__ = "memory_contexts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    # Who can recognise it again (e.g. "minecraft_pack"), and that source's identity for it.
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    external_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"kind IN ({_in(MEMORY_CONTEXT_KINDS)})", name="ck_memory_contexts_kind"),
        CheckConstraint(f"status IN ({_in(MEMORY_CONTEXT_STATUSES)})", name="ck_memory_contexts_status"),
        CheckConstraint("btrim(label) <> ''", name="ck_memory_contexts_label"),
        CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)", name="ck_memory_contexts_closed"),
        CheckConstraint(
            "kind <> 'general' OR (source IS NULL AND external_ref IS NULL AND parent_id IS NULL "
            "AND status <> 'closed')", name="ck_memory_contexts_general"),
        CheckConstraint("external_ref IS NULL OR source IS NOT NULL", name="ck_memory_contexts_ref"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="ck_memory_contexts_parent_self"),
        UniqueConstraint("id", "user_id", name="uq_memory_contexts_id_user"),
        ForeignKeyConstraint(["parent_id", "user_id"], ["memory_contexts.id", "memory_contexts.user_id"],
                             name="fk_memory_contexts_parent"),
        Index("uq_memory_contexts_general", "user_id", unique=True, postgresql_where=sa_text("kind = 'general'")),
        Index("uq_memory_contexts_ref", "user_id", "source", "external_ref", unique=True,
              postgresql_where=sa_text("external_ref IS NOT NULL")),
        Index("ix_memory_contexts_user_status", "user_id", "status", sa_text("last_active_at DESC")),
    )


class WorkingItem(Base, TimeFieldsMixin, LetGoMixin):
    """Unfinished business: a goal (with sub-goals), a commitment owed by one party to the other, her own
    intention, a question waiting for an answer, or, from her own thinking, a hypothesis or a decision.
    Stands on its own: its text, status, context and times are complete without its evidence links. Time
    and plan changes never close a goal."""

    __tablename__ = "working_items"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    context_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Who wants it (goal), who owes it (commitment), whose it is (intention), who asked (question).
    owner: Mapped[str] = mapped_column(String(16), nullable=False)
    owed_to: Mapped[str | None] = mapped_column(String(16), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    done_when: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "reported": the user said it; "inferred": she concluded it.
    epistemic: Mapped[str] = mapped_column(String(16), nullable=False)
    # Why she concluded it, from her own thinking (a thought handed to memory); null for what the user said.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # Which revision of each fact it was last checked against after that fact changed: {fact id: revision}.
    checked_facts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict,
                                                server_default=sa_text("'{}'::jsonb"))
    # A plan's own words, copied from the user's message ("going to see Nora in Lisbon in December").
    user_words: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The unresolved disagreement it depends on (a question her mind raised about a conflict): settling the
    # conflict closes it (services/memory_conflicts.settle).
    premise_conflict_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # A promise owed when something happens rather than at a time (services/memory_manager.note_commitment):
    # {"kind": "event", "text": "when the report finishes"} (her mind recognises it), or {"kind": "work", "work_id",
    # "request_id", "text"} (background work of hers: its end is recognised by code). ``trigger_met_at``: when code
    # saw that work end; until then the promise can't be kept.
    trigger: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    trigger_met_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A question of hers handed to her mind as a wake once (services/mind_conversation.py), so she can choose to
    # follow it up while they're quiet. Set for the backlog by migration e8b3f1a6c4d7, so it's never handed over.
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A promise of hers kept by words that went out on a channel that confirms delivery later (WhatsApp):
    # {"message_id", "reason", "at"} until the channel says delivered (then fulfilled) or failed (then it stays
    # open, with why). A question of hers: {"message_id", "at"}, the message she meant to ask it in, until the
    # questions reader marks it asked or lets it go back (services/open_questions.py). Migration f2a6d9c3b8e1.
    keeping: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Who it's with (PLAN_PEOPLE_P3.md, migration d9f3b6a1e4c7): the other party of a promise, whose question, plan
    # or goal it is; a row of the people table. The owner's row when no one else (``_item_person``). ``owner`` /
    # ``owed_to`` still say which side ("user" is that person, "columbina" her).
    person_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # A promise to someone on the phone: the conversation it was made in, the only one a reply that keeps it may
    # reach them in (services/person_promises.py). None: the owner's, or one no phone reply can keep.
    phone_conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(["person_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="SET NULL (person_id)", name="fk_working_items_person"),
        Index("ix_working_items_person", "person_id",
              postgresql_where=sa_text("person_id IS NOT NULL AND closed_at IS NULL")),
        ForeignKeyConstraint(["premise_conflict_id", "user_id"], ["memory_conflicts.id", "memory_conflicts.user_id"],
                             ondelete="SET NULL (premise_conflict_id)", name="fk_working_items_premise_conflict"),
        Index("ix_working_items_premise_conflict", "premise_conflict_id",
              postgresql_where=sa_text("premise_conflict_id IS NOT NULL")),
        CheckConstraint(f"kind IN ({_in(WORKING_ITEM_KINDS)})", name="ck_working_items_kind"),
        CheckConstraint(_WORKING_ITEM_STATUS_CHECK, name="ck_working_items_status"),
        CheckConstraint("owner IN ('user', 'columbina', 'shared')", name="ck_working_items_owner"),
        CheckConstraint("epistemic IN ('reported', 'inferred')", name="ck_working_items_epistemic"),
        CheckConstraint("btrim(text) <> ''", name="ck_working_items_text"),
        CheckConstraint(f"(closed_at IS NOT NULL) = (status IN ({_in(WORKING_ITEM_CLOSED)}))",
                        name="ck_working_items_closed"),
        CheckConstraint(f"parent_id IS NULL OR (kind IN ({_in(WORKING_ITEM_SERVES)}) AND parent_id <> id)",
                        name="ck_working_items_parent"),
        CheckConstraint("kind <> 'constraint' OR coalesce(btrim(user_words), '') <> ''",
                        name="ck_working_items_constraint_words"),
        CheckConstraint("(kind = 'commitment') = (owed_to IS NOT NULL)", name="ck_working_items_owed_to"),
        # Owed by one party to the other; "I'll remember to..." to herself is an intention.
        CheckConstraint("kind <> 'commitment' OR (owner IN ('user', 'columbina') AND owed_to IN ('user', 'columbina') "
                        "AND owner <> owed_to)", name="ck_working_items_commitment_parties"),
        CheckConstraint("kind <> 'intention' OR due_at IS NOT NULL", name="ck_working_items_intention_due"),
        CheckConstraint("revision >= 1", name="ck_working_items_revision"),
        CheckConstraint("kind <> 'plan' OR coalesce(btrim(user_words), '') <> ''", name="ck_working_items_plan_words"),
        *_time_checks("working_items"),
        UniqueConstraint("id", "user_id", name="uq_working_items_id_user"),
        UniqueConstraint("id", "context_id", name="uq_working_items_id_context"),
        ForeignKeyConstraint(["context_id", "user_id"], ["memory_contexts.id", "memory_contexts.user_id"],
                             name="fk_working_items_context"),
        ForeignKeyConstraint(["parent_id", "context_id"], ["working_items.id", "working_items.context_id"],
                             name="fk_working_items_parent"),
        Index("ix_working_items_user_status", "user_id", "status"),
        Index("ix_working_items_context_kind_status", "context_id", "kind", "status"),
        Index("ix_working_items_parent", "parent_id", postgresql_where=sa_text("parent_id IS NOT NULL")),
        Index("ix_working_items_due", "due_at", postgresql_where=sa_text("due_at IS NOT NULL AND closed_at IS NULL")),
        # A let-go plan prompts no follow-up (PLAN_PEOPLE_P2.md).
        ForeignKeyConstraint(["let_go_by", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="SET NULL (let_go_by)", name="fk_working_items_let_go_by"),
    )


class MemoryEvent(Base):
    """Something meaningful that happened, in a context: short, one line, never a sensor sample. Where it
    came from is an evidence link, not a column."""

    __tablename__ = "memory_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    context_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    epistemic: Mapped[str] = mapped_column(String(16), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    dedupe_key: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("epistemic IN ('observed', 'reported', 'inferred')", name="ck_memory_events_epistemic"),
        CheckConstraint("btrim(text) <> ''", name="ck_memory_events_text"),
        UniqueConstraint("id", "user_id", name="uq_memory_events_id_user"),
        ForeignKeyConstraint(["context_id", "user_id"], ["memory_contexts.id", "memory_contexts.user_id"],
                             name="fk_memory_events_context"),
        ForeignKeyConstraint(["item_id", "user_id"], ["working_items.id", "working_items.user_id"],
                             ondelete="SET NULL (item_id)", name="fk_memory_events_item"),
        Index("uq_memory_events_dedupe", "user_id", "dedupe_key", unique=True,
              postgresql_where=sa_text("dedupe_key IS NOT NULL")),
        Index("ix_memory_events_context", "context_id", sa_text("id DESC")),
        Index("ix_memory_events_user", "user_id", "id"),
    )


class MemoryManagerState(Base):
    """The manager's own bookkeeping per user, for the due checks and for inspection. Pending work is a
    query over working_items, never stored here."""

    __tablename__ = "memory_manager_state"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    focus_context_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    last_event_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    last_tick_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_decision: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(["focus_context_id", "user_id"], ["memory_contexts.id", "memory_contexts.user_id"],
                             ondelete="SET NULL (focus_context_id)", name="fk_memory_manager_state_focus"),
        Index("ix_memory_manager_state_next_check", "next_check_at"),
    )


class MemoryEvidence(Base):
    """Where a memory came from: one target (an item, an event, a fact or an entity) and one source, each a
    real, owner-checked foreign key. Deleting the source deletes the link and nothing else: the memory stands
    on its own. A fact's links (stage 3): ``origin`` where it was first said, ``restated``/``correction`` where
    its wording changed, ``support`` where it was said again unchanged."""

    __tablename__ = "memory_evidence"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fact_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    line_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=True)
    session_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("desktop_session_events.id", ondelete="CASCADE"), nullable=True)
    thought_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mind_thoughts.id", ondelete="CASCADE"), nullable=True)
    experience_id: Mapped[int | None] = mapped_column(
        ForeignKey("game_experiences.id", ondelete="CASCADE"), nullable=True)
    observation_id: Mapped[int | None] = mapped_column(
        ForeignKey("observations.id", ondelete="CASCADE"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("num_nonnulls(item_id, event_id, fact_id, entity_id, line_id) = 1", name="ck_memory_evidence_target"),
        CheckConstraint("num_nonnulls(message_id, session_event_id, thought_id, experience_id, observation_id) = 1",
                        name="ck_memory_evidence_source"),
        CheckConstraint(f"role IN ({_in(MEMORY_EVIDENCE_ROLES)}) AND (role <> 'resolution' OR item_id IS NOT NULL)",
                        name="ck_memory_evidence_role"),
        ForeignKeyConstraint(["item_id", "user_id"], ["working_items.id", "working_items.user_id"],
                             ondelete="CASCADE", name="fk_memory_evidence_item"),
        ForeignKeyConstraint(["event_id", "user_id"], ["memory_events.id", "memory_events.user_id"],
                             ondelete="CASCADE", name="fk_memory_evidence_event"),
        ForeignKeyConstraint(["line_id", "user_id"], ["page_lines.id", "page_lines.user_id"],
                             ondelete="CASCADE", name="fk_memory_evidence_line"),
        Index("ix_memory_evidence_line", "line_id", postgresql_where=sa_text("line_id IS NOT NULL")),
        ForeignKeyConstraint(["fact_id", "user_id"], ["semantic_memories.id", "semantic_memories.user_id"],
                             ondelete="CASCADE", name="fk_memory_evidence_fact"),
        ForeignKeyConstraint(["entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_memory_evidence_entity"),
        UniqueConstraint("item_id", "event_id", "fact_id", "entity_id", "role", "message_id", "session_event_id",
                         "thought_id", "experience_id", "observation_id", "line_id", name="uq_memory_evidence",
                         postgresql_nulls_not_distinct=True),
        Index("ix_memory_evidence_item", "item_id"),
        Index("ix_memory_evidence_event", "event_id"),
        Index("ix_memory_evidence_fact", "fact_id", postgresql_where=sa_text("fact_id IS NOT NULL")),
        Index("ix_memory_evidence_entity", "entity_id", postgresql_where=sa_text("entity_id IS NOT NULL")),
        Index("ix_memory_evidence_message", "message_id"),
        Index("ix_memory_evidence_session_event", "session_event_id"),
        Index("ix_memory_evidence_thought", "thought_id"),
        Index("ix_memory_evidence_experience", "experience_id"),
        Index("ix_memory_evidence_observation", "observation_id"),
    )



MEMORY_ENTITY_LINK_ROLES = ("participant", "place", "about", "reference")


class MemoryEntityLink(Base):
    """Who or what a plan or an episode involves: the user's sister in "visit Nora in December", the place it's
    at. One target (an item or an episode) per row, both owner-checked keys; it goes with either side."""

    __tablename__ = "memory_entity_links"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("num_nonnulls(item_id, episode_id) = 1", name="ck_memory_entity_links_target"),
        CheckConstraint(f"role IN ({_in(MEMORY_ENTITY_LINK_ROLES)})", name="ck_memory_entity_links_role"),
        ForeignKeyConstraint(["entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_memory_entity_links_entity"),
        ForeignKeyConstraint(["item_id", "user_id"], ["working_items.id", "working_items.user_id"],
                             ondelete="CASCADE", name="fk_memory_entity_links_item"),
        ForeignKeyConstraint(["episode_id", "user_id"], ["episodic_memories.id", "episodic_memories.user_id"],
                             ondelete="CASCADE", name="fk_memory_entity_links_episode"),
        UniqueConstraint("entity_id", "item_id", "episode_id", "role", name="uq_memory_entity_links",
                         postgresql_nulls_not_distinct=True),
        Index("ix_memory_entity_links_entity", "entity_id"),
        Index("ix_memory_entity_links_item", "item_id", postgresql_where=sa_text("item_id IS NOT NULL")),
        Index("ix_memory_entity_links_episode", "episode_id", postgresql_where=sa_text("episode_id IS NOT NULL")),
    )


PERSON_LINK_BASES = ("owner", "seen", "claimed")


class PersonLink(Base):
    """Two rows of the people table she found to be one person (PLAN_PEOPLE_P1.md, migration a1d5f8c3e7b9;
    services/people.py): "that was my sister texting", "it's me, new number". A link moves nothing: reading a person
    reads everything linked to them, and undoing one (``undone_at``) leaves each side with exactly what it had.
    ``basis``: whose word it rests on (``owner``: the owner said so; ``seen``: she saw it herself; ``claimed``: only
    the person's own claim). Where it came from: the owner's message in the app (``message_id``) or, for the phone,
    the conversation's opaque id (``phone_conversation_id``; phone messages aren't kept here) and her own
    ``reason``, never anyone's words. ``entity_a`` < ``entity_b``; one live record per pair and place (the app, or one
    phone conversation), so a link made on a phone wake is its own beside one made in the app."""

    __tablename__ = "person_links"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    entity_a: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    entity_b: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    basis: Mapped[str] = mapped_column(String(8), nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    phone_conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    undone_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("entity_a < entity_b", name="ck_person_links_order"),
        CheckConstraint(f"basis IN ({_in(PERSON_LINK_BASES)})", name="ck_person_links_basis"),
        CheckConstraint("btrim(reason) <> ''", name="ck_person_links_reason"),
        ForeignKeyConstraint(["entity_a", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_person_links_a"),
        ForeignKeyConstraint(["entity_b", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_person_links_b"),
        # One live record per pair and place (the app, or one phone conversation; migration b8e3f6a2d9c4).
        Index("uq_person_links_live", "user_id", "entity_a", "entity_b", sa_text("coalesce(phone_conversation_id, '')"),
              unique=True, postgresql_where=sa_text("undone_at IS NULL")),
        Index("ix_person_links_a", "entity_a"),
        Index("ix_person_links_b", "entity_b"),
    )


def ensure_owner_row(connection, user_id: uuid.UUID) -> None:
    """The owner's row in the people table (id = user_id), made if it isn't there; named from ``users.name``.
    Connection-level, so it can run inside a flush (the inserts below) as well as from services/people.py."""
    from sqlalchemy import select as sa_select
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    name = connection.execute(sa_select(User.name).where(User.id == user_id)).scalar()
    name = " ".join((name or "").split()) or "the owner"
    connection.execute(pg_insert(MemoryEntity.__table__).values(
        id=user_id, user_id=user_id, kind="person", name=name, is_owner=True, metadata={"names": [name]},
    ).on_conflict_do_nothing())


SELF_NAMESPACE = uuid.UUID("6f1d3c2a-8e4b-4f7a-9c5d-2b8e1a4f6c3d")  # the migration b4f8d2e6a9c1 has the same
SELF_NAME = "Jophiel"


def self_id(user_id: uuid.UUID) -> uuid.UUID:
    """Her own row's id in this account's people table (PLAN_HER_LIFE.md): fixed from the account's, no lookup."""
    return uuid.uuid5(SELF_NAMESPACE, str(user_id))


def ensure_self_row(connection, user_id: uuid.UUID) -> None:
    """Her own row in the people table, made if it isn't there (the migration made one for every account then)."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    connection.execute(pg_insert(MemoryEntity.__table__).values(
        id=self_id(user_id), user_id=user_id, kind="person", name=SELF_NAME, is_self=True,
        metadata={"names": [SELF_NAME]},
    ).on_conflict_do_nothing())


def _told_default(connection, target, *, saw: bool = False) -> None:
    """Who told her, when the writer didn't say (PLAN_PEOPLE_P2.md): the owner, about themselves (``said``) or about
    someone else (``told``); ``saw`` with no teller for what she was there for."""
    if target.basis is not None:
        return
    if saw:
        target.told_by_entity_id, target.basis = None, "saw"
        return
    ensure_owner_row(connection, target.user_id)
    target.told_by_entity_id = target.user_id
    target.basis = "said" if target.entity_id == target.user_id else "told"


@event.listens_for(SemanticMemory, "before_insert")
def _fact_person(mapper, connection, target) -> None:
    """A fact that names no one is the owner's (PLAN_PEOPLE_P1.md §2): it points at their row, never at nothing.
    Who told her and where from, when the writer didn't say (PLAN_PEOPLE_P2.md): the owner, from its message."""
    if target.user_id is None:
        return
    if target.entity_id is None:
        ensure_owner_row(connection, target.user_id)
        target.entity_id = target.user_id
    _told_default(connection, target)
    if not target.sources and target.source_message_id is not None:
        target.sources = [{"app": str(target.source_message_id)}]


@event.listens_for(PageLine, "before_insert")
def _line_person(mapper, connection, target) -> None:
    """A line that names no one is on the owner's page; told by them when the writer didn't say."""
    if target.user_id is None:
        return
    if target.entity_id is None:
        ensure_owner_row(connection, target.user_id)
        target.entity_id = target.user_id
    _told_default(connection, target, saw=target.part == "understanding")


@event.listens_for(WorkingItem, "before_insert")
def _item_person(mapper, connection, target) -> None:
    """An item that names no one is the owner's (PLAN_PEOPLE_P3.md): it points at their row."""
    if target.user_id is not None and target.person_id is None:
        ensure_owner_row(connection, target.user_id)
        target.person_id = target.user_id


@event.listens_for(EpisodicMemory, "before_insert")
def _memory_person(mapper, connection, target) -> None:
    """An episode is about someone: the owner's row when no one else (PLAN_PEOPLE_P2.md). A game episode is what she
    saw herself; any other was told by the owner, from its messages, when the writer didn't say."""
    if target.user_id is None:
        return
    if target.entity_id is None:
        ensure_owner_row(connection, target.user_id)
        target.entity_id = target.user_id
    _told_default(connection, target, saw=(target.context or {}).get("source") == "game")
    if not target.sources and target.source_message_ids:
        target.sources = [{"app": str(m)} for m in target.source_message_ids]


@event.listens_for(ChatMessage, "before_insert")
def _message_speaker(mapper, connection, target) -> None:
    """A user message in the app is the owner's (PLAN_PEOPLE_P2.md): it names their row; hers names no one."""
    from sqlalchemy import select as sa_select

    if target.role != "user" or target.conversation_id is None:
        return
    user_id = connection.execute(sa_select(Conversation.user_id).where(
        Conversation.id == target.conversation_id)).scalar()
    if user_id is None:
        return  # the insert itself fails on the missing conversation
    if target.speaker_entity_id is None or target.speaker_entity_id == user_id:
        ensure_owner_row(connection, user_id)
        target.speaker_entity_id = user_id


LET_GO_REQUEST_STATUSES = ("pending", "matched")


class MemoryLetGoRequest(Base):
    """Someone asked her to let something go (PLAN_PEOPLE_P2.md): who asked (a row of the people table), their
    words, where (``{"app": message id}`` / ``{"phone": conversation, "event": event id}``), what she understood it
    to cover. ``pending`` until it's matched to what it covers (``matched``: the memory ids), so a request made
    before what it's about was written down is still honoured when it is. Erased with the person who asked."""

    __tablename__ = "memory_let_go_requests"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    asked_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    words: Mapped[str] = mapped_column(Text, nullable=False)
    about: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="pending", server_default="pending")
    matched: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    matched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"status IN ({_in(LET_GO_REQUEST_STATUSES)})", name="ck_memory_let_go_requests_status"),
        CheckConstraint("btrim(words) <> '' AND btrim(about) <> ''", name="ck_memory_let_go_requests_text"),
        ForeignKeyConstraint(["asked_by", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_memory_let_go_requests_asked_by"),
        Index("ix_memory_let_go_requests_user", "user_id", "status"),
    )


# pending -> running -> written / nothing (no one but her spoke) / failed (attempts spent, error kept); backlog: what
# was there before the writer existed (migration c2e7a4f9d1b6), never written.
MEMORY_WRITE_STATUSES = ("pending", "running", "written", "nothing", "failed", "backlog")
MEMORY_WRITE_FINISHED = ("written", "nothing", "failed", "backlog")


class MemoryWrite(Base):
    """One stretch of a conversation claimed to be looked back on (services/look_back.py): an app conversation's messages ``from_sequence`` → ``through_sequence``, or a phone conversation's trail entries
    ``from_seq`` → ``through_seq`` (``events``: their ids, never text). Claimed by inserting it (unique per
    conversation and ``through``); retried with a lease and backoff like a memory job, never lost: ``failed`` keeps
    its error, shown on the System page. ``result``: only on claims from before the steps.

    Carried out in steps (migration d5e1b9c7a3f8): ``step`` is the one to run next, and ``attempts``, the lease and the
    backoff are that step's; ``steps`` holds each finished one (``status``, ``attempts``, ``error``, ``result``, and the
    ids of what it kept: never any text). One claim open per conversation at a time."""

    __tablename__ = "memory_writes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=True)
    phone_conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    from_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    through_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    from_seq: Mapped[float | None] = mapped_column(Float, nullable=True)
    through_seq: Mapped[float | None] = mapped_column(Float, nullable=True)
    events: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                      nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    step: Mapped[str | None] = mapped_column(String(24), nullable=True)
    steps: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("uq_memory_writes_app_open", "conversation_id", unique=True,
              postgresql_where=text("conversation_id IS NOT NULL AND status IN ('pending', 'running')")),
        Index("uq_memory_writes_phone_open", "user_id", "phone_conversation_id", unique=True,
              postgresql_where=text("phone_conversation_id IS NOT NULL AND status IN ('pending', 'running')")),
        CheckConstraint(f"status IN ({_in(MEMORY_WRITE_STATUSES)})", name="ck_memory_writes_status"),
        CheckConstraint(
            "(conversation_id IS NOT NULL AND phone_conversation_id IS NULL AND from_sequence IS NOT NULL "
            "AND through_sequence IS NOT NULL AND from_sequence <= through_sequence) "
            "OR (conversation_id IS NULL AND phone_conversation_id IS NOT NULL AND from_seq IS NOT NULL "
            "AND through_seq IS NOT NULL AND from_seq <= through_seq)", name="ck_memory_writes_where"),
        Index("uq_memory_writes_app", "conversation_id", "through_sequence", unique=True,
              postgresql_where=text("conversation_id IS NOT NULL")),
        Index("uq_memory_writes_phone", "user_id", "phone_conversation_id", "through_seq", unique=True,
              postgresql_where=text("phone_conversation_id IS NOT NULL")),
        Index("ix_memory_writes_due", "status", "next_attempt_at"),
    )


# --------------------------------------------------------------------------- #
# Observation (docs/COLUMBINA_MEMORY_SESSION2_SPEC.md): what a source reported
# --------------------------------------------------------------------------- #

OBSERVATION_ACTORS = ("user", "columbina", "environment", "tool", "system")
# inferred: her own reasoning (a thought handed to memory), neither observed nor reported.
OBSERVATION_EPISTEMIC = ("observed", "reported", "inferred")
OBSERVATION_ORIGINS = ("user", "external", "system", "model")
OBSERVATION_SALIENCE = ("routine", "notable", "critical")
OBSERVATION_PROCESSING_STATUSES = ("pending", "retry", "applied", "skipped", "failed")
OBSERVATION_AVAILABILITY = ("unknown", "online", "offline")


class Observation(Base):
    """One report from a source, normalized: immutable once written (a trigger allows only clearing a
    reference whose target went away). The source's own record stays authoritative; this is its common
    shape, with no message bodies copied in. Its id is identity, not commit order."""

    __tablename__ = "observations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Bound by the source when it knows (e.g. the world a skill ran in); else observation_bindings.
    context_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    source_instance: Mapped[str] = mapped_column(String(160), nullable=False)
    source_event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    actor: Mapped[str] = mapped_column(String(16), nullable=False)
    epistemic: Mapped[str] = mapped_column(String(16), nullable=False)
    content_origin: Mapped[str] = mapped_column(String(16), nullable=False)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    salience: Mapped[str] = mapped_column(String(16), nullable=False)
    caused_by_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    outcome_of_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=True)
    delivery_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_deliveries.id", ondelete="CASCADE"), nullable=True)
    experience_id: Mapped[int | None] = mapped_column(
        ForeignKey("game_experiences.id", ondelete="CASCADE"), nullable=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="SET NULL"), nullable=True)
    thought_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mind_thoughts.id", ondelete="CASCADE"), nullable=True)

    __table_args__ = (
        CheckConstraint(f"actor IN ({_in(OBSERVATION_ACTORS)})", name="ck_observations_actor"),
        CheckConstraint(f"epistemic IN ({_in(OBSERVATION_EPISTEMIC)})", name="ck_observations_epistemic"),
        CheckConstraint(f"content_origin IN ({_in(OBSERVATION_ORIGINS)})", name="ck_observations_origin"),
        CheckConstraint(f"salience IN ({_in(OBSERVATION_SALIENCE)})", name="ck_observations_salience"),
        CheckConstraint("char_length(summary) BETWEEN 1 AND 500 AND btrim(summary) <> ''",
                        name="ck_observations_summary"),
        CheckConstraint("schema_version >= 1", name="ck_observations_schema_version"),
        CheckConstraint("btrim(source) <> '' AND btrim(source_instance) <> '' AND btrim(source_event_key) <> ''",
                        name="ck_observations_identity"),
        CheckConstraint("caused_by_id IS NULL OR caused_by_id <> id", name="ck_observations_caused_by_self"),
        CheckConstraint("outcome_of_id IS NULL OR outcome_of_id <> id", name="ck_observations_outcome_self"),
        UniqueConstraint("user_id", "source", "source_instance", "source_event_key", name="uq_observations_source_key"),
        UniqueConstraint("id", "user_id", name="uq_observations_id_user"),
        ForeignKeyConstraint(["context_id", "user_id"], ["memory_contexts.id", "memory_contexts.user_id"],
                             name="fk_observations_context"),
        ForeignKeyConstraint(["caused_by_id", "user_id"], ["observations.id", "observations.user_id"],
                             ondelete="SET NULL (caused_by_id)", name="fk_observations_caused_by"),
        ForeignKeyConstraint(["outcome_of_id", "user_id"], ["observations.id", "observations.user_id"],
                             ondelete="SET NULL (outcome_of_id)", name="fk_observations_outcome_of"),
        Index("ix_observations_user_received", "user_id", sa_text("received_at DESC"), sa_text("id DESC")),
        Index("ix_observations_context_received", "context_id", sa_text("received_at DESC"), sa_text("id DESC"),
              postgresql_where=sa_text("context_id IS NOT NULL")),
        Index("ix_observations_message", "message_id", postgresql_where=sa_text("message_id IS NOT NULL")),
        Index("ix_observations_delivery", "delivery_id", postgresql_where=sa_text("delivery_id IS NOT NULL")),
        Index("ix_observations_experience", "experience_id", postgresql_where=sa_text("experience_id IS NOT NULL")),
        Index("ix_observations_session", "session_id", postgresql_where=sa_text("session_id IS NOT NULL")),
        Index("ix_observations_thought", "thought_id", postgresql_where=sa_text("thought_id IS NOT NULL")),
        Index("ix_observations_caused_by", "caused_by_id", postgresql_where=sa_text("caused_by_id IS NOT NULL")),
        Index("ix_observations_outcome_of", "outcome_of_id", postgresql_where=sa_text("outcome_of_id IS NOT NULL")),
    )


class ObservationProcessing(Base):
    """Whether one consumer has dealt with one observation: durable per row, so an observation that
    commits late (a lower id after higher ones were processed) is still processed. Only ``memory`` today."""

    __tablename__ = "observation_processing"

    observation_id: Mapped[int] = mapped_column(
        ForeignKey("observations.id", ondelete="CASCADE"), primary_key=True)
    consumer: Mapped[str] = mapped_column(String(16), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                      nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    rule_version: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        CheckConstraint(f"status IN ({_in(OBSERVATION_PROCESSING_STATUSES)})", name="ck_observation_processing_status"),
        CheckConstraint("attempts >= 0", name="ck_observation_processing_attempts"),
        CheckConstraint("(status IN ('applied', 'skipped', 'failed')) = (processed_at IS NOT NULL)",
                        name="ck_observation_processing_done"),
        ForeignKeyConstraint(["observation_id", "user_id"], ["observations.id", "observations.user_id"],
                             ondelete="CASCADE", name="fk_observation_processing_observation"),
        Index("ix_observation_processing_due", "consumer", "next_attempt_at", "observation_id",
              postgresql_where=sa_text("status IN ('pending', 'retry')")),
        Index("ix_observation_processing_user", "user_id", "consumer", "status"),
    )


class ObservationBinding(Base):
    """The context an observation was bound to after the fact (e.g. a user message, once her reply showed
    which context it was about). Kept apart so the observation itself never changes."""

    __tablename__ = "observation_bindings"

    observation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    context_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # How it was bound: focus_at_reply, focus_at_message, source_context_at_time.
    method: Mapped[str] = mapped_column(String(32), nullable=False)
    bound_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(["observation_id", "user_id"], ["observations.id", "observations.user_id"],
                             ondelete="CASCADE", name="fk_observation_bindings_observation"),
        ForeignKeyConstraint(["context_id", "user_id"], ["memory_contexts.id", "memory_contexts.user_id"],
                             name="fk_observation_bindings_context"),
        Index("ix_observation_bindings_context", "context_id"),
    )


class ObservationSource(Base):
    """A source's health and progress, per user and instance (a conversation, a game session): mutable,
    unlike its observations. Availability, freshness and meaningful change are kept apart: silence in a
    conversation says nothing about whether the user is there."""

    __tablename__ = "observation_sources"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_instance: Mapped[str] = mapped_column(String(160), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=sa_text("true"))
    availability: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown", server_default="unknown")
    last_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_change_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Adapter-specific durable ingestion progress (e.g. {"sequence": 41} for a conversation).
    position: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    last_decision: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict,
                                                server_default=sa_text("'{}'::jsonb"))
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"availability IN ({_in(OBSERVATION_AVAILABILITY)})", name="ck_observation_sources_availability"),
        CheckConstraint("revision >= 1", name="ck_observation_sources_revision"),
    )


class ObservationAdapter(Base):
    """An adapter's own run state, for all users: when capture began (nothing older is imported), its last
    run and decision."""

    __tablename__ = "observation_adapters"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_decision: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict,
                                                server_default=sa_text("'{}'::jsonb"))


# An observation is immutable: the only change allowed is clearing a reference whose target went away
# (a context removed by a reset, an expired causal link, a deleted game session).
OBSERVATION_IMMUTABLE_DDL = """
CREATE OR REPLACE FUNCTION observations_immutable() RETURNS trigger AS $$
BEGIN
    IF (NEW.context_id IS DISTINCT FROM OLD.context_id AND NEW.context_id IS NOT NULL)
       OR (NEW.caused_by_id IS DISTINCT FROM OLD.caused_by_id AND NEW.caused_by_id IS NOT NULL)
       OR (NEW.outcome_of_id IS DISTINCT FROM OLD.outcome_of_id AND NEW.outcome_of_id IS NOT NULL)
       OR (NEW.session_id IS DISTINCT FROM OLD.session_id AND NEW.session_id IS NOT NULL)
       OR (to_jsonb(NEW) - ARRAY['context_id', 'caused_by_id', 'outcome_of_id', 'session_id'])
          IS DISTINCT FROM (to_jsonb(OLD) - ARRAY['context_id', 'caused_by_id', 'outcome_of_id', 'session_id']) THEN
        RAISE EXCEPTION 'observations are immutable' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER observations_immutable BEFORE UPDATE ON observations
    FOR EACH ROW EXECUTE FUNCTION observations_immutable();
"""

event.listen(Observation.__table__, "after_create", DDL(OBSERVATION_IMMUTABLE_DDL).execute_if(dialect="postgresql"))

# Parents: a working item's parent is a goal, and no chain of parents (items or contexts) loops back.
# The composite keys already keep a parent in the same context (items) or user (contexts).
WORKING_MEMORY_PARENT_DDL = """
CREATE OR REPLACE FUNCTION working_items_parent_check() RETURNS trigger AS $$
DECLARE
    walker uuid;
    steps integer := 0;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.kind IS DISTINCT FROM OLD.kind
       AND EXISTS (SELECT 1 FROM working_items WHERE parent_id = NEW.id) THEN
        RAISE EXCEPTION 'working_items: a goal with sub-goals keeps its kind' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF (SELECT kind FROM working_items WHERE id = NEW.parent_id) IS DISTINCT FROM 'goal' THEN
        RAISE EXCEPTION 'working_items: a parent must be a goal' USING ERRCODE = 'check_violation';
    END IF;
    walker := NEW.parent_id;
    WHILE walker IS NOT NULL LOOP
        IF walker = NEW.id OR steps > 64 THEN
            RAISE EXCEPTION 'working_items: parents may not loop' USING ERRCODE = 'check_violation';
        END IF;
        steps := steps + 1;
        SELECT parent_id INTO walker FROM working_items WHERE id = walker;
    END LOOP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER working_items_parent_check BEFORE INSERT OR UPDATE OF parent_id, kind, context_id ON working_items
    FOR EACH ROW EXECUTE FUNCTION working_items_parent_check();
"""

MEMORY_CONTEXT_PARENT_DDL = """
CREATE OR REPLACE FUNCTION memory_contexts_parent_check() RETURNS trigger AS $$
DECLARE
    walker uuid;
    steps integer := 0;
BEGIN
    walker := NEW.parent_id;
    WHILE walker IS NOT NULL LOOP
        IF walker = NEW.id OR steps > 64 THEN
            RAISE EXCEPTION 'memory_contexts: parents may not loop' USING ERRCODE = 'check_violation';
        END IF;
        steps := steps + 1;
        SELECT parent_id INTO walker FROM memory_contexts WHERE id = walker;
    END LOOP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER memory_contexts_parent_check BEFORE INSERT OR UPDATE OF parent_id ON memory_contexts
    FOR EACH ROW EXECUTE FUNCTION memory_contexts_parent_check();
"""

event.listen(WorkingItem.__table__, "after_create", DDL(WORKING_MEMORY_PARENT_DDL).execute_if(dialect="postgresql"))
event.listen(MemoryContext.__table__, "after_create", DDL(MEMORY_CONTEXT_PARENT_DDL).execute_if(dialect="postgresql"))


# --------------------------------------------------------------------------- #
# Recall (docs/COLUMBINA_MEMORY_SESSION3_RECALL_SPEC.md): what a reply was given, and what it used
# --------------------------------------------------------------------------- #

RECALL_RELATIONS = ("supplied", "referenced")
RECALL_ASSOCIATION_STATUSES = ("none", "pending", "done", "ambiguous", "failed", "skipped")
RECALL_EMBEDDING_STATUSES = ("pending", "done", "failed")


class RecallReceipt(Base):
    """What one reply was given from memory: the search outcome and coverage, and counts that outlive the
    memories themselves. No memory text: a deleted memory leaves only the count behind."""

    __tablename__ = "recall_receipts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    assistant_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False, unique=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    purpose: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    coverage: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    association_status: Mapped[str] = mapped_column(String(16), nullable=False, default="none",
                                                    server_default="none")
    association_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('not_searched', 'matched', 'no_match', 'partial', 'failed')",
                        name="ck_recall_receipts_status"),
        CheckConstraint(f"association_status IN ({_in(RECALL_ASSOCIATION_STATUSES)})",
                        name="ck_recall_receipts_association"),
        UniqueConstraint("id", "user_id", name="uq_recall_receipts_id_user"),
        Index("ix_recall_receipts_conversation", "conversation_id", "created_at"),
        Index("ix_recall_receipts_user", "user_id", "created_at"),
    )


class RecallReference(Base):
    """One memory a reply was given (``supplied``) or that a span of the delivered answer is about
    (``referenced``, an association hypothesis, not proof the sentence is true). Exactly one target, a
    real foreign key with the same owner: deleting the memory deletes the row."""

    __tablename__ = "recall_references"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    receipt_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    relation: Mapped[str] = mapped_column(String(16), nullable=False)
    fact_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    line_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # A transcript passage she was given (stage 5): its owner is checked by a trigger (messages have no user column).
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)
    target_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    span_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    span_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    method: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"relation IN ({_in(RECALL_RELATIONS)})", name="ck_recall_references_relation"),
        CheckConstraint("num_nonnulls(fact_id, episode_id, event_id, item_id, message_id, line_id) = 1",
                        name="ck_recall_references_target"),
        CheckConstraint("(span_start IS NULL) = (span_end IS NULL) AND (span_start IS NULL OR "
                        "(span_start >= 0 AND span_end > span_start))", name="ck_recall_references_span"),
        CheckConstraint("relation = 'referenced' OR span_start IS NULL", name="ck_recall_references_supplied_span"),
        ForeignKeyConstraint(["receipt_id", "user_id"], ["recall_receipts.id", "recall_receipts.user_id"],
                             ondelete="CASCADE", name="fk_recall_references_receipt"),
        ForeignKeyConstraint(["line_id", "user_id"], ["page_lines.id", "page_lines.user_id"],
                             ondelete="CASCADE", name="fk_recall_references_line"),
        Index("ix_recall_references_line", "line_id", postgresql_where=sa_text("line_id IS NOT NULL")),
        ForeignKeyConstraint(["fact_id", "user_id"], ["semantic_memories.id", "semantic_memories.user_id"],
                             ondelete="CASCADE", name="fk_recall_references_fact"),
        ForeignKeyConstraint(["episode_id", "user_id"], ["episodic_memories.id", "episodic_memories.user_id"],
                             ondelete="CASCADE", name="fk_recall_references_episode"),
        ForeignKeyConstraint(["event_id", "user_id"], ["memory_events.id", "memory_events.user_id"],
                             ondelete="CASCADE", name="fk_recall_references_event"),
        ForeignKeyConstraint(["item_id", "user_id"], ["working_items.id", "working_items.user_id"],
                             ondelete="CASCADE", name="fk_recall_references_item"),
        Index("uq_recall_references_supplied", "receipt_id", "fact_id", "episode_id", "event_id", "item_id",
              "message_id", "line_id", unique=True,
              postgresql_where=sa_text("relation = 'supplied'"), postgresql_nulls_not_distinct=True),
        Index("ix_recall_references_receipt", "receipt_id"),
        Index("ix_recall_references_event", "event_id", postgresql_where=sa_text("event_id IS NOT NULL")),
        Index("ix_recall_references_item", "item_id", postgresql_where=sa_text("item_id IS NOT NULL")),
        Index("ix_recall_references_fact", "fact_id", postgresql_where=sa_text("fact_id IS NOT NULL")),
        Index("ix_recall_references_episode", "episode_id", postgresql_where=sa_text("episode_id IS NOT NULL")),
        Index("ix_recall_references_message", "message_id", postgresql_where=sa_text("message_id IS NOT NULL")),
    )


RECALL_REFERENCE_MESSAGE_OWNER_DDL = """
CREATE OR REPLACE FUNCTION recall_references_message_owner_check() RETURNS trigger AS $$
BEGIN
    IF NEW.message_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
            WHERE m.id = NEW.message_id AND c.user_id = NEW.user_id) THEN
        RAISE EXCEPTION 'a recalled message must belong to its owner' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER recall_references_message_owner_check BEFORE INSERT OR UPDATE ON recall_references
    FOR EACH ROW EXECUTE FUNCTION recall_references_message_owner_check();
"""
event.listen(RecallReference.__table__, "after_create",
             DDL(RECALL_REFERENCE_MESSAGE_OWNER_DDL).execute_if(dialect="postgresql"))


RECALL_HISTORY_STATUSES = ("complete", "partial", "no_history", "failed")
RECALL_HISTORY_SPEAKERS = ("user", "columbina", "source", "memory")


class RecallReconstruction(Base):
    """One history her ``recall_history`` tool rebuilt for a reply (docs/COLUMBINA_SOURCE_BACKED_RECALL.md):
    what was asked, the checked account (citations as spans into the passages, never copied text), how the
    collection went, and the reader's model and input digest, so what generation received can be traced
    later. Its passages are ``recall_reconstruction_sources``. Belongs to the reply's receipt."""

    __tablename__ = "recall_reconstructions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    receipt_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)  # as the tool was asked, bounded
    about: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    input_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    coverage: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"status IN ({_in(RECALL_HISTORY_STATUSES)})", name="ck_recall_reconstructions_status"),
        UniqueConstraint("id", "user_id", name="uq_recall_reconstructions_id_user"),
        ForeignKeyConstraint(["receipt_id", "user_id"], ["recall_receipts.id", "recall_receipts.user_id"],
                             ondelete="CASCADE", name="fk_recall_reconstructions_receipt"),
        Index("ix_recall_reconstructions_receipt", "receipt_id"),
    )


class RecallReconstructionSource(Base):
    """One passage a rebuilt history was shown: exactly one real target (a memory, or the message,
    observation, experience, session event or thought it came from), its version then (``fingerprint``),
    who asserted it, and whether the account cited it. No text: deleting the source deletes the row, and
    the reconstruction keeps only its counts. A trigger checks a source row belongs to the owner."""

    __tablename__ = "recall_reconstruction_sources"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    reconstruction_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    label: Mapped[str] = mapped_column(String(8), nullable=False)
    speaker: Mapped[str] = mapped_column(String(16), nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
    cited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    in_scope: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)
    said_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fact_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    line_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=True)
    observation_id: Mapped[int | None] = mapped_column(
        ForeignKey("observations.id", ondelete="CASCADE"), nullable=True)
    experience_id: Mapped[int | None] = mapped_column(
        ForeignKey("game_experiences.id", ondelete="CASCADE"), nullable=True)
    session_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("desktop_session_events.id", ondelete="CASCADE"), nullable=True)
    thought_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mind_thoughts.id", ondelete="CASCADE"), nullable=True)

    __table_args__ = (
        CheckConstraint(f"speaker IN ({_in(RECALL_HISTORY_SPEAKERS)})", name="ck_recall_reconstruction_sources_speaker"),
        CheckConstraint("num_nonnulls(fact_id, episode_id, event_id, item_id, message_id, observation_id, "
                        "experience_id, session_event_id, thought_id, line_id) = 1",
                        name="ck_recall_reconstruction_sources_target"),
        UniqueConstraint("reconstruction_id", "label", name="uq_recall_reconstruction_sources_label"),
        ForeignKeyConstraint(["reconstruction_id", "user_id"],
                             ["recall_reconstructions.id", "recall_reconstructions.user_id"],
                             ondelete="CASCADE", name="fk_recall_reconstruction_sources_reconstruction"),
        ForeignKeyConstraint(["line_id", "user_id"], ["page_lines.id", "page_lines.user_id"],
                             ondelete="CASCADE", name="fk_recall_reconstruction_sources_line"),
        Index("ix_recall_reconstruction_sources_line", "line_id", postgresql_where=sa_text("line_id IS NOT NULL")),
        ForeignKeyConstraint(["fact_id", "user_id"], ["semantic_memories.id", "semantic_memories.user_id"],
                             ondelete="CASCADE", name="fk_recall_reconstruction_sources_fact"),
        ForeignKeyConstraint(["episode_id", "user_id"], ["episodic_memories.id", "episodic_memories.user_id"],
                             ondelete="CASCADE", name="fk_recall_reconstruction_sources_episode"),
        ForeignKeyConstraint(["event_id", "user_id"], ["memory_events.id", "memory_events.user_id"],
                             ondelete="CASCADE", name="fk_recall_reconstruction_sources_event"),
        ForeignKeyConstraint(["item_id", "user_id"], ["working_items.id", "working_items.user_id"],
                             ondelete="CASCADE", name="fk_recall_reconstruction_sources_item"),
        Index("ix_recall_reconstruction_sources_reconstruction", "reconstruction_id"),
        Index("ix_recall_reconstruction_sources_message", "message_id", postgresql_where=sa_text("message_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_event", "event_id", postgresql_where=sa_text("event_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_item", "item_id", postgresql_where=sa_text("item_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_fact", "fact_id", postgresql_where=sa_text("fact_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_episode", "episode_id",
              postgresql_where=sa_text("episode_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_observation", "observation_id",
              postgresql_where=sa_text("observation_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_experience", "experience_id",
              postgresql_where=sa_text("experience_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_session_event", "session_event_id",
              postgresql_where=sa_text("session_event_id IS NOT NULL")),
        Index("ix_recall_reconstruction_sources_thought", "thought_id",
              postgresql_where=sa_text("thought_id IS NOT NULL")),
    )


class MemoryEventEmbedding(Base):
    """A memory event's embedding, written in the background so writing an event stays code-only. Recall
    works without it (context, words, time); a result whose fingerprint no longer matches is discarded."""

    __tablename__ = "memory_event_embeddings"

    event_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    text_version: Mapped[str] = mapped_column(String(16), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)
    vector: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                      nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"status IN ({_in(RECALL_EMBEDDING_STATUSES)})", name="ck_memory_event_embeddings_status"),
        CheckConstraint("(status = 'done') = (vector IS NOT NULL)", name="ck_memory_event_embeddings_vector"),
        ForeignKeyConstraint(["event_id", "user_id"], ["memory_events.id", "memory_events.user_id"],
                             ondelete="CASCADE", name="fk_memory_event_embeddings_event"),
        Index("ix_memory_event_embeddings_due", "status", "next_attempt_at"),
    )


# A receipt belongs to the user whose conversation the reply is in.
RECALL_RECEIPT_OWNER_DDL = """
CREATE OR REPLACE FUNCTION recall_receipts_owner_check() RETURNS trigger AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.id = NEW.assistant_message_id AND c.id = NEW.conversation_id
                         AND c.user_id = NEW.user_id) THEN
        RAISE EXCEPTION 'a recall receipt must belong to the reply''s owner' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER recall_receipts_owner_check BEFORE INSERT OR UPDATE ON recall_receipts
    FOR EACH ROW EXECUTE FUNCTION recall_receipts_owner_check();
"""

event.listen(RecallReceipt.__table__, "after_create", DDL(RECALL_RECEIPT_OWNER_DDL).execute_if(dialect="postgresql"))

# A rebuilt history's source rows belong to its owner (memories are checked by their composite keys).
RECALL_RECONSTRUCTION_SOURCE_OWNER_DDL = """
CREATE OR REPLACE FUNCTION recall_reconstruction_sources_owner_check() RETURNS trigger AS $$
BEGIN
    IF (NEW.message_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
            WHERE m.id = NEW.message_id AND c.user_id = NEW.user_id))
       OR (NEW.observation_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM observations o WHERE o.id = NEW.observation_id AND o.user_id = NEW.user_id))
       OR (NEW.experience_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM game_experiences g WHERE g.id = NEW.experience_id AND g.user_id = NEW.user_id))
       OR (NEW.thought_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM mind_thoughts t WHERE t.id = NEW.thought_id AND t.user_id = NEW.user_id))
       OR (NEW.session_event_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM desktop_session_events e JOIN desktop_sessions s ON s.id = e.session_id
            WHERE e.id = NEW.session_event_id AND s.owner_user_id = NEW.user_id)) THEN
        RAISE EXCEPTION 'a reconstruction source must belong to its owner' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER recall_reconstruction_sources_owner_check BEFORE INSERT OR UPDATE ON recall_reconstruction_sources
    FOR EACH ROW EXECUTE FUNCTION recall_reconstruction_sources_owner_check();
"""

event.listen(RecallReconstructionSource.__table__, "after_create",
             DDL(RECALL_RECONSTRUCTION_SOURCE_OWNER_DDL).execute_if(dialect="postgresql"))


# --------------------------------------------------------------------------- #
# Corrections (docs/COLUMBINA_MEMORY_CORRECTIONS.md): the user correcting something said or recorded earlier
# --------------------------------------------------------------------------- #

MEMORY_CORRECTION_KINDS = ("changed", "mistaken", "unspecified")
MEMORY_CORRECTION_STATUSES = ("pending", "processing", "applied", "failed")


class MemoryCorrection(Base):
    """One explicit correction by the user, as semantic consolidation read it from their message: what it's
    about, what was said or recorded before (when known), what holds now, and whether the thing changed
    or the earlier statement was a mistake. Written in the same transaction as the consolidated facts, then
    applied by the memory manager to the current memories it affects (``result`` says which and how). The
    queue and the structured record behind the ``corrected`` memory event; deleting the message deletes it."""

    __tablename__ = "memory_corrections"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    source_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False)
    memory_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memory_jobs.id", ondelete="SET NULL"), nullable=True)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    attribute: Mapped[str | None] = mapped_column(Text, nullable=True)
    previous_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    user_words: Mapped[str] = mapped_column(Text, nullable=False)
    # When the user said it (their message's time): corrections apply in this order.
    said_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                      nullable=False)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"kind IN ({_in(MEMORY_CORRECTION_KINDS)})", name="ck_memory_corrections_kind"),
        CheckConstraint(f"status IN ({_in(MEMORY_CORRECTION_STATUSES)})", name="ck_memory_corrections_status"),
        CheckConstraint("btrim(subject) <> '' AND btrim(new_value) <> '' AND btrim(user_words) <> ''",
                        name="ck_memory_corrections_text"),
        CheckConstraint("(status = 'applied') = (applied_at IS NOT NULL)", name="ck_memory_corrections_applied"),
        UniqueConstraint("user_id", "source_message_id", "fingerprint", name="uq_memory_corrections_once"),
        ForeignKeyConstraint(["event_id", "user_id"], ["memory_events.id", "memory_events.user_id"],
                             ondelete="SET NULL (event_id)", name="fk_memory_corrections_event"),
        Index("ix_memory_corrections_due", "status", "next_attempt_at"),
        Index("ix_memory_corrections_user", "user_id", "said_at"),
        Index("ix_memory_corrections_message", "source_message_id"),
    )


MEMORY_CORRECTION_OWNER_DDL = """
CREATE OR REPLACE FUNCTION memory_corrections_owner_check() RETURNS trigger AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.id = NEW.source_message_id AND c.user_id = NEW.user_id AND m.role = 'user') THEN
        RAISE EXCEPTION 'a correction must come from its owner''s own message' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER memory_corrections_owner_check BEFORE INSERT OR UPDATE OF source_message_id, user_id
    ON memory_corrections FOR EACH ROW EXECUTE FUNCTION memory_corrections_owner_check();
"""

event.listen(MemoryCorrection.__table__, "after_create",
             DDL(MEMORY_CORRECTION_OWNER_DDL).execute_if(dialect="postgresql"))


# pending -> processing -> applying (its corrections are queued) -> done; or failed (retried daily until
# ``daily_until`` first), or superseded (a newer change of the same fact took its items over). What's held is
# kept in ``memory_dependencies`` (stage 4), not by this status: a failure never lifts a hold.
MEMORY_FACT_REVISION_STATUSES = ("pending", "processing", "applying", "done", "failed", "superseded")
MEMORY_FACT_REVISION_HOLDING = ("pending", "processing", "applying")
MEMORY_FACT_REVISION_SETTLED = ("done", "failed", "superseded")


class MemoryFactRevision(Base):
    """A fact's wording changed in consolidation (``services/memory_reconcile.py``). Kept as evidence: the old
    and new versions and the message behind the change, then read for the change it supports (or none: a
    paraphrase); a supported change becomes a ``memory_corrections`` row that reaches the working items.
    ``held_item_ids``: open items that share a source with the old version, held from autonomous use until
    this is settled (only potentially affected, never assumed to state the fact)."""

    __tablename__ = "memory_fact_revisions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    fact_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("semantic_memories.id", ondelete="CASCADE"),
                                               nullable=False)
    from_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    to_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    old_content: Mapped[str] = mapped_column(Text, nullable=False)
    new_content: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False)
    memory_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memory_jobs.id", ondelete="SET NULL"), nullable=True)
    held_item_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list,
                                                server_default=sa_text("'[]'::jsonb"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                      nullable=False)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when its quick retries ran out: retried once a day until then, then failed (its items stay held).
    daily_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"status IN ({_in(MEMORY_FACT_REVISION_STATUSES)})", name="ck_memory_fact_revisions_status"),
        CheckConstraint("to_revision > from_revision", name="ck_memory_fact_revisions_order"),
        CheckConstraint(f"(status IN ({_in(MEMORY_FACT_REVISION_SETTLED)})) = (settled_at IS NOT NULL)",
                        name="ck_memory_fact_revisions_settled"),
        UniqueConstraint("fact_id", "to_revision", name="uq_memory_fact_revisions_once"),
        Index("ix_memory_fact_revisions_due", "status", "next_attempt_at"),
        Index("ix_memory_fact_revisions_user", "user_id", "status"),
    )


# required: the item only makes sense while the fact holds ("visit Nora in Lisbon" on where Nora lives);
# context: it mentions or was thought with the fact, without relying on it; none: checked, unrelated; unknown:
# not known yet (an older item that shares a source or a person with the fact).
MEMORY_DEPENDENCY_ROLES = ("required", "context", "none", "unknown")
# valid: checked against ``checked_revision``; pending: the fact changed and it's being rechecked; review: the
# recheck couldn't settle it (failed, or the item needs a look): it may be out of date.
MEMORY_DEPENDENCY_STATES = ("valid", "pending", "review")
# derived: written when the item was made; judged: by a recheck's reading; candidate: queued for one;
# confirmed: the user's turn said it still stands.
MEMORY_DEPENDENCY_ORIGINS = ("derived", "judged", "candidate", "confirmed")
# Only these hold an item from autonomous use while not valid (an incidental link never blocks it).
MEMORY_DEPENDENCY_HOLDING_ROLES = ("required", "unknown")


class MemoryDependency(Base):
    """What a working item relies on (stage 4, ``services/memory_dependencies.py``): one row per item and fact,
    separate from provenance (``memory_evidence`` says where it came from; this says what must still hold for
    it to be usable). Both ends are owner-keyed and go with either side. ``pending_revision_id``: the fact's
    change (``memory_fact_revisions``) that owns the recheck; a newer change takes it over."""

    __tablename__ = "memory_dependencies"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    fact_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    checked_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pending_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memory_fact_revisions.id", ondelete="SET NULL"), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"role IN ({_in(MEMORY_DEPENDENCY_ROLES)})", name="ck_memory_dependencies_role"),
        CheckConstraint(f"state IN ({_in(MEMORY_DEPENDENCY_STATES)})", name="ck_memory_dependencies_state"),
        CheckConstraint(f"origin IN ({_in(MEMORY_DEPENDENCY_ORIGINS)})", name="ck_memory_dependencies_origin"),
        CheckConstraint("state <> 'valid' OR checked_revision IS NOT NULL", name="ck_memory_dependencies_checked"),
        ForeignKeyConstraint(["item_id", "user_id"], ["working_items.id", "working_items.user_id"],
                             ondelete="CASCADE", name="fk_memory_dependencies_item"),
        ForeignKeyConstraint(["fact_id", "user_id"], ["semantic_memories.id", "semantic_memories.user_id"],
                             ondelete="CASCADE", name="fk_memory_dependencies_fact"),
        UniqueConstraint("item_id", "fact_id", name="uq_memory_dependencies"),
        Index("ix_memory_dependencies_fact", "user_id", "fact_id"),
        Index("ix_memory_dependencies_item", "user_id", "item_id"),
        Index("ix_memory_dependencies_unsettled", "user_id", "state", postgresql_where=sa_text("state <> 'valid'")),
        Index("ix_memory_dependencies_revision", "pending_revision_id",
              postgresql_where=sa_text("pending_revision_id IS NOT NULL")),
    )


# open -> known_confirmed (the user settled it: the memory holds), fact_changed (the fact was revised since), or
# forgotten (the fact was forgotten).
MEMORY_CONFLICT_STATUSES = ("open", "known_confirmed", "fact_changed", "forgotten")


class MemoryConflict(Base):
    """A message disagreed with a fact without saying it changed or was wrong (services/memory_conflicts.py,
    docs/COLUMBINA_MEMORY_CONFLICTS.md). Memory never decides which holds: the fact is left as it was, this row
    keeps the disagreement visible (recall marks the fact unresolved), and her mind gets it as a problem, so
    her mind chooses whether to ask, think it over or leave it. ``fact_revision`` is the version that was
    contradicted; a later revision of the fact settles it as ``fact_changed``."""

    __tablename__ = "memory_conflicts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    fact_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    fact_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    known_content: Mapped[str] = mapped_column(Text, nullable=False)  # the fact as it read then
    stated: Mapped[str] = mapped_column(Text, nullable=False)
    user_words: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    memory_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memory_jobs.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", server_default="open")
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # to her mind
    settled_by_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # The fact must be this user's: ownership is a key, not a convention.
        ForeignKeyConstraint(("fact_id", "user_id"), ("semantic_memories.id", "semantic_memories.user_id"),
                             ondelete="CASCADE", name="fk_memory_conflicts_fact_owner"),
        CheckConstraint(f"status IN ({_in(MEMORY_CONFLICT_STATUSES)})", name="ck_memory_conflicts_status"),
        CheckConstraint("(status = 'open') = (settled_at IS NULL)", name="ck_memory_conflicts_settled"),
        UniqueConstraint("fact_id", "source_message_id", name="uq_memory_conflicts_once"),
        UniqueConstraint("id", "user_id", name="uq_memory_conflicts_id_user"),
        Index("ix_memory_conflicts_user", "user_id", "status"),
        Index("ix_memory_conflicts_fact", "fact_id", "status"),
    )


# ``partial``: forgotten, but some messages that also held other things are set aside whole from memory.
MEMORY_FORGET_STATUSES = ("pending", "done", "partial", "nothing_found", "failed")


class MemoryForget(Base):
    """A user's request to forget something (services/memory_forget.py). Content-free once settled: the request
    words live only in ``request`` while it's pending and are cleared when it ends; what remains is which message
    asked, how many records of each kind went, and the messages they came from (``memory_forgotten_sources``)."""

    __tablename__ = "memory_forgets"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    source_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    memory_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memory_jobs.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    request: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)  # pending only
    removed: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    # Hashes of the request's word stems (stage 5), kept once it's done: a reply that went back over the forgotten
    # history can't make memory learn it again. No words, only hashes.
    fence: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                      nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"status IN ({_in(MEMORY_FORGET_STATUSES)})", name="ck_memory_forgets_status"),
        CheckConstraint("(status = 'pending') = (finished_at IS NULL)", name="ck_memory_forgets_finished"),
        CheckConstraint("status = 'pending' OR request IS NULL", name="ck_memory_forgets_request_cleared"),
        UniqueConstraint("source_message_id", name="uq_memory_forgets_message"),
        UniqueConstraint("id", "user_id", name="uq_memory_forgets_id_user"),
        Index("ix_memory_forgets_due", "next_attempt_at", postgresql_where=sa_text("status = 'pending'")),
        Index("ix_memory_forgets_user", "user_id", "created_at"),
    )


class MemoryForgottenSource(Base):
    """A message that something forgotten came from: memory never re-reads it as context or re-extracts from it,
    so what was forgotten can't come back from its source (the message itself stays in the chat)."""

    __tablename__ = "memory_forgotten_sources"

    forget_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Which characters of the message are about what was forgotten, as [start, end) pairs (stage 5); null: the
    # whole message (it couldn't be separated safely). Memory reads the rest; transcript search keeps it all.
    spans: Mapped[list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(["forget_id", "user_id"], ["memory_forgets.id", "memory_forgets.user_id"],
                             ondelete="CASCADE", name="fk_memory_forgotten_sources_forget"),
        Index("ix_memory_forgotten_sources_message", "user_id", "message_id"),
    )


class ChatMessageEmbedding(Base):
    """A message's embedding for transcript search by meaning (stage 5, services/transcript_search.py): what was
    said, as far as it was heard, filled in the background. Search works without it (by words); a vector whose
    fingerprint no longer matches the heard text is ignored and filled again."""

    __tablename__ = "chat_message_embeddings"

    message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("chat_messages.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)
    vector: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                      nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"status IN ({_in(RECALL_EMBEDDING_STATUSES)})", name="ck_chat_message_embeddings_status"),
        CheckConstraint("(status = 'done') = (vector IS NOT NULL)", name="ck_chat_message_embeddings_vector"),
        Index("ix_chat_message_embeddings_user", "user_id", postgresql_where=sa_text("status = 'done'")),
        Index("ix_chat_message_embeddings_due", "status", "next_attempt_at"),
    )


MEMORY_UPKEEP_VERDICTS = ("different", "merged", "skipped")


class MemoryUpkeepPair(Base):
    """Two current facts upkeep looked at as possible duplicates (services/memory_upkeep.py, stage 5), and what it
    decided. ``different`` pairs aren't judged again until either fact's fingerprint changes. Content-free: ids and
    fingerprints only. A merged pair's duplicate is gone (its row with it); the row then keeps only the verdict."""

    __tablename__ = "memory_upkeep_pairs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    fact_a: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    fact_b: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    fingerprint_a: Mapped[str] = mapped_column(String(32), nullable=False)
    fingerprint_b: Mapped[str] = mapped_column(String(32), nullable=False)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(120), nullable=True)  # a code reason, never memory text
    judged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"verdict IN ({_in(MEMORY_UPKEEP_VERDICTS)})", name="ck_memory_upkeep_pairs_verdict"),
        CheckConstraint("fact_a < fact_b", name="ck_memory_upkeep_pairs_order"),
        ForeignKeyConstraint(["fact_a", "user_id"], ["semantic_memories.id", "semantic_memories.user_id"],
                             ondelete="CASCADE", name="fk_memory_upkeep_pairs_a"),
        ForeignKeyConstraint(["fact_b", "user_id"], ["semantic_memories.id", "semantic_memories.user_id"],
                             ondelete="CASCADE", name="fk_memory_upkeep_pairs_b"),
        UniqueConstraint("fact_a", "fact_b", name="uq_memory_upkeep_pairs"),
        Index("ix_memory_upkeep_pairs_user", "user_id", "judged_at"),
    )


class AutonomousDelivery(Base):
    """What she said on her own in one quiet stretch of a conversation (services/autonomous_speech.py): the stretch
    is ``after_sequence``, the user's latest message then, so a new user message starts a new one. Reserved in
    the delivery transaction; ``key`` is the premise it was about (a conflict, an item) and ``words`` its content
    words, so the same question isn't asked again in other words until the user writes."""

    __tablename__ = "autonomous_deliveries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    after_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # question / decision / guess / ...
    key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    words: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb"))
    work_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("work_id", name="uq_autonomous_deliveries_work"),
        Index("uq_autonomous_deliveries_key", "conversation_id", "after_sequence", "key", unique=True,
              postgresql_where=sa_text("key IS NOT NULL")),
        Index("ix_autonomous_deliveries_stretch", "conversation_id", "after_sequence"),
    )


class CoordinatorWork(Base):
    """Durable background work and wake events (services/coordinator.py): thinking her mind started (``mind``,
    with a ``recall`` it depends on), a thought or proposal another part of her handed over (``mind`` with its
    result already there), a reconsideration she scheduled (``wake``: due at ``next_attempt_at``), and
    maintenance (``memory``, ``observation``). Leased like ``chat_jobs``. ``completed`` never means its result
    was said: that's ``coordinator_outputs``. A new user message in the conversation supersedes unfinished
    thinking (never a ``wake``): it raises ``cancellation_generation``, which the worker checks before accepting
    a result and before any delivery."""

    __tablename__ = "coordinator_work"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_coordinator_work_idempotency"),
        CheckConstraint("kind IN ('recall', 'mind', 'wake', 'memory', 'observation')", name="ck_coordinator_work_kind"),
        CheckConstraint("status IN ('queued', 'waiting_for_memory', 'running', 'completed', 'failed', "
                        "'cancelled', 'expired', 'superseded', 'blocked')", name="ck_coordinator_work_status"),
        Index("ix_coordinator_work_claim", "status", "lease_expires_at"),
        Index("ix_coordinator_work_conversation", "conversation_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True, nullable=False)  # the turn
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"),
                                                       nullable=True)
    activity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    trigger_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    dependency_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued")
    input: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)  # what the work reads (ids, labels)
    input_versions: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    cancellation_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())


class MindEvaluation(Base):
    """One evaluation of her mind (services/mind_turn.py): why it ran (a user's message or a wake), what she did
    and what was delivered. ``outcome``: said / partial / silent (stay_silent) / no_words (a wake she wrote nothing
    for) / cancelled / failed; ``delivery``: delivered / partial / not_sent / cancelled / failed. History shows an
    evaluation without a message as a labelled record, never as words she said. Written once per turn.

    ``phone_conversation_id``: the chat on the phone it could write to, when it was with someone there (else she was
    in the app). ``ended``: she marked that a talk ended (``talk_ended``: ``over`` / ``new_subject``);
    ``ended_through``: its last message: the app
    conversation's sequence, or on the phone the trail's ``seq`` (services/chat_look_back.py looks back then)."""

    __tablename__ = "mind_evaluations"
    __table_args__ = (
        UniqueConstraint("turn_id", name="uq_mind_evaluations_turn"),
        CheckConstraint("outcome IN ('said', 'partial', 'silent', 'no_words', 'cancelled', 'failed')",
                        name="ck_mind_evaluations_outcome"),
        Index("ix_mind_evaluations_conversation", "conversation_id", "finished_at"),
        Index("ix_mind_evaluations_user", "user_id", "finished_at"),
        Index("ix_mind_evaluations_ended", "user_id", "conversation_id",
              postgresql_where=text("ended_through IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"),
                                                              nullable=True)
    turn_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    reason: Mapped[str] = mapped_column(String(24), nullable=False)
    trigger_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    work_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("coordinator_work.id", ondelete="SET NULL"),
                                                      nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    delivery: Mapped[str] = mapped_column(String(16), nullable=False)
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    silence_reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # hers, a few words
    tools: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)  # tool names, in order
    phone_conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ended: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ended_through: Mapped[float | None] = mapped_column(Float, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CoordinatorOutput(Base):
    """One output record per phase of a request: ``immediate`` (what the evaluation that started thinking did
    meanwhile: respond / silent) and ``follow_up`` (the wake of her mind for a finished item: ``wake`` when
    dispatched, then what she did, ``said`` / ``silent`` / ``no_words``; or ``superseded`` / ``rejected`` when
    execution facts kept it from waking her), and what was actually delivered. Unique per (request, phase), so a
    retry or restart never repeats a phase. Silence is a row here, never an empty assistant message."""

    __tablename__ = "coordinator_outputs"
    __table_args__ = (
        UniqueConstraint("request_id", "phase", name="uq_coordinator_outputs_phase"),
        CheckConstraint("phase IN ('immediate', 'follow_up')", name="ck_coordinator_outputs_phase"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"),
                                                       nullable=False)
    work_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("coordinator_work.id", ondelete="SET NULL"),
                                                      nullable=True)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_origin: Mapped[str] = mapped_column(String(32), nullable=False)
    missing_capability: Mapped[str | None] = mapped_column(Text, nullable=True)
    # decided -> dispatched -> delivered / partial / cancelled / failed; not_sent (silent, blocked, superseded)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="decided")
    # Set atomically with the saved reply; cleared only after transport publication.
    announcement_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    chat_job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("chat_jobs.id", ondelete="SET NULL"),
                                                          nullable=True)
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())


class FollowThroughAttempt(Base):
    """One thing she did to carry out a promise or intention of hers when a change made it due, on a wake that
    wasn't a message (services/follow_through.py, migration a3f8c1e6d9b4). ``transition``: the observed change
    that made it due (two observations of one change share it). ``observe``: what shows the result (a phone state
    field, read fresh after ``issued_at``); None when the action's own answer proves it.
    ``status``: sending -> pending (the device took it; the result isn't known) -> achieved / failed / unresolved;
    cancelled when the item closed meanwhile. A command accepted is never the goal reached."""

    __tablename__ = "follow_through_attempts"
    __table_args__ = (
        CheckConstraint("status IN ('sending', 'pending', 'achieved', 'failed', 'unresolved', 'cancelled')",
                        name="ck_follow_through_attempts_status"),
        Index("ix_follow_through_attempts_item", "user_id", "item_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("working_items.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True)
    transition: Mapped[str] = mapped_column(String(80), nullable=False)
    wake_work_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    observe: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="sending")
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    checks: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    check_work_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    settled_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())


class PracticeNote(Base):
    """One note of hers from using her tools (the tool-learning revamp, services/practice.py, app/ai/practice.py;
    migration b9d4e2f7a1c3): what works or doesn't with a tool in one place (an app or game), or an idea to try
    there. ``surface``: the device (``phone`` today). ``source``: ``practice`` (a review of her own use wrote it) or
    ``user`` (the user's words, written by them or by her on their word; a review never changes it). ``pinned``
    (migration a8e2d5c1f9b3): the user pinned it, so a review reads it but never rewrites or removes it, whoever wrote
    it. Removed notes are deleted, not kept: a note is a working note, not a record."""

    __tablename__ = "practice_notes"
    __table_args__ = (
        CheckConstraint("status IN ('known', 'to_try')", name="ck_practice_notes_status"),
        CheckConstraint("source IN ('practice', 'user')", name="ck_practice_notes_source"),
        CheckConstraint("kind IN ('tool', 'strategy', 'thing', 'talk', 'person')", name="ck_practice_notes_kind"),
        CheckConstraint("basis IN ('seen', 'general')", name="ck_practice_notes_basis"),
        Index("ix_practice_notes_place", "user_id", "surface", "place"),
        ForeignKeyConstraint(["person_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             ondelete="CASCADE", name="fk_practice_notes_person"),
        Index("ix_practice_notes_person", "user_id", "person_id", postgresql_where=text("person_id IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    surface: Mapped[str] = mapped_column(String(16), nullable=False)
    place: Mapped[str] = mapped_column(String(80), nullable=False)
    tool: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # tool: how to use her tools well there (her hands read it with the screen); strategy: free text on how to play
    # there (her planner reads it; migration d1f4b7a2c9e5, services/strategy.py), or ``thing``: what one kind of
    # thing in the place is and does (her planner and her mind read it; migration e6c3a9f1d4b8).
    # On surface ``conversation`` (migration c3f8a1d6e9b2, services/conversation_review.py): ``talk``, her own habits
    # with this person, and ``person``, what she's learned about them; place ``conversation``.
    kind: Mapped[str] = mapped_column(String(10), nullable=False, default="tool", server_default="tool")
    # Who a talk or person note is about (migration a1d5f8c3e7b9): the app chat's are the owner's row, the
    # phone's that phone person's. ``surface`` / ``place`` still say where it was learned. Filled in on insert
    # from them when left out (``_note_person`` below).
    person_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="known")
    source: Mapped[str] = mapped_column(String(8), nullable=False, default="practice")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # What a note rests on (migration f8a2c5e9b1d3): ``seen`` (play, the game's own screens, the user's word) or
    # ``general`` (a thing note from what the model knows of the game, not yet seen in play: always to_try).
    basis: Mapped[str] = mapped_column(String(8), nullable=False, default="seen", server_default="seen")
    # Its earlier versions, newest first (migration d3a8f6b1c5e2): [{"text", "status", "tool", "at"}], at most
    # services/practice.HISTORY_KEPT. Only the reviewer reads them, to see advice going in circles.
    history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list,
                                          server_default="[]")  # a string: ``text`` here is the column above
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())


class PlaceLayout(Base):
    """A place she uses (services/place_memory.py, app/ai/place_memory.py; migrations e4b9a2c7d1f3, f5c1a8e3b7d2):
    the header her lasting entries (``place_entries``) hang from, and ``her_layout``, her own lines about it
    (keep_in_mind). Her words, never a screenshot. This sitting's part lives in Redis only."""

    __tablename__ = "place_layouts"
    __table_args__ = (UniqueConstraint("user_id", "surface", "place", name="uq_place_layouts_place"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    surface: Mapped[str] = mapped_column(String(16), nullable=False)
    place: Mapped[str] = mapped_column(String(80), nullable=False)
    her_layout: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    # The worlds she came into here, by lowered name: {"name", "visits", "last"} (migration c9d2e6a4f8b1).
    worlds: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())
    entries: Mapped[list["PlaceEntry"]] = relationship(back_populates="layout", cascade="all, delete-orphan",
                                                       passive_deletes=True)


class PlaceEntry(Base):
    """One thing she knows of a place that holds next time (migration f5c1a8e3b7d2): a control fixed to the screen,
    a landmark or area of her own village, farm or world, or a thing she saw there (``near`` the landmark or area
    it's by). Per ``world`` (the name the screens give it; empty when the place has none, and always for a control:
controls are the whole place's, migration c9d2e6a4f8b1). Written by the updater
    from her screenshots, as edits; the owner can fix or remove one (/api/practice/places)."""

    __tablename__ = "place_entries"
    __table_args__ = (Index("ix_place_entries_place_world", "place_id", "world"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    place_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("place_layouts.id", ondelete="CASCADE"), nullable=False)
    world: Mapped[str] = mapped_column(String(80), nullable=False, default="", server_default="")
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    near_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("place_entries.id", ondelete="SET NULL"),
                                                      nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())
    layout: Mapped[PlaceLayout] = relationship(back_populates="entries")


class PracticeReview(Base):
    """One review of a stretch of her hands (services/practice.review; migration d3a8f6b1c5e2): what it found, so the
    next review of the same place reads how earlier stretches went (summary, result, counts, the user's advice)."""

    __tablename__ = "practice_reviews"
    __table_args__ = (Index("ix_practice_reviews_user", "user_id", "surface", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    surface: Mapped[str] = mapped_column(String(16), nullable=False)
    places: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    tallies: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    changes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    # What she watches for from now on, per place it reviewed ({"place", "text"}; migration b2f7c4e9a1d8): the newest
    # review of a place holds what she sees with every screen there (none listed for it: nothing).
    watch: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ConversationReview(Base):
    """What a look back on a chat came to understand (services/conversation_review.py; migration c3f8a1d6e9b2): the
    second step of its claim, ``write_id``. What it
    found (summary, looking back), what she watches for from now on, what it changed in her notes and the questions
    it handed her. ``outcome``: reviewed, nothing (a stretch with nothing to learn from), failed, or backlog
    (marked reviewed by the migration)."""

    __tablename__ = "conversation_reviews"
    __table_args__ = (
        UniqueConstraint("conversation_id", "through_sequence", name="uq_conversation_reviews_through"),
        Index("ix_conversation_reviews_user", "user_id", "created_at"),
        Index("ix_conversation_reviews_conversation", "conversation_id", "through_sequence"),
        Index("uq_conversation_reviews_phone_claim", "user_id", "phone_conversation_id", "claim_key", unique=True,
              postgresql_where=text("phone_conversation_id IS NOT NULL")),
        Index("ix_conversation_reviews_people", "people", postgresql_using="gin"),
        CheckConstraint(
            "(source = 'app' AND conversation_id IS NOT NULL AND through_sequence IS NOT NULL) "
            "OR (source = 'phone' AND phone_conversation_id IS NOT NULL)", name="ck_conversation_reviews_source"),
        Index("uq_conversation_reviews_write", "write_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # One reviewer (PLAN_PEOPLE_P4.md, migration a7c3e9f2d5b8): ``app`` (a conversation in the app, by sequence) or
    # ``phone`` (a chat on the phone, by its opaque id; no message text is kept; ``claim_key`` only on rows from before
    # the one claim). ``people``: everyone it covered (``memory_entities`` ids): past reviews are read per
    # person.
    source: Mapped[str] = mapped_column(String(8), nullable=False, default="app", server_default="app")
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"),
                                                              nullable=True)
    phone_conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    claim_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The claim this review is the second step of (services/look_back.py, migration d5e1b9c7a3f8).
    write_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("memory_writes.id", ondelete="SET NULL"),
                                                       nullable=True)
    people: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=False, default=list,
                                                    server_default=text("'{}'::uuid[]"))
    from_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    through_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    looking_back: Mapped[str | None] = mapped_column(Text, nullable=True)
    watch: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    changes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    questions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PersonWatch(Base):
    """What she's still trying to understand about one person (PLAN_PEOPLE_P4.md P5, migration a7c3e9f2d5b8): at
    most three lines, replaced only by a review that covered them (services/conversation_review.py); read with the
    owner in every app moment, with someone on the phone when she's with them, and when someone is named. Goes with
    the person (cascade)."""

    __tablename__ = "person_watch"
    __table_args__ = (
        ForeignKeyConstraint(["person_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                             name="fk_person_watch_person", ondelete="CASCADE"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    person_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    lines: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    review_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversation_reviews.id", ondelete="SET NULL"),
                                                        nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())


class StrategyReview(Base):
    """One look back of her strategy reviewer at a stretch of play (services/strategy.py; migration d1f4b7a2c9e5):
    how her plans held up against what the screens showed (never the score), the user's strategies she used, and
    what it changed in her strategy notes. The next review of the same place reads the newest few."""

    __tablename__ = "strategy_reviews"
    __table_args__ = (Index("ix_strategy_reviews_user", "user_id", "surface", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    surface: Mapped[str] = mapped_column(String(16), nullable=False)
    places: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    planned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    plan_judgment: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    looking_back: Mapped[str | None] = mapped_column(Text, nullable=True)
    plans: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    changes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# --------------------------------------------------------------------------- #
# Learning capture (docs/learning-system/01-capture-and-ownership.md; implementation and settings:
# docs/learning-system/01-implementation.md). Raw decision captures: what each learner was given and produced,
# and what actually executed. Written in the background by services/learning_capture.py, never on the reply
# path; kept LEARNING_CAPTURE_RETENTION_DAYS (30), and removed sooner with their conversation, message, game
# session or a forgotten memory. Links between attempts and executions are plain ids, not foreign keys: they are
# written asynchronously and out of order, and a missing one is a visible gap, never a failed insert.
# --------------------------------------------------------------------------- #

# The planner and hard thoughts joined in post-audit 1 (docs/learning-system/POST-AUDIT-01-implementation.md).
# mind: one evaluation of her mind (services/mind_turn.py): what she read, the tools she used, what she said.
CAPTURE_LEARNERS = ("mind", "hands", "planner", "hard_thought")
CAPTURE_ATTEMPT_STATUSES = ("ok", "invalid", "unavailable", "error")
# plan_apply: what application code did with the planner's decision (the plan revision it made, the rules it
# carried); thought_route: where a hard thought's conclusion went; step_check: code counting a plan step done;
# desktop_action: one action of her hands on her own desktop (services/desktop_control).
CAPTURE_EXECUTION_KINDS = ("reply", "heard", "channel_delivery", "skill_run", "plan_apply", "thought_route",
                           "step_check", "desktop_action")
# pack_dropped: trajectory chunks the game pack let go of before the backend took them (its buffer was full).
CAPTURE_GAP_REASONS = ("queue_full", "retries_exhausted", "unserializable", "source_gone", "shutdown", "pack_dropped")
# succeeded: did what was intended; deviated: did something, not exactly that (a reply cut off, a partial
# delivery); failed: known failure; unknown: no result known (yet, or ever); not_executed: never started;
# cancelled: stopped on purpose; handed_off: given to another owner (background work); not_sent: silence chosen.
CAPTURE_RESULTS = ("succeeded", "deviated", "failed", "unknown", "not_executed", "cancelled", "handed_off",
                   "not_sent")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


class CaptureBlob(Base):
    """Exact, immutable content an attempt referenced instead of embedding (a system prompt, a schema), per user:
    an attempt's ``{"$blob": sha}`` resolves here while the attempt exists; orphans are pruned."""

    __tablename__ = "capture_blobs"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                   nullable=False)


class DecisionAttempt(Base):
    """One learner invocation as it happened: the exact input frozen when supplied, the output when produced.
    ``id`` is assigned before the call and travels downstream; an actual retry is a new row whose
    ``prior_attempt_id`` is the one before; a persistence retry reuses the same id (insert does nothing twice).
    ``absent`` names what wasn't captured on purpose (no prediction, no alternatives), never filled in later."""

    __tablename__ = "decision_attempts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    learner: Mapped[str] = mapped_column(String(24), nullable=False)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(24), nullable=True)
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=True)
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=True)
    game_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="CASCADE"), nullable=True)
    prior_attempt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    upstream: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    versions: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    input: Mapped[dict] = mapped_column(JSONB, nullable=False)
    input_refs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb"))
    output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    absent: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb"))
    # Optional links later plans fill (a prediction made before acting; how a choice was selected). Null: none.
    prediction_ref: Mapped[str | None] = mapped_column(String(80), nullable=True)
    selection: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    blob_hashes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    produced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(_in("learner", CAPTURE_LEARNERS), name="ck_decision_attempts_learner"),
        CheckConstraint(_in("status", CAPTURE_ATTEMPT_STATUSES), name="ck_decision_attempts_status"),
        Index("ix_decision_attempts_user", "user_id", "captured_at"),
        Index("ix_decision_attempts_turn", "turn_id"),
        Index("ix_decision_attempts_session", "game_session_id"),
        Index("ix_decision_attempts_conversation", "conversation_id", "started_at"),
        Index("ix_decision_attempts_expires", "expires_at"),
        Index("ix_decision_attempts_blobs", "blob_hashes", postgresql_using="gin"),
    )


class DecisionAttemptSource(Base):
    """What an attempt's input was made from (``message:<id>``, ``fact:<id>``, ``item:<id>``, ...): how a
    forgotten memory or message finds the raw copies to remove."""

    __tablename__ = "decision_attempt_sources"

    attempt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision_attempts.id", ondelete="CASCADE"),
                                                  primary_key=True)
    ref: Mapped[str] = mapped_column(String(80), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    __table_args__ = (Index("ix_decision_attempt_sources_ref", "user_id", "ref"),)


class DecisionExecution(Base):
    """What actually happened to an attempt's decision, recorded by the executor (delivery, hands, an effect's
    owner), separate from what was intended. ``result='unknown'`` is honest absence of a result; a later settle
    may replace only an unknown one."""

    __tablename__ = "decision_executions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    executor: Mapped[str] = mapped_column(String(40), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=True)
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=True)
    game_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="CASCADE"), nullable=True)
    intended: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    executed: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"))
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    deviation: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(_in("kind", CAPTURE_EXECUTION_KINDS), name="ck_decision_executions_kind"),
        CheckConstraint(_in("result", CAPTURE_RESULTS), name="ck_decision_executions_result"),
        Index("ix_decision_executions_attempt", "attempt_id"),
        Index("ix_decision_executions_turn", "turn_id"),
        Index("ix_decision_executions_message", "assistant_message_id"),
        Index("ix_decision_executions_user", "user_id", "captured_at"),
        Index("ix_decision_executions_expires", "expires_at"),
    )


class CaptureGap(Base):
    """A capture known to be lost: queue full, retries exhausted, unserializable, its source gone before it was
    saved, or still queued at shutdown. Content-free. A sudden crash can lose records without a gap."""

    __tablename__ = "capture_gaps"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    record_kind: Mapped[str] = mapped_column(String(16), nullable=False)  # attempt / execution
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    label: Mapped[str] = mapped_column(String(40), nullable=False)  # learner or execution kind
    reason: Mapped[str] = mapped_column(String(24), nullable=False)
    tries: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(_in("reason", CAPTURE_GAP_REASONS), name="ck_capture_gaps_reason"),
        UniqueConstraint("record_id", name="uq_capture_gaps_record"),
        Index("ix_capture_gaps_user", "user_id", "detected_at"),
    )


# Her trajectory (docs/learning-system/POST-AUDIT-01-fill-missing-experience-capture.md; implementation:
# docs/learning-system/POST-AUDIT-01-implementation.md): every game tick the pack's client exposed, in chunks the
# pack encoded (JSON, gzipped: a checkpoint then one frame per tick, and the events in between). Each connection is
# a stream; a chunk is self-contained, so retention may drop any one. Raw capture: kept
# LEARNING_CAPTURE_RETENTION_DAYS, removed with the user or the game session it was collected in. Chunks name
# their stream by id, not a foreign key: they arrive asynchronously, and a missing piece shows as a hole in seq.


class TrajectoryStream(Base):
    """One connection of her player (pack ``src/trajectory.js``): a run is a pack process, a stream one
    connection in it. ``ended_at`` null: the end was never seen (still connected, or the pack stopped without
    saying so). Never continuous with another stream."""

    __tablename__ = "trajectory_streams"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    stream_index: Mapped[int] = mapped_column(Integer, nullable=False)
    game: Mapped[str] = mapped_column(String(32), nullable=False)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # the pack's clock
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    end_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=-1, server_default="-1")  # as the pack said
    coverage: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_trajectory_streams_user", "user_id", "started_at"),
                      Index("ix_trajectory_streams_expires", "expires_at"))


class TrajectoryChunk(Base):
    """About 5 s of her trajectory as the pack encoded it (``data``: ``encoding`` bytes, never rewritten). ``id`` is
    ``uuid5(stream, "seq:<n>")``, so a chunk saved twice is one row. Times are the pack's clock; ``captured_at``
    the backend's."""

    __tablename__ = "trajectory_chunks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    stream_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # The session live when the backend collected it (None: she was in the world outside any session).
    game_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("desktop_sessions.id", ondelete="CASCADE"), nullable=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    first_tick: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ticks: Mapped[int] = mapped_column(Integer, nullable=False)
    events: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    final: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    format: Mapped[int] = mapped_column(Integer, nullable=False)
    encoding: Mapped[str] = mapped_column(String(16), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)  # stored (encoded)
    raw_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    kinds: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    overhead: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("stream_id", "seq", name="uq_trajectory_chunks_stream_seq"),
        Index("ix_trajectory_chunks_user", "user_id", "started_at"),
        Index("ix_trajectory_chunks_session", "game_session_id", "started_at"),
        Index("ix_trajectory_chunks_expires", "expires_at"),
    )


@event.listens_for(PracticeNote, "before_insert")
def _note_person(mapper, connection, target) -> None:
    """A talk or person note is about someone (``place`` = their row in the people table; the owner's for an older
    place), when the writer didn't say."""
    if target.person_id is not None or target.kind not in ("talk", "person") or target.user_id is None:
        return
    if target.surface != "conversation":
        return
    try:  # one surface for everyone (PLAN_PEOPLE_P4.md P11): place = the person's row in the people table
        target.person_id = uuid.UUID(str(target.place))
    except ValueError:  # the owner's, written before people had places
        ensure_owner_row(connection, target.user_id)
        target.person_id = target.user_id
