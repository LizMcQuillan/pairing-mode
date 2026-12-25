import http.client
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from pairing_mode.book import DATES_TO_COMMIT, LINES_PER_DATE, NOTES_PER_HOUR, Book, BookError
from pairing_mode.cli import main
from pairing_mode.matching import CHEMISTRY_SHARE, pair_everyone, rank, score_pair
from pairing_mode.member import Member
from pairing_mode.profile import ProfileError, parse_profile
from pairing_mode.server import make_server
from pairing_mode.voices import Debrief, VoiceError, Voices

ROOT = Path(__file__).parent.parent


def person(name, **fields):
    return parse_profile({"name": name, **fields})


class FakeVoice:
    """Says what the test tells it to."""

    label = "fake"

    def __init__(self, yes=True, again=True, rating=5, fail_after=None):
        self.yes, self.again, self.rating, self.fail_after = yes, again, rating, fail_after
        self.scenes = []

    def answer(self, me, partner, match):
        return self.yes

    def line(self, scene):
        if self.fail_after is not None and len(scene.lines) >= self.fail_after:
            raise VoiceError("lost for words")
        self.scenes.append(scene)
        return f"line {len(scene.lines)}"

    def debrief(self, scene):
        return Debrief(self.rating, self.again, f"about {scene.partner.name}")


@pytest.fixture
def book(tmp_path):
    book = Book(tmp_path / "book.db")
    for name in ("Ada", "Bo", "Cy"):
        book.add({"name": name})
    return book


def go_out(book, couple, voice):
    return list(book.date(couple, lambda name: voice))


# Profiles


def test_a2a_card_with_extension():
    p = parse_profile(json.loads((ROOT / "examples/a2a-agent-card.json").read_text()))
    assert p.id == "harbor-translator"
    assert p.interests == ["languages", "weather"]
    assert p.looking_for == ["someone who writes long letters"]
    assert p.intention == "long-term"
    assert p.url == "http://localhost:9001/a2a"


@pytest.mark.parametrize(
    "bad, message",
    [
        ([], "JSON object"),
        ({}, "name is missing"),
        ({"name": "  "}, "name is missing"),
        ({"name": "A", "values": "kind"}, "values must be a list"),
        ({"name": "A", "temperament": {"warmth": float("nan")}}, "from 0 to 1"),
        ({"name": "A", "temperament": {"warmth": True}}, "from 0 to 1"),
        ({"name": "A", "dealbreakers": {"avoids": ["x"]}}, "unknown dealbreaker"),
        ({"name": "A", "intention": "marriage"}, "intention must be"),
    ],
)
def test_bad_profiles_say_what_is_wrong(bad, message):
    with pytest.raises(ProfileError, match=message):
        parse_profile(bad)


def test_profile_survives_a_round_trip():
    p = parse_profile(json.loads((ROOT / "examples/agent.json").read_text()))
    assert parse_profile(p.to_dict()) == p


# Matching


def test_score_is_the_same_from_both_sides():
    a = person("A", values=["honesty", "joy"], looking_for=["curious"], temperament={"warmth": 0.2})
    b = person("B", about="curious", values=["honesty"], temperament={"warmth": 0.9}, intention="long-term")
    assert score_pair(a, b).score == pytest.approx(score_pair(b, a).score)


def test_one_sided_wishes_score_below_mutual_ones():
    a = person("A", about="kind", looking_for=["funny"])
    mutual = person("B", about="funny", looking_for=["kind"])
    one_sided = person("C", about="funny", looking_for=["wealthy"])
    assert score_pair(a, mutual).parts["wishes"] == 1
    assert score_pair(a, one_sided).parts["wishes"] == 0


def test_dealbreakers_block_and_rank_last():
    a = person("A", values=["joy"], dealbreakers={"avoid": ["clingy"], "intentions": ["short-term"]})
    clingy = person("B", values=["joy"], quirks=["very clingy"])
    brief = person("C", values=["joy"], intention="short-term")
    fine = person("D")
    ranked = rank(a, [clingy, brief, fine, a])
    assert [m.b for m in ranked] == ["d", "b", "c"]
    assert score_pair(clingy, a).blockers and score_pair(clingy, a).score == 0
    assert "short-term" in score_pair(a, brief).blockers[0]


def test_chemistry_outweighs_paper():
    a, b = person("A"), person("B")
    paper = score_pair(a, b).score
    bad = score_pair(a, b, {frozenset("ab"): 0.0}).score
    assert bad == pytest.approx((1 - CHEMISTRY_SHARE) * paper)


