from app.services.tts import clause_chunker


def test_clause_chunker_emits_punctuation_early():
    feed, flush = clause_chunker()
    assert list(feed("This is a complete first sentence. More")) == [
        "This is a complete first sentence."
    ]
    assert list(flush()) == ["More"]


def test_clause_chunker_bounds_unpunctuated_first_audio():
    feed, _ = clause_chunker(max_chars=30)
    chunks = list(feed("This opening sentence keeps going without any punctuation at all"))
    assert chunks[0] == "This opening sentence keeps"
    assert all(len(chunk) <= 30 for chunk in chunks)


def test_clause_chunker_lengthens_clauses_after_the_first():
    feed, flush = clause_chunker()
    text = "Oh nice, you found a cave, that looks pretty deep. Want me to grab some torches first?"
    chunks = [*feed(text), *flush()]
    assert chunks == [
        "Oh nice, you found a cave,",
        "that looks pretty deep. Want me to grab some torches first?",
    ]


def _pieces(text, size=3):
    from app.services.tts import sentence_chunker
    feed, flush = sentence_chunker()
    out = []
    for i in range(0, len(text), size):
        out += feed(text[i:i + size])
    return [*out, *flush()]


def test_sentences_are_never_cut_at_a_comma():
    text = "Wait, really, you did that all by yourself? Okay, I'm actually impressed, and a little jealous. Tell me more, please!"
    assert _pieces(text) == ["Wait, really, you did that all by yourself?",
                             "Okay, I'm actually impressed, and a little jealous. Tell me more, please!"]


def test_a_full_stop_inside_a_sentence_is_not_its_end():
    for text in ("I was thinking... maybe we could go tomorrow", "It costs about 3.50 at the shop",
                 "You should ask Dr. Smith about it", "They open at 9 a.m. Monday"):
        assert _pieces(text) == [text]
        assert _pieces(text, 1) == [text]


def test_a_very_long_sentence_is_cut_at_a_comma_and_nothing_is_lost():
    text = ("and then we walked along the river, " * 12).strip()
    pieces = _pieces(text)
    assert len(pieces) > 1 and all(p.endswith(",") for p in pieces) and " ".join(pieces) == text
    endless = "a" * 500
    assert "".join(_pieces(endless)) == endless
