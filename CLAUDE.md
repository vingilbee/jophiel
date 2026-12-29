# Project: Jophiel (General Conversational Agent)

## One mind (2026-11-13)

One persistent mind owns her decisions, conversation continuity and scheduling choices; Student 1, Student 2,
the shared-state pipeline, appraisal and mood were removed. Every wake (a message, thinking she started that
finished, a thought or proposal from another part of her, a reconsideration she scheduled) is one evaluation
of the agent loop with her prompt and tools (`services/mind_turn.py`). Personality is text-only
`core_memory.profile`, cached once per process by `services/personality.py`. Apply migrations `a6d2f8c4e9b1`
and `b7e2c9f4a1d6` (`uv run alembic upgrade head`) before starting this version. Continuity follow-up (2026-11-14):
migration `c8e4a1f7b3d2` (`mind_evaluations`,
`learning_assessments.awaiting_notes`); a fresh "Now" per evaluation, unmerged history with app records, wake chains.
Phone affinity B1 (2026-11-22): migration `a4d7e1c9b3f2` (phone people, conversations, affinities, outbound replies).
Phone affinity B2 (2026-11-22): migration `b5e8d2a7c4f1` (exchange readings, shadow proposals, requests for space,
authorized details; its phone-scoped assessments and lessons went with the old learner, 2026-11-26).
Phone affinity B3 (2026-11-22): migration `c6f9e3b8d5a2` (`phone_outbound.attempt_key`: one claim per autonomous
reply attempt).
Phone privacy (2026-11-23): migration `d7a1f4c8e2b9` (`phone_disclosures.verified`: grants checked against the user's
own message).
Promises and questions (2026-11-23): migration `e8b3f1a6c4d7` (`working_items.trigger` / `trigger_met_at` /
`offered_at`, question statuses `asked` / `stale`, evidence role `asked`; the open-question backlog is marked handed
over). A promise of hers is one item with its time (and durable wake) or condition; it's fulfilled only in the delivery
commit of the words that keep it (`workers/chat.py` `_carried_out`), after a check model reads that those words carry it out
(`services/promise_check.py`, fails closed); on WhatsApp it waits for the channel's delivered status (migration
`f2a6d9c3b8e1`, `working_items.keeping`). An undelivered attempt re-arms its wake (`coordinator.rearm_promise`).
Questions: `services/open_questions.py`.
Follow-through (2026-11-23, history: removed 2026-12-21, "Reliable hands" below): migration `a3f8c1e6d9b4` (`follow_through_attempts`). A quick thought that finds a promise
or intention of hers due now (`act`) wakes her mind with her tools even with nothing to say, once per item and observed
change; each device action there is a recorded, fenced attempt, achieved only on the device's own answer or a fresh
report (check wakes, bounded); `services/follow_through.py`.
Phone control (phase 9, 2026-11-24; `frontend-phone/PLAN_PHASE_9.md`): her hands on the phone's screen, reply turns
only (`ai/tools/phone_control.py`: read_phone_screen first; act by number, by point as a fallback, several fingers with
phone_pinch / phone_gesture; 80 actions a turn; `taken_over` stops her for the turn, `taken_over_after` when the action
itself happened first; one chat line per turn; phone_tap_points: up to 20 taps in one step, the phone settles and
reads only after the last, phone app action `tap_points`). Screens travel
sealed to the waiting worker and are never stored (`services/phone_control.py`: turn supersession, render, the
short-term memory of 10 text-only screens for 30 min in process memory, wiped when the phone reports `control_on`
false). No migration.
Waiting on her devices (2026-11-24): `run_command(background=true)` (controller 0.14.0, relay feature `command_jobs`)
keeps a long command running as `cmd:…` (`check_command` / `stop_command`); its end comes back as `CommandDone`
and goes on her hands' trail (`desktop_control.command_finished`), so her background mind can wake her to follow up.
`come_back_to(..., on="desktop"|"phone")`: if she uses that device again before it's due, it moves to the same
delay after her last use (`coordinator._reset`). No migration; update the VM's controller to use background commands.
Looking again (2026-11-25, history: code's look removed 2026-12-21, "Reliable hands" below): a reply turn whose hands acted on the phone screen (not taken over) schedules a wake
10 s after it ends (`services/phone_look.py`, origin `phone_look:<turn>`); that wake has the screen tools for what the
user's message asked, within 10 min of it, dropped by any newer message of theirs; a look that acts schedules the next.
The one exception to phase 9's "reply turns only". No migration.
Cut-off phone turns (2026-11-25): each step of her hands is kept as one line (what she did, the screen's first line;
`phone_control.note_step`, process memory, wiped with her screens), and a turn stopped by the user's new words is read
back step by step in her history; a look is scheduled only after a turn she finished herself (`PhoneControl.answered`).
Latency (2026-11-25): her prompt is two system messages, the standing part first (`prompts.build_prompt_parts`)
and this evaluation's moment (Now, senses, memory, devices, delivery rules) right before the message it answers, so
OpenAI's prompt cache serves the standing prompt and the history; the history window's start moves every
`chat.HISTORY_STEP` (12) messages, not every turn. Voice marks now split `model_ttft` into each model call
(tokens, cached tokens) and tool (`app/ai/loop_timing.py`), and context prep into history / memory check / reads;
reads that don't depend on her memory check run alongside it. No migration.

Tool learning (2026-11-26): migration `b9d4e2f7a1c3` (`practice_notes`). The old learner (retrospective assessment,
memory lessons, game trials, learning's follow-ups and proposals, phone lessons) is removed, code and tables
(migration `c1e5a9d3f7b2`, not reversible). In its place, practice: every action of her phone hands goes on a trail in Redis (tool, what she said to it, item or point, what
came back, the screen as text, the picture she aimed on with her marks; never typed text; wiped with her screens), a
stretch is reviewed once her hands are still `PRACTICE_SETTLE_SECONDS` (`services/practice.py`,
contract `app/ai/practice.py`, trace `var/practice_reviews.jsonl`), and she keeps plain notes per app and tool, and on how the
place itself behaves (`known` / `to_try`: something seen once is to try; the user's own never rewritten). She reads an app's notes with its first screen in a turn;
`keep_phone_note` keeps one the user gives her; `/api/practice/notes` + the System page's Learning part edit them.
Tool descriptions say what a tool does in every app; how to use it well in one is a note.
Review history (2026-11-27): migration `d3a8f6b1c5e2` (`practice_reviews`, `practice_notes.history`). Every review is
kept (summary, result, counts, the user's advice) and a rewritten note keeps its last versions; the next review of
the same place reads the newest few of both and fills `looking_back` (better or worse than before, advice going
round in circles) before it changes any note. Reviewer effort is `medium`.
Judging play (2026-11-27): the reviewer judges how she played (her plan and notes followed or broken, wasted steps,
mix-ups), never the score; `result` is a fact only and earlier results aren't shown to it. Pinned notes (migration
`a8e2d5c1f9b3`, `practice_notes.pinned`): a note the user pinned is read by every review and shown to her first, but
never rewritten or removed, whoever wrote it; pin / unpin on the System page's Learning part (PATCH `pinned`).
What she watches for (2026-11-28): migration `b2f7c4e9a1d8` (`practice_reviews.watch`). Each review also writes, per place
it saw, at most three lines on the mistakes that keep coming back there and what to do instead; the newest review of a
place holds them, and they come with every screen there (read once a turn), not only with her notes every
`REMIND_EVERY` actions. A line stays (she doesn't change between sessions): it leaves only when a newer mistake needs
its slot or a review shows it wrong (`unwatch`); `practice.check_watch` keeps the rest. The reviewer's pictures come in pairs
(the one she aimed on and the next one kept, captioned as the screen after that tap): a tap is judged by what it did (since 2026-12-21 it sees every picture: below). Her notes per place are capped at 6 (was 12): a review merges instead of piling up.
Her phone hands think (`phone_control_reasoning_effort`, `low`) from their first answer in a turn (`agent.build_agent`
`hands`); a reply that only talks stays quick.
Working memory of a place (2026-11-27): migration `e4b9a2c7d1f3` (`place_layouts`). Each turn's moment carries what
her hands did on the phone lately (`phone_control.recent_steps`: her finished turns, 15 min, with time and app; a
stopped turn is read back in history instead). Her picture of a place (`services/place_memory.py`, contract
`app/ai/place_memory.py`): each screenshot is offered to a background updater (`place-memory` worker): an update at
once, one at a time per place, screens during it are the next on the newest. One small vision call sees the
screenshot it saw last time and the newest, and answers with edits (add / change / remove by id, each with a `why`
that goes only to the trace): this sitting (what she's doing, where she is, the world, up to 15 entries she's keeping
track of; Redis, gone an hour after last use and with her screens' wipe; out of view isn't gone) and what lasts
(migration `f5c1a8e3b7d2`, `place_entries` under `place_layouts`: control / landmark / area / thing, per world).
Shown with a place's screens when it changed (lasting entries in full once a turn) and in her moment; her own lines
via `keep_in_mind`; `/api/practice/places` (+ `/entries/{id}`) and the System page's Learning part.
Positions: pixels only for controls fixed to the screen, things in the place by what's around them (the reviewer too).
Worlds of a place (2026-11-28): migration `c9d2e6a4f8b1` (`place_layouts.worlds`). Controls are kept once per place
(world `''`), only landmarks, areas and things per world; a control says where it is and what it's for, never the
value it shows. Each time she comes into a world it's counted and the updater reads the counts, so it tells names
that come back (her village) from one visit (an opponent's base, a match): no app-specific rule.
Strategy and planning (2026-11-28): migration `d1f4b7a2c9e5` (`practice_notes.kind` `tool` / `strategy`,
`strategy_reviews`). Strategy notes are free text per place on how to play there (10 of hers, 10 of the user's); her
hands read only tool notes, her planner only strategies. `plan_ahead(goal)` (her choice, phone tools): one
call with no tools at `planner_reasoning_effort` (medium; steps say how each card looks, and the reviewer never takes her "no X here" as fact) over the newest picture and the place's strategies;
no deadline of hers (the user's decision, 2026-11-29: a timed-out plan was lost whole), only `planner_max_seconds`; trace `var/plans.jsonl`. The plan
lives for the sitting in Redis (`plan:<user>:<surface>`, an hour, wiped with her screens), whole with its place's
first screen in a turn and then as the next step; `plan_step` / `end_plan`; it goes on the practice trail with its
marks. A second reviewer (`services/strategy.py`, `strategy` worker) runs after the place review on a stretch with a
plan or one the place reviewer calls play (`Review.play`), reading its verdict on her hands: strategy judged by play,
never the score; `app/ai/strategy.check` holds it like the place reviewer (evidence for every change, a new one is
to_try, no earlier version back, pinned never touched, the user's never removed and rewritten only when a plan of
that stretch played it; their words stay in its history). Trace `var/strategy_reviews.jsonl`.
Things in a place (2026-11-28): migration `e6c3a9f1d4b8` (`practice_notes.kind` `thing`). One note per building, trap,
hero, troop or spell she met (what it looks like, where it turns up, what it did, what worked against it); the strategy
reviewer keeps hers in the same call (`things`, `app/ai/strategy.check_things`: 30 of hers per place, seen once is
to_try, from what the stretch showed incl. screens' text; the user's and pinned never changed). General game
knowledge (migration `f8a2c5e9b1d3`, `practice_notes.basis` `seen` / `general`): for a thing the stretch showed, the
reviewer may write what the model knows of it, always to_try and marked not seen in play; play rewrites it as seen,
and general knowledge never overwrites a note from play. Her planner reads them beside strategies; her mind reads both in conversation with
`read_play_notes(place?, hands?)` (a memory read tool, off on phone-scoped wakes like the rest).
Under her finger (2026-11-29, `app/ai/tools/phone_under.py`): phone_tap_on / phone_tap_point / phone_tap_points cut a
square around each point of the picture she tapped on and the caption model says what was there, while the phone taps;
one line after the answer's first line (records keep only the first). A fact beside her words, no judgement in code.
Her plan's reminders say what's done, what she skipped and why, and what's next (no "follow or leave").
Her own looks (2026-11-29, `services/phone_look.py` `own_look` / `screen_for`): `come_back_to(on="phone")` on a turn
that has their screen is a look too (same message, window and checks, at setting and when due; code's next look never
replaces it); past the window or after their newer words it wakes her without the screen. A moved look stays a look.
Thing notes say what a thing did (to which troops, what stopped it), by the game's name; seen only standing or moving
is no note; known needs its effect seen again or an info screen.
The planner may answer `nothing_yet` (a loading screen, another app): no plan kept, she's told what it saw. Every turn
of hers keeps its last screen on the practice trail, and every read_phone_screen while a stretch is on it (`practice.last_look` / `looks`); both
reviewers see up to `LOOKS_REVIEWED` (6) of them, spread, always the last.
Not an assistant (2026-11-30): migration `a9c3e7f1b5d4` (her profile: no preset interests or preferences, no feeds
the code no longer gives; "Her life" is what she's done). The base prompt no longer calls her an agent; she's an AI
who doesn't volunteer what she lacks. Her moments: `note_moment` (phone hands) keeps her own line on what stood out,
beside the turn's steps (`phone_control.note_moment`, same memory and wipe), shown in what she did lately (every
moment in the window) and a stopped turn's read-back. No migration.
Looking back over conversations (2026-11-30, `PLAN_CONVERSATION_LEARNING.md`; one reviewer for the app chat and
chats on the phone since 2026-12-10, `PLAN_PEOPLE_P4.md`): migrations `c3f8a1d6e9b2` (`conversation_reviews`; every
existing conversation marked `backlog`), `d4b9e2a6f1c8` (the affinity readings and labels dropped, not reversible),
`a7c3e9f2d5b8` (below). Two sources, one stretch (`app/ai/conversation_review.Stretch`): the app chat (messages after
the newest review's `through_sequence`, the owner its one person) and a chat on the phone (every chat notification's
messages, every chat she sees, the user's decision, on a short-lived Redis trail per conversation,
`phone_review:trail:*`, `phone_review_trail_seconds`, wiped with the notification sense, never Postgres;
`services/phone_review.py` keeps only the trail). Each person has a label (p1…), the owner too by name; when it's due, its
claim and its retries: "One look back" below. Every review is a `conversation_reviews` row (`source` app / phone; `people` = everyone it
covered, so past reviews are read per person; a phone row and its trace keep no message text: the prompt asks for her own words and `conversation_review.scrub` takes message text out of everything it writes (summary, reading, looking_back, note text and evidence, watch lines, questions and their reasons): any verbatim run of 6+ words, and a shorter message quoted whole, emoji included; the phone trace is counts and what changed, no narrative, and a failed phone review records only the kind of failure, never its text; a chat where only the owner wrote is reviewed too). One call (luna,
`medium`, one prompt with a phone line when it's on the phone) over every message (heard text, refs m1…), her record
of each turn (silences and why, tools in one line), her notes on the people there, past reviews with them, their
watch lines and her open questions; `app/ai/conversation_review.check` keeps notes only with refs of the stretch, each
about one person (`about`; new = to_try, the user's, pinned and linked untouched; caps per person: the owner talk 10
/ person 20, anyone else 5 / 8; on the phone talk notes only where she wrote), and a check model reads each against
the one written policy (no rules about people, no fixed labels; anything about the people in it may stay, the
owner's decision; fails closed). No general knowledge (the user's decision). It's for understanding (what was going
on, what they wanted, how they were, how what she did landed), not judging her style (the user's decision). Notes:
`practice_notes` surface `conversation`, place = the person's `memory_entities` id. Watch lines (what she's still
trying to understand, ≤3 a person, `person_watch`) and questions only for people she talks with there: the owner and
anyone she has written to in that chat (a `phone_outbound` to them); someone she only watched gets notes only; a
review replaces only the watch lines of the people it covered. Her questions become `MindThought` (trigger
`look_back`) handed to memory as `thought_concluded` with `person_id` (and a phone person's
`phone_conversation_id`): `thought_memory` keeps them as that person's working items; she decides whether to ask. A
question for someone on the phone is offered (`open_questions.hand_over`, a follow-up wake bound to them) only while
their conversation has a live notification whose newest message is theirs (her hands stay off non-owner wakes);
otherwise she sees it whenever she's with them (`person_promises.open_with(kinds=…)`), marks it asked / answered
herself (`update_item`; no consumer reads phone replies; the app chat's consumer reads only the owner's questions). Where she reads them: the owner's notes in the standing
prompt (the app chat's and a group's alike) and their watch lines in every moment; someone else's notes and watch
lines where they're concerned (`relationship_lines` on a wake that can write to them, `read_person`, `who_comes_up`
when named). Forgetting someone takes their notes, watch lines and place in her reviews (a phone review that covered
only them goes). Trace `var/conversation_reviews.jsonl` (`source`); the System page's Learning part edits the owner's
notes and shows what she's still trying to understand about each person and the reviews that covered them
(`GET /api/memory/people/{id}/looking-back`). Tests keep the trail off unless they give their own Redis
(`tests/conftest.py`). A talk note is one message of theirs she'll see coming and the move she makes with it (not
replying written as such; help only from their asking; the move, never her words): measured 2026-12-04 on the sim's
chats, vague "next time" notes didn't change her replies and help notes made her offer help nobody asked for.
One reviewer (2026-12-10, `PLAN_PEOPLE_P4.md`): migration `a7c3e9f2d5b8` (`conversation_reviews.source` /
`phone_conversation_id` / `claim_key` / `people`, `conversation_id` nullable; `person_watch`, the owner's backfilled
from their newest review; talk / person notes moved to surface `conversation`, place = entity id). `PHONE_POLICY`, the
`phone-review` worker and `var/phone_reviews.jsonl` are gone.
People table (2026-12-05, `PLAN_PEOPLE_P1.md`): migration `a1d5f8c3e7b9`. `memory_entities` is the one people
table: the owner has a row (`is_owner`, id = their user id, named from `users.name`, made at signup and on first need),
every fact with no one named points at it (backfilled; `models._fact_person` fills it on insert; `entity_id` stays
nullable), every phone person has one (`phone_people.entity_id`, made with them). Readers treat the owner's row as "no
entity" (`people.subject`: claim tags, upkeep, reconcile, fingerprints), and the extractor, `ambiguous`, `about` and
`prune` skip the owner's and phone people's rows (`memory_entities._talked_about`), so nothing she sees changed.
`person_links`: two rows she found to be one person (`same_person` / `not_same_person` beside `note_commitment`, also
on phone-scoped wakes where they find only that conversation's people and "the user"); a record, never a merge
(`people.linked` follows live links; undo sets `undone_at`; one live record per pair and place, the app or one phone
conversation, migration `b8e3f6a2d9c4`, so the owner's word and a phone claim stand apart); `basis` owner / seen / claimed (owner only on the user's
own app message); phone grants unchanged. Talk / person notes by person (`practice_notes.person_id`: the app chat's
the owner, the phone's the phone person's entity; filled from surface / place on insert); both reviewers read a
person's notes with everyone linked (a phone read never the owner's side). `people.forget` takes a person whole
(facts, notes, phone records, links); `phone_people.delete_person` goes through it. `memory_reset` keeps the owner's
and phone people's rows. System page Learning part: links, undo (`/api/memory/person-links`).
Memory per person, 2a / 2b / 2d (2026-12-05, `PLAN_PEOPLE_P2.md`): migration `c2e7a4f9d1b6`. A speaker per message
(`chat_messages.speaker_entity_id`: the owner's row on their messages, `models._message_speaker`); `semantic_memories`
unique per `(user_id, entity_id, normalized_key)` (lookups by key take the person: `long_term_memory.by_key`);
`episodic_memories.entity_id`; on facts and episodes `told_by_entity_id`, `basis` (`said` / `told` / `saw`) and
`sources` (a list of `{"app": id}` / `{"phone": conversation, "event": id}`; backfilled as told by the owner, game
episodes `saw`); let-go columns on facts, episodes and working items, and `memory_let_go_requests` (nothing sets them
until 2c). How she knows someone is derived, no column (`people.known_how`). The stretch writer
(`services/memory_writer.py`, contract `app/ai/memory_writer.py`, now the first step of "One look back" below), trace
`var/memory_writer.jsonl`; its claims are `memory_writes`. `people.forget` also takes what that person told her (facts, episodes), their
let-go requests and their trace lines.
The switch, 2c (2026-12-05, the owner's decision after the dry1 / dry2 test): no migration. The stretch writer keeps her
memories (`memory_writer.save`, in the transaction that marks its stretch written, under the memory lock, corrections
read once more) through the one save path (`long_term_memory.keep_fact` / `keep_episode` / `keep_plan`): a plan said
again revises the one it `updates` (never a second copy); a phone stretch's plan is a dated fact told by them; a
disagreement leaves its fact as it was, kept unresolved (app only); its links stay trace-only suggestions. The per-turn
pass (`long_term_memory._extract`, `TurnCheck`) keeps only the owner's corrections and disagreements, at once.
"Forget that" is letting go (`services/memory_let_go.py`, her `let_go` tool on reply turns and on phone-scoped wakes,
their words checked against their own message): kept, out of per-turn recall unless their words bring it up (then
marked), out of working memory, follow-ups, KNOWN and `what_i_know`; the owner's request covers anything, someone
else's only what they told her (links on `owner` / `seen` only), plans only the owner's. System page Learning part:
people she knows, erase one (`GET /api/memory/everyone`, `DELETE /api/memory/people/{id}` takes someone only heard of
too, never the owner).
Her mind knows who she's with (2026-12-09, `PLAN_PEOPLE_P3.md`): migration `d9f3b6a1e4c7` (`working_items.person_id`,
backfilled to the owner and filled on insert; `semantic_memories.always_shown`; unlifted requests for space become
memories of that person; `phone_disclosures` and `phone_contact_boundaries` dropped, not reversible in data). Information
is open, control is closed: a phone wake has her recall, working memory, notes and memory tools (`let_go`, links,
`note_commitment`…; not `think_it_over`), never accounts, devices or phone hands. The only check left on a message to
someone else is codes (`services/phone_reply_check.py`: one-time codes, reset / sign-in links, PINs; her draft alone,
a model with a written policy, fails closed); `phone_authority.py`, grants and `remembered` are gone, and the phone
reviewer and memory writer keep what's about the owner too. A request for space is a memory she keeps
(`note_request_for_space`, `always_shown`: shown whenever she's with them); no code blocks a follow-up. Promises per
person (`services/person_promises.py`): `note_commitment` / `note_intention` / `come_back_to` take a person (on a phone
wake, the sender and conversation the wake is bound to, else a tool error: never the owner or the newest sender); one
to someone on the phone keeps its conversation (migration `e2b7d4a9c1f6`, `working_items.phone_conversation_id`) and
is kept only by a reply to that person delivered there (migration `f3c8e5b1a7d2`, `phone_outbound.recipient_person_id`:
who it answered, in a group too), whenever it's first known as sent: done at once (`reply_notification`'s `on_sent`),
a late done (`phone_actions._record_late`) or its echo (`phone_people.ingest`); read by the promise check with the
wake's own promise first and then every other in batches, idempotent; never by her words to the owner. Who comes up
(`services/who_comes_up.py`): the person she's with plus anyone a message names, their memories and notes in her
moment. Her prompts name people (`app/ai/naming.py`): "the user" reads as the owner by name ("your owner" without one)
in the prompt and her tools' descriptions; app chat "You're speaking with {owner}", phone "This is {owner}'s phone.
You're writing to {person}…". System page: each person's memories (`GET /api/memory/people/{id}/memories`).
Her own life, piece 1 (2026-12-11, `PLAN_HER_LIFE.md`): migration `b4f8d2e6a9c1` (`memory_entities.is_self`: her own
row beside the owner's, one per account, id `models.self_id(user_id)`, made at signup; `people.self_entity`). Nothing
that lists the people she knows shows it (`people._people` / `resolve`, `_talked_about`, `who_comes_up`, links), nothing
erases it (`forget`, `memory_reset`); an unnamed memory still goes to the owner. The memory writer sees her as `me`:
from her own words only opinions and tastes (`preference` / `fact`, `said`, told by her; an event, a time, the past, a
goal or a plan about her from her words alone is dropped in `check`); someone else's claim about her is `told` by them
until a message of hers agrees (both cited); a changed mind is the same key, old wording kept as history. Her facts
stay out of the owner's corrections, the extractor's KNOWN, upkeep merges and `what_i_know`. Her events come only from
records: each new `practice_reviews` row becomes one episode about her (`saw`, source `{"practice": id}`, in the
review's transaction; `services/her_life.py` `keep_session`), and `saw` episodes with people are read as her life,
never saved twice. Each turn's moment carries "Your days lately" (`her_life.lately`: ≤4 lines, last 7 days, newest
first; only episodes about her she saw herself and her game sessions, never someone's claim about her or what she only
watched); recall names her "you" ("You said it yourself"). An event about her she agreed with stays told by whoever
said it; a key only she has is never the owner's (`long_term_memory.by_key`). System page: her row first in people she knows, erase per
memory only (`DELETE /api/memory/people/{self}/memories/{id}`), never rewrite. The clean start: `memory_reset` scope
`people` (reviews, watch lines, talk / person notes, phone people, conversations and replies; never her tool /
strategy / thing notes or `practice_reviews`; each person through `people.forget`, so nothing about them is left
pointing at no one), never in a reset with no scope named (`memory_reset.DEFAULT`); `reset_memory.py --all
--clean-start` — run once on the dev DB only with the owner's go-ahead.
One look back for chats (2026-12-19, `PLAN_MEMORY_SIMPLE.md` step 1; the memory writer's and the conversation reviewer's
workers are gone): migration `d5e1b9c7a3f8` (`memory_writes.step` / `steps`, one open claim per conversation;
`conversation_reviews.write_id`; everything said so far marked `backlog`). One `look-back` worker, one claim
(`memory_writes`) per stretch of the app chat or of a chat on the phone, two model calls in order, each a step that
commits its own result: `happened` (the writer's prompt and checks: facts, events, plans), then `understood` (the
reviewer's: notes, watch lines, questions), which also reads what the first just kept ("What you just wrote down about
this") and what they asked to let go, never to be written about. `services/look_back.py` is the shell (claim, a lease,
5 attempts and a backoff per step; a step that fails for good ends `failed` on the System page and the next still runs),
with nothing about chats in it; `services/chat_look_back.py` is the chat: `ready` (when: below), at most 80 messages a stretch, the rest in further ones, in order; one `reading` for both
steps, so refs (`m1`…) and labels (`user`, `p1`…) are the same in both. A step reads again before it commits and starts
over when something was let go, corrected or erased meanwhile (`Changed`). A phone chat's messages leave the trail
(`phone_review.release`) once both steps are done or failed for good; a trail gone before that fails the step; its
errors keep only their kind. `scripts/look_back_eval.py` counts what's remembered, missed and made up on saved and
made-up chats (real models, a throwaway database).
When she looks back (2026-12-19, step 1b): migration `e7a2c4f9b6d1` (`mind_evaluations.ended` / `ended_through` /
`phone_conversation_id`). People look back when something ends, not when a timer runs out: she marks it herself with
`talk_ended` (`over` / `new_subject`, on every evaluation, a phone wake's too; code never reads words for it), kept on
her evaluation with the talk's last message (`mind_turn._ended_through`: her goodbye included, unless they cut it off; a
new subject's talk ends before everything they wrote since her last words). `chat_look_back.ready` looks back 60 s after
a new subject (`SETTLE`) and 5 min after a goodbye (`PARTED`: if they write again meanwhile it wasn't one, so "brb" needs
no reading), and the stretch ends there; measured 2026-12-19 on made-up chats: goodbyes 44 of 45 marked, new subjects
mostly missed when typed (they wait for the goodbye or the quiet), pauses marked often in voice. Else at 40 messages, 20 quiet minutes, or 5
once she has been with someone else or in another chat since (`conversation_review_elsewhere_seconds`). A game's session
is looked back on by its own reviewers; it doesn't end the chat.
One page per person (2026-12-20, step 2, the owner's decision after the step 2 comparison): migration `f3b8d6a1c9e4`
(`page_lines`; evidence, recall references and reconstruction sources may point at a line, `line_id`). What she knows
about someone is short lines (`services/pages.py`, the one writer and the one whole reader): basics (looking back's
first call, the owner's corrections at once) and understanding (its second call); a line keeps its old wording, older
words never overwrite newer, pinned and let-go lines are never written again; a disagreement is one line holding both
sides (each side apart, code builds the sentence) until a message settles it. Pages start empty: nothing is converted;
the old facts, notes and fixers' tables stay until a later step drops them. "Forget that" (`memory_let_go`) also reads
watch lines, her open and waiting questions and how she describes someone (`memory_entities.relation`, owner only;
never who a person simply is); a memory is covered when it could bring the thing back up, and a mixed memory goes
whole (the owner's decision). A let-go question is dropped before `thought_memory` keeps it.
The old memory is gone (2026-12-20, step 2's end): migration `a2c6e8f1d4b7` (not reversible) drops `semantic_memories`,
the fixers' and the old forgetting's tables, every `fact_id`, `working_items.premise_conflict_id` / `checked_facts` and
the talk / person practice notes (`practice_notes` is tool / strategy / thing only). Their modules went too
(`memory_corrections`, `memory_reconcile`, `memory_dependencies`, `memory_conflicts`, `memory_upkeep`, `memory_forget`):
older sections above that name any of these are history.

Her phone hands' model (2026-12-20): `phone_control_model` (`gpt-6.1-terra`): from her hands' first answer in a turn every
later call of her loop runs on it (`agent.build_agent` `hands_model`); talking stays on luna. After a swipe or gesture
`app/ai/tools/phone_changed.py` has a model that sees only the picture before and after say what changed (second line
of the answer, kept in her steps). Tokens per call: `var/phone_usage.jsonl`, read with
`uv run python scripts/phone_usage_report.py`. No migration. Her phone screenshots build up to
`PHONE_SCREENSHOTS_MOST` (20) and then drop back to the newest 3 together (`desktop_control/tools.pictures_shown`), so
OpenAI's prompt cache serves most of each step.
Her practice review investigates (2026-12-21; the one-call reviewer is gone): `services/practice_look.py` (contract
`app/ai/practice_look.py`), called by `practice.review`. Each action is first looked at alone by `practice_look_model`
(`gpt-6.1-terra`: only the screen before and after it, never what she meant or said); the reviewer
(`practice_review_model`, terra too) then sees every picture small, opens, zooms or compares the ones it wants, and gives a verdict per
action (worked / failed only with a picture after it, else can't tell); counts are code's, from the verdicts, and a note is
known only on a judged action. The trace keeps verdicts without what was on her screen. The strategy review takes its pictures
from the same set. `scripts/practice_review_eval.py` runs it on a saved stretch. No migration. Every reviewer call is shown the same tools and only told which it may call (`agent.allowed_tools`, mode `required` to force one), and the review itself is written through `write_review` (strict), never a structured output: a different tool list misses OpenAI's prompt cache (measured 2026-12-21 on the Hay Day stretch: 44% → 80% cached, fresh input 137k → 80k).
Photos (2026-12-21, `services/photos.py`): migration `b7d3e9a1f5c2` (`chat_messages.photo_notes`, `search_tsv` over
both). She sees the photos the user attaches: the picture itself is on its message for at least `SHOWN_FOR` (10)
messages (the boundary moves every `HISTORY_STEP`, for the prompt cache), then its description stands in and
`look_at_photo` (`app/ai/tools/photos`) opens it again. The description is written once in the background (`photos`
worker, `ai/vision.describe_photo`: only what's visible, never codes or card numbers); looking back waits for it and
reads it beside the message, marked as what the photo shows, never the user's words; transcript search finds the photo by
it; deleting a photo deletes it. A photo with no words is a message. Photos from before the migration aren't described.
Reliable hands (2026-12-21, `PLAN_RELIABLE_HANDS.md`; the owner's session of that day: she redid finished requests on
the phone and pressed Next in a loop). Migrations `c4a9e2f6d8b3` (`mind_evaluations.actions`) and `d5b1f7a3c9e2`
(`follow_through_attempts` dropped, its and code's looks' waiting wakes cancelled; not reversible). She remembers what
she did: every tool call of an evaluation is kept short (`app/ai/tool_record.py`: tool, main arguments, first line of
the answer; never what she types, a message's words, a screen or other people's messages read back) on its record and
in `var/mind_turns.jsonl`, and her history shows them on the reply they belong to ("your tools: get_route (…)"), from
the record, never in her words. One way to come back: code's 10 s look is gone; only her own `come_back_to` wakes her,
and the wake shows her note of what's left first, their message only as where it started, and what she already did
(`services/phone_look.py`). A turn whose hands acted and scheduled nothing leaves a fact in her next moments ("you left
their phone at … in Spotify; nothing is scheduled…", `phone_control.left`), no wake. Promises are plain notes:
follow-through, its attempts, fences, checks, sweep and `settle_attempt` are gone; a promise's condition met wakes her
once (`services/promise_conditions.py`: `trigger_met_at`, wake `condition`), never for a change her own device action
caused (a field reported within `OWN_SECONDS` of her action on it, `mark_own` in `phone_actions.act`); after that only
her `come_back_to`. The promise check model stays. One set of phone powers: a come-back about the owner's own request
(she chose it and they asked, or it's tied to her promise, or a look, or a condition met; `phone_look.hands`) has the
reply turn's phone tools, hands included; never on `third_party` wakes or phone follow-ups, and on any wake nothing
(taps, presses, `phone_action`) while the Jophiel app is in front. A media key answers with what plays now (waiting
briefly for a report after the press) and what's queued next when the phone reports `media.next`. Tests: a fake
Spotify phone (`tests/fake_phone.py`) and the session's scenarios (`tests/test_hands_session.py`); with real models
`scripts/hands_eval.py` (`HANDS_EVAL_DATABASE_URL` / `HANDS_EVAL_REDIS_URL`, throwaway; report in `var/hands_eval/`).
Her mind on terra (2026-12-21, the owner's choice after `hands_eval.py`: luna pressed at once, played songs early
and missed repeat; terra waited, kept the promise and used the screen): `mind_model` (`gpt-6.1-terra`) for typed
messages and every wake; voice stays on `voice_chat_model` (luna), games on `game_mind_model`, specialists on
`chat_model`. About 9× luna per turn, mostly the first call missing the prompt cache: `PLAN_COST.md`. No migration.
Reading online (2026-12-21, the owner's decisions; `PLAN_NOTES_AND_WEB.md` step 2, her before the strategy reviewer):
`search_web(question)` (`app/ai/tools/web`) on every evaluation of her mind but nudges (voice and wakes with someone on
the phone included). Only her question goes to a separate reader (`services/web_read.py`, contract `app/ai/web_read.py`):
one `web_read_model` (luna) call with OpenAI's built-in web search and no other tool, answering with short claims each
with its link; a claim whose link isn't a page the search returned is dropped (code's one check). Page text never
reaches her loop (her hands and accounts): the separation is the protection against pages, no word lists. 4 reads an
evaluation (`web_reads_per_turn`). Each read is an observation `conversation.web_read` (question, claims, links) and a
`reported` memory event her recall finds ("You read online for …, what pages said, not checked"); never a page line
about anyone (looking back keeps from her own words only opinions). Numbers only in `var/web_reads.jsonl` (tokens,
searches, claims kept / dropped, seconds; never the question). The reader is told the date and time in the user's zone
(and the search their zone, `user_location`): pages say "today" / "tomorrow" for their own day. A link matches a page
the search returned or opened by host and path, its own query parameters included. `scripts/web_eval.py` (reader:
questions × runs; mind: her real turns, throwaway DB). Measured 2026-12-21 on luna: reader 57/57 answered, none wrong,
1 of 83 claims dropped, ~9k input tokens and ~3 s a read; her mind on luna searched in 16/16 turns that needed it,
never on small talk, 5–8 s a searching turn. No migration.
Which way they face (2026-12-22, `PLAN_HEADING.md`): `get_position` also answers a heading (phone
`modules/jophiel-senses` `Heading.kt`: the fix's course while they move, else the rotation-vector compass for
600 ms, true north; upright = the back camera's way), sealed with the point and never stored (`Outcome.heading`).
Code turns it into facts (`app/ai/bearing.py`: 8 sectors + a clock hour, "may be off" when the compass says so):
`where_am_i` says which way they face, `search_places(nearby)` gives each place a `direction`, and `get_route` from
their position says which way the route leaves and its first two steps (`google_maps.route(steps=True)`). An older
phone sends no heading: compass names only. No migration.
The transcriber stops inventing words (2026-12-22, `PLAN_VOICE_OUTSIDE.md` step 1; on a bus every "Jofy" was
invented): `services/stt.py` prompts carry no names (`fix_name` still spells a real mention); an echo is also a whole
transcript that is a piece of the prompt, or a label and a colon ("context:"); gpt-4o models are asked for token
logprobs and each transcript's mean / lowest probability goes to `var/stt.jsonl` (numbers and outcome, never text).
`MIN_MEAN_PROBABILITY` stays `None` (record only) until a week outside sets it. No migration.
Hearing in noise (2026-12-22, step 2, phone repo `fix/voice-outside`): Silero VAD v5 (MIT, `modules/jophiel-audio`
`assets/silero_vad.onnx`, onnxruntime-android) runs on the capture thread (`SpeechDetector.kt`, 512-sample steps) and
each frame carries `speech` (0–1, absent until loaded); `src/voice/vad.ts` decides by it (start 0.5, keep 0.35) and
falls back to loudness without it; any utterance ends at `maxUtteranceMs` (15 s). All on the Developer screen (Speech
model switch to compare). Hold to talk dropped (the owner, 2026-12-22: hands-free on the road comes first). No migration.
A call stays spoken while muted (2026-12-22, step 3): the phone reports `call_live` beside `hearing_enabled` (the call
on, muted or not, not paused for a phone call; an older phone's unreported = the mic's state, `SenseReport.call_on`).
`chat._call_open` speaks her messages and nudges on a live call muted or not, and a message typed during one is answered
aloud (job `speak`, still a typed turn: `voice` False); her Ears line says "call on, their microphone muted: you can
talk, you can't hear them". Phone: a reply's audio arriving while idle settles like her own (`beginUnpromptedSpeech`).
No migration.
Every voice turn ends (2026-12-22, step 4): a voice turn stopped before the worker said so (its job queued behind a
wake, a transcript not in yet) gets the route's own `stopped` (`run_voice_turn`), so the phone never waits forever and
refuses the next utterance; the phone settles a pending turn on a new utterance or another voice turn's transcript.
Phone: sense fields cross to Kotlin as JSON text (a nested null crashed `noteSent`); `open_app` finds an app by a
label inside the name whose other words are in its package ("Google Maps" → "Maps"). No migration.
Maps that tell the truth (2026-12-22, step 5): `navigate_to` answers with what Maps reports after it (it waits up to
`NAVIGATION_WAIT_SECONDS` (6) for the phone's next `navigation` report: the trip it shows now, with the one before, or
that nothing changed and the old trip is still its last word; `phone.py` `_trip_after`), so a drive trip that stayed
over a transit request is seen. Phone: transit opens Maps' directions without `dir_action=navigate` (the trip starts on
Start). `get_route` transit asks for `transitDetails` (`google_maps.TRANSIT_FIELDS`) and lists each ride (line, towards,
board stop and time, stops, get-off stop) and the walks between (`Route.transit`). No migration.
Her wakes don't hold up their voice (2026-12-22, step 6): `chat.claim_next_job` takes someone's message before any
wake job, a spoken one first (a conversation's messages still in order, one job per conversation); a second worker
slot `chat-reply` (`workers/chat.run_reply`) takes messages only, beside `chat`, on the same turn loop (each job
cancels only the tasks it started, `_JOB`). `come_back_to(on="navigation")`: the wake keeps the trip's next step
when set and comes as soon as a Maps report differs (a new step, the trip ending or starting; distance and time left
never), else at her time (`services/navigation_wakes.py`, from `phone_state.report`); `navigate_to` marks the trip as
her own change (`promise_conditions.OWN_FIELDS`). No migration.
Her voice from the API (2026-12-22, temporary, the owner's choice for a trip without the GPU): `TTS_ENGINE=openai`
(`tts_openai_model` gpt-4o-mini-tts, deprecated, off 2027-01-06; `tts_openai_voice` coral) streams 24 kHz PCM from
OpenAI's speech API (`services/tts.py`); `audio_start` announces `tts.sample_rate()`; the worker keeps its connection
warm. Measured from the Mac: ~1.9 s cold, 0.4–1.3 s warm to first sound. `local` = the sidecar, her own voice. No migration.
Live guidance, backend (2026-12-23): migration `b3e7c1a9d5f2` (`guided_trips`, `guided_trip_lines`). She guides a Maps
trip in her own words (`services/guidance.py`, the spec; tools `app/ai/tools/guidance.py`): `guide_trip` on / off, and
`say_at` (the words, metres before the step's point, heads-up or turn, the turn also worded for cutting in, for the
current step or a later one named in Maps' words). The `guidance` worker follows each trip from `phone_state` (own-change
filter not applied: the first step of a trip she started counts) and each new step runs one evaluation that only writes
lines (`Evaluation.reason` `guidance`, terra, those two tools alone), beside a reply under way: the one thing that runs
alongside. A new step cancels the writing for the last one; lines already kept stay. Both sides read the trip in "Now"
(`guidance.describe`), the writing also the reply so far (`chat.said_so_far`); it leaves no `mind_evaluations` row. Maps'
own instruction in her voice at 15 m stands in until her turn line has audio, always recorded as Maps' words; one line
per step and moment is served, none after the phone settled one; only the phone's outcome makes a line said. The trip
ends when she stops it, after 60 s without a Maps trip, 15 min with none starting or 45 min without the phone;
`navigate_to` carries it to the new destination and drops the old lines. Phone contract: a `guidance` frame or push says
"read again", `GET /api/phone/guidance`, `…/lines/{id}/audio/{plain|cut_in}` (PCM, `X-Sample-Rate`), `POST …/outcome`;
`guide_trip` refuses until the phone reports `says_lines`. Audio in Redis 3 h; numbers only in `var/guidance.jsonl`.
Live guidance, phone (2026-12-23; phone repo README, "Live guidance"): a native follower beside the notification
listener decides when each line is due, app closed or not; said on a call, else a notification with a buzz. Seen on an
emulator walk: Maps shows no distance for the last 35-50 m before a turn (worked out from its progress bar's metres, else
walking pace), and at a trip's start its step changes several times in seconds.
Live guidance, steps (2026-12-23): migration `c7d2a9e4f1b6` (`guided_trips.step_repeat` / `before` / `write_at`). Two
steps in a row in the same words are told apart by the phone, which sees the distance (`GuideFollow.past`: suddenly
further than a point they were close to, or Maps' metre count past it, held 2 s); it reports `navigation.step_repeat`
(only when there were any; `come_back_to(on="navigation")` wakes on it too), and lines are served with the count they
belong to. Her writing starts for a step Maps stayed on 2 s (`guidance.HOLD_SECONDS`); a step back within 5 s is the same
step, its lines as they were (`_step_back`).
Live guidance in the chat (2026-12-23): one entry per trip where it began (`guidance.entries`, message kind `trip`, phone
only like `phone_activity`; frame `trip`, whole each time), opening to the lines that reached them, Maps' words marked as
Maps'. Her history has an ended trip as one app record where it ended (`guidance.records`); "Now" only the one that's on.
Real directions (2026-12-23, `services/trip_route.py`, the spec): the destination and travel mode from her `navigate_to`
and Google's route from where they stand (every step, with its turn), in Redis 2 h, wiped with the trip; never a position.
Read at the start, on a new destination and once a step settles after a reroute; the writing waits at most 2 s for it.
"Now" shows Google's step beside Maps' only when the words match one coming step, else both, said to differ; a trip they
started themselves has no known destination and says so. A line she wrote for the step in front of her ("Rerouting") is
never kept for a later one. The phone says Maps' own words only for a step on show 2 s without a break. No migration.
Typing during a call (2026-12-23): `stop` ends only the turn it names (none named: the running one); opening the mic
(`voice_start`) doesn't end a typed reply (`_ActiveTurn.voice`), and something recorded meanwhile ends it only if it has
words (`voice_over_typed`). A clip without words answers `done` with its `turn_id` and `no_words`. `voice_end` and
`voice_cancel` may carry `mic` (`schemas/chat.MicReport`, numbers only; nonsense is dropped, never the clip), written on
the clip's row in `var/stt.jsonl`, or as a row `no_clip`. Phone: audio only from 1.5 s before you start talking. No migration.
Words lost to the transcriber's echo (2026-12-24): a clip whose transcript is only the request read back ("context:",
"###", the prompt's own words) is asked again on `gpt-transcribe` with no prompt (`stt.ECHO_RETRY_MODEL`; `retried` in
`var/stt.jsonl`); still nothing = silence as before. `gpt-4o-transcribe` without its prompt invents words in noise: don't. `stt_model` is `gpt-transcribe`
since then (the owner's choice: 64 of 90 of their recorded sentences exactly right against 51-54).
Phone: two sounds tell you without the screen (`src/voice/cues.ts`): up = the server saved it (`ack`), down = lost, say it
again; none = the mic never took it for speech. No migration.
Guidance by GPS, step 1: follow and record (2026-12-24, `PLAN_GPS_GUIDANCE.md`; nothing she says or reads changed): on a
walk `trip_route` keeps the line of every step of Google's route (`google_maps.Step.points`) in its Redis record and serves
it to the phone (`for_phone`, `GuidanceTrip.route`; another `id` = another route; none for a drive, transit or an unknown
destination); the phone is told when one was read. Phone: `RouteTracker.kt` has GPS on (every 1-2 s) while there's a route
and Maps shows the trip, `RouteFollow.kt` (pure) places each position on the line: step, metres to its turn, metres off it,
going with / against / stopped or not known. Only the phone knows the place; so far it goes to a log on the phone alone
(Developer screen, "Keep a GPS log", off by default). No migration.
Guidance by GPS, step 2: her lines by the route (2026-12-24): migration `d8e3b5f1a7c4` (`guided_trips.guided_by` /
`route_id` / `route_tries` / `route_write_at`, `guided_trip_lines.route_id` / `route_step`). On a walk to a place she sent
Maps to, one evaluation writes the lines for all of the route's steps as soon as it's read (`guidance.claim_routes`,
`say_at` by step number, the last number the destination), and the phone says each by its own measured distance to that turn.
`trip_route.way` says what a trip goes by: `route`, `maps` (no known destination, no route, a drive, an app without
`follows_routes`, or GPS too poor), or `coming` (the route is being read: nothing of Maps' is said, 30 s at most). By the
route, Maps' words are never said, its steps start no writing, and they don't make a new route be read. The phone reports
`PUT /api/phone/guidance/place` (route, step, `by` gps / maps), never a position; at `maps` the line she wrote for the route's
step is served for the Maps step that fits it. "Rerouting..." is never said on any trip: Maps' words are said only for a
step it gave a distance for (all 7 logged ones had none), no word matching. Off the route or walking back: step 4 below. The backend must be updated before the phone app: an older one refuses `follows_routes`.
Guidance by GPS, step 3: what she knows when they ask (2026-12-24): the phone's place report also carries `where`
(`GuidanceWhere`: metres to the next turn and from the last, on or off the route, walking with it / against it /
standing, the way they last walked, its error and age; never a position), at once when one of those changes, else every
5 s on a call and 15 s without. "Now", `where_am_i` and `get_route` read it as facts (`trip_route._where`): ahead and
behind are by the way they last walked, "not known" until they've walked some 15 s; a stop or turning round shows 20 s
to a minute late, and she's told so. On any trip she guides, the compass is never used for left / right / behind
(`bearing.walked`: only a heading from moving counts). A place older than `trip_route.OLD_SECONDS` (30) gives no metres
and no direction any more, only that it isn't known now and which turn came next then. The backend before the phone app here too. No migration.
Guidance by GPS, step 4: off the route (2026-12-24): the phone alone decides they've left it (`RouteFollow.kt` `RouteLeft`,
every limit in one place: away from the line by more than GPS explains, or walking back, for some seconds; not in a new
route's first 40 s, not once arrived, never on poor GPS) and says so in its place report (`left`: `off` / `against`, no
position). Only that reads another route, from where they are (`trip_route._left`), never Maps' words; one that couldn't be
read leaves the old one and is tried again (`AGAIN_SECONDS`) while they're off it. Its lines are written as a first route's,
told how they left the one before (`left_before`), and the new way out's line is what tells them: said at once, whichever way
they walk, cutting in like a turn. The phone begins the new route with its last 30 s of positions (`RouteWalk`, memory
only), so which way they go is known at once. The backend before the phone app here too. No migration.
After the first real walks (2026-12-25): (1) phone: a sound that paused her before her reply's first audio left the player
paused, so whole replies went unheard; the hold always resumes it now. (2) Far from the route isn't poor GPS: the phone's
trust goes by the position's own error there (`RouteTrust.sure`), so they've left it and another route is read; walking
well beside the line (a square) is placed too. (3) `get_position` waits up to 6 s for a position within 20 m
(`Position.kt`), and its `accuracy_m` is on `Outcome`: a route isn't begun from one worse than `trip_route.ROUGH_M` (50)
while a better one may come (12 s). (4) A user's message stops a check she scheduled too (`chat.stop_own_wakes`; not a
result that's waited for, nor a follow-up with someone on the phone), and it comes due again a minute later, 6 times at
most (`coordinator.rearm_wake`); a model call of her own loop silent for `agent.STALL_SECONDS` (45) is given up, tried once
more if nothing had come. (5) On a call a due line waits up to 8 s for its audio instead of being shown. No migration;
restart the workers.
Voice while she guides a trip runs on `mind_model` (terra), without thinking first (`app/ai/chat.voice_model`, the
owner's choice, 2026-12-24); all other voice stays on `voice_chat_model` (luna).

Aware of today, session 1 (2026-12-25, `PLAN_AWARENESS.md` steps 1-2; before: at 12:41 on the 24th her prompt didn't hold the
word "snowboard", four hours into his snowboarding day). `scripts/awareness_eval.py` replays a real day's moments with what was
true at each (private: `var/awareness_eval/`, never committed): `prepare` takes a copy of the database back to each moment and
builds what she'd read with the code as it is, `run` asks luna and terra and a judge, `delay` measures consecutive turns. Her
mind's history holds the whole day (`chat.get_history(day=True)`, `_earlier_today`): the newest 24-35 messages as before, today's
earlier ones as words only with the time after a quiet stretch, from 4:00 their time, `day_history_chars` (40,000) at most, the
oldest going `DAY_CHUNK` at a time; a cache point of its own (`app/ai/chat._build_inputs`). Trip line-writing keeps the short one.
Working memory's focus runs out `memory_focus_hours` (4) after she last turned to it (`memory_manager._faded`; never while its
game runs), then it's General: what she notes in it doesn't count, since every note goes to the focus. Memory's search for a
message counts its meaning half alone, half with the last few messages (`RecallRequest.around`); names, contexts and let-go
things still go by the message only. Gone from her prompt: the never-used diary, cut-off replies under "Recent". Measured on 10
real messages x 4: terra 17 -> 37 of 40 understood, luna 6 -> 14; false claims 8 and 11 -> 0; first word +0.13 s (terra), +0.25 s
(luna). Not fixed by it: the phone's "walking" still beats his own words, and her phone thoughts take his moving as hers (the
picture, steps 3-4). No migration; restart the workers.
Voice on terra (2026-12-25, the owner's choice after that replay): `voice_chat_model` is `gpt-6.1-terra`, without thinking
first; specialists on voice turns stay on `chat_model` (luna). Estimated 1.2-1.8 cents a voice turn (luna ~0.15-0.2).

Her picture of what's going on, session 2 (2026-12-25, `PLAN_AWARENESS.md` step 3): migration `e9a4c7b2d5f8` (`scenes`,
`scene_lines`). **Nothing of hers reads it yet** (step 4, once the owner has watched it a day or two): it runs, and the System
page's Mind part shows it ("What's going on") with why each line changed. Contract `app/ai/scene.py` (pure), service
`services/scene.py`, worker `scene` (polls every 2 s, ~12 ms; no hook in the chat or phone code). Her own part is code's, from
records (call, game, trip, her hands' last step: `phone_control.last_step`), so she can't think she's where they are. The rest
is at most 12 short lines a small model (`scene_model`, luna) edits by id: people, around, ahead, unknown; each says how she knows it
(`told` / `looked_up` / `sensed` / `guessed`), since when and until when. Code holds: an edit cites what it was shown, and a claim its
evidence doesn't carry becomes a guess; a told line is only reworded or ended on their words or something she looked up; on
anything less (a reading, a time gone by) a rewording is refused and an end only marks it in doubt; movement, music or a
reading alone is never a line and never doubts their words (she reads the phone herself; a place does); guesses fade first (1 h, sensed 2 h, told 12 h, in
doubt 1 h; something ahead must say when it stops being ahead, else it fades in 3 h). An update runs once something new settled (4 s after her reply, a phone change that stood 30 s, a game / trip / her
hands starting or ending, a line's own time coming), never in a turn. Not read: notifications, and what she said on a wake about
someone else's message. "Forget that" deletes its lines but a request that found only those stays pending for the look back;
`people.forget` deletes lines naming the person; `memory_reset` scope `working` clears it. Trace `var/scene.jsonl` (numbers only).
`scripts/awareness_eval.py picture` runs a real day through it, judges the picture at each moment and puts it in the replay's requests.
Two moments, hers and theirs (2026-12-25, the owner's call: aware of her own surroundings, the base for games and acting on her own): the
picture reads as "You" and then "{name}'s moment, not yours". Hers is code's only: after `her_part`, `scene.surroundings` says where she is now
in one form for every kind of place (`app/ai/scene.Here`: place, doing, what it's for, where in it, what's around her), read live and never
stored or shown to the updater (a phone screen's text goes with her screens' wipe). So far any app on their phone (`place_memory.latest`, her hands
there in the last 60 s; the goal is her plan's) and what she's thinking over; Minecraft and her desktop next. It never keeps a goal, promise or
question of hers: memory does, the picture only names the one she's on. No migration of its own.

Her voice is Breeze TTS 2 (2026-12-27, the owner's choice by ear, instead of GPT-SoVITS and OpenAI's): `TTS_ENGINE=breeze`,
Breeze-TTS-2.cpp's server on the Legion's RTX 5070, reached over Tailscale only (it has no password; its address is in `.env`,
never here). The voice is saved there as `seed42` (`tts_breeze_*`: guidance 2, seed 42). `services/tts.py`: its replies are cut
by `sentence_chunker`, whole sentences only, never at a comma (`reply_chunker` picks; the other engines keep `clause_chunker`).
Round brackets are Breeze's sound effects, so `breeze_text` turns an aside in brackets into commas. The server makes one piece
at a time (409: asked again, `BREEZE_BUSY_SECONDS`), a connection lost before any sound is asked again, and a laptop that's off
(`SpeechReport.unreachable`, 3 s) makes the rest of that reply text only. ~0.2-0.3 s to first sound from the Mac at home. Between two pieces `pause_after` adds the breath Breeze leaves out.
No migration.
How she sounds (2026-12-27, `app/ai/delivery.py`): in a voice reply she writes notes for her own voice, `[[voice: soft, worried]]`
(free words, until the next one) and `[[sound: laugh]]` (laugh, sigh, cough, clears throat). The prompt only says her voice can do
this, and only when Breeze speaks a voice turn; no code or rule picks a feeling. `stream_chat` takes them out of her words
(`Notes`; a `delivery` event), so nothing stored, shown, pushed or remembered has them; the chat worker says each part with its
note (`tts.SpokenReply` cuts the reply into pieces with notes). When she speaks first during a call (`AgentRuntimeContext.said_aloud`:
`presence.voice_live` on a wake, or a message typed during a call) she's told too; a wake's notes wait beside its message in Redis
(`voice:notes:<message>`, 1 h, each with its place in the text) and go out with the announcement; lost = her usual voice. Trips'
lines stay in her usual voice (the owner's choice). The wording was measured: with "That voice suits ordinary talk; it does not
suit everything you say" 3 of 48 everyday replies had a note and 16 of 16 emotional ones; a stronger line silenced them. No migration.

Lessons about her own tools (2026-12-27): looking back on a chat has a third step, `used` (`services/tool_lessons.py`, contract
`app/ai/tool_lessons.py`), because what she understood of people was filling up with it (7 of her 10 talk notes on the owner). Only
on a stretch of the app chat in which she used `phone_action`, `guide_trip`, `say_at`, `get_route`, `search_places` or `where_am_i`:
one text-only call (`conversation_review_model`) over the talk with her calls between the messages. At most 12 lessons, kept as
`practice_notes` of surface `tools` (apart from her hands' notes, surface `phone`), `to_try` until another day bears them out (code
decides), in her standing prompt; the same thing again `holds`, its words stay. The conversation reviewer and its policy check refuse
how an app or tool works. A look back never spends its attempts while the OpenAI account is out of credit (`look_back._no_credit`).
Trace `var/tool_lessons.jsonl`; tests write no real review traces (`tests/conftest.py`). No migration.
`scripts/know_people_eval.py` (a test, nothing of hers uses it): learning a person in two steps, what she noticed after each talk and
one page thought over once a day, on a real week beside the page of today; private results in `var/know_people_eval/`.

## Overview
Jophiel is a general conversational agent with a persistent identity, personality, memory, and one mind that decides what she does. The primary product experience is natural text and voice conversation across everyday topics, including social exchanges, reflection, curiosity, disagreement, and practical collaboration. Her behavior should follow the conversation rather than defaulting to an assistant task, advice, or a deliverable.

`NutritionDetection` is the historical workspace name. MacroVision food-photo inference and weight/calorie APIs are specialist capabilities retained in the codebase; they do not define Jophiel's identity or the app's main focus.

**Core features:**
- General text and voice conversation with Jophiel
- One mind owning what she says (or doesn't), her background thinking, what she keeps open and when she comes back to it
- Persistent memory and context, with screen awareness and integrations where available
- Practical collaboration and specialist tools when the user requests them

**Evaluation focus:**
- Default behavioral tests should evaluate general, multi-turn conversation and Jophiel's identity, not meal planning or nutrition assistance.
- Include greetings, casual chat, reflection, topic changes, ambiguity, corrections, disagreement, and context-sensitive follow-ups across varied topics.
- Judge relevance, naturalness, continuity, and appropriate conversational moves. A useful turn need not produce a plan, artifact, tool call, or advice.
- Keep food/meal scenarios as explicitly scoped specialist or regression coverage. Historical dinner fixtures and dated reports are evidence of earlier implementation work, not the default product brief.

---

## Tech Stack
- **Frontend:** React (with Vite), package manager/runtime: **Bun** (use `bun install`, `bun run dev`, `bun add <pkg>` — not npm/yarn)
- **Backend:** Python, FastAPI, dependency/env manager: **uv** (use `uv sync`, `uv run <cmd>`, `uv add <pkg>` — not pip/poetry) `uv run uvicorn app.main:app --reload` 
- **Database:** PostgreSQL
- **ML Model:** PyTorch. Nutrition inference in `/app/ai/MacroVision` — fine-tuned ZoeDepth (depth) + an RGB/depth ViT cross-attention regressor, optionally combined with a Qwen3-VL VLM. Served via the `/api/predict` FastAPI endpoint. See the Decisions section for details.
- **Chatbot:** Jophiel is a general-purpose personal companion/orchestrator backed by LangChain (`langchain-openai` + `langgraph`) → OpenAI (`gpt-6-luna` by default, reasoning off). Domain capabilities such as nutrition live behind specialist sub-agents. Responses stream; code lives in `/app/ai`.
- **Auth:** (fill in — e.g. JWT, OAuth, Supabase Auth — TBD)
- **Image storage:** (fill in — e.g. S3, Cloudflare R2, or local disk for dev)

---

## Project Structure
```
/frontend                 # Vite + React 19 + TS, styled with Tailwind v4
  /src
    /components       # reusable UI: Logo, Button, ProtectedRoute, AppHeader, ProviderIcon, VoiceOrb, SenseStrip,
                       #   DesktopSessionPanel, ThoughtStream, MindPanel (what her mind keeps open and will come back to),
                       #   Avatar (her glyph mark + user initial), system/ (the System page's field: FieldMap, PartPage,
                       #   LogDrawer (watch log / signals / errors), TraceView (a turn or decision through every part),
                       #   GoalCard (her hands' goal + plan), log.tsx + format.ts (timeline pieces), anatomy, shapes,
                       #   icons, LearningDetails = what the Learning page was)
    /pages             # route-level pages: LandingPage, LoginPage, HousePage (/dashboard), ChatPage, PredictPage, IntegrationsPage,
                       #   SystemPage (owner only: her parts as a live field; replaced LearningPage, /learning redirects)
    /audio             # mic capture worklet client, PCM playback, VAD, wake word
    /senses            # the eye: screen.ts (getDisplayMedia + sampling) + screen.worker.ts (diff/encode)
    /hooks             # custom React hooks: useAuth (session context), useChatSocket, useVoiceSession,
                       #   useAwareness (report senses up), useScreenSense (the eye toggle),
                       #   useDesktopSession (app-level desktop agent session provider)
    /api               # API client: client.ts (fetch wrapper), auth.ts, predict.ts, chat.ts, integrations.ts, desktop.ts, learning.ts
    /types             # shared TypeScript types
    App.tsx            # react-router-dom routes
    main.tsx           # entry: BrowserRouter + AuthProvider
    index.css          # Tailwind import + dark theme tokens (@theme)
  vite.config.ts        # Tailwind plugin + /api proxy -> localhost:8000
  package.json
  bun.lock

/backend
  /app
    /api               # FastAPI route handlers
      /routes
        predict.py      # POST /api/predict — image upload -> macro prediction (auth'd)
        chat.py         # chatbot: WebSocket /api/chat/ws (streams reply) + REST conversation history
        dashboard.py    # weight/calorie CRUD endpoints
        integrations.py # Google OAuth connect/callback/status/disconnect
        desktop.py      # desktop agent environments/sessions/plan under /api/desktop (404 unless DESKTOP_AGENT_ENABLED);
                        #   PUT/GET .../environments/{id}/security: the owner's security-monitoring switch + channel health
        practice.py     # her practice notes (tool learning) and strategies (kind): GET/POST/PATCH/DELETE /api/practice/notes (owner only);
                        #   her pictures of places: GET/PATCH/DELETE /api/practice/places
        learning.py     # moves she taught herself and her challenges under /api/learning; learning capture
                        #   (chains, gaps, trajectory) under /api/learning/capture
        system.py       # her parts as one system: GET /api/system/status (worker heartbeats per part),
                        #   GET /api/system/parts/{part} (a part's recent activity, the owner's own),
                        #   GET /api/system/watch (thoughts, memory captured, hands' goal as one log),
                        #   GET /api/system/errors (what went wrong across parts),
                        #   GET /api/system/signals[/stream] (hand-offs between parts, SSE live); owner only
        auth.py         # signup/signin (web cookie), POST /auth/token (phone bearer token, 90-day sliding), signout
        phone.py        # the phone app's device: PUT/PATCH/DELETE /api/phone/device (FCM token, notification switches);
                        #   PUT /api/phone/state (what the phone reports about itself from the background);
                        #   POST /api/phone/notifications (its notifications, phase 8); action results
      deps.py           # shared deps (get_current_user, get_current_user_optional): bearer header or cookie;
                        #   validate_origin passes a valid bearer (can't be forged cross-site)
    /models            # (empty — nutrition inference lives in /ai/MacroVision)
    /ai                # chatbot agent (LangChain + Anthropic) + nutrition model
      agent.py          # ChatOpenAI model + build_agent(tools) / cached get_agent()
      openai_http.py    # HTTP clients for OpenAI calls before a reply: 120 s keep-alive, one pool per event loop,
                        #   streamed replies closed so their connection is reused
      chat.py           # stream_chat / complete_chat; assembles the orchestrator per turn
      context.py        # AgentRuntimeContext (user_id + per-user integration handles)
      messages.py       # role/content <-> LangChain message conversions
      mcp_registry.py   # builds MultiServerMCPClient config from tools/*/config.json
      prompts.py        # orchestrator prompt; delegation section built from the registry
      /subagents       # one specialist agent per MCP toolset
        registry.py     # SubAgentSpec list — the orchestrator's tools are built from this
        builder.py      # spec + live MCP tools -> a single delegation tool
      /integrations    # connections to third-party accounts (auth only, no tools)
        registry.py     # IntegrationProvider registry — the API/UI list is built from this
        /google         # OAuth 2.0: oauth.py, credentials.py, scopes.py, provider.py
      vision.py         # captions a screen frame to one line (small model)
      /observe          # registry.py: what each kind of observation looks like and its memory rule (pure)
      practice.py       # her practice notes (pure): the trail's steps, the reviewer's prompt and contract, checks, how notes read
      strategy.py       # her strategy (pure): the planner's contract and prompt, her live plan, the strategy reviewer's contract and check
      scene.py          # her picture of what's going on (pure): the updater's contract and prompt, what of its edits is kept
      place_memory.py   # her picture of a place (pure): the updater's prompt and contract, how a picture reads to her
      /security         # coverage.py: what she could see of a log channel over a window, and why not the rest (pure)
      /recall           # contracts.py: recall requests, typed results, memory references, limits (pure);
                        #   history.py: source-backed history contracts, reader prompt/schema, check, rendering (pure)
      /mind             # her background mind's pure parts:
                        #   contracts.py (Scope, Moment, Source, Body, Command), tick.py (what changed, pressure, tick
                        #   text; the Minecraft source), situation.py (what a source tells the general mind), gates.py (how hard
                        #   to think: Jev / OpenAI Decisions / chat / Strands), think.py (quick thoughts),
                        #   plan.py (her planner: the one author of her game plan),
                        #   effort.py (her effort, pure: outcome / approach / actions / the user's rules as a
                        #   timeline she and her planner read)
      /desktop          # desktop agent runtime: driver.py + driver_loop.py (gameplay model loop), skill_driver.py (her hands
                        #   in a game pack), practice.py (her learner, stage H1), play_log.py (view angle +
                        #   recent play, counted by code), relay.py (TLS controller relay, own process:
                        #   `uv run python -m app.ai.desktop.relay`; RelaySupervisor listens only on the approved
                        #   network) + tls.py (its self-signed certificate) + network.py
                        #   (the approved network: where it may listen, pure decision + reading interfaces) +
                        #   firewall.py (the LAN port rule: `uv run python -m app.ai.desktop.firewall show|check`)
      /tools           # MCP tool servers the agent can call
        /screen         # look_at_screen — NOT MCP; one tool on the orchestrator itself
        /attachments    # read_attachment: her own reading of attached files (overview / pages / find, bounded
                        #   per call and per reply) — NOT MCP; on the orchestrator when the user has readable files
        /web            # search_web: her reading online through a separate reader (claims + links, never pages)
                        #   — NOT MCP; on the orchestrator on every evaluation but nudges
        /mind           # her mind's own tools (stay_silent, think_it_over, stop_thinking, come_back_to,
                        #   drop_come_back) — NOT MCP; on every evaluation
        /memory         # her working-memory tools (set_goal, update_item, note_commitment, note_intention,
                        #   note_question, switch_context) — NOT MCP; on the orchestrator for every evaluation;
                        #   recall.py: her read tools (search_memories incl. "said", read_memory, read_timeline, what_i_know), recall_history
        /desktop        # game tools (start/replan/pause/...) — NOT MCP; on the orchestrator, only with her Minecraft pack
        /security       # get_security_activity: her desktop's security records, read only, with coverage — NOT MCP;
                        #   on the orchestrator whenever the user has a paired desktop (not on game-event turns)
        guidance.py      # guide_trip / say_at: guiding a Maps trip aloud — NOT MCP; on the orchestrator, and alone on
                        #   the line-writing evaluations
        phone_control.py # her hands on the user's phone screen (phase 9): read_phone_screen, phone_tap/... — NOT MCP;
                        #   on the orchestrator on the user's reply turns when they have a phone; pictures via screenshot_hook;
                        #   phone_grounding.py: phone_tap_on's pointing model (UI-TARS-1.5 on OpenRouter, only with
                        #   OPENROUTER_API_KEY): she says what to tap, it finds where
      /desktop_control # her own Windows desktop: screenshot, move_mouse,
                        #   click, drag, scroll, keyboard — NOT MCP; on the orchestrator on reply turns with a paired VM;
                        #   screenshot_hook shows her the pictures (pre-model hook)
        /gmail          # gmail_api.py (REST) + server.py (MCP) + client.py (adapter)
        /drive          # user-scoped Drive/Docs/Slides MCP tools and PDF/Office export
        /macrovision    # server.py (MCP over the nutrition model) + mount.py + scope.py
      /MacroVision      # image -> macro model (inference only)
        architecture.py  # nn.Module defs (ViT regressor, cross-attn fusion) + ckpt remap
        predictor.py     # MacroVisionPredictor + get_predictor() cached singleton
        __init__.py      # public surface: get_predictor, NutritionPrediction
        weights/         # model weights (gitignored, transferred manually)
    /db
      models.py         # SQLAlchemy/ORM models
      session.py        # DB session/connection setup
    /core
      config.py         # Settings (env/.env)
      security.py       # password hashing + session tokens
      crypto.py         # Fernet encryption for OAuth tokens + signed OAuth state
      /schemas           # Pydantic request/response schemas (incl. chat.py: WS request + conversation/message output)
    /services          # business logic (separate from routes; incl. chat.py: conversation/message
                       #   persistence, awareness.py: the agent's sense of the current moment,
                       #   salience.py: whether it's worth speaking first,
                       #   scene.py: her picture of what's going on (contract app/ai/scene.py), run and shown, not read by her yet,
                       #   desktop_sessions.py: desktop agent ownership + session state machine + plan,
                       #   desktop_link.py: desktop VM pairing codes, device tokens, controller heartbeats,
                       #   capture gate, the machine status controllers report; desktop_relay.py: the relay as the
                       #   dashboard sees it (status.json, network approval, firewall check); desktop_preview.py: latest game frame in Redis (10 s TTL);
                       #   desktop_commands.py: API -> relay command stream + decision outcomes,
                       #   security_activity.py: her desktop's security logs:
                       #   the owner's monitoring switch (epochs), intake from the relay, coverage, the read query;
                       #   mind_security.py: those records as a source of her mind (investigations from the logs' own
                       #   severity, her periodic look, coverage gaps, late evidence);
                       #   desktop_control.py: general desktop control (access, one action there and back,
                       #   each action recorded as a desktop_action capture + desktop observation),
                       #   voice_latency.py: per-stage voice-turn timing marks -> var/voice_latency.jsonl,
                       #   read with `uv run python scripts/voice_latency_report.py`;
                       #   game_learning.py: game experience -> reflection -> lessons/proposals/episode;
                       #   game_skills.py: moves she taught herself, kept as skills her hands use (H2);
                       #   game_planning.py: her planner's jobs: input, decision, applying it;
                       #   game_moment.py: what changed in her game since a moment (counted by code);
                       #   game_correction.py: she corrects a reply the game outdated while she said it;
                       #   mind.py + mind_hard.py: her general mind (attention per user, quick and hard thoughts,
                       #   where conclusions go), over sources (app/ai/mind/contracts.py);
                       #   mind_minecraft.py: Minecraft as a source and a body (its senses and view coverage);
                       #   effort.py: her effort in a game session, built from what was recorded (read-only);
                       #   mind_conversation.py: memory's disagreements handed to her mind as wakes (no conversation
                       #   sweeps of its own); mind_turn.py: one evaluation of her mind (what a wake is given, the
                       #   evaluation's record, trace var/mind_turns.jsonl); mind_state.py: her continuity as one view
                       #   (GET /api/mind/state);
                       #   memory_manager.py: her working memory (contexts, goals, commitments, intentions,
                       #   questions, her hypotheses and decisions, events); GET /api/memory/working inspects it;
                       #   thought_memory.py: her finished thoughts (and learning's follow-ups) handed to memory,
                       #   matched against her open and recently closed items, kept or skipped;
                       #   open_questions.py: her questions' states (unasked / asked / answered / stale): a consumer
                       #   reading messages for what they ask or answer, and one question handed to her mind while
                       #   the user is quiet;
                       #   observation.py + observation_adapters.py + observation_memory.py: what sources
                       #   report (conversation, Minecraft) reaching working memory;
                       #   GET /api/memory/observations inspects it;
                       #   recall.py + recall_references.py + recall_embeddings.py: one read service over facts,
                       #   episodes, memory events and working items, reply receipts, event embeddings
                       #   GET /api/memory/recall inspects it;
                       #   recall_expand.py + recall_history.py: source-backed history, evidence links followed
                       #   to the user's words across contexts, rebuilt and checked;
                       #   memory_reset.py: wipe user memory for tests, `uv run python scripts/reset_memory.py`;
                       #   learning_capture.py: what each learner was given and produced, and what executed (background
                       #   writer, gaps; planner and hard thoughts too); trajectory_capture.py + trajectory.py: her
                       #   trajectory, every game tick pulled from the pack in chunks, read back; capture_chains.py: reading chains back;
                       #   transcript_search.py: what was said (heard text, by speaker), her "said" search;
                       #   attachment_text.py: attached files' text pulled out once per page (PDF via pypdfium2, Word,
                       #   PowerPoint, Excel, text, CSV; no OCR: scanned pages marked) and read in bounded pieces;
                       #   file_shared / file_read observations reach memory, the text stays with the file;
                       #   attachment_memory.py: facts learned while she read a file linked to her reads of it
                       #   (shown as file + pages when read back; a deleted file is said to be, never an error);
                       #   memory_directory.py: her rundown by area (what_i_know), built when read;
                       #   look_back.py + chat_look_back.py: looking back on a chat (one claim, two steps: memory_writer.py
                       #   what happened, conversation_review.py what she understands now);
                       #   her_life.py: her own life (her sessions as episodes about her, her recent days per turn);
                       #   phone app (frontend-phone/PLAN_PHASE_0-3.md): phone_devices.py (a signed-in phone, one per
                       #   bearer session), presence.py (is the user at any app: per-socket, Redis),
                       #   phone_state.py (what the phone reports about itself, latest value per field, Redis; phase 8: media,
                       #   navigation, the Messages switch) + phone_notifications.py (its notifications, Redis only,
                       #   news labelled someone else's words; a turn they cause gets no device action) +
                       #   phone_actions.py (one-shot actions on the phone: socket or push, lines in the chat) +
                       #   phone_people.py (people she meets on the phone: persons, conversations, default affinity,
                       #   her replies and their echoes, read_person) +
                       #   phone_relationships.py (reading a conversation, requests for space kept as memories
                       #   (always shown with them), a person's record and review) +
                       #   phone_reply_check.py (P3: the codes check: a model reads her draft alone for one-time codes,
                       #   reset / sign-in links and PINs before it goes to anyone; fails closed) +
                       #   mind_phone_scope.py (a wake that can write to someone: that conversation, who she's with and
                       #   what she knows of them, who comes up; bound to that one conversation) +
                       #   person_promises.py (P3: who a promise is with; one to someone on the phone kept by a reply
                       #   there) + who_comes_up.py (P3: the person she's with and anyone named, their memories) +
                       #   phone_replies.py (B3: her own replies there: the messages that woke her bound at the tick,
                       #   follow-ups by stable ids, the checked send rechecked at the send point, claimed once) +
                       #   mind_desktop.py (her hands' actions on her desktop as a source of her background mind: a
                       #   trail in Redis from desktop_control; nothing when not connected or at rest) +
                       #   mind_phone.py (the phone as a source of her background mind: a tick on each change and a
                       #   heartbeat), push.py (push
                       #   outbox: her messages the user hasn't seen anywhere, re-checked when due), fcm.py (FCM HTTP v1);
                       #   promise_conditions.py: a promise's condition met wakes her once (never her own change);
                       #   guidance.py: a Maps trip she guides, its lines written and made ahead (worker `guidance`);
                       #   trip_route.py: that trip's destination and Google's directions for it, as facts, and on
                       #   foot the route's line for the phone to follow by GPS, and which of the two (route or
                        #   Maps) a trip goes by;
                       #   phone_look.py: her come-backs to the phone (her own looks, which wakes get her hands);
                       #   strategy.py: her plans (plan_ahead's model call, the sitting's plan) and her strategy review;
                       #   coordinator.py: background thinking she started and the durable wake events that bring her
                       #   back (finished thinking, her thoughts and proposals, reconsiderations she scheduled), outputs
                       #   per wake; autonomous_speech.py: those events' delivery fences)
    /workers           # external workers: chat, memory, whatsapp, file_deletion, push (phone notifications),
                       #   coordinator (background thinking and her mind's wakes), desktop (gameplay driver) + agent_events (Jophiel on game events)
                       #   + game_learning (reflection on ended game sessions), all three when DESKTOP_AGENT_ENABLED;
                       #   learning (raw-capture retention) + practice (her practice notes from her phone hands)
                       #   + look-back (looking back on a chat, the app's or one on the phone)
                       #   + scene (her picture of what's going on)
                       #   (runner.py starts one thread per queue: `python -m app.workers`)
    main.py             # FastAPI app entrypoint
  /desktop_controller   # desktop agent action contract + controller core (0.12: discovery.py finds the relay by mDNS,
                        #   startup.py = login start per OS, machine.py = status/capabilities, input_macos.py,
                        #   input_linux.py); commands.py = run_command (one shell command, output as text, 0.13.0); desktop.py = general desktop control (her hands
                        #   on the whole VM desktop: bounded actions, released on failure); security.py = the VM's event
                        #   logs read only (wevtutil), bookmarks checked by record number, gaps/resets reported. uv workspace member (pydantic, pyyaml,
                        #   websockets only): runs in the game VM, also imported by the backend. Lives inside backend/ because
                        #   the Docker image builds from backend/ only.
                        #   Its tests run with the backend's: `uv run pytest` (testpaths includes it)
  /desktop_profiles     # trusted per-game input profiles (YAML): `uv run desktop-profile-check desktop_profiles/*.yaml`
  pyproject.toml         # uv-managed deps; [tool.uv.workspace] member desktop_controller
  uv.lock                # uv lockfile (committed; covers the workspace member too)
  alembic/              # DB migrations (if using Alembic)

/infra/desktop          # runbook: connect the game VM (Legion) to the Mac's relay

/game_packs/minecraft   # stage G: Jophiel's own Minecraft player (Node + Mineflayer, run with node, deps via bun).
                        #   State reader (+ src/surroundings.js: the shape of the place; src/terrain.js: the lie of the land; src/air.js: her own air; src/kills.js: her kills, counted), skills (src/skills: contract, runner, one file per skill group), background modes
                        #   (src/modes: guard/gather/pickup put a running skill on hold and resume it), loopback API,
                        #   viewer; scripts/server.js = private server on the Mac. Runbook in its README;
                        #   src/sandbox.js = the sealed box her own code runs in (stage H; Node >= 24);
                        #   src/needs.js = what it takes to get an item or mine a block (GET /needs/<name>);
                        #   src/trajectory.js = her trajectory: every tick, damage causes, actions, in chunks (GET /trajectory);
                        #   her view: src/view.js (rays from her eyes),
                        #   src/scene.js (openings, passages, structures, water, lava), src/landmarks.js (stable ids L3,
                        #   saved with the world), src/perception.js (kept fresh, into her state as "In view"),
                        #   src/view_image.js (material/depth PNGs, GET /view/image), src/navigation.js (standing spots,
                        #   bounded route checks: go_to's grounding); skill look_around in src/skills/looking.js;
                        #   backend side: app/ai/desktop/practice.py + services/game_practice.py (H1, her learner).
                        #   `bun run test`, `bun run smoke`, `bun run itest` (real server, needs the EULA accepted)

/model_weights          # pretrained weights copied/downloaded from the separate training repo (gitignored)

docker-compose.yml      # local dev: postgres + backend + frontend (if used)
```

> Update this structure section as the repo evolves — keep it accurate, not aspirational.

---

## Commands

### Frontend (run from `/frontend`)
- `bun install` — install dependencies
- `bun run dev` — start dev server
- `bun run build` — production build
- `bun run lint` — lint check
- `bun test` — run frontend tests (if configured)

### Backend (run from `/backend`)
- `uv sync` — install/sync dependencies into `.venv` from `uv.lock`
- `uv add <pkg>` — add a dependency (updates `pyproject.toml` + `uv.lock`)
- `uv run uvicorn app.main:app --reload` — start dev server
- `uv run pytest` — run tests
- `uv run alembic upgrade head` — apply DB migrations
- `uv run alembic revision --autogenerate -m "message"` — create migration

### Database
- Local Postgres connection string lives in `.env` (never commit `.env`)
- (fill in: how to seed local DB, reset DB, etc.)

---

## Conventions

### General
- Keep frontend and backend concerns separate — no business logic in React components beyond UI state.
- Environment variables go in `.env` files (gitignored); document required keys in `.env.example`.

### Frontend (React)
- Use functional components + hooks only, no class components.
- TypeScript strict mode — avoid `any`.
- API calls centralized in `/src/api`, not scattered in components.
- Component naming: PascalCase. Hooks: `useX` naming.

### Backend (FastAPI)
- All DB access goes through `/app/db` — no raw queries in route handlers.
- Request/response validation via Pydantic schemas in `/app/schemas`.
- Route handlers stay thin — actual logic lives in `/app/services`.
- Use type hints everywhere.

### ML / Inference
- This repo only does **inference** — loading pretrained model weights and serving predictions. Training code/data lives in a separate repo.
- Model loading should happen once at startup (not per-request) for performance.
- Document model input shape, preprocessing steps, and output format clearly (e.g. in `/app/models/README.md` or inline).
- Keep model weight files out of git (use `.gitignore` + manual transfer or external storage if needed).

### Git / Commits
- Commit style: Conventional Commits (`feat:`, `fix:`, `chore:`, `refactor:`, etc.)
- Branch naming: `feature/xxx`, `fix/xxx`, `chore/xxx`
- PRs: (fill in — template, required reviewers, etc.)

---

## Things to Avoid
- Don't commit `.env`, model weight files, or uploaded user images.
- Don't put inference logic directly inside FastAPI route functions — keep it in `/app/models` or a service layer.
- Don't mix npm and bun — this project uses Bun exclusively for the frontend.
- Don't mix pip/poetry and uv — the backend uses uv exclusively; always go through `uv` so `uv.lock` stays authoritative.
- (Add more as you discover repo-specific gotchas.)

---

## Decisions

Each line is the rule you need while coding. The detail lives in the module docstrings named here (and in git history).

**Foundations**
- **Auth:** server-side sessions, not JWT. An opaque `httpOnly` cookie token; only its SHA-256 hash is stored. Argon2 passwords. Routes under `/api/auth`.
- **Chatbot:** LangChain `ChatOpenAI` + LangGraph ReAct agent, default `gpt-6-luna` (`CHAT_MODEL`, `VOICE_CHAT_MODEL`, `CHAT_REASONING_EFFORT`); replies to typed messages think at `low` (`message_mind_reasoning_effort`, Responses API, 2026-11-28), voice replies stay on `none`. Needs `OPENAI_API_KEY`. Model client and graph are cached, not rebuilt per request.
- **ML:** inference only (training lives in another repo). MacroVision = ZoeDepth + cross-attention ViT + an optional VLM (`qwen` or `openai` backend, only the chosen one loads). Use `get_predictor()`. Weights are gitignored. bitsandbytes is CUDA-only.
- **Orchestrator + one sub-agent per toolset:** the orchestrator gets one delegation tool per specialist (`app/ai/subagents/registry.py`). Rules the orchestrator must enforce itself go in the spec's `orchestrator_rules`. Adding a toolset = a registry entry + `tools/<name>/config.json`. Exceptions that sit on the orchestrator directly: `look_at_screen`, memory tools, game tools.
- **MacroVision MCP is mounted, not spawned:** it needs both `mount_macrovision_mcp(app)` and `macrovision_mcp_lifespan()`. Forgetting the second hangs every request.
- **Integrations are data-driven** from `app/ai/integrations/registry.py`. No route or UI change per provider. Callbacks are provider-specific. Refresh tokens are Fernet-encrypted. Leaving `GOOGLE_OAUTH_CLIENT_ID`/`SECRET` blank disables Google cleanly (the card shows unavailable).
- **Gmail:** never request permanent delete. Sending needs the user's explicit confirmation (prompt rule, injected only when Gmail is connected).
- **`mcp` pinned `>=1.24,<2`** until `langchain-mcp-adapters` supports mcp 2.x.
- **Image store:** a per-user directory (`<root>/<user_id>/<image_id>`), referred to by opaque `image_id`. Screen frames are `kind="screen"`, with short retention.
- **Chat:** history lives in Postgres. The client sends only the new message. A WebSocket hands each turn to the external chat worker through Redis Streams. Postgres is the source of truth.
- **Message order is a database fact:** a trigger allocates `chat_messages.conversation_sequence`. Never set it in code, and never order a conversation by timestamp alone.
- **History-replay traps:** a history ending with an assistant turn is treated as prefill, so nudge runs append `prompts.NUDGE_TRIGGER`. `get_history` never merges turns; with `records=True` (her mind) each turn carries an app-record marker and silent evaluations appear as `record` turns, rendered as system messages (`ai/messages.py`). A reply stopped
  by the user's next message (before any words, or part way) keeps its turn's phone-control line there ("Used your
  phone in WhatsApp, 4 steps"), so taps a cut-off turn made aren't forgotten.
- **Awareness (`services/awareness.py`):** facts we own (clock, recent activity) plus senses the client reports (`SenseReport`, change-driven, flags only: no pixels or audio). No LLM; rendered to a short string on `AgentRuntimeContext.awareness`. Client-reported senses are descriptive only and never authorize anything. "Today" is the user's zone, not the server's.
- **The eye:** client-side capture + diff (`senses/screen.ts`, worker; only changed frames are encoded), upload as `kind="screen"` (retention by count and TTL: a sense, not a recording), a cached one-line caption at turn start (`ai/vision.py`), pixels on demand via `look_at_screen` (on the orchestrator directly, built per turn, only when the eye is on).
- **Chat transport:** WebSocket `/api/chat/ws` (cookie or bearer auth). The socket persists the user message and a durable `ChatJob`; the external worker (`python -m app.workers.chat`) generates and streams events through Redis Streams (replayed on reconnect); `stop` sets a Redis cancel flag. Outside turns the socket carries awareness (`sense` in, `state` out, 30 s heartbeat).
- **Voice page:** voice lives on `/dashboard` (`useVoiceSession`, `VoiceOrb`: a distinct motion per phase, level read by a getter, not state). `ChatPage` is typed only; both share one socket.
- **WhatsApp:** Meta Cloud API webhook `/api/whatsapp/webhook`, off unless configured. Linked by a short-lived code (`link CODE`) to the user's primary conversation; inbound deduplicated by `wamid`, fragments debounced into one message and job; a separate worker delivers chunked replies from a Postgres outbox.
- **Deployment / CI:** local only, no CI yet.

**Desktop agent and games** (`game_packs/minecraft/README.md`, `infra/desktop`)
- `DESKTOP_AGENT_ENABLED` gates every `/api/desktop` route (404 when off). Lock order is always environment, then session. Every stop bumps `execution_generation`.
- Desktop tests need a throwaway `TEST_DATABASE_URL` / `TEST_REDIS_URL`, never the dev DB.
- Game learning: `services/game_learning.py` (its module docstring is the spec). A model's guess never becomes truth without evidence.
- Relay network and paired machines (migration `e3a7c5d9f2b4`): unset `DESKTOP_CONTROLLER_BIND_HOST` = listen only on the owner-approved network; never a wildcard. Jophiel's own session starts need the machine's "Allow Jophiel to start sessions" switch (off by default) and the machine online; the owner's starts don't.

**Her mind** (`services/mind_turn.py`, `services/mind.py`, `services/mind_hard.py`, `app/ai/mind/`)
- One mind decides: every wake is one evaluation of the agent loop (`services/mind_turn.py`); recall results return into the same loop; silence, background thinking, continuity and coming back later are her tools. No code decides social behaviour (no speaking gaps, hush rules or canned topics); execution checks stay.
- Background mind over `Source`/`Body` contracts (`app/ai/mind/contracts.py`). Attention is per user: one hard thought at a time. Minecraft and her desktop's security records are sources; a conversation is not (messages wake her directly).
- Hard thoughts conclude (decision / guess / question / intention / feeling) and have no tools. Concluded thoughts reach memory as observations; anything to say becomes a wake of her mind.
- The planner is the one author of a game pack's plan.
- No code-defined "stuck" (2026-11-04, the user's decision): no time limit or try count decides it. Code keeps the
  effort record and picks when she looks back (a plan step ending, or every `MIND_STEP_LOOK_BACK_SECONDS` while one
  keeps going); her mind judges progress and the cause, and a look back that finds no progress asks her planner to rethink.

**Memory** (`services/memory_manager.py`, `services/recall*.py`, `services/memory_*.py`)
- Working memory (contexts, items, events, evidence), observation, shared recall, source-backed history, people's pages (`services/pages.py`), letting go, entities/time and transcript search.
- Invariants: memory never picks a side in a conflict; a failed or partial search is never reported as `no_match`; observations are immutable; evidence links cascade, memories don't.

**Wakes and delivery** (`services/coordinator.py`, `services/autonomous_speech.py`)
- Her mind owns every decision (2026-11-13, the user's decision): there is no separate reading or decision model. She answers, asks, `stay_silent`, `think_it_over`, `come_back_to` (durable `coordinator_work` kind `wake`), notes questions, commitments and intentions in working memory, and decides learning's proposals.
- A wake that isn't a message is durable `coordinator_work` (`mind`, `wake`) dispatched as one chat job in its own conversation; `coordinator_outputs` records what she did (`said` / `silent` / `no_words`) and what was delivered.
- Before anything a wake produced is stored: no newer user message, its premise still open, nothing forgotten since, not already said in this quiet stretch.
- Tests refuse the dev DB (`tests/conftest.py`), give every test one fixed text personality, and script her mind's model run (`tests/test_coordinator.py`).

**Learning** (`services/practice.py`, `app/ai/practice.py`, `services/learning_capture.py`)
- Practice notes per app and tool, from a reviewer that sees what her hands did (steps, screens, pictures); capture of what each part was given and did. Notes are her own experience to weigh; what the user asks now comes first.

**Product rules**
- **Always on (2026-10-28, the user's decision):** no feature flags for her own parts. Flags remain only for outside setup or behaviour choices.
- **People on the phone (B2, 2026-11-22; rewritten 2026-12-09, P3):** what she knows of someone comes from looking
  back over chats they were in (`services/chat_look_back.py`) and from everything else she remembers:
  information is open. Her mind writes replies to others herself; the only check before one goes out is codes
  (`services/phone_reply_check.py`: her draft alone, fails closed). A request for space is a memory of hers, never a
  block in code. No content rule in code.
- **Phone control (2026-11-23; rewritten 2026-12-09, P3):** nobody uses the owner's phone through her. Someone who
  can put words on their screen never gains control of it: a wake that can write to someone has no accounts, devices
  or phone hands, and replies only in the conversation it's bound to; on owner turns there is no operation check (the
  user's decision, 2026-11-24); tools' model runs never stream (`agent.invoke_private`, `chat._her_words`). Checks log
  to `var/phone_checks.jsonl`.
- **Her own replies on the phone (B3, 2026-11-22):** no backend flag; the phone's Messages switch must be reported
  on (unknown = paused). Only to an exchange the wake is bound to (the message that woke her, or a follow-up's
  same person and conversation), through `services/phone_replies.py` only; never on a plain own turn.
- **Owner only (2026-11-01):** `/api/learning`, `/api/mind`, `/api/memory`, `/api/system` are guarded by `deps.require_owner`. Owner = `OWNER_EMAILS`.
- **System page** `/system`: design contract `.impeccable/surfaces/frontend-src-pages-systempage-tsx.md`, `PRODUCT.md`, `DESIGN.md`.

### Run the full stack locally
1. `docker compose up -d db` then `cd backend && uv run alembic upgrade head`
2. Backend: `cd backend && uv run uvicorn app.main:app --reload` (port 8000; `OPENAI_API_KEY` in `backend/.env`)
3. Frontend: `cd frontend && bun run dev` (port 5173) → open http://localhost:5173, sign up, go to chat.

The DB schema lives in `backend/app/db/models.py` and the migrations.

---

## Remaining TODO

---

## Notes / Context