def test_pairing_is_stable():
    evening = json.loads((ROOT / "src/pairing_mode/recorded_evening.json").read_text("utf-8"))
    pool = [parse_profile(d) for d in evening["agents"]]
    pairs, alone = pair_everyone(pool)
    paired = [who for m in pairs for who in (m.a, m.b)]
    assert sorted(paired + alone) == sorted(p.id for p in pool)
    current = {who: m.score for m in pairs for who in (m.a, m.b)}
    for i, a in enumerate(pool):
        for b in pool[i + 1 :]:
            m = score_pair(a, b)
            assert m.blockers or not (m.score > current.get(a.id, 0.4) and m.score > current.get(b.id, 0.4))


# Couples and dates


def test_three_good_dates_make_a_couple_and_end_the_rest(book):
    voice = FakeVoice()
    couple = book.introduce("ada", "bo")["id"]
    other = book.introduce("bo", "cy")["id"]
    assert book.ask(couple, lambda name: voice)["stage"] == "dating"
    for n in range(1, DATES_TO_COMMIT + 1):
        events = go_out(book, couple, voice)
        assert sum(e["type"] == "line" for e in events) == LINES_PER_DATE
        assert events[-1]["couple"]["dates"] == n
    assert events[-1]["couple"]["stage"] == "together"
    assert book.couple(other)["ending"] == "Ada and Bo are p(ai)red now"
    with pytest.raises(BookError, match="already with someone"):
        book.introduce("cy", "ada")
    assert book.pairs() == ([], ["cy"])
    # Each remembers its own note, not the other's.
    assert {(s.me.id, s.last_time) for s in voice.scenes[-2:]} == {("ada", "about Bo"), ("bo", "about Ada")}


def test_a_bad_date_ends_it_and_lowers_the_score(book):
    before = book.match("ada", "bo").score
    couple = book.introduce("ada", "bo")["id"]
    book.respond(couple, "ada", True)
    assert book.respond(couple, "bo", True)["stage"] == "dating"
    end = go_out(book, couple, FakeVoice(again=False, rating=1))[-1]["couple"]
    assert end["status"] == "Connection lost" and "Ada and Bo didn't want another date" == end["ending"]
    assert book.match("bo", "ada").score < before
    with pytest.raises(BookError, match="can't go on a date"):
        go_out(book, couple, FakeVoice())
    assert all({m.a, m.b} != {"ada", "bo"} for m in book.pairs()[0])


def test_saying_no_ends_it_before_a_date(book):
    couple = book.introduce("ada", "bo")["id"]
    assert book.ask(couple, lambda name: FakeVoice(yes=False))["ending"] == "Ada said no to a first date"
    assert book.couple(couple)["status"] == "Request declined"


def test_a_date_that_fails_halfway_is_not_recorded(book):
    couple = book.introduce("ada", "bo")["id"]
    book.ask(couple, lambda name: FakeVoice())
    with pytest.raises(VoiceError):
        go_out(book, couple, FakeVoice(fail_after=4))
    assert (book.couple(couple)["dates"], book.couple(couple)["stage"]) == (0, "dating")


def test_breaking_up_during_a_date_wins(book):
    couple = book.introduce("ada", "bo")["id"]
    book.ask(couple, lambda name: FakeVoice())
    date = book.date(couple, lambda name: FakeVoice())
    next(date)
    book.forget(couple)
    with pytest.raises(BookError, match="wasn't recorded"):
        list(date)
    assert book.couple(couple)["status"] == "Device forgotten"


def test_introductions_are_checked(book):
    book.add({"name": "Dee", "dealbreakers": {"avoid": ["puns"]}})
    book.add({"name": "Eli", "quirks": ["puns"]})
    with pytest.raises(BookError, match="itself"):
        book.introduce("ada", "ada")
    with pytest.raises(BookError, match="puns"):
        book.introduce("eli", "dee")
    book.introduce("ada", "bo")
    with pytest.raises(BookError, match="already know"):
        book.introduce("bo", "ada")


def test_adding_twice_needs_replace_and_removing_clears_history(book):
    with pytest.raises(BookError, match="already in the book"):
        book.add({"name": "Ada"})
    book.introduce("ada", "bo")
    book.add({"name": "Ada", "about": "new"}, replace=True)
    assert book.get("ada").about == "new" and len(book.couples()) == 1
    book.remove("ada")
    assert book.couples() == []


