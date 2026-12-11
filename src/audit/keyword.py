"""Case-insensitive keyword matching over audit records."""

from __future__ import annotations

import json
from typing import Any


def record_contains(record: Any, keyword: str) -> bool:
    """Whether *keyword* occurs, ignoring case, in the JSON text of *record*.

    The JSON is ASCII-escaped first, as it always has been, so every keyword
    that matched before still matches. Escaping turns accented and non-Latin
    letters into ``\\uXXXX`` sequences, so a keyword containing such letters is
    also looked for in the unescaped text, where they appear as written. The
    keyword as typed decides that, not its lowercase form: some non-ASCII
    letters (the Kelvin sign) lowercase to ASCII ones.
    """
    needle = keyword.lower()
    if needle in json.dumps(record).lower():
        return True
    return not keyword.isascii() and needle in json.dumps(record, ensure_ascii=False).lower()
