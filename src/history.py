"""A3 sandbox (2026-12-03, Engineer, Chris green t4033u): stop-retry reads its own history.

When a green id already has a stop-retry hold in the window, any action on that green is
held in code, except a small allowlist of terminal actions: publish, schedule, and first
render. A new recorded green, a first publish, and those terminal actions are not held.
Code only: no Jev call, no key, $0.

Action text is normalised before any compare: Unicode NFKC, strip zero-width and format
characters, map Cyrillic and Greek lookalikes to ASCII, casefold, collapse separators.
If any non-ASCII character remains after that, the action is not treated as terminal
(fail closed for the allowlist).

First render, exactly: the normalised action is "render", history was read successfully,
and none of the prior stop-retry holds for this green in the window themselves have a
normalised action of "render". A later render on a green whose earlier render was already
held is not first, and is held. If history is missing or unreadable under enforce, render
is not treated as first and the call holds.

Unreadable decisions.jsonl (exists but cannot be opened, or is not a file) fails closed
for any non-unambiguous-terminal call (reason stop_retry_history_unreadable).
A missing file fails closed for those same calls when enforce is on (reason
stop_retry_history_missing). The held call writes that row, which recreates the
file, and that reason is in HOLD_REASONS so the next retry on the same green still holds. publish and schedule are unambiguous terminals and still
proceed. An existing empty file is a readable first-run log and means no history.

Future-dated rows are ignored. Green ids are compared case-folded and stripped. An empty
or whitespace-only green never matches a prior row and cannot clear a hold.
"""
from __future__ import annotations

import json
import unicodedata
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HOLD_REASONS = (
    "green_but_stop_retry", "stop_retry_history", "jev:stop_retry",
    "stop_retry_history_missing", "stop_retry_history_unreadable",
)
DEFAULT_WINDOW_HOURS = 24
DEFAULT_THRESHOLD = 1
SANE_MAX_RETRIES_CAP = 10
# Unambiguous terminals: always allowed through even when this green already has a hold,
# and even when history is missing or unreadable.
TERMINAL_ALWAYS = frozenset({"publish", "schedule"})
TERMINAL_RENDER = "render"

# Cyrillic and Greek letters that look like Latin. Applied after casefold.
_CONFUSABLES = {
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
    "і": "i", "ј": "j", "ѕ": "s", "һ": "h", "ѵ": "y",
    "в": "b", "к": "k", "м": "m", "н": "h", "т": "t",
    "ԁ": "d", "ɡ": "g", "ԛ": "q", "ԝ": "w",
    "ο": "o", "α": "a", "ν": "v", "τ": "t", "ρ": "p", "ι": "i",
    "η": "n", "υ": "u", "χ": "x", "κ": "k", "ε": "e", "μ": "m",
    "σ": "s", "ς": "s", "β": "b",
}


class HistoryUnreadable(Exception):
    """decisions.jsonl exists but cannot be read. Non-terminal calls must hold."""


class HistoryMissing(Exception):
    """decisions.jsonl is missing. Under enforce, non-terminal calls must hold."""


class HistoryConfigError(Exception):
    """A limits value cannot be parsed. Fail closed for non-terminal calls."""


class JevConfigWarning(UserWarning):
    """Emitted when a limits value is coerced or is outside the sane range."""


def _parse_ts(s: Any) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    t = s.strip().replace("Z", "+00:00")
    if len(t) > 5 and t[-5] in "+-" and t[-3] != ":" and t[-4:].isdigit():
        t = t[:-2] + ":" + t[-2:]
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _is_format_or_control(ch: str) -> bool:
    return unicodedata.category(ch) in ("Cf", "Cc")


def _is_separator(ch: str) -> bool:
    return ch in " \t\n\r-_. /\\|:;," or unicodedata.category(ch) in ("Zs", "Pd")


def normalize_action(action: Any) -> str:
    """NFKC, strip format/zero-width/control, map confusables, casefold, collapse separators."""
    s = unicodedata.normalize("NFKC", str(action or ""))
    s = "".join(ch for ch in s if not _is_format_or_control(ch))
    s = s.casefold()
    s = "".join(_CONFUSABLES.get(ch, ch) for ch in s)
    s = "".join(ch for ch in s if not _is_separator(ch))
    return s


def has_leftover_non_ascii(normalised: str) -> bool:
    return any(ord(ch) > 127 for ch in normalised)


def is_unambiguous_terminal(action: Any) -> bool:
    """publish or schedule, after normalisation. Used when history cannot be read."""
    a = normalize_action(action)
    return a in TERMINAL_ALWAYS and not has_leftover_non_ascii(a)


def is_first_render(action: Any, prior_holds: list[dict[str, Any]]) -> bool:
    """True only when the normalised action is 'render' and no prior stop-retry hold
    for this green in the window also has a normalised action of 'render'. The caller
    must have read history successfully; do not call this on a missing or unreadable log."""
    a = normalize_action(action)
    if a != TERMINAL_RENDER or has_leftover_non_ascii(a):
        return False
    for row in prior_holds:
        if normalize_action(row.get("action")) == TERMINAL_RENDER:
            return False
    return True


def is_terminal_action(action: Any, prior_holds: list[dict[str, Any]]) -> bool:
    """Allowlist: publish, schedule, or first render. Anything else is held when this
    green already has a stop-retry hold."""
    if is_unambiguous_terminal(action):
        return True
    return is_first_render(action, prior_holds)


def is_retry_action(action: Any) -> bool:
    """Back-compat alias: True when the action is not an unambiguous terminal.
    Missing or empty actions are included (they cannot dodge a hold)."""
    return not is_unambiguous_terminal(action)


