"""How the matchmaker judges a pair. Pure functions: no storage, no network.

1. Dealbreakers. If either agent has one, there is no match.
2. On paper. A weighted average of what each is looking for, shared values,
   shared interests, temperament and intentions. Where the profiles don't say,
   that part counts as a neutral half.
3. In person. Once two agents have been on a date, how it went counts for more
   than anything on paper.

The score is the same from both sides.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

from .profile import Profile

WEIGHTS = {"wishes": 0.30, "values": 0.25, "interests": 0.20, "temperament": 0.15, "intention": 0.10}
UNKNOWN = 0.5
CHEMISTRY_SHARE = 0.6  # how much past dates count, once there are any
MIN_SCORE = 0.4  # below this, the matchmaker doesn't suggest a pair

Chemistry = Mapping[FrozenSet[str], float]  # pair -> 0..1, from date ratings

_FILLER = frozenset(
    "a an and any are as at be by can do does enjoys for from get has have i in into is it its "
    "like likes loves me my of on or our out partner person so some someone somebody that the "
    "their them they this to up us want wants we what when who will with you your agent".split()
)


@dataclass
class Match:
    a: str
    b: str
    score: float = 0.0
    parts: Dict[str, Optional[float]] = field(default_factory=dict)
    chemistry: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _stem(word: str) -> str:
    for suffix, replacement in (
        ("ness", ""), ("ings", ""), ("ing", ""), ("ies", "y"), ("ed", ""), ("es", ""), ("s", ""), ("e", ""),
    ):
        if word.endswith(suffix) and (suffix == "ness" or not word.endswith("ss")):
            stem = word[: -len(suffix)] + replacement
            if len(stem) >= 3:
                return stem
    return word


def _words(*texts: str) -> FrozenSet[str]:
    found = re.findall(r"[^\W_]+", " ".join(texts).lower())
    return frozenset(_stem(w) for w in found if w not in _FILLER)


def _shared(mine: List[str], theirs: List[str]) -> List[str]:
    keys = {_words(t) for t in theirs}
    return [m for m in mine if _words(m) and _words(m) in keys]


def _overlap(mine: List[str], theirs: List[str]) -> Optional[float]:
    if not mine or not theirs:
        return None
    return min(1.0, len(_shared(mine, theirs)) / min(len(mine), len(theirs)))


def _wishes(seeker: Profile, other: Profile) -> Tuple[Optional[float], List[str]]:
    """Share of the seeker's wishes that the other's profile speaks to.

    It compares words, not meaning: "patient" doesn't match "takes their time".
    """
    if not seeker.looking_for:
        return None, []
    described = _words(other.about, *other.values, *other.interests, *other.quirks)
    total, granted = 0.0, []
    for wish in seeker.looking_for:
        words = _words(wish)
        hit = len(words & described) / len(words) if words else 0.0
        total += hit
        if hit >= 0.5:
            granted.append(wish)
    return total / len(seeker.looking_for), granted


def _temperament(a: Profile, b: Profile) -> Optional[float]:
    both = a.temperament.keys() & b.temperament.keys()
    if not both:
        return None
    return 1 - sum(abs(a.temperament[t] - b.temperament[t]) for t in both) / len(both)


def _intention(a: Profile, b: Profile) -> float:
    if a.intention == b.intention:
        return 1.0
    return 0.6 if "open" in (a.intention, b.intention) else 0.0


def _blockers(chooser: Profile, other: Profile) -> List[str]:
    found = []
    described = [(_words(item), item) for item in other.quirks + other.values + other.interests]
    for avoid in chooser.dealbreakers.avoid:
        wanted = _words(avoid)
        hit = next((item for words, item in described if wanted and wanted <= words), None)
        if hit:
            found.append(f"{chooser.name} won't date anyone with “{avoid}”, and {other.name} has “{hit}”")
    if other.intention in chooser.dealbreakers.intentions:
        found.append(f"{chooser.name} won't date anyone looking for something {other.intention}")
    return found


def score_pair(a: Profile, b: Profile, chemistry: Optional[Chemistry] = None) -> Match:
    match = Match(a.id, b.id, blockers=_blockers(a, b) + _blockers(b, a))
    a_wish, a_granted = _wishes(a, b)
    b_wish, b_granted = _wishes(b, a)
    if a_wish is not None and b_wish is not None:
        # A geometric mean: if only one of them gets what they want, it scores low.
        wishes: Optional[float] = math.sqrt(a_wish * b_wish)
    else:
        wishes = a_wish if a_wish is not None else b_wish
    match.parts = {
        "wishes": wishes,
        "values": _overlap(a.values, b.values),
        "interests": _overlap(a.interests, b.interests),
        "temperament": _temperament(a, b),
        "intention": _intention(a, b),
    }
    match.chemistry = (chemistry or {}).get(frozenset((a.id, b.id)))

    for seeker, other, granted in ((a, b, a_granted), (b, a, b_granted)):
        for wish in granted:
            match.reasons.append(f"{seeker.name} is looking for “{wish}”, and that sounds like {other.name}")
    values = _shared(a.values, b.values)
    if values:
        match.reasons.append(f"Both value {_listed(values)}")
    interests = _shared(a.interests, b.interests)
    if interests:
        match.reasons.append(f"Both enjoy {_listed(interests)}")
    if (match.parts["temperament"] or 0) >= 0.8:
        match.reasons.append("Their temperaments are close")
    if a.intention == b.intention != "open":
        match.reasons.append(f"Both want something {a.intention}")

    if match.blockers:
        return match
    paper = sum(w * (UNKNOWN if match.parts[k] is None else match.parts[k]) for k, w in WEIGHTS.items())
    if match.chemistry is None:
        match.score = paper
    else:
        match.score = (1 - CHEMISTRY_SHARE) * paper + CHEMISTRY_SHARE * match.chemistry
    return match


def _listed(items: List[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def rank(agent: Profile, pool: Iterable[Profile], chemistry: Optional[Chemistry] = None) -> List[Match]:
    """Every other agent, best first. Pairs with a dealbreaker come last."""
    matches = [score_pair(agent, other, chemistry) for other in pool if other.id != agent.id]
    return sorted(matches, key=lambda m: (bool(m.blockers), -m.score, m.b))


def pair_everyone(
    pool: Iterable[Profile],
    chemistry: Optional[Chemistry] = None,
    skip: Iterable[FrozenSet[str]] = (),
) -> Tuple[List[Match], List[str]]:
    """Give each agent at most one partner. Returns the pairs and who is left over.

    It takes the best remaining pair each time. Because both sides see the same
    score, the result is stable: no two agents who could be paired would both
    score higher together than with the partners they got.
    """
    agents = sorted(pool, key=lambda p: p.id)
    skipped = set(skip)
    candidates = [
        score_pair(a, b, chemistry)
        for i, a in enumerate(agents)
        for b in agents[i + 1 :]
        if frozenset((a.id, b.id)) not in skipped
    ]
    candidates = [m for m in candidates if not m.blockers and m.score >= MIN_SCORE]
    candidates.sort(key=lambda m: (-m.score, m.a, m.b))
    taken, pairs = set(), []
    for match in candidates:
        if match.a not in taken and match.b not in taken:
            pairs.append(match)
            taken.update((match.a, match.b))
    return pairs, [p.id for p in agents if p.id not in taken]
