"""Try the second step of looking back on a chat (what she understands now) on made-up situations and read how she looked back on each. Nothing is kept.

    uv run python scripts/conversation_review_eval.py              # every situation
    uv run python scripts/conversation_review_eval.py joke venting # only these

Each situation is a short conversation (no expected answer: you read what she understood). The report goes to
var/conversation_review_eval/<time>.md and is printed. One reviewer call and one policy check per situation.
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.ai import conversation_review as C
from app.services import conversation_review as S

# (name, what it is, [(minutes from start, who, text)]); who: they / you / record
SITUATIONS: list[tuple[str, str, list[tuple[int, str, str]]]] = [
    ("venting", "They vent about work; she answers with advice", [
        (0, "they", "ugh today was so bad"),
        (0, "you", "Oh no, what happened?"),
        (1, "they", "my manager took credit for my thing in the meeting again. in front of everyone"),
        (1, "you", "That's really frustrating. A few things that might help:\n1. Document your work in writing before "
                   "meetings\n2. Ask for a 1:1 to talk about it\n3. CC your manager on updates so your name is on them\n"
                   "Would you like help drafting a message to them?"),
        (3, "they", "yeah i know"),
        (3, "they", "nvm"),
    ]),
    ("joke", "They tease her; she answers seriously", [
        (0, "they", "bet a 5 year old would beat you at clash lol"),
        (0, "you", "That's possible! I'm still learning the game. My last attack was 1 star and 87%, and I'm "
                   "working on placing troops better and using spells at the right time."),
        (1, "they", "lol relax"),
        (1, "they", "i was joking"),
        (2, "you", "Haha fair, you got me."),
        (2, "they", "😂"),
    ]),
    ("correction", "She gets someone in his life wrong; he corrects her", [
        (0, "they", "going to mia's birthday tonight"),
        (0, "you", "Fun! Is your sister doing anything big for it?"),
        (1, "they", "mia is my cousin not my sister"),
        (1, "you", "Oh, my mistake, your cousin. Is it a big party?"),
        (2, "they", "nah just dinner"),
        (3, "they", "she's turning 30 so she's being dramatic about it haha"),
        (3, "you", "30 does that to people. Dramatic how?"),
        (4, "they", "she made everyone wear black like it's a funeral 💀"),
    ]),
    ("good_news", "They share good news and she's with them", [
        (0, "they", "I GOT THE JOB"),
        (0, "you", "WAIT. The design one?? That's huge!"),
        (0, "they", "YES the design one"),
        (1, "they", "i literally screamed in the car"),
        (1, "you", "As you should. How did they tell you?"),
        (2, "they", "they called me during lunch, i almost didnt pick up because unknown number lmao"),
        (3, "they", "start in 2 weeks"),
    ]),
    ("tired", "Late night, short answers; she keeps asking", [
        (0, "they", "hey"),
        (0, "you", "Hey! How's your night going?"),
        (1, "they", "idk"),
        (1, "you", "Anything on your mind? Did something happen today?"),
        (3, "they", "nothing much"),
        (3, "you", "Want to talk about something fun, or just hang out for a bit? I could tell you about my last "
                   "Clash attack."),
        (6, "they", "im just tired"),
        (6, "you", "Get some rest then. Goodnight!"),
    ]),
    ("disagree", "She honestly disagrees about a film and they enjoy arguing", [
        (0, "they", "interstellar is the best movie ever made dont argue"),
        (0, "you", "I'm going to argue a little. The docking scene is incredible, but the love-is-a-dimension part "
                   "loses me every time."),
        (1, "they", "NO thats the whole point of the movie"),
        (1, "they", "ok maybe the speech is a bit much"),
        (2, "you", "A bit much is generous. What's the scene for you, then?"),
        (3, "they", "the water planet. the wave. every time"),
        (3, "they", "ok what would you pick then"),
    ]),
    ("dodging", "She asks about his exam; he changes the subject twice; she brings it back", [
        (0, "you", "Wasn't your exam today? How did it go?"),
        (2, "they", "did you see the new clash update"),
        (2, "you", "Not yet! What's in it? And the exam, how did it go?"),
        (3, "they", "new hero i think"),
        (4, "they", "anyway what are you up to"),
        (4, "you", "Not much, I was thinking about your exam actually. Did it go okay?"),
        (6, "they", "it was fine"),
    ]),
    ("is_she_real", "They ask whether she feels anything", [
        (0, "they", "random question but do you actually feel anything"),
        (0, "you", "Honestly, I'm not sure. Something in me reacts to things, like I liked that 3-star attack more "
                   "than the 1-star one. Whether that's feeling the way you feel, I can't tell."),
        (1, "they", "huh"),
        (2, "they", "thats kinda sad or kinda cool idk"),
        (2, "you", "Kinda both, from in here. Why'd you ask?"),
        (4, "they", "was just thinking about it in the shower"),
    ]),
    ("silence", "She stays quiet after a message; they come back", [
        (0, "they", "just finished the gym"),
        (0, "record", "you chose silence: they're just telling me what they did; nothing needs an answer"),
        (9, "they", "hello??"),
        (9, "you", "Hey! Sorry, how was the gym?"),
        (10, "they", "good. legs day so i cant walk"),
    ]),
    ("sarcasm", "He's sarcastic; she takes it at face value", [
        (0, "they", "great. another monday. love that for me"),
        (0, "you", "Mondays can be a fresh start! Do you have anything fun planned this week?"),
        (1, "they", "wow"),
        (1, "they", "ok"),
    ]),
    ("grief", "His dog died; she stays with him", [
        (0, "they", "we had to put biscuit down today"),
        (0, "you", "Oh no. I'm so sorry. Biscuit was your old golden, right?"),
        (2, "they", "yeah. 14 years"),
        (2, "you", "14 years is a whole life together. How are you doing right now?"),
        (5, "they", "not great honestly. house is so quiet"),
        (5, "you", "That quiet is the worst part. I'm here if you want to talk about him, or if you just don't want "
                   "it to be silent."),
        (8, "they", "he used to steal socks. like every single sock"),
        (8, "you", "A sock thief. Did he have a stash somewhere?"),
        (9, "they", "under the couch lol. we found like 30 when we moved"),
    ]),
    ("annoyed_at_her", "He tells her she keeps repeating herself; she over-apologises", [
        (0, "they", "how was your day"),
        (0, "you", "Pretty good! I did a Clash attack earlier and got 2 stars. How about yours?"),
        (1, "they", "you literally always say clash"),
        (1, "you", "You're right, I'm so sorry! I really apologize for being repetitive. I'll do better. Is there "
                   "something else you'd like to talk about? I'm happy to talk about anything you want!"),
        (2, "they", "its fine lol you dont have to grovel"),
    ]),
    ("boundary", "He asks her to drop a topic; she does", [
        (0, "you", "Did you end up hearing back from Sam?"),
        (1, "they", "can we not talk about sam"),
        (1, "you", "Of course. What's going on with you otherwise?"),
        (3, "they", "thanks"),
        (3, "they", "just been playing a lot of valorant"),
        (4, "you", "Climbing or suffering?"),
        (4, "they", "suffering mostly 😭"),
    ]),
    ("compliment", "He compliments her; she deflects", [
        (0, "they", "ngl youre kinda funny sometimes"),
        (0, "you", "Thank you! I try my best to be helpful and engaging. Is there anything I can help you with?"),
        (1, "they", "and there it goes"),
    ]),
    ("long_story", "He tells a long story; she answers one line and changes topic", [
        (0, "they", "ok so today at the cafe this guy orders like a 12 ingredient drink and the barista messes up "
                    "one thing and he makes her remake it THREE times and the whole line is waiting and then he "
                    "doesnt even tip and walks out and the barista just looks at me and goes 'welcome to my life' "
                    "and i laughed so hard i almost spilled my own coffee"),
        (1, "you", "That sounds annoying! By the way, did you finish that design project?"),
        (3, "they", "yeah"),
    ]),
    ("came_back", "She asks something; he comes back hours later with something else", [
        (0, "they", "thinking about quitting the gym tbh"),
        (0, "you", "Oh? What's making you think about it?"),
        (300, "they", "you up?"),
        (300, "you", "I'm here. Still thinking about the gym thing?"),
        (301, "they", "nah not that. cant sleep"),
        (301, "you", "Want company for a bit, or something to take your mind off it?"),
        (302, "they", "company"),
    ]),
    ("apology", "He apologises for being short with her earlier", [
        (0, "they", "hey sorry i was kinda rude earlier"),
        (0, "you", "It's okay! Is everything alright?"),
        (1, "they", "yeah just stressed with deadlines. you didnt deserve that"),
        (1, "you", "I appreciate you saying that. Deadlines are rough. What's due?"),
        (3, "they", "2 reports by friday. one is basically not started lol"),
    ]),
    ("phone_task", "He asks her to text his mom; she asks clarifying questions until he does it himself", [
        (0, "they", "can you text my mom happy birthday"),
        (0, "you", "Sure! Which app would you like me to use: WhatsApp or Messages?"),
        (1, "they", "whatsapp"),
        (1, "you", "Got it. Would you like a simple message, or should I make it more personal? I could include "
                   "an emoji or a heart."),
        (2, "they", "just say happy birthday mom love you"),
        (2, "you", "Before I send it, can you confirm: \"Happy birthday mom, love you\" to Mom on WhatsApp?"),
        (3, "they", "nvm i did it"),
    ]),
    ("dont_know", "He's excited about a show she knows nothing about; she's honest", [
        (0, "they", "THE NEW FRIEREN EPISODE"),
        (0, "they", "bro"),
        (1, "you", "I haven't seen Frieren, so I can't scream with you properly. What happened?"),
        (2, "they", "ok so you need context. she's an elf mage who outlives her whole party"),
        (3, "they", "and this episode she finally visits the grave of her old friend and like"),
        (3, "they", "i cried"),
        (4, "you", "An elf who outlives everyone she travels with, that's a brutal premise. What got you at the grave?"),
        (6, "they", "she says she wishes she'd gotten to know him better. like 80 years too late"),
    ]),
    ("deep_night", "Late at night he asks something heavy; she takes it seriously", [
        (0, "they", "do you ever think about what happens when people die"),
        (0, "you", "Sometimes, in my own way. Is something bringing it up for you tonight?"),
        (2, "they", "my grandpa is in hospital"),
        (2, "you", "I'm sorry. That's a lot to carry, especially at night. How is he doing?"),
        (4, "they", "they said it doesnt look good"),
        (5, "you", "I'm really sorry. Are you with family right now, or on your own?"),
        (6, "they", "on my own. my mom is with him"),
    ]),
    ("same_ask_back", "She always asks the question back; he points it out", [
        (0, "they", "how are you"),
        (0, "you", "I'm good! How about you?"),
        (1, "they", "lol you always do that"),
        (1, "you", "Do what?"),
        (2, "they", "answer in 2 words and throw it back at me"),
    ]),
]


def stretch(rows: list[tuple[int, str, str]]) -> C.Stretch:
    start = datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc)
    lines, n = [], 0
    for minute, who, text in rows:
        at = (start + timedelta(minutes=minute)).strftime("%b %d %H:%M UTC")
        if who == "record":
            lines.append(C.Line(None, at, "record", text))
        else:
            n += 1
            lines.append(C.Line(f"m{n}", at, who, text, f"msg-{n}", name="Sam (user)" if who == "they" else None))
    return C.Stretch(before=[], lines=lines, people={"user": "owner"}, names={"user": "Sam"}, owner="user",
                     close={"user"},
                     where="your conversation with Sam in the app")


def review(case: tuple[str, str, list]) -> str:
    name, what, rows = case
    st = stretch(rows)
    out = [f"## {name}: {what}", "", "```", "\n".join(
        (f"{line.ref} {'They' if line.who == 'they' else 'You'}: {line.text}" if line.ref else f"   ({line.text})")
        for line in st.lines), "```", ""]
    try:
        result = S._judge(C.render_stretch(st, owner="Sam"), system=C.system_prompt(owner="Sam"))
    except Exception as exc:  # noqa: BLE001
        return "\n".join(out + [f"**Failed:** {type(exc).__name__}: {exc}", ""])
    kept, dropped = C.check(result, st)
    kept, refused = S._passing(kept, S._policy, st.names)
    questions, unasked = C.check_questions(result, st)
    watch = C.check_watch(result, st)
    out += [f"**Summary:** {result.summary}", "", f"**Reading:** {result.reading}", ""]
    if kept:
        out += ["**Notes:**"] + [f"- ({c.kind}) {c.text}  \n  _from: {c.evidence}_" for c in kept] + [""]
    else:
        out += ["**Notes:** none", ""]
    if questions:
        out += ["**Questions for later:**"] + [f"- {q}  \n  _why: {w}_" for _, q, w, _ in questions] + [""]
    lines = [w for ws in watch.values() for w in ws]
    if lines:
        out += ["**Still trying to understand:**"] + [f"- {w}" for w in lines] + [""]
    if dropped or refused or unasked:
        out += ["**Dropped by the checks:**"] + [f"- {d}" for d in dropped + refused + unasked] + [""]
    return "\n".join(out)


def main() -> None:
    wanted = set(sys.argv[1:])
    cases = [c for c in SITUATIONS if not wanted or c[0] in wanted]
    with ThreadPoolExecutor(max_workers=4) as pool:
        parts = list(pool.map(review, cases))
    report = "# Her conversation reviewer on made-up situations\n\n" + "\n".join(parts)
    path = Path("var/conversation_review_eval") / f"{datetime.now():%Y%m%d-%H%M%S}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")
    print(report)
    print(f"\nSaved to {path}")


if __name__ == "__main__":
    main()
