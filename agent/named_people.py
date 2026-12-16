"""People named with a role in user text ("the owners are Nicole Curcio and Nick Di Biase").

Kynver bug #d3c91699: names Will gave Forge were lost twice, once because nothing saved them to Contacts
and once because context compaction summarised them away. Deterministic regex, no model call; shared by
the compaction anchor (agent/context_compressor.py) and the Kynver plugin's contact-capture gate.
"""

from __future__ import annotations

import re

_PERSON_ROLES = (
    r"co-owner|homeowner|owner|landlord|tenant|client|customer|vendor|supplier|subcontractor|contractor|"
    r"plumber|electrician|cleaner|handyman|inspector|adjuster|lawyer|attorney|accountant|bookkeeper|realtor|"
    r"broker|lender|buyer|seller|partner|property manager|manager|guest"
)
_PERSON_ROLE = rf"(?i:{_PERSON_ROLES})s?"
_PERSON_WORD = r"[A-Z][a-z\u00C0-\u017F]+(?:['\u2019-][A-Z]?[a-z\u00C0-\u017F]+)?"
_PERSON_NAME = rf"{_PERSON_WORD}(?:\s+(?:(?:[Dd]i|[Dd]e|[Dd]a|[Dd]el|[Vv]an|[Vv]on|[Ll]a|[Ll]e|[Dd]u)\s+)?{_PERSON_WORD}){{1,3}}"
_PERSON_LIST = rf"{_PERSON_NAME}(?:\s*(?:,\s*(?:and\s+)?|\s+and\s+|\s*&\s*){_PERSON_NAME})*"
_PERSON_PATTERNS = (
    re.compile(
        rf"\b({_PERSON_ROLE})\b(?:\s+(?:of|for|at|on)\s+[^.\n:;?!]{{1,60}}?\s+(?:are|is|was|were)"
        rf"|(?:\s+(?:are|is|was|were|named|called))?)\s*[:\-\u2013\u2014=]?\s*({_PERSON_LIST})"
    ),
    re.compile(rf"({_PERSON_LIST})\s+(?:is|are|was|were)\s+(?:(?i:my|our|the|his|her|their|an?)\s+)?(?:new\s+)?({_PERSON_ROLE})\b"),
    re.compile(rf"({_PERSON_LIST}),\s+(?i:my|our|the|his|her|their|an?)\s+({_PERSON_ROLE})\b"),
)
_PERSON_SPLIT = re.compile(r"\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*")
_NOT_PERSON_WORDS = frozenset(
    "the this that my our your their his her and or also but so then ok okay yes hi hey please mr mrs ms dr "
    "is are was were here there now today "
    "llc inc ltd corp co company group property properties management services bank county city state court "
    "street st avenue ave road rd drive dr lane blvd way unit suite".split()
)
CONTACT_DETAIL_PATTERNS = (
    re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)"),
    re.compile(r"\b[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+\b"),
    re.compile(
        r"\b\d{1,6}\s+(?:[NSEW]{1,2}\s+)?(?:\d{1,3}(?:st|nd|rd|th)|[A-Z][a-z]+)(?:\s+[A-Z][a-z]+){0,2}\s+"
        r"(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Blvd|Ln|Lane|Way|Ct|Court|Pl|Place|Pkwy|Hwy)\b\.?"
    ),
)


def named_people(text: str) -> list[str]:
    """``Name (role)`` for each full name given next to a role word; first role wins, input order kept."""
    found: dict[str, str] = {}
    for n, pattern in enumerate(_PERSON_PATTERNS):
        for m in pattern.finditer(text):
            role, names = (m.group(1), m.group(2)) if n == 0 else (m.group(2), m.group(1))
            role = role.lower()
            role = role[:-1] if role.endswith("s") and role[:-1] in _PERSON_ROLES.split("|") else role
            for name in _PERSON_SPLIT.split(names):
                words = name.split()
                while len(words) > 2 and words[0].lower().rstrip(".") in _NOT_PERSON_WORDS:
                    words.pop(0)
                if not 2 <= len(words) <= 5 or any(w.lower().rstrip(".") in _NOT_PERSON_WORDS for w in words):
                    continue
                found.setdefault(" ".join(words), role)
    return [f"{name} ({role})" for name, role in found.items()]


def contact_details(text: str, limit: int = 20) -> list[str]:
    """Phones, emails and street addresses in ``text``, deduped, input order kept."""
    out: list[str] = []
    for pattern in CONTACT_DETAIL_PATTERNS:
        for m in pattern.finditer(text):
            val = m.group(0).strip().rstrip(".,;:")
            if val not in out:
                out.append(val)
    return out[:limit]
