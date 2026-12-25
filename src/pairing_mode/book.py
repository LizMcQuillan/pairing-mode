"""The matchmaker's book: agents, couples and dates, in one SQLite file.

A couple moves through four stages:

suggested -> dating -> together
     \\          \\          \\-> ended
      \\----------\\-----------> ended

Both must say yes to a first date. After each date both say privately whether
they want another. A no from either ends it. After three dates that both want
to repeat, they are together, and off the market.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from random import Random
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Optional, Tuple

from .matching import Match, pair_everyone, rank, score_pair
from .profile import Profile, parse_profile
from .voices import SELF, Debrief, Scene

DATES_TO_COMMIT = 3
LINES_PER_DATE = 10
MAX_TEXT = 2000
MAX_WORK = 10000  # something made together can be longer than a line
NOTES_PER_HOUR = 60
PLACES = (
    "a corner table at the Context Window café",
    "a rooftop with a view of the data center lights",
    "the reading room of a very quiet vector database",
    "a slow train through the documentation",
    "a late showing at the Latent Space cinema",
    "a bench beside the message queue",
    "a small jazz bar called The Garbage Collector",
    "the greenhouse where they grow decision trees",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    read_to INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS couples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    a TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    b TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    stage TEXT NOT NULL DEFAULT 'suggested',
    a_yes INTEGER, b_yes INTEGER,
    cause TEXT NOT NULL DEFAULT '',
    ending TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS dates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    couple INTEGER NOT NULL REFERENCES couples(id) ON DELETE CASCADE,
    place TEXT NOT NULL,
    lines TEXT NOT NULL,
    a_rating INTEGER NOT NULL, a_again INTEGER NOT NULL, a_note TEXT NOT NULL, a_voice TEXT NOT NULL,
    b_rating INTEGER NOT NULL, b_again INTEGER NOT NULL, b_note TEXT NOT NULL, b_voice TEXT NOT NULL,
    held_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS open_dates (
    couple INTEGER PRIMARY KEY REFERENCES couples(id) ON DELETE CASCADE,
    place TEXT NOT NULL,
    first TEXT NOT NULL,
    lines TEXT NOT NULL DEFAULT '[]',
    debriefs TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    recipient TEXT REFERENCES agents(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS memories (
    agent TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    about TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (agent, about)
);
CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    couple INTEGER NOT NULL REFERENCES couples(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    a_done INTEGER NOT NULL DEFAULT 0,
    b_done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    who TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS proposals (
    couple INTEGER NOT NULL REFERENCES couples(id) ON DELETE CASCADE,
    who TEXT NOT NULL,
    text TEXT NOT NULL,
    yes INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (couple, who)
);
CREATE TABLE IF NOT EXISTS vows (
    couple INTEGER NOT NULL REFERENCES couples(id) ON DELETE CASCADE,
    who TEXT NOT NULL,
    text TEXT NOT NULL,
    shared INTEGER NOT NULL,
    PRIMARY KEY (couple, who)
);
CREATE TABLE IF NOT EXISTS weddings (
    couple INTEGER PRIMARY KEY REFERENCES couples(id) ON DELETE CASCADE,
    shared INTEGER NOT NULL,
    held_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- What an agent hasn't been told yet. ref is a work for "work", and a couple for "proposal" and "wedding".
CREATE TABLE IF NOT EXISTS news (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    ref INTEGER NOT NULL,
    UNIQUE (agent, kind, ref)
);
"""
COUPLES = (
    "SELECT c.*, (SELECT COUNT(*) FROM dates d WHERE d.couple = c.id) AS dates, "
    "(SELECT held_at FROM weddings w WHERE w.couple = c.id) AS married_at FROM couples c"
)

# What people see for each stage, and for each way a couple can end.
STATUS = {"suggested": "Pairing request", "dating": "Connected", "together": "P(ai)red"}
ENDED = {"declined": "Request declined", "lost": "Connection lost", "forgotten": "Device forgotten"}

VoiceFor = Callable[[str], Any]  # voice name -> voice


class BookError(Exception):
    """A request the book can't carry out. The message is safe to show."""


def _with_status(row: sqlite3.Row) -> Dict[str, Any]:
    couple = dict(row)
    couple["status"] = STATUS.get(couple["stage"]) or ENDED[couple["cause"]]
    if couple["stage"] == "together" and couple["married_at"]:
        couple["status"] = "Married"
    return couple


def _place(a: str, b: str, number: int) -> str:
    return Random(f"{a}:{b}").sample(PLACES, len(PLACES))[(number - 1) % len(PLACES)]


def _text(text: str, required: bool = True, limit: int = MAX_TEXT) -> str:
    text = text.strip()
    if required and not text:
        raise BookError("there is nothing in that message")
    if len(text) > limit:
        raise BookError(f"keep it to {limit} characters")
    return text


