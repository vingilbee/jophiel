# Phase 10 — Her hands on the phone, apart from her mind and mouth

Draft, 2026-11-25. Nothing built yet.

## Why

Phase 9 put her hands inside a reply turn: she reads the screen, taps, reads again, all in one evaluation of her
mind. The turn is also her mouth, so:

- **Your words kill the hands.** Clash of Clans test, 2026-11-26 05:06–05:09 UTC: three attacks (6, 12 and 11 taps)
  each ended by your next utterance ("Dragon Duke is the…", talking at 05:07:59, a short "stop"). She never said a
  word; each new turn started the attack over from a fresh screen.
- **Letting your words through doesn't work either** (48279e7, reverted in 433485d): the turn heard you, but it
  couldn't answer, because the mouth is the same turn, busy tapping.
- **Workarounds pile up** around "the turn ended": the look-again wake (`phone_look.py`), cut-off steps read back
  (`note_step`), which turn owns the phone (`begin_turn`, `taken_over_after`, `PhoneControl.answered`).

## The shape

Two parts and one record between them. No planner.

| Part | What it is | Touches the screen | Talks to you |
|---|---|---|---|
| **Her mind / mouth** | Reply turns and wakes, as now | No | Yes |
| **Her hands** | One running job per user in a worker, its own model loop with the screen tools | Yes | No |
| **The job** | goal, your instructions (versioned), status, step log | — | — |

