"""A3 sandbox (2026-12-03, Engineer, t4033u): caller-side schema hints for bad_input, goal_required
and field-name mix-ups. Hints only: nothing here relaxes a rule, aliases a field or changes a
choice. Input content is never logged, only its length and a hint code."""
from __future__ import annotations

import re
from typing import Any

EXAMPLE = ("python -m src.cli '{\"caller\":\"engineer\",\"action\":\"publish\","
           "\"goal\":\"what you are about to do and why\",\"green\":\"t123u\"}'")

GOAL_ALIASES = ("task", "objective", "purpose", "reason", "description", "why", "intent", "goal_text", "prompt")
GREEN_ALIASES = ("green_id", "greenid", "green_ids", "greens", "approval", "approval_id", "chris_green")
ACTION_ALIASES = ("action_type", "act", "operation", "op", "verb")
CALLER_ALIASES = ("bot", "agent", "name", "from", "caller_name", "seat")


def classify_bad_input(raw: str | None) -> tuple[str, str]:
    """(code, human hint) for input that is not a JSON object. Never echoes the input."""
    t = (raw or "").strip()
    if not t:
        return "empty_input", "input is empty. Pass one JSON object as a single quoted argument."
    if not t.startswith("{"):
        return "not_object", "input must be one JSON object starting with '{'. Do not pass plain text or a list."
    if re.match(r"^\{\s*[A-Za-z_]+\s*:", t):
        return "unquoted_keys", ("keys are not quoted. The shell likely removed the double quotes. "
                                 "Wrap the whole JSON in single quotes and keep double quotes inside.")
    if "'" in t[:40] and '"' not in t[:40]:
        return "single_quotes", "JSON needs double quotes around keys and strings, not single quotes."
    if re.search(r",\s*[}\]]", t):
        return "trailing_comma", "remove the trailing comma before a closing brace or bracket."
    if t.count("{") != t.count("}"):
        return "unbalanced_braces", "braces do not match. The argument may be cut off by an unescaped quote in a value."
    return "invalid_json", "input is not valid JSON. Check quotes and escapes (an apostrophe in a value inside single quotes ends the shell string)."


def schema_hints(state: dict[str, Any]) -> list[str]:
    """Field-name mix-ups seen in decisions.jsonl. Returns short hints; empty when the state is clean."""
    if not isinstance(state, dict):
        return []
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    keys = {**{k: 1 for k in ctx}, **{k: 1 for k in state}}
    out: list[str] = []
    has = lambda k: isinstance(state.get(k), str) and state.get(k).strip() or isinstance(ctx.get(k), str) and ctx.get(k).strip()
    for a in GREEN_ALIASES:
        if a in keys and not has("green"):
            out.append(f"unknown field '{a}': the green field is named 'green' (not '{a}'). Without it the call has no green and needs approval.")
            break
    if not has("goal"):
        for a in GOAL_ALIASES:
            if a in keys:
                out.append(f"found '{a}' but the goal field is named 'goal'. Rename it. goal must be a non-empty string under 300 chars.")
                break
    if not has("action"):
        for a in ACTION_ALIASES:
            if a in keys:
                out.append(f"found '{a}' but the action field is named 'action'. Rename it.")
                break
    if not has("caller"):
        for a in CALLER_ALIASES:
            if a in keys:
                out.append(f"found '{a}' but the caller field is named 'caller'. Set your bot name.")
                break
    return out
