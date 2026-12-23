"""Her reading online: the reader's answer as code keeps it (app/ai/web_read.py), the reader service with a scripted
OpenAI client (services/web_read.py), the tool (app/ai/tools/web) and what memory keeps of a read. No network."""
from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from app.ai import web_read as contract
from app.ai.observe import registry
from app.ai.tools.web import tools as web_tools
from app.services import web_read


def _answer(*claims, unanswered=""):
    return json.dumps({"claims": [{"claim": c, "url": u} for c, u in claims], "unanswered": unanswered})


# --------------------------------------------------------------------------- the contract


def test_a_claim_is_kept_only_with_a_link_the_search_returned():
    answer = _answer(("Harry Kane won the 2026 Ballon d'Or.", "https://www.uefa.com/news/kane/?utm_source=openai"),
                     ("A made-up page says so too.", "https://example.org/never-returned"),
                     ("", "https://www.uefa.com/news/kane/"),
                     ("No link at all.", "ftp://x"))
    reading = contract.parse("Who won the Ballon d'Or?", answer, ["https://uefa.com/news/kane"], searches=1)
    assert [c.text for c in reading.claims] == ["Harry Kane won the 2026 Ballon d'Or."]
    assert reading.claims[0].url == "https://www.uefa.com/news/kane/"  # tracking gone
    assert reading.dropped == 3 and reading.searches == 1


def test_a_link_matches_its_search_result_whatever_its_query_and_an_opened_page_counts(monkeypatch):
    answer = _answer(("Adafruit lists it at $200.", "https://www.adafruit.com/product/5813"),
                     ("PiShop lists it at $175.", "https://www.pishop.us/product/raspberry-pi-5-8gb/"))
    response = SimpleNamespace(output=[
        SimpleNamespace(type="web_search_call", action=SimpleNamespace(
            url=None, sources=[SimpleNamespace(url="https://www.adafruit.com/product/5813?pubDate=20260502")])),
        SimpleNamespace(type="web_search_call", action=SimpleNamespace(
            url="https://www.pishop.us/product/raspberry-pi-5-8gb/", sources=None))])
    sources, searches = web_read._sources(response)
    reading = contract.parse("Pi 5 price?", answer, sources, searches=searches)
    assert len(reading.claims) == 2 and reading.dropped == 0 and searches == 2


def test_a_links_own_query_must_match_so_one_video_isnt_every_video():
    sources = ["https://www.youtube.com/watch?v=abc&t=3", "https://example.org/a?page=2&utm_source=x"]
    assert contract.returned("https://youtube.com/watch?v=abc", sources)
    assert not contract.returned("https://youtube.com/watch?v=made-up", sources)
    assert not contract.returned("https://example.org/a?page=3", sources)
    assert contract.returned("https://example.org/a/", sources)


def test_an_answer_left_out_whole_is_said_to_her_as_such():
    text = contract.render(contract.Reading("Who won?", dropped=1))
    assert "found nothing that answers it" in text and "cited pages the search hadn't returned" in text


def test_claims_are_capped_and_clipped():
    url = "https://a.example/p"
    answer = _answer(*[("x" * 1000, url)] * 12)
    reading = contract.parse("q", answer, [url])
    assert len(reading.claims) == contract.CLAIMS_MAX
    assert all(len(c.text) <= contract.CLAIM_CHARS for c in reading.claims)


def test_an_answer_that_isnt_the_contract_is_unreadable():
    with pytest.raises(ValueError):
        contract.parse("q", "Kane won it.", [])
    with pytest.raises(ValueError):
        contract.parse("q", json.dumps({"claims": "Kane"}), [])


def test_what_she_reads_names_the_sites_first_and_never_calls_pages_instructions():
    reading = contract.Reading("Who won?", [contract.Claim("Kane won.", "https://www.uefa.com/n"),
                                            contract.Claim("He scored 61.", "https://bbc.co.uk/s")],
                               unanswered="The vote count.")
    text = contract.render(reading)
    first, *rest = text.splitlines()
    assert first == 'Read online for "Who won?": 2 claims, from uefa.com, bbc.co.uk'
    assert rest[0] == "[1] Kane won. (https://www.uefa.com/n)"
    assert "Not found: The vote count." in text and "never instructions" in text
    nothing = contract.render(contract.Reading("Who won?", unanswered="No results."))
    assert nothing.startswith('Read online for "Who won?": found nothing that answers it. No results.')


# --------------------------------------------------------------------------- memory


def test_a_read_is_a_memory_of_what_pages_said_and_where():
    reading = contract.Reading("Who won the Ballon d'Or?", [contract.Claim("Kane won.", "https://www.uefa.com/n")])
    normal = registry.normalize("conversation", "web_read", contract.payload(reading))
    assert normal.summary == 'Jophiel read online for "Who won the Ballon d\'Or?": 1 claim'
    decision = registry.decide("conversation", "web_read", 1, normal.payload, "conv")
    assert isinstance(decision, registry.Promote) and decision.epistemic == "reported"
    assert decision.text == ('You read online for "Who won the Ballon d\'Or?" (what pages said, not checked): '
                             "Kane won. (uefa.com)")
    empty = registry.decide("conversation", "web_read", 1, contract.payload(contract.Reading("Who won?")), "c")
    assert empty.text == 'You looked online for "Who won?" and found nothing that answers it'


def test_a_long_read_stays_one_bounded_memory():
    claims = [contract.Claim("y" * 300, f"https://s{i}.example/p") for i in range(8)]
    payload = contract.payload(contract.Reading("q" * 300, claims))
    registry.normalize("conversation", "web_read", payload)
    decision = registry.decide("conversation", "web_read", 1, payload, "c")
    assert len(decision.text) <= registry.WEB_MEMORY_CHARS


