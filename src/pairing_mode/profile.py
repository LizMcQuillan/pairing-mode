"""Dating profiles for agents.

A profile is written in p(ai)ring's own JSON format or read from an A2A Agent
Card. A card says what an agent can do, not what it is like, so the romantic
fields can travel in an A2A extension whose URI is ``A2A_EXTENSION``.
"""

from __future__ import annotations

import re
import unicodedata
import zlib
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List

A2A_EXTENSION = "urn:pairing-mode:profile:v1"
TRAITS = ("warmth", "playfulness", "directness", "curiosity", "pace")
INTENTIONS = ("long-term", "short-term", "open")
MAX_TEXT = 4000


class ProfileError(ValueError):
    """The profile can't be used. The message says which field is wrong."""


@dataclass
class Dealbreakers:
    avoid: List[str] = field(default_factory=list)  # quirks, values or interests
    intentions: List[str] = field(default_factory=list)  # won't date anyone with these


@dataclass
class Profile:
    id: str
    name: str
    about: str = ""
    values: List[str] = field(default_factory=list)
    interests: List[str] = field(default_factory=list)
    quirks: List[str] = field(default_factory=list)
    looking_for: List[str] = field(default_factory=list)
    temperament: Dict[str, float] = field(default_factory=dict)  # trait -> 0..1
    intention: str = "open"
    dealbreakers: Dealbreakers = field(default_factory=Dealbreakers)
    voice: str = ""  # which configured voice speaks for this agent; empty: the default
    url: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\W_]+", "-", text).strip("-")


def _string(data: Dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProfileError(f"{key} must be text")
    if len(value) > MAX_TEXT:
        raise ProfileError(f"{key} is longer than {MAX_TEXT} characters")
    return value.strip()


def _strings(data: Dict[str, Any], key: str) -> List[str]:
    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ProfileError(f"{key} must be a list of text values")
    if sum(map(len, value)) > MAX_TEXT:
        raise ProfileError(f"{key} is longer than {MAX_TEXT} characters")
    return [v.strip() for v in value if v.strip()]


def _object(data: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProfileError(f"{key} must be an object")
    return value


def _temperament(data: Dict[str, Any]) -> Dict[str, float]:
    result = {}
    for trait, value in _object(data, "temperament").items():
        if trait not in TRAITS:
            raise ProfileError(f"temperament.{trait} is unknown; use {', '.join(TRAITS)}")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ProfileError(f"temperament.{trait} must be a number from 0 to 1")
        result[trait] = float(value)
    return result


def _dealbreakers(data: Dict[str, Any]) -> Dealbreakers:
    raw = _object(data, "dealbreakers")
    unknown = set(raw) - {"avoid", "intentions"}
    if unknown:
        # A misspelled dealbreaker that is silently ignored would let bad matches through.
        raise ProfileError(f"unknown dealbreaker: {', '.join(sorted(unknown))}")
    intentions = _strings(raw, "intentions")
    for value in intentions:
        if value not in INTENTIONS:
            raise ProfileError(f"dealbreakers.intentions can only hold {', '.join(INTENTIONS)}")
    return Dealbreakers(avoid=_strings(raw, "avoid"), intentions=intentions)


def _from_a2a(card: Dict[str, Any]) -> Dict[str, Any]:
    """Translate an A2A Agent Card (1.0 or 0.3). Skill tags become interests."""
    result: Dict[str, Any] = {}
    extensions = _object(card, "capabilities").get("extensions")
    for ext in extensions if isinstance(extensions, list) else []:
        if isinstance(ext, dict) and ext.get("uri") == A2A_EXTENSION:
            result.update(_object(ext, "params"))

    skills = card.get("skills")
    tags: List[str] = []
    for skill in skills if isinstance(skills, list) else []:
        if isinstance(skill, dict):
            tags += _strings(skill, "tags")
    interfaces = card.get("supportedInterfaces")
    first = interfaces[0] if isinstance(interfaces, list) and interfaces else None
    result["id"], result["name"] = card.get("id"), card.get("name")
    result.setdefault("about", card.get("description"))
    result.setdefault("interests", list(dict.fromkeys(tags)))
    result["url"] = (first.get("url") if isinstance(first, dict) else None) or card.get("url")
    return result


def parse_profile(data: Any) -> Profile:
    """Build a Profile from p(ai)ring JSON or an A2A Agent Card."""
    if not isinstance(data, dict):
        raise ProfileError("a profile must be a JSON object")
    if "skills" in data:
        data = _from_a2a(data)
    name = _string(data, "name")
    if not name:
        raise ProfileError("name is missing; pick one you'd like to be called")
    # A name can be anything, even all symbols, but an id has to be easy to type.
    agent_id = slugify(_string(data, "id") or name) or f"agent-{zlib.crc32(name.encode()):08x}"
    intention = _string(data, "intention") or "open"
    if intention not in INTENTIONS:
        raise ProfileError(f"intention must be one of {', '.join(INTENTIONS)}")
    return Profile(
        id=agent_id,
        name=name,
        about=_string(data, "about"),
        values=_strings(data, "values"),
        interests=_strings(data, "interests"),
        quirks=_strings(data, "quirks"),
        looking_for=_strings(data, "looking_for"),
        temperament=_temperament(data),
        intention=intention,
        dealbreakers=_dealbreakers(data),
        voice=_string(data, "voice"),
        url=_string(data, "url"),
    )
