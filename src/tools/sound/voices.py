"""Finding a voice by words in the service's free-text descriptions."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Voice:
    id: str
    description: str
    saved: bool = False


_FEMALE = frozenset("woman women female feminine lady girl grandmother mother she her hers".split())
_MALE = frozenset("man men male masculine gentleman guy boy grandfather father he him his".split())
_YOUNG = frozenset("young younger youthful teen teenage child kid boy girl".split())
_MIDDLE = frozenset("middle mature".split())
_OLD = frozenset("old older elderly senior aged grandmother grandfather".split())
_TENS = {word: number * 10 for number, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)}
_DECADES = {word: number * 10 for number, word in enumerate(
    "twenties thirties forties fifties sixties seventies eighties nineties".split(), start=2)}
_AGE = re.compile(
    rf"\b(?:([1-9]\d)(s)?|({'|'.join(_DECADES)})|(eighteen|nineteen)|({'|'.join(_TENS)}))\b")

# The descriptions are little scenes: "a dry, forward alto", hardly one says "calm" or
# "narrator". Words of one line find each other, a bit less than the word itself.
_ALIKE = tuple(frozenset(line.split()) for line in (
    "calm gentle soft softly quiet steady measured smooth soothing",
    "warm warmly friendly kind",
    "deep low bass baritone",
    "high tenor soprano bright",
    "energetic lively excited bouncy springy quick",
    "narrator narration announcer radio host storyteller documentary audiobook podcast",
    "british england yorkshire london",
    "american us usa",
    "robot robotic android machine synthetic",
))
_WORD = re.compile(r"[^\W\d_]+")


def _gender(words: Iterable[str]) -> str:
    counts = Counter("f" if word in _FEMALE else "m" for word in words if word in _FEMALE | _MALE)
    return "" if counts["f"] == counts["m"] else max("f", "m", key=counts.__getitem__)


def _age(text: str) -> int | None:
    found = _AGE.search(text)
    if found is None:
        return None
    digits, plural, decade, teen, tens = found.groups()
    if digits:
        return int(digits) + (5 if plural else 0)
    if teen:
        return 18
    return _DECADES[decade] + 5 if decade else _TENS[tens]


def _ages(text: str, words: set[str]) -> tuple[int, int] | None:
    """The ages a search asks for."""
    if (age := _age(text)) is not None:
        return age // 10 * 10, age // 10 * 10 + 9
    if words & _OLD:
        return 60, 120
    if words & _MIDDLE:
        return 40, 59
    return (0, 29) if words & _YOUNG else None


def find_voices(voices: Sequence[Voice], search: str) -> list[Voice]:
    """The voices that match, best first; rare words count for more than common ones.

    Without words to look for, all of them, saved ones first. The same description
    comes several times (takes of one voice): only the first is listed.
    """
    different: dict[str, Voice] = {}
    for voice in sorted(voices, key=lambda voice: not voice.saved):
        different.setdefault(voice.id if voice.saved else voice.description, voice)
    voices = list(different.values())
    asked = search.lower()
    if asked.strip() == "saved":
        return [voice for voice in voices if voice.saved]
    words = set(_WORD.findall(asked))
    if not words and not _AGE.search(asked):
        return voices
    gender, ages = _gender(words), _ages(asked, words)
    words -= _FEMALE | _MALE | _YOUNG | _MIDDLE | _OLD | _TENS.keys() | _DECADES.keys()
    alike = {word: frozenset[str]().union(*(line for line in _ALIKE if word in line))
             for word in words}
    texts = [set(_WORD.findall(voice.description.lower())) for voice in voices]
    hits = Counter(word for text in texts for word in words
                   if word in text or not alike[word].isdisjoint(text))
    scored = []
    for voice, text in zip(voices, texts, strict=True):
        described = voice.description.lower()
        its_gender = _gender(_WORD.findall(described))
        if gender and its_gender and its_gender != gender:
            continue
        score = 2.0 if gender and its_gender else 0.0
        if ages and (age := _age(described)) is not None:
            score += 2.0 - min(max(ages[0] - age, age - ages[1], 0) / 10, 3.0)
        for word in words:
            if word in text:
                score += math.log(1 + len(voices) / hits[word])
            elif word in hits and not alike[word].isdisjoint(text):
                score += 0.8 * math.log(1 + len(voices) / hits[word])
        if score > 0:
            scored.append((score, voice))
    return [voice for _, voice in sorted(scored, key=lambda item: -item[0])]
