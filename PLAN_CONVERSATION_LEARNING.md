# Learning to talk: plan

The goal (owner, 2026-11-29): she talks like a person, not an assistant, and who she is grows out of what
happened to her: how she was with strangers, with the owner, what landed and what didn't. Like her Clash
practice, but for conversation. Many sessions; this file carries the decisions between them.

## Decisions so far

- **No general knowledge (2026-11-29, "A").** What she learns about talking and about people comes only from her
  own conversations. Every note cites the messages it came from. The reviewer may use judgement to *see* a
  misstep, but never writes a rule about people ("people usually…"). Unlike game thing-notes' `basis general`.
- **State must move her, or it goes.** The old cognition system (appraisal, mood) was deleted because her state
  changed nothing she said. Every piece of state from here on gets a test that shows it changes her replies.
- **She's an AI who doesn't volunteer it** (2026-11-30). Honest when asked; no "I can't taste it myself" asides.
  Preset interests and preferences were removed from her profile (migration `a9c3e7f1b5d4`): what she likes, she
  forms from what she does.
- **Judge how she talked, never engagement.** How much the user replied is evidence of a misread, never a score.
  Optimising for replies makes a people-pleaser.
- **The reviewer never speaks.** When it doesn't understand something, it writes a question of hers; she decides
  whether and when to ask (her open questions; `hand_over` may wake her once while the user is quiet). The
  answer becomes evidence for the next review.
- **The user marks what's wrong, not what's right.** Hand-written "good replies" become templates; the eval checks
  for the tells (report shape, listing everything given, same opener) instead.

## What the experiments showed (2026-11-30)

Six tries to stop the report voice after a Clash attack ("We got **2 stars and 75%**… we're back at your village"):
a rewritten prompt, a separate talk step without the tool log, moments in her own words, a `note_moment` tool
(live: never used in 60 actions), her own past replies shown as a fact (she copied them), revising a draft. None
changed the shape on gpt-6-luna. Model comparison on the same input: Gemini 4 Neon, DeepSeek V4.1 Flash and Qwen3.8
Max Prime sounded like someone who'd just played; Kimi was as report-like as luna. Every model still went through
everything it was given. The owner judged "I tried! 75% and two stars—victory, but that Town Hall absolutely
refused to go down before time ran out >:( …" human enough: the target is narrower than "no result first".

## Phases

1. **Remove contradictions** (done 2026-11-30): base prompt, profile, dead feeds.
2. **Conversation reviewer** (this step, below).
3. **Eval**: scripted multi-turn conversations, a judge that looks for the marked tells, run before and after.
4. **Her day**: what she actually did (Clash, phone, conversations) as material when asked about herself.
5. **Talk step on another model** (optional): her words after play from a model that talks better, hands stay.
6. Later: recall picks the notes that fit the moment (once there are too many to show), her state with causes
   (built from reviews: how a conversation went, what stung), her self (opinions formed in conversation), the
   relationship as a narrative, initiative from all of that.

## The conversation reviewer (phase 2)

- **A stretch** is the messages of one conversation since its last review. Due when the conversation has been
  quiet `CONVERSATION_REVIEW_QUIET_SECONDS` (20 min), or sooner once it has `CONVERSATION_REVIEW_MAX_MESSAGES` (40)
  unreviewed messages. Existing conversations are marked reviewed by the migration (no backlog run).
- **It reads** (text only): the stretch with times and refs (m1…), a few messages before it, her record of each
  turn (silences and why, her tools in one line, never screens), her notes on how she talks and on the user,
  their earlier versions, her watch lines, recent review summaries.
- **It writes**: a summary, looking back (better or worse than before, advice going in circles), notes of two
  kinds (`talk`: her own habits with this person; `person`: what she's learned about them), at most three watch
  lines, and questions she'd like answered instead of guesses.
- **Rules**: every note and watch line cites message refs from this stretch (checked in code); a new note is
  `to_try`, `known` once a later stretch shows it again; the user's notes and pinned notes are never changed; a
  check model reads each new or rewritten note against a written policy (about her and this person, from what
  happened; no rules about people) and drops the ones that fail (fails closed).
- **Storage**: notes in `practice_notes` (surface `conversation`, place `conversation`, kinds `talk` / `person`),
  so the System page's Learning part lists and edits them; reviews in `conversation_reviews`; trace
  `var/conversation_reviews.jsonl`.
- **Questions** become thoughts of hers (`mind_thoughts`, trigger `look_back`, conclusion `question`) handed to
  memory like a hard thought's: `thought_memory` matches them against her open questions, the question tracker
  follows them, `hand_over` may bring one up while the user is quiet.
- **Where they come back**: her notes in the standing prompt (they change only after a review, so the prompt cache
  holds); her watch lines in each turn's moment. Never on a wake kept to someone else's phone conversation.
- **Risk to watch**: shown her own lines word for word, she copied them. Watch lines describe the pattern with a
  short quote, never whole replies.