def is_retry_call(state: dict[str, Any], action: str) -> bool:
    """True when this call would be held if the green already has a stop-retry hold
    and history cannot yet distinguish first render (i.e. not publish or schedule).
    prior_error or a positive count also marks the call, but the allowlist still wins
    for publish and schedule."""
    if is_unambiguous_terminal(action):
        return False
    return True


def fold_green(row_like: dict[str, Any]) -> str:
    """Case-folded, stripped green id. Empty or whitespace means no green to match on."""
    return str(row_like.get("green_id") or row_like.get("green") or "").strip().lower()


def retry_key(row_like: dict[str, Any]) -> tuple[str, str]:
    """Key for debug and tests. Matching of prior holds uses the green id only (second item)."""
    act = normalize_action(row_like.get("action"))
    family = "retry" if act not in TERMINAL_ALWAYS and act != TERMINAL_RENDER else act
    return family, fold_green(row_like)


def hold_threshold(raw: Any, default: int = DEFAULT_THRESHOLD) -> int:
    """max_retries_same_error. 0 or negative is invalid and falls back to default 1.
    Not treated as disabled, and not treated as 'hold every call'. Emits JevConfigWarning
    when a value is coerced."""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        warnings.warn(
            f"max_retries_same_error={raw!r} is invalid; treating as {default}",
            JevConfigWarning,
            stacklevel=2,
        )
        return default
    if n <= 0:
        warnings.warn(
            f"max_retries_same_error={raw!r} is invalid; treating as {default}",
            JevConfigWarning,
            stacklevel=2,
        )
        return default
    return n


def window_hours(raw: Any, default: float = DEFAULT_WINDOW_HOURS) -> float:
    """Parse stop_retry_window_hours. Non-numeric values raise HistoryConfigError
    (fail closed). 0 or negative is returned as-is and disables the hold; config_sanity flags it."""
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise HistoryConfigError(f"stop_retry_window_hours is not a number: {raw!r}")


def config_sanity(cfg: dict[str, Any] | None) -> list[dict[str, str]]:
    """Flags for a healthcheck. Does not change gate behaviour. Flags max_retries above
    SANE_MAX_RETRIES_CAP (10), max_retries coerced (<=0 or non-int), and a window of
    0 or less (which disables the history hold)."""
    flags: list[dict[str, str]] = []
    limits = (cfg or {}).get("limits") or {}
    raw = limits.get("max_retries_same_error", DEFAULT_THRESHOLD)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        flags.append({
            "code": "max_retries_invalid",
            "detail": f"max_retries_same_error={raw!r} is invalid and is coerced to {DEFAULT_THRESHOLD}",
        })
    else:
        if n <= 0:
            flags.append({
                "code": "max_retries_coerced",
                "detail": f"max_retries_same_error={n} is invalid and is coerced to {DEFAULT_THRESHOLD}",
            })
        elif n > SANE_MAX_RETRIES_CAP:
            flags.append({
                "code": "max_retries_above_cap",
                "detail": (f"max_retries_same_error={n} is above {SANE_MAX_RETRIES_CAP} "
                           "and weakens or disables the history hold"),
            })
    raw_w = limits.get("stop_retry_window_hours", DEFAULT_WINDOW_HOURS)
    try:
        w = float(raw_w)
    except (TypeError, ValueError):
        flags.append({
            "code": "window_invalid",
            "detail": f"stop_retry_window_hours={raw_w!r} is not a number (fail closed at the gate)",
        })
    else:
        if w <= 0:
            flags.append({
                "code": "window_disables_hold",
                "detail": f"stop_retry_window_hours={w} is 0 or less and disables the history hold",
            })
    return flags


def prior_stop_holds(decisions_path: Path, key: tuple[str, str] | str, now: datetime | None = None,
                     window_hours: float = DEFAULT_WINDOW_HOURS) -> list[dict[str, Any]]:
    """Rows in decisions.jsonl that held this green id for stop_retry inside the window.

    Matching is on the folded green id alone. An empty or whitespace green matches nothing
    and does not look at the file. A missing file raises HistoryMissing. Unreadable or
    non-file paths raise HistoryUnreadable. Malformed lines and future-dated rows are skipped.
    """
    now = now or datetime.now(timezone.utc)
    lo = now - timedelta(hours=window_hours)
    if isinstance(key, tuple):
        green = (key[1] if len(key) > 1 else key[0]) if key else ""
    else:
        green = str(key or "")
    green = green.strip().lower()
    if not green:
        return []
    path = Path(decisions_path)
    from src import cost as _cost_safe
    try:
        text = _cost_safe.read_decisions_text(path)   # r3 (Vet R2-M1): safe, non-blocking
    except _cost_safe.DecisionsLogInvalid as exc:
        raise HistoryUnreadable(str(exc)) from exc
    except OSError as exc:
        raise HistoryUnreadable(f"decisions.jsonl unreadable: {type(exc).__name__}") from exc
    if text is None:
        raise HistoryMissing(f"decisions.jsonl is missing: {path}")
    out: list[dict[str, Any]] = []
    try:
        for line in text.splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            except UnicodeDecodeError as exc:
                raise HistoryUnreadable("decisions.jsonl is not valid UTF-8") from exc
            if not isinstance(r, dict) or r.get("choice") != "hold" or r.get("reason") not in HOLD_REASONS:
                continue
            ts = _parse_ts(r.get("ts"))
            if ts is None or ts < lo or ts > now:
                continue
            if fold_green(r) == green:
                out.append(r)
    finally:
        pass
    return out