Her mind starts a job with a goal and instructions in her own words ("attack this base: Dragon Duke at a top corner,
ability right away; King, Queen and 3 Healers on the opposite side; then the Electro Dragons; Warden last, ability at
the Town Hall"). The hands work through it, looking after each step, until done, stuck, paused or stopped.

**Does her mind need to stay awake?** No. The hands are what keep running. Her mind sleeps between wakes, like any
other time, and wakes on:

1. **Your words**: a normal reply turn, which never cancels the hands. At most it cuts off what she's saying.
2. **The hands**: they finished, they're stuck or need something from you, they report something worth knowing
   (their call, not a code rule), or you tapped Stop on the banner. Each one is a durable `coordinator_work` wake
   (origin `hands:<job>:<event>`), and she decides whether to say anything.

No heartbeat and no code-defined "stuck": the hands judge progress, her mind judges what to do about it.

## How they stay in sync

- **One writer per field.** Her mind writes the goal, instructions and status (pause / resume / stop). The hands
  write the steps and their reports. Neither writes the other's part.
- **A version on the job.** Every change her mind makes bumps it. Before each action the hands check the version;
  if it moved, they read the new instructions (or stop, or pause) before acting. A pause or stop also ends an action
  that's waiting on the phone (the phase 7 channel already supports cancelling a wait).
- **Her mind always sees the job.** Every evaluation's moment carries a "Hands" section: goal, status, the
  instructions as they stand, the last few steps (what was done, the screen's first line), the hands' latest
  report. So "where did you put the Warden?" gets a true answer without touching the phone, and "stop" or "wait"
  is hers to judge (see below).
- **Stop words are hers to decide** (owner, 2026-11-25): no fixed check pauses the hands on a word. Your "wait"
  reaches her as a reply turn; she calls `pause_hands` or `stop_hands` if that's what you meant. The existing voice
  check (`_classify_hold` in `api/routes/chat.py`) still only decides whether her *speech* goes on; it never touches
  the hands. (Whether that speech check should go too is a separate decision.)
- **The banner's Stop is your hand, not words**: it pauses the job at once (as today's `taken_over`) and wakes her.

## Her mind's tools (reply turns and wakes, replacing the phone screen tools there)

- `use_phone(goal, instructions)`: start a job (or replace the running one, which ends it first).
- `tell_hands(instructions)`: change or add to the instructions of the running job.
- `pause_hands()` / `resume_hands()` / `stop_hands(reason)`.
- Reading the screen herself: see open question 1.

Starting a job follows the same say-so as phase 9: only on a turn your own words caused, never on a turn someone
else's words caused.

**What stays with her mind, unchanged** (these aren't screen control, nothing fights over them):

- Phase 8's one-shot `phone_action`s: opening an app, media controls and the like.
- Her replies from a notification's Reply button (`reply_notification`, `services/phone_replies.py`, B3), with all
  their checks. A turn a notification caused still gets no screen control at all.

Only acting on the screen (reading it to act, tapping, swiping, typing) moves to the hands.

**Speed.** The hand-off costs one extra model call (~1 s; tonight her turn took ~1.1 s from ready to its first
screen read). Won back by reading the screen in code the moment a job starts, so the hands' first model call already
has it and can tap; and she can say "on it" while the hands start, not after.

## Her hands (new)

- A worker thread in `python -m app.workers` (queue `hands`), one job per user, claimed with a fence like other jobs.
- Its own agent loop: the phase 9 screen tools (moved, not copied: `read_phone_screen`, `phone_tap`,
  `phone_tap_point(s)`, `phone_swipe`, `phone_pinch`, `phone_gesture`, …) plus `report(note)`, `need_her(question)`
  and `done(summary)`. Its prompt: the goal, the current instructions, the step log, the newest few pictures. It
  speaks to nobody.
- The phone's `turn` field carries the job id, so the phone's newer-turn rule keeps working unchanged: only the
  hands send actions.
- **Bounds** (execution checks, not judgement): a cap on actions per job and on a job's length (numbers to pick),
  and the phone's own refusals (locked, screen off, own app, Phone control off) end or pause the job with a wake.

## Records

- Postgres `hands_jobs` (goal, instructions with their versions, status, started/ended, outcome) and `hands_steps`
  (one line per action: what she did, the screen's first line; **never** screen content). Migration needed.
  This finally shows where she tapped after the fact.
- Screens stay as in phase 9: never stored; the short-term text memory stays in process memory.
- The chat keeps one line per job ("Used your phone in Clash of Clans, 31 steps").

## What gets deleted

- `services/phone_look.py` and its hooks in `ai/chat.py`, `ai/context.py`, `workers/chat.py`, `coordinator.py`.
- The read-back of cut-off turns (`note_step` / `steps` in `services/chat.py`): the job's step log replaces it.
- Reply-turn ownership of the phone: `begin_turn` per reply turn, `taken_over_after`, `PhoneControl.answered`,
  `MAX_ACTIONS_PER_TURN` on reply turns.
- The phone screen tools on her orchestrator (they move to the hands).

The net is about even or simpler, as long as the old in-turn path is removed, not kept next to the new one.

## Phone app

- Probably nothing for the basic loop: the job id goes in `turn`, the banner and Stop work as now.
- Banner: it hides 20 s after the last action; a long think by the hands would hide it mid-job. Either keep it up
  while a job runs (a `control_hold` ping) or accept the flicker.
- Settings later: a Hands row (the running job, Stop).

## Build order

1. Job record, migration, `hands` worker with the moved tools; her mind's `use_phone` / `stop_hands`; the "Hands"
   section in her moment. Old path removed in the same step.
2. `tell_hands`, pause / resume, version checks between steps, wakes from the hands.
3. Banner hold on the phone; the System page shows the job and its steps.
4. Desktop control onto the same shape (later, if it works on the phone).

## Open questions (with the defaults we'd go with)

1. **Can her mind read the screen herself** (to answer "what's on my screen?" without starting a job)?
   Default: from the hands' latest screen while a job runs; otherwise a read-only read that doesn't take control
   (a small phone change: reads don't count as a newer turn).
2. **The hands' model.** Default: the same as her mind's to start with; a faster one later if the loop is slow.
3. **Bounds.** Default: generous, about 300 actions or 15 minutes per job.
4. **The banner.** Default: kept up for the whole job.