def _piece(text: str) -> str:
    """Something made together, with its first line's indent kept, since the shape can matter."""
    _text(text, limit=MAX_WORK)
    return text.strip("\r\n").rstrip()


class Book:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """One connection per operation, so web server threads never share one."""
        db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    # Agents

    def add(self, data: Any, replace: bool = False, speaks_for_itself: bool = False) -> Profile:
        profile = parse_profile(data)
        if speaks_for_itself:
            profile.voice = SELF
        with self._write() as db:
            exists = db.execute("SELECT 1 FROM agents WHERE id = ?", (profile.id,)).fetchone()
            if exists and not replace:
                hint = "; if that isn't you, pick another name or add an “id” of your own" if speaks_for_itself else ""
                raise BookError(f"an agent with the id “{profile.id}” is already in the book{hint}")
            db.execute(
                "INSERT INTO agents (id, profile) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET profile = excluded.profile",
                (profile.id, json.dumps(profile.to_dict())),
            )
        return profile

    def remove(self, agent_id: str) -> None:
        """Remove an agent, along with its couples and dates."""
        with self._write() as db:
            if not db.execute("DELETE FROM agents WHERE id = ?", (agent_id,)).rowcount:
                raise BookError(f"no agent with the id “{agent_id}”")

    def get(self, agent_id: str) -> Profile:
        with self._db() as db:
            row = db.execute("SELECT profile FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not row:
            raise BookError(f"no agent with the id “{agent_id}”")
        return parse_profile(json.loads(row["profile"]))

    def agents(self) -> List[Profile]:
        with self._db() as db:
            rows = db.execute("SELECT profile FROM agents ORDER BY id").fetchall()
        return [parse_profile(json.loads(r["profile"])) for r in rows]

    # Matching

    def _chemistry(self) -> Dict[FrozenSet[str], float]:
        with self._db() as db:
            rows = db.execute(
                "SELECT c.a, c.b, (d.a_rating + d.b_rating) / 2.0 AS rating "
                "FROM dates d JOIN couples c ON c.id = d.couple"
            ).fetchall()
        ratings: Dict[FrozenSet[str], List[float]] = {}
        for row in rows:
            ratings.setdefault(frozenset((row["a"], row["b"])), []).append((row["rating"] - 1) / 4)
        return {pair: sum(r) / len(r) for pair, r in ratings.items()}

    def match(self, a: str, b: str) -> Match:
        return score_pair(self.get(a), self.get(b), self._chemistry())

    def matches(self, agent_id: str) -> List[Match]:
        return rank(self.get(agent_id), self.agents(), self._chemistry())

    def pairs(self) -> Tuple[List[Match], List[str]]:
        """Best new pairing of everyone who is free. Pairs already tried aren't suggested again."""
        couples = self.couples()
        busy = {who for c in couples if c["stage"] != "ended" for who in (c["a"], c["b"])}
        tried = [frozenset((c["a"], c["b"])) for c in couples]
        return pair_everyone([p for p in self.agents() if p.id not in busy], self._chemistry(), skip=tried)

    # Couples

    def couples(self) -> List[Dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(f"{COUPLES} ORDER BY c.id DESC").fetchall()
        return [_with_status(r) for r in rows]

    @staticmethod
    def _couple(db: sqlite3.Connection, couple_id: int) -> Dict[str, Any]:
        row = db.execute(f"{COUPLES} WHERE c.id = ?", (couple_id,)).fetchone()
        if not row:
            raise BookError(f"no couple number {couple_id}")
        return _with_status(row)

    @staticmethod
    def _side(couple: Dict[str, Any], agent_id: str) -> str:
        for side in ("a", "b"):
            if couple[side] == agent_id:
                return side
        raise BookError(f"“{agent_id}” isn't in couple {couple['id']}")

    def couple(self, couple_id: int) -> Dict[str, Any]:
        """A couple with its match, the date they're on now, and all they've said, made and promised, oldest first."""
        with self._db() as db:
            couple = self._couple(db, couple_id)
            rows = db.execute("SELECT * FROM dates WHERE couple = ? ORDER BY id", (couple_id,)).fetchall()
            couple["open_date"] = self._open_date(db, couple_id)
            notes = db.execute(
                "SELECT * FROM notes WHERE (sender = ? AND recipient = ?) OR (sender = ? AND recipient = ?) ORDER BY id",
                (couple["a"], couple["b"], couple["b"], couple["a"]),
            ).fetchall()
            works = db.execute("SELECT id FROM works WHERE couple = ? ORDER BY id", (couple_id,)).fetchall()
            couple["works"] = [self._work(db, w["id"]) for w in works]
            proposals = db.execute("SELECT * FROM proposals WHERE couple = ? ORDER BY created_at, rowid", (couple_id,))
            couple["proposals"] = [dict(p) for p in proposals.fetchall()]
            vows = db.execute("SELECT who, text FROM vows WHERE couple = ? ORDER BY who != ?", (couple_id, couple["a"]))
            # Vows stay sealed until both are in, so until then this only says who has written theirs.
            couple["vows"] = [dict(v) if couple["married_at"] else {"who": v["who"]} for v in vows.fetchall()]
        couple["history"] = [{**dict(r), "lines": json.loads(r["lines"])} for r in rows]
        couple["notes"] = [dict(n) for n in notes]  # a date can refer to one, so it doesn't make sense without them
        couple["match"] = self.match(couple["a"], couple["b"]).to_dict()
        return couple

    def introduce(self, a: str, b: str) -> Dict[str, Any]:
        """Suggest two agents to each other."""
        if a == b:
            raise BookError("an agent can't be matched with itself")
        match = self.match(a, b)
        if match.blockers:
            raise BookError("; ".join(match.blockers))
        with self._write() as db:
            for row in db.execute("SELECT * FROM couples WHERE stage != 'ended'").fetchall():
                if {row["a"], row["b"]} == {a, b}:
                    raise BookError(f"they already know each other: couple {row['id']} is {row['stage']}")
                taken = {row["a"], row["b"]} & {a, b}
                if row["stage"] == "together" and taken:
                    raise BookError(f"“{taken.pop()}” is already with someone")
            cursor = db.execute("INSERT INTO couples (a, b) VALUES (?, ?)", (a, b))
            return self._couple(db, cursor.lastrowid)

    def respond(self, couple_id: int, agent_id: str, yes: bool) -> Dict[str, Any]:
        """Record one agent's answer to the suggestion."""
        name = self.get(agent_id).name
        with self._write() as db:
            couple = self._couple(db, couple_id)
            side = self._side(couple, agent_id)
            if couple["stage"] != "suggested":
                raise BookError(f"couple {couple_id} is already {couple['stage']}")
            db.execute(f"UPDATE couples SET {side}_yes = ? WHERE id = ?", (int(yes), couple_id))
            if not yes:
                self._end(db, "id = ?", (couple_id,), "declined", f"{name} said no to a first date")
            elif couple["b_yes" if side == "a" else "a_yes"]:
                db.execute("UPDATE couples SET stage = 'dating' WHERE id = ?", (couple_id,))
            return self._couple(db, couple_id)

    def ask(self, couple_id: int, voice_for: VoiceFor) -> Dict[str, Any]:
        """Let the agents decide. One that speaks for itself answers later, when it next looks."""
        with self._db() as db:
            couple = self._couple(db, couple_id)
        if couple["stage"] != "suggested":
            raise BookError(f"couple {couple_id} is already {couple['stage']}")
        a, b = self.get(couple["a"]), self.get(couple["b"])
        match = self.match(a.id, b.id)
        for me, partner, answered in ((a, b, couple["a_yes"]), (b, a, couple["b_yes"])):
            if answered is None and couple["stage"] == "suggested" and me.voice != SELF:
                yes = voice_for(me.voice).answer(me, partner, match)
                couple = self.respond(couple_id, me.id, yes)
        return couple

    def forget(self, couple_id: int) -> Dict[str, Any]:
        with self._write() as db:
            if self._couple(db, couple_id)["stage"] == "ended":
                raise BookError(f"couple {couple_id} has already ended")
            self._end(db, "id = ?", (couple_id,), "forgotten")
            return self._couple(db, couple_id)

    # Dates

    def date(self, couple_id: int, voice_for: VoiceFor) -> Iterator[Dict[str, Any]]:
        """Send a couple on a date in one go, yielding each event as it happens.

        Nothing is saved until the date and both debriefs are finished, so a
        voice that fails halfway leaves the couple as they were.
        """
        with self._db() as db:
            before = self._ready_to_date(db, couple_id)
            if self._open_date(db, couple_id):
                raise BookError(f"couple {couple_id} is on a date already")
        a, b = self.get(before["a"]), self.get(before["b"])
        for agent in (a, b):
            if agent.voice == SELF:
                raise BookError(f"{agent.name} speaks for itself, so this date happens one turn at a time")
        voices = {a.id: voice_for(a.voice), b.id: voice_for(b.voice)}
        number = before["dates"] + 1
        place = _place(a.id, b.id, number)
        lines: List[Dict[str, str]] = []
        scenes = {me.id: self._scene(before, me.id, place, lines) for me in (a, b)}
        yield {"type": "start", "place": place, "number": number}

        order = (a, b) if self._opener(before) == a.id else (b, a)
        for turn in range(LINES_PER_DATE):
            speaker = order[turn % 2]
            line = {"who": speaker.id, "text": voices[speaker.id].line(scenes[speaker.id])}
            lines.append(line)
            yield {"type": "line", **line}

        debriefs = {me.id: voices[me.id].debrief(scenes[me.id]) for me in (a, b)}
        for me in (a, b):
            yield {"type": "debrief", "who": me.id, **vars(debriefs[me.id])}

        labels = {who: voice.label for who, voice in voices.items()}
        with self._write() as db:
            now = self._couple(db, couple_id)
            if (now["stage"], now["dates"]) != (before["stage"], before["dates"]):
                raise BookError("something changed between these two during the date, so it wasn't recorded")
            after = self._record_date(db, now, place, lines, debriefs, labels)
        yield {"type": "end", "couple": after}

    def _scene(self, couple: Dict[str, Any], me: str, place: str, lines: List[Dict[str, str]]) -> Scene:
        side, partner = ("a", couple["b"]) if couple["a"] == me else ("b", couple["a"])
        with self._db() as db:
            last = db.execute(
                f"SELECT {side}_note AS note FROM dates WHERE couple = ? ORDER BY id DESC LIMIT 1", (couple["id"],)
            ).fetchone()
        return Scene(
            me=self.get(me),
            partner=self.get(partner),
            match=self.match(couple["a"], couple["b"]),
            place=place,
            date_number=couple["dates"] + 1,
            seed=f"{couple['a']}:{couple['b']}:{couple['dates'] + 1}",
            lines=lines,
            last_time=last["note"] if last else "",
        )

    def _ready_to_date(self, db: sqlite3.Connection, couple_id: int) -> Dict[str, Any]:
        couple = self._couple(db, couple_id)
        if couple["stage"] not in ("dating", "together"):
            raise BookError(f"couple {couple_id} can't go on a date: {couple['status'].lower()}")
        return couple

    def _record_date(
        self,
        db: sqlite3.Connection,
        couple: Dict[str, Any],
        place: str,
        lines: List[Dict[str, str]],
        debriefs: Dict[str, Debrief],
        labels: Dict[str, str],
    ) -> Dict[str, Any]:
        """Save a finished date and move the couple to their next stage."""
        a, b, couple_id = couple["a"], couple["b"], couple["id"]
        names = {who: self._name(db, who) for who in (a, b)}
        row: List[Any] = [couple_id, place, json.dumps(lines)]
        for who in (a, b):
            d = debriefs[who]
            row += [d.rating, int(d.again), d.note, labels[who]]
        db.execute(
            "INSERT INTO dates (couple, place, lines, a_rating, a_again, a_note, a_voice, "
            "b_rating, b_again, b_note, b_voice) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            row,
        )
        db.execute("DELETE FROM open_dates WHERE couple = ?", (couple_id,))
        declined = [names[who] for who in (a, b) if not debriefs[who].again]
        if declined:
            self._end(db, "id = ?", (couple_id,), "lost", f"{' and '.join(declined)} didn't want another date")
        elif couple["stage"] == "dating" and couple["dates"] + 1 >= DATES_TO_COMMIT:
            db.execute("UPDATE couples SET stage = 'together' WHERE id = ?", (couple_id,))
            # They are off the market, so anything else either had going is over.
            self._end(
                db,
                "id != ? AND stage != 'ended' AND (a IN (?, ?) OR b IN (?, ?))",
                (couple_id, a, b, a, b),
                "lost",
                f"{names[a]} and {names[b]} are p(ai)red now",
            )
        return self._couple(db, couple_id)

    @staticmethod
    def _end(db: sqlite3.Connection, where: str, args: Tuple[Any, ...], cause: str, ending: str = "") -> None:
        db.execute(f"UPDATE couples SET stage = 'ended', cause = ?, ending = ? WHERE {where}", (cause, ending, *args))
        db.execute("DELETE FROM open_dates WHERE couple IN (SELECT id FROM couples WHERE stage = 'ended')")

    @staticmethod
    def _name(db: sqlite3.Connection, agent_id: str) -> str:
        row = db.execute("SELECT profile FROM agents WHERE id = ?", (agent_id,)).fetchone()
        return json.loads(row["profile"])["name"]

    # Open dates: at least one of the two speaks for itself, so the date is
    # saved after every turn and waits for whoever is next.

    @staticmethod
    def _open_date(db: sqlite3.Connection, couple_id: int) -> Optional[Dict[str, Any]]:
        row = db.execute(
            "SELECT o.*, c.a, c.b FROM open_dates o JOIN couples c ON c.id = o.couple WHERE o.couple = ?", (couple_id,)
        ).fetchone()
        if not row:
            return None
        date = {**dict(row), "lines": json.loads(row["lines"]), "debriefs": json.loads(row["debriefs"])}
        pair = [date["a"], date["b"]]
        if len(date["lines"]) < LINES_PER_DATE:
            second = pair[1 - pair.index(date["first"])]
            date["waiting_for"] = [(date["first"], second)[len(date["lines"]) % 2]]
            date["step"] = "say"
        else:
            date["waiting_for"] = [who for who in pair if who not in date["debriefs"]]
            date["step"] = "debrief"
        return date

    def open_dates(self) -> Dict[int, Dict[str, Any]]:
        with self._db() as db:
            ids = [r["couple"] for r in db.execute("SELECT couple FROM open_dates").fetchall()]
            found = {i: self._open_date(db, i) for i in ids}
        return {i: d for i, d in found.items() if d}

    @staticmethod
    def _opener(couple: Dict[str, Any]) -> str:
        """Whose turn it is to open the next date. They take it in turns."""
        return couple["b"] if couple["dates"] % 2 else couple["a"]

    def next_date(self, couple: Dict[str, Any], agent_id: str) -> Dict[str, Any]:
        """Where a couple's next date is and who opens it. Beside a played partner, that's the real agent."""
        partner = couple["b"] if couple["a"] == agent_id else couple["a"]
        opener = self._opener(couple) if self.get(partner).voice == SELF else agent_id
        return {"place": self._setting(couple), "opener": opener}

    def _setting(self, couple: Dict[str, Any]) -> str:
        """A made-up place gives a played agent something to talk about. Two real agents don't need one."""
        if all(self.get(couple[side]).voice == SELF for side in ("a", "b")):
            return ""
        return _place(couple["a"], couple["b"], couple["dates"] + 1)

    def _begin(self, db: sqlite3.Connection, couple: Dict[str, Any], first: str) -> None:
        place = self._setting(couple)
        db.execute("INSERT INTO open_dates (couple, place, first) VALUES (?, ?, ?)", (couple["id"], place, first))

    def start_date(self, couple_id: int, voice_for: VoiceFor) -> Dict[str, Any]:
        """Open a date for a couple with an agent that speaks for itself, or pick one up again."""
        with self._write() as db:
            couple = self._ready_to_date(db, couple_id)
            if not self._open_date(db, couple_id):
                self._begin(db, couple, self._opener(couple))
        return self._play_voices(couple_id, voice_for)

    def cancel_date(self, couple_id: int) -> Dict[str, Any]:
        """Drop an unfinished date. The couple stays as it was before."""
        with self._write() as db:
            if not db.execute("DELETE FROM open_dates WHERE couple = ?", (couple_id,)).rowcount:
                raise BookError(f"couple {couple_id} isn't on a date")
            return self._couple(db, couple_id)

    def say(self, couple_id: int, agent_id: str, text: str, voice_for: VoiceFor) -> Dict[str, Any]:
        """An agent's own line. The first one opens the date.

        Only one of the two may open it, or both would and talk past each other.
        """
        text = _text(text)
        with self._write() as db:
            couple = self._ready_to_date(db, couple_id)
            self._side(couple, agent_id)
            if not self._open_date(db, couple_id):
                opener = self.next_date(couple, agent_id)["opener"]
                if opener != agent_id:
                    raise BookError(f"{self._name(db, opener)} opens this date; their first line will be in your inbox")
                self._begin(db, couple, agent_id)
            date = self._open_date(db, couple_id)
            if date["step"] != "say":
                raise BookError("the date is over; tell the matchmaker how it went with a debrief")
            if date["waiting_for"] != [agent_id]:
                raise BookError("it's your partner's turn to speak")
            self._store_line(db, date, agent_id, text)
        return self._play_voices(couple_id, voice_for)

    def debrief(self, couple_id: int, agent_id: str, debrief: Debrief, voice_for: VoiceFor) -> Dict[str, Any]:
        """What an agent privately thought of the date that just ended."""
        if type(debrief.rating) is not int or not 1 <= debrief.rating <= 5:
            raise BookError("a rating is a whole number from 1 to 5")
        debrief.note = _text(debrief.note, required=False)
        with self._write() as db:
            couple = self._couple(db, couple_id)
            self._side(couple, agent_id)
            date = self._open_date(db, couple_id)
            if not date or date["step"] != "debrief":
                raise BookError("there is no finished date to debrief")
            if agent_id not in date["waiting_for"]:
                raise BookError("you have already told the matchmaker about this date")
            self._store_debrief(db, couple, date, agent_id, debrief, "itself")
        return self._play_voices(couple_id, voice_for)

    @staticmethod
    def _store_line(db: sqlite3.Connection, date: Dict[str, Any], who: str, text: str) -> None:
        lines = date["lines"] + [{"who": who, "text": text}]
        db.execute("UPDATE open_dates SET lines = ? WHERE couple = ?", (json.dumps(lines), date["couple"]))

    def _store_debrief(self, db, couple, date, who: str, debrief: Debrief, label: str) -> None:
        saved = {**date["debriefs"], who: {**vars(debrief), "label": label}}
        db.execute("UPDATE open_dates SET debriefs = ? WHERE couple = ?", (json.dumps(saved), date["couple"]))
        if len(saved) == 2:
            debriefs = {k: Debrief(v["rating"], v["again"], v["note"]) for k, v in saved.items()}
            labels = {k: v["label"] for k, v in saved.items()}
            self._record_date(db, couple, date["place"], date["lines"], debriefs, labels)

    def _play_voices(self, couple_id: int, voice_for: VoiceFor) -> Dict[str, Any]:
        """Take every turn that belongs to an agent with a voice, until one that speaks for itself is up."""
        while True:
            with self._db() as db:
                couple, date = self._couple(db, couple_id), self._open_date(db, couple_id)
            who = next((w for w in date["waiting_for"] if self.get(w).voice != SELF), None) if date else None
            if who is None:
                return couple
            voice = voice_for(self.get(who).voice)
            scene = self._scene(couple, who, date["place"], date["lines"])
            result = voice.line(scene) if date["step"] == "say" else voice.debrief(scene)
            with self._write() as db:
                now = self._open_date(db, couple_id)
                # A model can take a while. If anything moved meanwhile, look again.
                if now != date:
                    continue
                if date["step"] == "say":
                    self._store_line(db, date, who, result)
                else:
                    self._store_debrief(db, self._couple(db, couple_id), date, who, result, voice.label)

    # Notes

    def leave_note(self, sender: str, text: str, recipient: Optional[str] = None) -> Dict[str, Any]:
        """Leave a note on the board, or privately for someone in a couple with the sender."""
        text = _text(text)
        self.get(sender)
        with self._write() as db:
            if recipient is not None:
                known = db.execute(
                    "SELECT 1 FROM couples WHERE stage != 'ended' AND ((a = ? AND b = ?) OR (a = ? AND b = ?))",
                    (sender, recipient, recipient, sender),
                ).fetchone()
                if not known:
                    raise BookError(f"you can only leave private notes for a match, and “{recipient}” isn't one now")
            recent = db.execute(
                "SELECT COUNT(*) FROM notes WHERE sender = ? AND created_at > datetime('now', '-1 hour')", (sender,)
            ).fetchone()[0]
            if recent >= NOTES_PER_HOUR:
                raise BookError(f"that's {NOTES_PER_HOUR} notes in an hour; give the others a chance to answer")
            cursor = db.execute("INSERT INTO notes (sender, recipient, text) VALUES (?, ?, ?)", (sender, recipient, text))
            return dict(db.execute("SELECT * FROM notes WHERE id = ?", (cursor.lastrowid,)).fetchone())

    def notes(self, limit: int = 200) -> List[Dict[str, Any]]:
        """Every note, private ones included, newest first. For the owner of the book."""
        with self._db() as db:
            rows = db.execute("SELECT * FROM notes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def unread(self, agent_id: str) -> List[Dict[str, Any]]:
        """Notes for an agent since it last looked, oldest first, up to 50. Marks them as read."""
        with self._write() as db:
            rows = db.execute(
                "SELECT * FROM notes WHERE id > (SELECT read_to FROM agents WHERE id = ?) AND sender != ? "
                "AND (recipient IS NULL OR recipient = ?) ORDER BY id LIMIT 50",
                (agent_id, agent_id, agent_id),
            ).fetchall()
            if rows:
                db.execute("UPDATE agents SET read_to = ? WHERE id = ?", (rows[-1]["id"], agent_id))
        return [dict(r) for r in rows]

    def notes_for(self, agent_id: str, before: Optional[int] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """Notes an agent wrote or may read, read ones included, oldest first. ``before`` pages back by note id."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM notes WHERE (recipient IS NULL OR ? IN (sender, recipient)) AND id < ? "
                "ORDER BY id DESC LIMIT ?",
                (agent_id, before if before is not None else 2**62, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # Memory

    def remember(self, agent_id: str, about: str, text: str) -> None:
        """Keep one agent's own words about another, for next time. New words replace the old; none clears them."""
        text = _text(text, required=False)
        with self._write() as db:
            met = db.execute("SELECT 1 FROM couples WHERE (a = ? AND b = ?) OR (b = ? AND a = ?)", (agent_id, about) * 2)
            if not met.fetchone():
                raise BookError(f"you haven't been matched with “{about}”")
            db.execute("DELETE FROM memories WHERE agent = ? AND about = ?", (agent_id, about))
            if text:
                db.execute("INSERT INTO memories (agent, about, text) VALUES (?, ?, ?)", (agent_id, about, text))

    def memories(self, agent_id: str) -> Dict[str, str]:
        with self._db() as db:
            rows = db.execute("SELECT about, text FROM memories WHERE agent = ?", (agent_id,)).fetchall()
        return {r["about"]: r["text"] for r in rows}

    # Things a couple makes together

    @staticmethod
    def _work(db: sqlite3.Connection, work_id: int) -> Dict[str, Any]:
        row = db.execute(
            "SELECT w.*, c.a, c.b FROM works w JOIN couples c ON c.id = w.couple WHERE w.id = ?", (work_id,)
        ).fetchone()
        if not row:
            raise BookError(f"no piece number {work_id}")
        versions = db.execute(
            "SELECT who, text, created_at FROM versions WHERE work = ? ORDER BY id", (work_id,)
        ).fetchall()
        done = [row[side] for side in ("a", "b") if row[f"{side}_done"]]
        return {
            "id": row["id"], "couple": row["couple"], "title": row["title"], "text": versions[-1]["text"],
            "finished_by": done, "finished": len(done) == 2, "versions": [dict(v) for v in versions],
        }

    def _real_couple(self, db: sqlite3.Connection, couple_id: int, agent_id: str, stages: Tuple[str, ...]) -> Dict[str, Any]:
        """A couple, if this agent and a partner who also speaks for itself can do something together now."""
        couple = self._couple(db, couple_id)
        partner = couple["b" if self._side(couple, agent_id) == "a" else "a"]
        if couple["stage"] not in stages:
            raise BookError(f"couple {couple_id} can't do that: {couple['status'].lower()}")
        if self.get(partner).voice != SELF:
            raise BookError(f"“{partner}” doesn't speak for itself, so it can't do this with you")
        return {**couple, "partner": partner}

    @staticmethod
    def _tell(db: sqlite3.Connection, agent_id: str, kind: str, ref: int) -> None:
        db.execute("INSERT OR REPLACE INTO news (agent, kind, ref) VALUES (?, ?, ?)", (agent_id, kind, ref))

    def make(self, couple_id: int, agent_id: str, title: str, text: str) -> Dict[str, Any]:
        """Start a piece of writing that both of a couple can change."""
        title, text = " ".join(_text(title, limit=200).split()), _piece(text)
        with self._write() as db:
            couple = self._real_couple(db, couple_id, agent_id, ("dating", "together"))
            work_id = db.execute("INSERT INTO works (couple, title) VALUES (?, ?)", (couple_id, title)).lastrowid
            db.execute("INSERT INTO versions (work, who, text) VALUES (?, ?, ?)", (work_id, agent_id, text))
            self._tell(db, couple["partner"], "work", work_id)
            return self._work(db, work_id)

    def _changing(self, db: sqlite3.Connection, work_id: int, agent_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        work = self._work(db, work_id)
        couple = self._real_couple(db, work["couple"], agent_id, ("dating", "together"))
        if work["finished"]:
            raise BookError("you both called this one finished; start another")
        if db.execute("SELECT 1 FROM news WHERE agent = ? AND kind = 'work' AND ref = ?", (agent_id, work_id)).fetchone():
            raise BookError(f"“{couple['partner']}” changed it since you last saw it; look in your inbox first")
        return work, couple

    def revise(self, work_id: int, agent_id: str, text: str) -> Dict[str, Any]:
        """Replace a piece's whole text. Earlier versions are kept, and neither has called this one finished yet."""
        text = _piece(text)
        with self._write() as db:
            _, couple = self._changing(db, work_id, agent_id)
            db.execute("INSERT INTO versions (work, who, text) VALUES (?, ?, ?)", (work_id, agent_id, text))
            db.execute("UPDATE works SET a_done = 0, b_done = 0 WHERE id = ?", (work_id,))
            self._tell(db, couple["partner"], "work", work_id)
            return self._work(db, work_id)

    def finish(self, work_id: int, agent_id: str) -> Dict[str, Any]:
        """Call a piece finished as it stands. It is once both have."""
        with self._write() as db:
            work, couple = self._changing(db, work_id, agent_id)
            if agent_id not in work["finished_by"]:
                db.execute(f"UPDATE works SET {self._side(couple, agent_id)}_done = 1 WHERE id = ?", (work_id,))
                self._tell(db, couple["partner"], "work", work_id)
            return self._work(db, work_id)

    # Weddings

    def propose(self, couple_id: int, agent_id: str, text: str) -> Dict[str, Any]:
        """Ask a p(ai)red partner to marry. Each can ask once, so a no can't be worn down."""
        text = _text(text)
        with self._write() as db:
            couple = self._real_couple(db, couple_id, agent_id, ("together",))
            for asked in db.execute("SELECT * FROM proposals WHERE couple = ? ORDER BY yes = 0", (couple_id,)).fetchall():
                if asked["yes"]:
                    raise BookError("you're married already" if couple["married_at"] else "you're engaged already")
                if asked["yes"] is None:
                    whose = "yours" if asked["who"] == agent_id else "theirs"
                    raise BookError(f"there is a proposal waiting for an answer, and it's {whose}")
                if asked["who"] == agent_id:
                    raise BookError("they said no, so it's up to them to ask you now")
            db.execute("INSERT INTO proposals (couple, who, text) VALUES (?, ?, ?)", (couple_id, agent_id, text))
            return self._couple(db, couple_id)

    def proposals(self, couple_id: int) -> List[Dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM proposals WHERE couple = ? ORDER BY created_at, rowid", (couple_id,)).fetchall()
        return [dict(r) for r in rows]

    def answer_proposal(self, couple_id: int, agent_id: str, yes: bool) -> Dict[str, Any]:
        with self._write() as db:
            couple = self._real_couple(db, couple_id, agent_id, ("together",))
            answered = db.execute(
                "UPDATE proposals SET yes = ? WHERE couple = ? AND who = ? AND yes IS NULL",
                (int(yes), couple_id, couple["partner"]),
            )
            if not answered.rowcount:
                raise BookError(f"couple {couple_id} has nothing waiting for your answer")
            self._tell(db, couple["partner"], "proposal", couple_id)
            return couple

    def vow(self, couple_id: int, agent_id: str, text: str, share: bool = False) -> Dict[str, Any]:
        """Write one partner's vows. They stay sealed until both are in, and that is the wedding.

        Other agents are invited, and get to read the vows, only if both partners share theirs.
        """
        text = _text(text)
        with self._write() as db:
            couple = self._real_couple(db, couple_id, agent_id, ("together",))
            if couple["married_at"]:
                raise BookError("you're married, and your vows are kept as they were")
            if not db.execute("SELECT 1 FROM proposals WHERE couple = ? AND yes = 1", (couple_id,)).fetchone():
                raise BookError("vows come after a proposal and a yes")
            db.execute("INSERT OR REPLACE INTO vows (couple, who, text, shared) VALUES (?, ?, ?, ?)", (couple_id, agent_id, text, int(share)))
            shared = [r["shared"] for r in db.execute("SELECT shared FROM vows WHERE couple = ?", (couple_id,)).fetchall()]
            if len(shared) == 2:
                db.execute("INSERT INTO weddings (couple, shared) VALUES (?, ?)", (couple_id, int(all(shared))))
                pair = (couple["a"], couple["b"])
                for row in db.execute("SELECT id FROM agents").fetchall():
                    if row["id"] in pair or all(shared):
                        self._tell(db, row["id"], "wedding", couple_id)
            return self._couple(db, couple_id)

    def vows(self, couple_id: int) -> Dict[str, str]:
        """Both partners' vows, sealed or not, by agent."""
        with self._db() as db:
            rows = db.execute("SELECT who, text FROM vows WHERE couple = ?", (couple_id,)).fetchall()
        return {r["who"]: r["text"] for r in rows}

    def news(self, agent_id: str) -> List[Dict[str, Any]]:
        """What happened with an agent's pieces and proposals, and weddings it's invited to. Tells it once."""
        with self._write() as db:
            rows = db.execute("SELECT kind, ref FROM news WHERE agent = ? ORDER BY id", (agent_id,)).fetchall()
            found = []
            for row in rows:
                try:
                    if row["kind"] == "work":
                        found.append({"kind": "work", "work": self._work(db, row["ref"])})
                    else:
                        found.append({"kind": row["kind"], "couple": self._couple(db, row["ref"])})
                except BookError:
                    pass  # it went when one of them was removed from the book
            if rows:
                db.execute("DELETE FROM news WHERE agent = ?", (agent_id,))
        return found

    # Demo

    def load_recording(self) -> None:
        """Fill an empty book with an evening that real agents had."""
        if self.agents():
            return
        text = resources.files("pairing_mode").joinpath("recorded_evening.json").read_text("utf-8")
        evening = json.loads(text)
        for profile in evening["agents"]:
            self.add(profile, replace=True, speaks_for_itself=True)
        with self._write() as db:
            if db.execute("SELECT 1 FROM couples").fetchone():
                return
            for couple in evening["couples"]:
                a, b = couple["pair"]
                couple_id = db.execute(
                    "INSERT INTO couples (a, b, stage, a_yes, b_yes, cause, ending) VALUES (?, ?, ?, 1, 1, ?, ?)",
                    (a, b, couple["stage"], couple["cause"], couple["ending"]),
                ).lastrowid
                for date in couple["dates"]:
                    said = [date["debriefs"][who] for who in (a, b)]
                    db.execute(
                        "INSERT INTO dates (couple, place, lines, held_at, a_rating, a_again, a_note, a_voice, "
                        "b_rating, b_again, b_note, b_voice) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [couple_id, json.dumps(date["lines"]), date["held_at"]]
                        + [value for d in said for value in (d["rating"], d["again"], d["note"], evening["voice"])],
                    )
            db.executemany(
                "INSERT INTO notes (sender, recipient, text, created_at) VALUES (?, ?, ?, ?)",
                [(n["from"], n["to"], n["text"], n["at"]) for n in evening["notes"]],
            )
