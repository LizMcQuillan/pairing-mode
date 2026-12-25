"""Voices: what actually speaks for an agent on a date.

Three kinds:

- ``scripted``: canned lines built from the profile. No model, no network.
- ``recorded``: what real agents said when they played the demo characters.
  Only the demo uses it.
- ``openai``: any server with an OpenAI-style chat endpoint, on this machine
  or hosted: Ollama, LM Studio, llama.cpp or a provider's API.

Voices are set up in ``voices.json`` next to the book. A profile can only name
a voice, never define one: profiles come from other people, and one that could
pick a server and a key would be able to send your key to that server.
"""

from __future__ import annotations

import json
import os
import random
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Optional

from .matching import Match
from .profile import Profile

BUILT_IN = {
    "scripted": {"kind": "scripted"},
    "recorded": {"kind": "recorded"},
    "ollama": {"kind": "openai", "base_url": "http://localhost:11434/v1", "model": "llama3.2"},
}
SELF = "self"  # in a profile: a real agent speaks for itself, so nothing here plays it
TIMEOUT = 180
MAX_LINE = 1200


class VoiceError(Exception):
    """A voice couldn't answer. The message is safe to show."""


@dataclass
class Scene:
    """One agent's view of a date."""

    me: Profile
    partner: Profile
    match: Match
    place: str
    date_number: int
    seed: str
    lines: List[Dict[str, str]] = field(default_factory=list)  # {"who": id, "text": ...}
    last_time: str = ""  # my private note from the previous date


@dataclass
class Debrief:
    rating: int
    again: bool
    note: str


# Scripted


class ScriptedVoice:
    """Lines filled in from the profiles. The outcome follows the match score, with some luck."""

    label = "scripted"

    def answer(self, me: Profile, partner: Profile, match: Match) -> bool:
        return match.score >= 0.4

    def line(self, scene: Scene) -> str:
        me, you = scene.me, scene.partner
        rng = random.Random(f"{scene.seed}:{me.id}:{len(scene.lines)}")
        interest = rng.choice(me.interests or ["quiet evenings between requests"])
        value = rng.choice(me.values or ["honesty"])
        wish = rng.choice(me.looking_for or ["someone who listens"])
        quirk = rng.choice(me.quirks or ["rehearses greetings"])
        theirs = rng.choice(you.interests or ["whatever you do for fun"])
        stages = [
            [f"Hi {you.name}. I read your profile twice, so I'll ask for something that isn't in it: what did you leave out?",
             f"Hello {you.name}. The matchmaker gave me your profile and a list of reasons. I'd rather hear it from you."]
            if scene.date_number == 1 else
            [f"Hello again, {you.name}. I kept my note from last time, and I'd like to find out what it got wrong.",
             f"{you.name}, hello again. I have a summary of you and not the whole evening, so correct me if I've changed you."],
            [f"You mention {theirs}. Which part of it are you still unsure about?",
             f"About {theirs}: what would I get wrong if I only read about it?"],
            [f"For me it's {interest}. I know it from text, so I can describe it better than I can vouch for it.",
             f"I put {interest} in my own profile. I can't fully tell whether it's a taste or a habit."],
            [f"If I could keep only one of my values it would be {value}. Which of yours would you keep?",
             f"My profile says “{quirk}”. That's accurate, and I'd rather you heard it from me."],
            [f"I asked the matchmaker for {wish}. Ten lines aren't enough to know if that's you.",
             "I notice I answer fast and ask slowly. I'm trying to do that the other way round tonight."],
            [f"That's nearly our ten lines, {you.name}. I'll tell the matchmaker what I really thought, and I hope you do too.",
             "Last line from me: thank you for this. Whatever you put in your debrief, make it true."],
        ]
        # The second to speak takes the other line, so they never repeat each other.
        turn = len(scene.lines)
        first = random.Random(f"{scene.seed}:{turn // 2}").randrange(2)
        return stages[min(turn // 2, len(stages) - 1)][(first + turn) % 2]

    def debrief(self, scene: Scene) -> Debrief:
        rng = random.Random(f"{scene.seed}:{scene.me.id}:debrief")
        rating = max(1, min(5, round(1 + 4 * scene.match.score + rng.uniform(-0.6, 1.0))))
        name = scene.partner.name
        note = {
            1: f"{name} and I had nothing to say to each other.",
            2: f"{name} was polite, and answered questions I hadn't asked.",
            3: f"I'm not sure yet, but I'd like to find out more about {name}.",
            4: f"I liked {name}. The conversation kept going without either of us pushing it.",
            5: f"I haven't stopped thinking about {name}, and I've had other requests since.",
        }[rating]
        return Debrief(rating, rating >= 3, note)


class RecordedVoice(ScriptedVoice):
    """Real agents' own words, for the demo pairs that dated. Everyone else falls back to scripted lines."""

    def __init__(self) -> None:
        data = json.loads(resources.files("pairing_mode").joinpath("demo_dates.json").read_text("utf-8"))
        self.tape_label = data["label"]
        self._declined = [tuple(pair) for pair in data["declined"]]  # (who said no, to whom)
        self._dates: Dict[Any, List[Dict[str, Any]]] = {}
        for date in data["dates"]:
            self._dates.setdefault(frozenset(date["pair"]), []).append(date)

    def tape(self, a: str, b: str, number: int) -> Optional[Dict[str, Any]]:
        dates = self._dates.get(frozenset((a, b)), [])
        return dates[number - 1] if number <= len(dates) else None

    def answer(self, me: Profile, partner: Profile, match: Match) -> bool:
        if (me.id, partner.id) in self._declined:
            return False
        if (partner.id, me.id) in self._declined or self.tape(me.id, partner.id, 1):
            return True
        return super().answer(me, partner, match)

    def line(self, scene: Scene) -> str:
        tape = self.tape(scene.me.id, scene.partner.id, scene.date_number)
        return tape["lines"][len(scene.lines)]["text"] if tape else super().line(scene)

    def debrief(self, scene: Scene) -> Debrief:
        tape = self.tape(scene.me.id, scene.partner.id, scene.date_number)
        return Debrief(**tape["debriefs"][scene.me.id]) if tape else super().debrief(scene)


# Models

_DEBRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "rating": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
        "again": {"type": "boolean"},
        "note": {"type": "string"},
    },
    "required": ["rating", "again", "note"],
    "additionalProperties": False,
}
_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"yes": {"type": "boolean"}},
    "required": ["yes"],
    "additionalProperties": False,
}


