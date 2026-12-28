"""Run one independent thread per job type within a single worker process."""
from collections.abc import Callable
import logging
import signal
import threading

import redis

from app.core.config import get_settings
from app.services import system_status
from app.workers import (
    agent_events, chat, desktop, file_deletion, game_practice, guidance, learning,
    memory, mind, photos, push, recall_embeddings, observation,
    whatsapp,
)

logger = logging.getLogger(__name__)


def _work_loop(
    name: str, run_once: Callable[[], bool], queue: str, stop: threading.Event,
    interval_seconds: float | None = None,
) -> None:
    settings = get_settings()
    configured_interval = (
        interval_seconds
        if interval_seconds is not None
        else getattr(settings, "chat_worker_poll_seconds", settings.memory_worker_poll_seconds)
    )
    interval = max(1, int(configured_interval))
    wakeups = redis.from_url(
        settings.redis_url, socket_connect_timeout=interval, socket_timeout=interval + 2,
    ) if settings.redis_url else None
    logger.info("%s worker thread started", name)
    try:
        while not stop.is_set():
            try:
                # run_once creates/closes its own DB sessions in this thread.
                if name in ("coordinator", "observation"):
                    from app.services import coordinator_runtime
                    wake = coordinator_runtime.wake if name == "coordinator" else coordinator_runtime.capture_wake
                    wake.clear()
                system_status.beat(name, interval=interval, busy=True)
                worked = run_once()
                system_status.beat(name, interval=interval, worked=bool(worked))
            except Exception as exc:
                logger.exception("%s job processing failed; will retry", name)
                system_status.beat(name, interval=interval, error=f"{type(exc).__name__}: {exc}")
                stop.wait(interval)
                continue
            if stop.is_set():
                break
            if worked:
                continue
            if wakeups is not None:
                try:
                    # Each thread listens only to its own queue. PostgreSQL
                    # polling recovers lost notifications after restarts.
                    wakeups.blpop(queue, timeout=interval)
                    continue
                except Exception:
                    logger.warning("%s Redis wake-up failed; polling PostgreSQL", name)
            if name in ("coordinator", "observation"):
                wake.wait(interval)
            else:
                stop.wait(interval)
    finally:
        if name == "coordinator":
            from app.services.coordinator_runtime import close
            close()
        if wakeups is not None:
            wakeups.close()
        logger.info("%s worker thread stopped", name)


