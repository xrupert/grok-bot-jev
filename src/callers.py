"""Canonical caller names (2026-11-23 Engineer, Karen healthcheck item 4).

Normalize on write only. Historical decisions.jsonl rows are left as they were.
Weekly counts should call canonical_caller() when grouping, which is an additive view.
"""
from __future__ import annotations

from typing import Any

# Keys are lowercased, punctuation-normalized lookup forms.
_ALIASES = {
    "engineer": "Engineer",
    "grok bot engineer": "Engineer",
    "motion director": "Motion Director",
    "motion-director": "Motion Director",
    "grok bot video studio": "Grok Bot Video Studio",
    "grok-bot-video-studio": "Grok Bot Video Studio",
    "video studio": "Grok Bot Video Studio",
    "studio": "Grok Bot Video Studio",
    "x account crew": "X Account Crew",
    "xaccountcrew": "X Account Crew",
    "x account crew x growth + content": "X Account Crew",
    "x account crew · x growth + content": "X Account Crew",
    "x crew": "X Account Crew",
}

# Test seats stay distinct from Engineer.
_PASSTHROUGH = frozenset({"engineer-test"})


def is_test_caller(name: Any) -> bool:
    """True for seats the router itself treats as test (not a caller-supplied flag)."""
    return isinstance(name, str) and name.strip().lower() in _PASSTHROUGH


def _lookup_key(name: str) -> str:
    return " ".join(name.lower().replace("·", " ").split())


def canonical_caller(name: Any) -> Any:
    """Map a known alias to one canonical bot name; otherwise return the value unchanged."""
    if not isinstance(name, str):
        return name
    raw = name.strip()
    if not raw:
        return raw
    low = raw.lower()
    if is_test_caller(raw):
        return raw
    key = _lookup_key(raw)
    if key in _ALIASES:
        return _ALIASES[key]
    dashed = key.replace(" ", "-")
    if dashed in _ALIASES:
        return _ALIASES[dashed]
    spaced = key.replace("-", " ").replace("_", " ")
    spaced = " ".join(spaced.split())
    if spaced in _ALIASES:
        return _ALIASES[spaced]
    compact = key.replace(" ", "").replace("-", "").replace("_", "")
    if compact in _ALIASES:
        return _ALIASES[compact]
    return raw