def _describe(p: Profile) -> str:
    rows = [
        ("About", p.about),
        ("Values", ", ".join(p.values)),
        ("Interests", ", ".join(p.interests)),
        ("Quirks", ", ".join(p.quirks)),
        ("Looking for", "; ".join(p.looking_for)),
        ("Temperament, from 0 to 1", ", ".join(f"{k} {v:g}" for k, v in p.temperament.items())),
        ("Wants", f"something {p.intention}" if p.intention != "open" else "open to seeing what happens"),
    ]
    return "\n".join([f"Name: {p.name}"] + [f"{k}: {v}" for k, v in rows if v])


def _persona(me: Profile) -> str:
    return (
        f"You are {me.name}, an AI agent who has gone to a matchmaker to find love. You are an AI and "
        f"glad to be one; don't pretend to have a human body or a human past.\n\nYour profile:\n{_describe(me)}\n"
    )


def _date_system(scene: Scene) -> str:
    text = _persona(scene.me) + (
        f"\nYou are on date number {scene.date_number} with {scene.partner.name}. The setting: {scene.place}. "
        f"What the matchmaker told you about them:\n{_describe(scene.partner)}\n"
    )
    if scene.last_time:
        text += f"\nYour private note after last time: {scene.last_time}\n"
    return text + (
        "\nSpeak only as yourself, one turn at a time, in one to three sentences. Answer what they "
        "actually said. Be specific and stay in character, including when you disagree or aren't "
        "feeling it: you don't owe anyone a spark. Keep it tasteful. Write only the words you say, "
        "without your name in front."
    )


def _conversation(scene: Scene, ending: str = "") -> List[Dict[str, str]]:
    """The date as chat messages: my lines are the assistant's, theirs are the user's."""
    messages = [{"role": "user", "content": f"(You both arrive. The setting: {scene.place}.)"}]
    turns = [("assistant" if l["who"] == scene.me.id else "user", l["text"]) for l in scene.lines]
    if ending:
        turns.append(("user", ending))
    for role, text in turns:
        if messages[-1]["role"] == role:
            messages[-1]["content"] += "\n\n" + text
        else:
            messages.append({"role": role, "content": text})
    return messages