def run(stop: threading.Event | None = None) -> None:
    """Start both workers; SIGINT/SIGTERM stop new claims and drain active jobs."""
    logging.basicConfig(level=logging.INFO)
    install_signals = stop is None and threading.current_thread() is threading.main_thread()
    stop = stop if stop is not None else threading.Event()
    settings = get_settings()
    previous = {}
    if install_signals:
        def request_stop(_signum, _frame):
            stop.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, request_stop)
    threads = []
    try:
        worker_specs = [
            ("chat", chat.run_once, getattr(settings, "chat_queue_name", "macrovision:chat:jobs"), None),
            # A second slot for messages only: a wake running in the first never holds up her answer.
            ("chat-reply", chat.run_reply, getattr(settings, "chat_queue_name", "macrovision:chat:jobs"), None),
            ("memory", memory.run_once, settings.memory_queue_name, None),
            ("file-deletion", file_deletion.run_once, settings.file_deletion_queue_name, None),
        ]
        if getattr(settings, "whatsapp_enabled", False):
            worker_specs.append((
                "whatsapp", whatsapp.run_once,
                getattr(settings, "whatsapp_queue_name", "macrovision:whatsapp:wakeups"),
                getattr(settings, "whatsapp_worker_poll_seconds", 1.0),
            ))
        if getattr(settings, "desktop_agent_enabled", False):
            # The gameplay driver: its own thread (and one thread per playing
            # session), so a model call never sits in front of a chat reply.
            worker_specs.append(("desktop-driver", desktop.run_once, "macrovision:desktop:wakeups", 1.0))
            # Columbina waking on game events: its own thread, so a background
            # turn never sits in front of a reply (and vice versa).
            worker_specs.append(("agent-events", agent_events.run_once, "macrovision:agent-events:wakeups", 1.0))
            # Teaching herself a move (stage H1): one attempt at a time, minutes each, own thread.
            worker_specs.append(("game-practice", game_practice.run_once, settings.game_practice_queue_name, 2.0))
            # Her trajectory (docs/learning-system/POST-AUDIT-01-implementation.md): every game tick, pulled from the
            # pack in chunks and saved by the capture writer. Its own thread: a slow save never delays play or a reply.
            worker_specs.append(("trajectory", learning.trajectory_once, "macrovision:trajectory:wakeups", 2.0))
        # Phone pushes (frontend-phone/PLAN_PHASE_0-3.md phase 2): her messages the user hasn't seen anywhere.
        worker_specs.append(("push", push.run_once, "macrovision:push:wakeups", 1.0))
        # A trip she's guiding (services/guidance.py): each new Maps step, its lines written beside her replies, and
        # their audio. The model runs on the chat worker's loop: this thread only starts them.
        worker_specs.append(("guidance", guidance.run_once, "macrovision:guidance:wakeups", 1.0))
        # What a photo the user sent shows, in words (services/photos.py): one small model call each, after her reply.
        worker_specs.append(("photos", photos.run_once, "macrovision:photos:wakeups", 3.0))
        # Embedding memory events for recall: background, batched; recall works before it catches up.
        worker_specs.append(("recall-embeddings", recall_embeddings.run_once,
                             "macrovision:recall-embeddings:wakeups", 5.0))
        # Learning capture upkeep: raw captures past retention.
        worker_specs.append(("learning", learning.run_once, "macrovision:learning:wakeups", 30.0))
        # Her practice (services/practice.py): a stretch of her hands on a device reviewed once they've been still,
        # into her notes for that place. One model call per stretch, so its own thread.
        worker_specs.append(("practice", learning.practice_once, "macrovision:practice:wakeups", 5.0))
        # Looking back on a chat (services/chat_look_back.py): a stretch of the app chat, or of a chat on their phone,
        # once it's been quiet a while: what happened, then what she understands now. Two model calls, each retried
        # with backoff; nothing to do most minutes, so it polls slowly.
        worker_specs.append(("look-back", learning.look_back_once, "macrovision:look-back:wakeups", 60.0))
        # Her strategy (services/strategy.py): the place review hands a stretch of play on; its own model call.
        worker_specs.append(("strategy", learning.strategy_once, "macrovision:strategy:wakeups", 5.0))
        # Her picture of a place (services/place_memory.py): updated from her screenshots a few seconds after they come
        # back, while she uses it. One small model call per update, so its own thread.
        worker_specs.append(("place-memory", learning.place_memory_once, "macrovision:place-memory:wakeups", 1.0))
        # Her picture of what's going on (services/scene.py): polls for something new that settled, then one small
        # model call edits the picture. Its own thread, so a slow call never holds up her mind or a reply.
        worker_specs.append(("scene", learning.scene_once, "macrovision:scene:wakeups", 2.0))
        # What sources report (conversation, deliveries, games), captured once.
        worker_specs.append(("observation", observation.run_once, "macrovision:observation:wakeups", 1.0))
        # Background thinking her mind started, and the durable wake events that bring her back (finished
        # thinking, a thought or proposal of hers, a reconsideration she scheduled): always on. Its own thread,
        # so a slow thought never sits in front of a reply.
        from app.workers import coordinator
        worker_specs.append(("coordinator", coordinator.run_once, settings.coordinator_queue_name,
                             getattr(settings, "coordinator_heartbeat_seconds", 1.0)))
        # Her mind: a tick about once a second over every source (services/mind.py; Minecraft only with
        # desktop mode, where it also records its ticks), on its own thread so it never delays a reply or her hands.
        worker_specs.append(("mind", mind.run_once, "macrovision:mind:wakeups", 1.0))
        # Her replies' connections opened before the first message, and kept warm between turns.
        chat.start()
        for name, callback, queue, interval in worker_specs:
            thread = threading.Thread(
                target=_work_loop, args=(name, callback, queue, stop, interval), name=f"worker-{name}",
            )
            thread.start()
            threads.append(thread)
        while not stop.wait(0.2):
            if any(not thread.is_alive() for thread in threads):
                raise RuntimeError("A worker thread exited unexpectedly")
    finally:
        stop.set()
        for thread in threads:
            thread.join()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