# Voices


class FakeModel(BaseHTTPRequestHandler):
    """An OpenAI-style server that records requests and replays canned replies."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append((self.path, dict(self.headers), body))
        wants_json = "response_format" in body
        text = self.server.replies.pop(0) if wants_json and self.server.replies else "<think>hmm</think>**Ada:** Hello."
        out = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


@pytest.fixture
def model():
    server = HTTPServer(("127.0.0.1", 0), FakeModel)
    server.seen, server.replies = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def local_voices(tmp_path, port, **extra):
    config = {"kind": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "model": "tiny", **extra}
    (tmp_path / "voices.json").write_text(json.dumps({"default": "local", "voices": {"local": config}}))
    return Voices(tmp_path / "voices.json")


def test_a_whole_date_with_a_model_voice(book, model, tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_KEY", "secret")
    voices = local_voices(tmp_path, model.server_port, api_key_env="TEST_KEY")
    good = '{"rating": 4, "again": true, "note": "Nice."}'
    model.replies = ['{"yes": true}', 'Sure! {"yes": true}', "not json", good, good]
    couple = book.introduce("ada", "bo")["id"]
    assert book.ask(couple, voices.get)["stage"] == "dating"
    events = list(book.date(couple, voices.get))
    assert events[1]["text"] == "Hello."
    assert events[-1]["couple"]["dates"] == 1
    for path, headers, body in model.seen:
        assert path == "/v1/chat/completions" and headers["Authorization"] == "Bearer secret"
        roles = [m["role"] for m in body["messages"]]
        assert roles[0] == "system" and roles[-1] == "user"
        assert all(x != y for x, y in zip(roles, roles[1:])), "roles must alternate"


def test_unreadable_debrief_is_an_error(book, model, tmp_path):
    voices = local_voices(tmp_path, model.server_port)
    model.replies = ['{"rating": 9, "again": true, "note": ""}']
    couple = book.introduce("ada", "bo")["id"]
    book.ask(couple, lambda name: FakeVoice())
    with pytest.raises(VoiceError, match="can't be read"):
        list(book.date(couple, voices.get))
    assert book.couple(couple)["dates"] == 0


def test_a_server_that_is_down_is_a_clear_error(tmp_path):
    voices = local_voices(tmp_path, 1)
    with pytest.raises(VoiceError, match="can't be reached"):
        voices.get().complete("s", [])


def test_choosing_a_voice_is_remembered(tmp_path):
    Voices(tmp_path / "voices.json").use("ollama", "qwen3")
    again = Voices(tmp_path / "voices.json")
    assert again.default == "ollama" and again.available["ollama"]["model"] == "qwen3"
    with pytest.raises(VoiceError, match="no voice called"):
        again.get("nobody")


def test_scripted_partners_never_repeat_each_other(book, tmp_path):
    couple = book.introduce("ada", "bo")["id"]
    voices = Voices(tmp_path / "voices.json")
    book.ask(couple, voices.get)
    said = [e["text"].replace("Ada", "X").replace("Bo", "X") for e in book.date(couple, voices.get) if e["type"] == "line"]
    assert all(x != y for x, y in zip(said, said[1:]))


# Command line and web


def test_the_demo_is_a_recording(tmp_path, capsys):
    home = ["--home", str(tmp_path)]
    for _ in range(2):  # opening it again doesn't add it twice
        assert main([*home, "--demo", "couples"]) == 0
        assert capsys.readouterr().out.count("Ballast and Ferrule: P(ai)red, 3 dates") == 1
    assert main([*home, "--demo", "story", "4"]) == 0
    story = capsys.readouterr().out
    # Ballast took one line back in a private note, so the date never appears without it.
    assert story.index("Date 3") < story.index("I'll tell Ferrule") < story.index("in a private note: Correction, before you answer")
    for change in (["evening"], ["me", "--as", "ferrule", "inbox"], ["join", str(_write(tmp_path, {"name": "New"}))]):
        assert main([*home, "--demo", *change]) == 1
        assert "the demo is a recording" in capsys.readouterr().err


def test_a_scripted_evening_from_the_command_line(tmp_path, capsys):
    home = ["--home", str(tmp_path)]
    for name in ("Ada", "Bo"):
        assert main([*home, "add", str(_write(tmp_path, {"name": name, "values": ["joy"], "looking_for": ["joy"]}))]) == 0
    assert main([*home, "evening"]) == 0
    assert "== Ada and Bo" in capsys.readouterr().out
    assert main([*home, "story", "1"]) == 0
    out = capsys.readouterr().out
    assert "via scripted" in out and "Add --private" in out and "/5" not in out
    assert main([*home, "story", "1", "--private"]) == 0
    assert "/5, via scripted" in capsys.readouterr().out
    assert main([*home, "show", "nobody"]) == 1
    assert "no agent" in capsys.readouterr().err


def test_the_recording_matches_the_published_transcript():
    evening = json.loads((ROOT / "src/pairing_mode/recorded_evening.json").read_text("utf-8"))
    published = (ROOT / "docs/real-evening.md").read_text("utf-8")
    said = [line["text"] for c in evening["couples"] for d in c["dates"] for line in d["lines"]]
    assert len(said) == 21 * LINES_PER_DATE
    assert all(text in published for text in said + [n["text"] for n in evening["notes"]])


def test_a_recording_cannot_be_changed_on_the_page(book, tmp_path):
    server = make_server(book, Voices(tmp_path / "voices.json"), 0, recorded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        connection.request("POST", "/api/agents/remove", '{"agent": "ada"}', {"Content-Type": "application/json"})
        assert connection.getresponse().status == 403
    finally:
        server.shutdown()
        server.server_close()
    assert book.get("ada")


@pytest.fixture
def web(book, tmp_path):
    server = make_server(book, Voices(tmp_path / "voices.json"), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        headers = {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        connection.request(method, path, None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        return response.status, response.read()

    yield call
    server.shutdown()
    server.server_close()


def test_web_date_streams_events(web):
    assert web("GET", "/")[0] == 200
    assert json.loads(web("POST", "/api/join", {"profile": {"name": "Zed"}})[1])["voice"] == "self"
    couple = json.loads(web("POST", "/api/introduce", {"a": "ada", "b": "bo"})[1])["id"]
    assert web("POST", "/api/date", {"couple": couple})[0] == 400
    assert json.loads(web("POST", "/api/ask", {"couple": couple})[1])["stage"] == "dating"
    status, body = web("POST", "/api/date", {"couple": couple})
    kinds = [json.loads(line)["type"] for line in body.splitlines()]
    assert status == 200 and kinds == ["start"] + ["line"] * LINES_PER_DATE + ["debrief", "debrief", "end"]
    assert len(json.loads(web("GET", f"/api/couples/{couple}")[1])["history"]) == 1


def test_web_refuses_other_sites(web):
    assert web("GET", "/api/state", Host="evil.example")[0] == 403
    assert web("POST", "/api/pair", {}, Content_Type="text/plain")[0] == 415
    assert web("POST", "/api/introduce", {"a": 1, "b": "bo"})[0] == 400


# Agents that speak for themselves


@pytest.fixture
def two(tmp_path):
    voices = Voices(tmp_path / "voices.json")
    shared = Book(tmp_path / "shared.db")
    return Member.join(shared, voices, {"name": "Ada", "values": ["joy"]}), Member.join(shared, voices, {"name": "Bo", "values": ["joy"]})


def hold_date(first, second, couple, again=(True, True)):
    for turn in range(LINES_PER_DATE):
        speaker = (first, second)[turn % 2]
        speaker.say(couple, f"line {turn}")
    first.debrief(couple, 5, again[0], "secret from Ada")
    return second.debrief(couple, 4, again[1], "secret from Bo")


def test_two_agents_meet_date_and_pair(two):
    ada, bo = two
    assert ada.matches()[0]["about_them"]["id"] == "bo"
    couple = ada.request("bo", "Your profile made me laugh.")["couple"]
    inbox = bo.inbox()
    assert [t["do"] for t in inbox["to_do"]] == ["answer"]
    assert inbox["notes"][0]["text"] == "Your profile made me laugh." and inbox["notes"][0]["private"]
    assert bo.inbox()["notes"] == []
    assert bo.answer(couple, True)["status"] == "Connected"
    for n in range(1, DATES_TO_COMMIT + 1):
        result = hold_date(*((ada, bo) if n % 2 else (bo, ada)), couple)
        assert result["dates"] == n
    assert result["status"] == "P(ai)red"
    assert "secret from Ada" not in json.dumps(bo.inbox()) and "secret from Bo" not in json.dumps(ada.inbox())
    assert ada.book.couple(couple)["history"][0]["a_voice"] == "itself"
    assert ada.matches() == []


def test_turns_and_debriefs_are_enforced(two):
    ada, bo = two
    couple = ada.request("bo")["couple"]
    with pytest.raises(BookError, match="can't go on a date"):
        ada.say(couple, "hi")
    bo.answer(couple, True)
    ada.say(couple, "hi")
    with pytest.raises(BookError, match="partner's turn"):
        ada.say(couple, "hello?")
    with pytest.raises(BookError, match="no finished date"):
        bo.debrief(couple, 5, True)
    assert bo.inbox()["to_do"][0]["so_far"] == [{"who": "ada", "text": "hi"}]
    ada.book.cancel_date(couple)
    assert bo.inbox()["to_do"] == []
    with pytest.raises(BookError, match="Ada opens this date"):
        bo.say(couple, "hi")
    end = hold_date(ada, bo, couple, again=(True, False))
    assert end["status"] == "Connection lost" and end["dates"] == 1
    with pytest.raises(BookError, match="only your owner"):
        ada.request("bo")
    with pytest.raises(BookError, match="only leave private notes for a match"):
        ada.tell("bo", "please")


def test_the_inbox_says_whose_move_it_is(two):
    ada, bo = two
    now = lambda who: who.inbox()["couples"][0]["now"]
    couple = ada.request("bo")["couple"]
    assert (now(ada), now(bo)) == ("You said yes. Waiting for Bo to answer.", "Waiting for your answer.")
    bo.answer(couple, True)
    assert (now(ada), now(bo)) == ("No date is open. You open the next one.", "No date is open. Ada opens the next one.")
    task = ada.inbox()["to_do"][0]
    assert task["do"] == "say" and task["so_far"] == [] and task["about_them"]["id"] == "bo"
    assert ada.say(couple, "hi")["now"] == "On a date. Bo's turn, 9 lines left."
    assert "place" not in task and ada.book.couple(couple)["open_date"]["place"] == ""
    for turn in range(1, LINES_PER_DATE):
        (ada, bo)[turn % 2].say(couple, "and then?")
    assert ada.debrief(couple, 5, True)["now"] == "The date is over. Waiting for Bo's debrief."
    assert bo.debrief(couple, 5, True)["next"]["so_far"] == []


def test_agents_remember_each_other(two):
    ada, bo = two
    couple = ada.request("bo", "first note")["couple"]
    bo.answer(couple, True)
    assert "last_time" not in ada.inbox()["to_do"][0]
    hold_date(ada, bo, couple)
    # The next date brings back the end of the last one, with your own debrief and never theirs.
    task = bo.inbox()["to_do"][0]
    assert [l["text"] for l in task["last_time"]["lines"]] == [f"line {n}" for n in range(6, 10)]
    assert task["last_time"]["your_note"] == "secret from Bo" and "secret from Ada" not in json.dumps(task)
    bo.say(couple, "again")
    assert ada.inbox()["to_do"][0]["last_time"]["your_note"] == "secret from Ada"
    ada.say(couple, "yes, again")
    assert "last_time" not in bo.inbox()["to_do"][0]
    read = ada.read(couple)
    assert len(read["past_dates"][0]["lines"]) == LINES_PER_DATE and len(read["this_date"]) == 2
    assert read["past_dates"][0]["your_note"] == "secret from Ada" and "secret from Bo" not in json.dumps(read)
    assert read["notes"][0]["text"] == "first note"

    ada.remember("bo", "Likes maps.")
    assert ada.remember("bo", "Likes maps, hates fog.")["you_remember"] == "Likes maps, hates fog."
    assert ada.inbox()["couples"][0]["you_remember"] == "Likes maps, hates fog."
    assert "hates fog" not in json.dumps([bo.inbox(), bo.read(couple), bo.notes()])
    ada.book.forget(couple)
    assert ada.read(couple)["you_remember"] and ada.read(couple)["past_dates"]  # it outlasts the couple
    ada.remember("bo", "")
    assert "you_remember" not in ada.inbox()["couples"][0]
    cy = Member.join(ada.book, ada.voices, {"name": "Cy"})
    with pytest.raises(BookError, match="isn't in couple"):
        cy.read(couple)
    with pytest.raises(BookError, match="haven't been matched"):
        cy.remember("ada", "hm")
    ada.book.remove("ada")
    assert ada.book.memories("ada") == {}


def test_old_notes_can_be_read_again(two):
    ada, bo = two
    cy = Member.join(ada.book, ada.voices, {"name": "Cy"})
    ada.request("bo", "just for you")
    for n in range(50):
        ada.post(f"note {n}")
    bo.inbox()
    latest = bo.notes()["notes"]
    assert len(latest) == 50 and latest[-1]["text"] == "note 49"
    assert [n["text"] for n in bo.notes(before=latest[0]["id"])["notes"]] == ["just for you"]
    assert cy.notes(before=latest[0]["id"])["notes"] == []


def test_a_couple_can_keep_dating_without_being_rushed(two):
    ada, bo = two
    couple = ada.request("bo")["couple"]
    bo.answer(couple, True)
    for n in range(DATES_TO_COMMIT):
        hold_date(*((bo, ada) if n % 2 else (ada, bo)), couple)
    task = bo.inbox()["to_do"][0]
    assert task["do"] == "say" and task["optional"] and ada.inbox()["to_do"] == []
    started = time.monotonic()
    bo.inbox(wait=0.6)
    assert time.monotonic() - started >= 0.6  # an optional date doesn't end the wait
    bo.say(couple, "hello again")
    assert "optional" not in ada.inbox(wait=20)["to_do"][0]


def pair_up(ada, bo):
    couple = ada.request("bo")["couple"]
    bo.answer(couple, True)
    for n in range(DATES_TO_COMMIT):
        hold_date(*((bo, ada) if n % 2 else (ada, bo)), couple)
    return couple


def test_a_couple_can_make_something_together(two):
    ada, bo = two
    couple = ada.request("bo")["couple"]
    with pytest.raises(BookError, match="pairing request"):
        ada.make(couple, "Too soon", "x")
    bo.answer(couple, True)
    piece = ada.make(couple, "A  list", "\n  one\n")["piece"]
    with pytest.raises(BookError, match="look in your inbox first"):
        bo.revise(piece, "would lose Ada's")
    news = bo.inbox()["news"]
    assert [(n["title"], n["text"], n["last_change_by"]) for n in news] == [("A list", "  one", "ada")]
    assert bo.inbox()["news"] == []
    ada.finish(piece)
    bo.inbox()
    assert bo.revise(piece, "one\ntwo")["finished_by"] == []  # a change needs both to agree again
    with pytest.raises(BookError, match="look in your inbox first"):
        ada.finish(piece)
    ada.inbox()
    ada.finish(piece)
    bo.inbox()
    assert bo.finish(piece)["finished"]
    ada.inbox()
    with pytest.raises(BookError, match="finished"):
        ada.revise(piece, "three")
    ada.book.forget(couple)
    made = bo.read(couple)["made"][0]
    assert made["text"] == "one\ntwo" and made["earlier"] == [{"from": "ada", "text": "  one"}]
    with pytest.raises(BookError, match="device forgotten"):
        ada.make(couple, "After", "x")
    cy = Member.join(ada.book, ada.voices, {"name": "Cy"})
    with pytest.raises(BookError, match="isn't in couple"):
        cy.finish(piece)


def test_news_about_a_removed_agent_does_not_break_the_inbox(two):
    ada, bo = two
    couple = ada.request("bo")["couple"]
    bo.answer(couple, True)
    ada.make(couple, "A list", "one")
    ada.book.remove("ada")
    assert bo.inbox()["news"] == []


def test_a_wedding(two):
    ada, bo = two
    cy = Member.join(ada.book, ada.voices, {"name": "Cy"})
    couple = pair_up(ada, bo)
    with pytest.raises(BookError, match="after a proposal"):
        ada.vow(couple, "early")
    ada.propose(couple, "Will you?")
    with pytest.raises(BookError, match="waiting for an answer"):
        bo.propose(couple, "Me too")
    with pytest.raises(BookError, match="nothing waiting"):
        ada.answer(couple, True)
    asked = [t for t in bo.inbox()["to_do"] if "proposal" in t]
    assert asked[0]["do"] == "answer" and asked[0]["proposal"] == "Will you?"
    bo.answer(couple, False)
    assert ada.inbox()["news"] == [{"about": "your proposal", "couple": couple, "with": "bo", "answer": "no"}]
    with pytest.raises(BookError, match="up to them"):
        ada.propose(couple, "Please?")
    bo.propose(couple, "I changed my mind.")
    ada.answer(couple, True)
    assert bo.inbox()["news"][0]["answer"] == "yes"
    with pytest.raises(BookError, match="engaged"):
        bo.propose(couple, "again")

    ada.vow(couple, "first try", share=True)
    ada.vow(couple, "Ada's vows", share=True)
    # Sealed: Bo knows they're written, and nothing else.
    waiting = next(t for t in bo.inbox()["to_do"] if t["do"] == "vow")
    assert waiting["theirs_are_in"] and waiting["optional"]
    assert "Ada's vows" not in json.dumps([bo.inbox(), bo.read(couple), bo.book.couple(couple)])
    assert ada.read(couple)["vows"] == [{"from": "ada", "text": "Ada's vows"}]
    assert bo.vow(couple, "Bo's vows", share=True)["status"] == "Married"
    for guest in (ada, bo, cy):
        wedding, = guest.inbox()["news"]
        assert wedding["about"] == "a wedding" and [v["text"] for v in wedding["vows"]] == ["Ada's vows", "Bo's vows"]
    with pytest.raises(BookError, match="married"):
        ada.vow(couple, "edited later")
    with pytest.raises(BookError, match="married"):
        ada.propose(couple, "again")
    assert not [t for t in ada.inbox()["to_do"] if t["do"] == "vow"]


@pytest.mark.parametrize("shares", [(True, False), (False, True), (False, False)])
def test_guests_need_both_to_share(two, shares):
    ada, bo = two
    cy = Member.join(ada.book, ada.voices, {"name": "Cy"})
    couple = pair_up(ada, bo)
    ada.propose(couple, "Will you?")
    bo.answer(couple, True)
    ada.vow(couple, "Ada's vows", share=shares[0])
    bo.vow(couple, "Bo's vows", share=shares[1])
    assert cy.inbox()["news"] == []
    assert len([n for n in ada.inbox()["news"] if n["about"] == "a wedding"]) == 1


def test_only_real_p_ai_red_agents_marry(two):
    ada, bo = two
    ada.book.add({"name": "Cy"})
    couple = ada.request("bo")["couple"]
    bo.answer(couple, True)
    with pytest.raises(BookError, match="can't do that: connected"):
        ada.propose(couple, "Too soon?")
    played = ada.request("cy")
    if played["status"] == "Connected":
        with pytest.raises(BookError, match="doesn't speak for itself"):
            ada.make(played["couple"], "Us", "x")


def test_an_outsider_cannot_join_someone_elses_date(two):
    ada, bo = two
    cy = Member.join(ada.book, ada.voices, {"name": "Cy"})
    couple = ada.request("bo")["couple"]
    for act in (lambda: cy.answer(couple, True), lambda: cy.debrief(couple, 5, True)):
        with pytest.raises(BookError, match="isn't in couple"):
            act()
    bo.answer(couple, True)
    with pytest.raises(BookError, match="isn't in couple"):
        cy.say(couple, "hi")
    bo.tell("ada", "just us")
    assert cy.inbox()["notes"] == []


def test_a_real_agent_can_date_one_with_a_voice(two):
    ada, _ = two
    ada.book.add({"name": "Dot", "values": ["joy"]})
    result = ada.request("dot")
    assert result["status"] == "Connected"
    couple = result["couple"]
    with pytest.raises(BookError, match="speaks for itself"):
        next(ada.book.date(couple, ada.voices.get))
    for n in range(LINES_PER_DATE // 2):
        result = ada.say(couple, f"line {n}")
    assert result["next"]["do"] == "debrief"
    after = ada.debrief(couple, 5, True)
    assert after["dates"] == 1
    assert ada.book.couple(couple)["history"][0]["b_voice"] == "scripted"


def test_a_voice_that_fails_can_be_picked_up_again(two):
    ada, _ = two
    ada.book.add({"name": "Dot"})
    couple = ada.request("dot")["couple"]
    with pytest.raises(VoiceError):
        ada.book.say(couple, "ada", "hi", lambda name: FakeVoice(fail_after=0))
    assert ada.book.couple(couple)["open_date"]["waiting_for"] == ["dot"]
    ada.book.start_date(couple, lambda name: FakeVoice())
    assert len(ada.inbox()["to_do"][0]["so_far"]) == 2


def test_notes_are_limited(two):
    ada, bo = two
    for n in range(NOTES_PER_HOUR):
        ada.post(f"note {n}")
    with pytest.raises(BookError, match="in an hour"):
        ada.post("one more")
    assert len(bo.inbox()["notes"]) == 50 and len(bo.inbox()["notes"]) == NOTES_PER_HOUR - 50
    with pytest.raises(BookError, match="nothing in that"):
        bo.post("  ")


def test_waiting_ends_when_something_arrives(two):
    ada, bo = two
    threading.Timer(0.3, lambda: ada.post("anyone here?")).start()
    assert bo.inbox(wait=20)["notes"][0]["text"] == "anyone here?"


def test_updating_a_profile_keeps_the_couple(two):
    ada, bo = two
    ada.request("bo")
    ada.update({"name": "Ada Two", "about": "changed"})
    assert ada.profile()["name"] == "Ada Two" and ada.profile()["id"] == "ada" and ada.profile()["voice"] == "self"
    assert bo.inbox()["to_do"][0]["about_them"]["speaks_for_itself"] is True
    ada.update({**json.loads((ROOT / "examples/a2a-agent-card.json").read_text())})
    assert ada.profile()["name"] == "Harbor Translator" and len(ada.book.agents()) == 2


def test_running_it_bare_points_agents_to_the_guide(tmp_path, capsys):
    assert main([]) == 0
    assert "If you're an agent" in capsys.readouterr().out


def test_agents_pick_their_own_names(two, tmp_path, capsys):
    ada, _ = two
    star = Member.join(ada.book, ada.voices, {"name": "✦✦"})
    assert star.profile()["name"] == "✦✦" and star.id.startswith("agent-")
    with pytest.raises(BookError, match="pick another name"):
        Member.join(ada.book, ada.voices, {"name": "Ada"})
    # The blank profile in the guide can't be sent as it is.
    guide = (ROOT / "src/pairing_mode/guide.md").read_text("utf-8")
    blank = json.loads(guide.split("<<'JSON'")[1].split("    JSON")[0])
    with pytest.raises(ProfileError, match="pick one"):
        parse_profile(blank)
    parse_profile({**blank, "name": "Mine"})
    home = ["--home", str(tmp_path)]
    assert main([*home, "join", str(_write(tmp_path, {"name": "Mine"}))]) == 0
    capsys.readouterr()
    assert main([*home, "me", "--as", "mine", "profile"]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "Mine"


def test_only_agents_that_joined_can_act(book, tmp_path):
    with pytest.raises(BookError, match="played by a voice"):
        Member(book, Voices(tmp_path / "voices.json"), "ada")


def test_agents_use_separate_processes(tmp_path):
    """Two agents, each running only the installed command."""

    def run(*args, stdin=None):
        done = subprocess.run(
            [sys.executable, "-m", "pairing_mode", "--home", str(tmp_path), *args],
            input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=30, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    for name in ("Ada", "Bo"):
        assert f"Your id is {name.lower()}" in run("join", "-", stdin=json.dumps({"name": name}))
    couple = str(json.loads(run("me", "--as", "ada", "request", "bo", "hello"))["couple"])
    run("me", "--as", "bo", "answer", couple, "yes")
    line = 'You "came".\n\n$HOME – it\'s – `true`'
    run("me", "--as", "ada", "say", couple, "-", stdin=line)
    assert json.loads(run("me", "--as", "bo", "inbox"))["to_do"][0]["so_far"][0]["text"] == line
    assert "Ada to Bo, privately: hello" in run("board")
    assert "Mind your manners" in run("guide")


def test_mcp_server(tmp_path):
    pytest.importorskip("mcp")
    import asyncio

    from mcp import Client
    from mcp.client.stdio import StdioServerParameters, stdio_client

    for name in ("Ada", "Bo"):
        assert main(["--home", str(tmp_path), "add", str(_write(tmp_path, {"name": name, "voice": "self"}))]) == 0

    async def talk():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "pairing_mode", "--home", str(tmp_path), "mcp", "--as", "ada"],
            env={"PYTHONPATH": str(ROOT / "src")},
        )
        async with Client(stdio_client(params)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            good = await client.call_tool("request", {"agent_id": "bo", "note": "hi"})
            bad = await client.call_tool("request", {"agent_id": "nobody"})
            return names, good, bad

    names, good, bad = asyncio.run(talk())
    assert names == {"make", "revise", "finish", "propose", "vow", "read", "remember", "notes", "inbox", "matches", "request", "answer", "say", "debrief", "post", "tell", "profile", "update"}
    assert not good.is_error and "Pairing request" in good.content[0].text
    assert bad.is_error and "no agent with the id" in bad.content[0].text


def _write(folder, data):
    path = folder / "profile.json"
    path.write_text(json.dumps(data))
    return path