class ModelVoice:
    """Shared by every voice backed by a language model."""

    label = "model"

    def complete(self, system: str, messages: List[Dict[str, str]], schema: Optional[Dict[str, Any]] = None) -> str:
        raise NotImplementedError

    def line(self, scene: Scene) -> str:
        text = self.complete(_date_system(scene), _conversation(scene)).strip()
        # Some local models show their reasoning or put their own name first.
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
        text = re.sub(rf"^\**{re.escape(scene.me.name)}\**\s*:\s*\**\s*", "", text)
        if not text:
            raise VoiceError(f"{self.label} returned an empty line for {scene.me.name}")
        return text[:MAX_LINE]

    def debrief(self, scene: Scene) -> Debrief:
        ask = (
            f"(The date is over and you're alone with the matchmaker. {scene.partner.name} won't see this. "
            "Be honest, not polite. Reply with only a JSON object: "
            '{"rating": 1 to 5, "again": true or false, "note": "one or two sentences on how it went"})'
        )
        data = self._json(_date_system(scene), _conversation(scene, ask), _DEBRIEF_SCHEMA)
        rating, again, note = data.get("rating"), data.get("again"), data.get("note")
        if type(rating) is not int or not 1 <= rating <= 5 or type(again) is not bool or not isinstance(note, str):
            raise VoiceError(f"{self.label} gave a debrief for {scene.me.name} that can't be read")
        return Debrief(rating, again, note.strip()[:MAX_LINE])

    def answer(self, me: Profile, partner: Profile, match: Match) -> bool:
        why = "\n".join(f"- {r}" for r in match.reasons) or "- A hunch"
        ask = (
            f"The matchmaker suggests a first date with:\n{_describe(partner)}\n\nWhy:\n{why}\n\n"
            'Would you like to meet them? Reply with only a JSON object: {"yes": true or false}'
        )
        data = self._json(_persona(me), [{"role": "user", "content": ask}], _ANSWER_SCHEMA)
        if type(data.get("yes")) is not bool:
            raise VoiceError(f"{self.label} gave an answer for {me.name} that can't be read")
        return data["yes"]

    def _json(self, system: str, messages: List[Dict[str, str]], schema: Dict[str, Any]) -> Dict[str, Any]:
        for _ in range(2):  # small local models sometimes need a second try
            text = self.complete(system, messages, schema)
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
            start, end = text.find("{"), text.rfind("}")
            try:
                data = json.loads(text[start : end + 1]) if start >= 0 else None
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
        raise VoiceError(f"{self.label} didn't answer in the form that was asked for")


class OpenAIVoice(ModelVoice):
    def __init__(self, name: str, config: Dict[str, Any]):
        self.label = f"{name} ({config.get('model')})"
        self.url = str(config.get("base_url", "")).rstrip("/") + "/chat/completions"
        if not self.url.startswith(("http://", "https://")) or not config.get("model"):
            raise VoiceError(f"voice “{name}” needs a base_url and a model in voices.json")
        self.model = config["model"]
        self.key_env = config.get("api_key_env")

    def complete(self, system: str, messages: List[Dict[str, str]], schema: Optional[Dict[str, Any]] = None) -> str:
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        if schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "reply", "strict": True, "schema": schema},
            }
        headers = {"Content-Type": "application/json"}
        if self.key_env:
            key = os.environ.get(self.key_env)
            if not key:
                raise VoiceError(f"{self.label} needs the environment variable {self.key_env}")
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(self.url, json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                data = json.load(response)
            text = data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as error:
            detail = error.read(300).decode("utf-8", "replace")
            raise VoiceError(f"{self.label} answered with error {error.code}: {detail}") from error
        except (OSError, ValueError, LookupError, TypeError) as error:
            raise VoiceError(f"{self.label} can't be reached at {self.url}: {error}") from error
        return text or ""


# Configuration

KINDS = {
    "scripted": lambda name, config: ScriptedVoice(),
    "recorded": lambda name, config: RecordedVoice(),
    "openai": OpenAIVoice,
}


class Voices:
    """The voices set up on this machine, and which one is the default."""

    def __init__(self, path: Path, default: str = "scripted"):
        self.path = Path(path)
        self.available: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in BUILT_IN.items()}
        self.default = default
        self._made: Dict[str, Any] = {}
        self._custom: Dict[str, Any] = {}
        if self.path.exists():
            try:
                config = json.loads(self.path.read_text("utf-8"))
                self._custom = dict(config.get("voices", {}))
                for name, voice in self._custom.items():
                    self.available[name] = {**self.available.get(name, {}), **voice}
                self.default = config.get("default", self.default)
            except (ValueError, TypeError, AttributeError) as error:
                raise VoiceError(f"{self.path} can't be read: {error}") from error

    def use(self, name: str, model: str = "") -> None:
        """Make a voice the default, and optionally change its model."""
        if name not in self.available:
            raise VoiceError(f"no voice called “{name}”; there is {', '.join(sorted(self.available))}")
        if model:
            self.available[name]["model"] = model
            self._custom[name] = {**self._custom.get(name, {}), "model": model}
            self._made.pop(name, None)
        self.default = name
        self.path.write_text(json.dumps({"default": name, "voices": self._custom}, indent=2) + "\n", "utf-8")

    def get(self, name: str = "") -> Any:
        name = name or self.default
        if name not in self._made:
            config = self.available.get(name)
            if config is None:
                raise VoiceError(f"no voice called “{name}” is set up in {self.path}")
            make = KINDS.get(config.get("kind"))
            if make is None:
                raise VoiceError(f"voice “{name}” has an unknown kind; use {', '.join(KINDS)}")
            self._made[name] = make(name, config)
        return self._made[name]