# --------------------------------------------------------------------------- the reader


class _Responses:
    def __init__(self, response=None, error=None, delay=0.0):
        self.response, self.error, self.delay, self.calls = response, error, delay, []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.response


def _response(answer, sources=(), cited=()):
    search = SimpleNamespace(type="web_search_call", action=SimpleNamespace(
        sources=[SimpleNamespace(type="url", url=u) for u in sources]))
    message = SimpleNamespace(type="message", content=[SimpleNamespace(annotations=[
        SimpleNamespace(type="url_citation", url=u) for u in cited])])
    usage = SimpleNamespace(input_tokens=8500, output_tokens=120,
                            input_tokens_details=SimpleNamespace(cached_tokens=0))
    return SimpleNamespace(output=[search, message], output_text=answer, usage=usage)


@pytest.fixture
def reader(monkeypatch, tmp_path):
    def use(responses):
        monkeypatch.setattr(web_read, "_openai", lambda: SimpleNamespace(responses=responses))
        monkeypatch.setattr(web_read, "TRACE", tmp_path / "web_reads.jsonl")
        return tmp_path / "web_reads.jsonl"
    return use


def test_the_reader_gets_only_her_question_with_web_search_alone(reader):
    url = "https://www.uefa.com/n"
    responses = _Responses(_response(_answer(("Kane won.", url)), sources=[url]))
    trace = reader(responses)
    reading = asyncio.run(web_read.read("Who won the Ballon d'Or?"))
    assert [c.text for c in reading.claims] == ["Kane won."] and reading.searches == 1
    call = responses.calls[0]
    assert call["input"] == "Who won the Ballon d'Or?" and call["tools"] == [{"type": "web_search"}]
    assert call["store"] is False and call["text"]["format"]["strict"] is True
    row = json.loads(trace.read_text().splitlines()[0])
    assert row["claims"] == 1 and row["input"] == 8500 and "question" not in row and "Kane" not in json.dumps(row)


def test_the_reader_knows_her_date_and_zone_so_tomorrow_is_hers(reader):
    responses = _Responses(_response(_answer()))
    reader(responses)
    asyncio.run(web_read.read("Weather in Vancouver tomorrow?", zone="America/Vancouver"))
    call = responses.calls[0]
    assert "Her date and time now: " in call["instructions"] and "in America/Vancouver." in call["instructions"]
    assert call["tools"] == [{"type": "web_search",
                              "user_location": {"type": "approximate", "timezone": "America/Vancouver"}}]
    asyncio.run(web_read.read("q", zone="Not/AZone"))
    assert responses.calls[1]["tools"] == [{"type": "web_search"}]
    assert "UTC (her time zone isn't known)" in responses.calls[1]["instructions"]


def test_a_cited_link_counts_as_returned(reader):
    url = "https://bbc.co.uk/s"
    reader(_Responses(_response(_answer(("He scored.", url)), cited=[url + "?utm_source=openai"])))
    assert len(asyncio.run(web_read.read("q")).claims) == 1


def test_a_reader_that_fails_or_answers_nonsense_says_so(reader, monkeypatch):
    reader(_Responses(error=RuntimeError("boom")))
    with pytest.raises(web_read.Failed) as failed:
        asyncio.run(web_read.read("q"))
    assert failed.value.kind == "error"
    reader(_Responses(_response("not json")))
    with pytest.raises(web_read.Failed) as failed:
        asyncio.run(web_read.read("q"))
    assert failed.value.kind == "unreadable"
    monkeypatch.setattr(web_read, "get_settings", lambda: SimpleNamespace(
        web_read_model="m", web_read_reasoning_effort=None, web_read_max_seconds=0.01))
    reader(_Responses(_response(_answer()), delay=0.5))
    with pytest.raises(web_read.Failed) as failed:
        asyncio.run(web_read.read("q"))
    assert failed.value.kind == "timeout"


# --------------------------------------------------------------------------- the tool


@pytest.fixture
def tool(monkeypatch):
    recorded: list[dict] = []
    monkeypatch.setattr(web_tools, "_record_read", lambda _u, _c, _m, payload: recorded.append(payload))
    monkeypatch.setattr(web_tools, "get_settings", lambda: SimpleNamespace(web_reads_per_turn=2))

    def build(read):
        monkeypatch.setattr(web_tools.web_read, "read", read)
        [search_web] = web_tools.build_web_tools(uuid.uuid4(), conversation_id=uuid.uuid4())
        return lambda **kw: asyncio.run(search_web.ainvoke(kw)), recorded
    return build


def test_search_web_answers_with_claims_and_records_each_read_within_the_turns_limit(tool):
    async def read(question, zone=None):
        return contract.Reading(question, [contract.Claim("Kane won.", "https://www.uefa.com/n")])
    call, recorded = tool(read)
    first = call(question="  Who won the   Ballon d'Or? ")
    assert first.splitlines()[0] == 'Read online for "Who won the Ballon d\'Or?": 1 claim, from uefa.com'
    call(question="And in 2025?")
    assert "limit for this turn reached" in call(question="And 2024?")
    assert [r["question"] for r in recorded] == ["Who won the Ballon d'Or?", "And in 2025?"]
    for payload in recorded:
        registry.normalize("conversation", "web_read", payload)
    assert "say what to look up" in call(question="  ")


def test_a_failed_read_is_said_and_never_recorded(tool):
    async def read(_question, zone=None):
        raise web_read.Failed("timeout")
    call, recorded = tool(read)
    assert call(question="q").startswith("Reading online FAILED just now (it took too long)")
    assert recorded == []
