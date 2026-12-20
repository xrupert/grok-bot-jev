"""Jev spend tracking and the hard cap (2026-11-16 Engineer, Chris greens t3082s12374, t3123s12587).

The cap counts actual cost_cents only: the sum of logged Jev-call cost_cents (from r.usage) over
decisions.jsonl rows whose ts falls in the window. Estimates (est_cost_cents / budget_cents_cap)
are a pre-check against what is left and are never booked as spent (Chris t3123s12587, 11/17).

committed_cents on each new row is the amount that row counts toward the cap, which is the actual
cost_cents when present and 0 otherwise. Summing committed_cents of rows written after this change
equals what the cap counted. Historical committed_cents from 11/16-11/17 were bot estimates
(typically 5c or 50c) and are ignored by spent_cents; that is why D:554 on 11/17 12:46 PM ET
reported 8.9490c left of a 500c cap after spending cost_cents 26.051040 + old committed 465.0 =
491.051040, while a November sum of cost_cents alone is about 26.8c.

Window default: the calendar month in America/New_York. Live cap is $15 (1500c) since t3122u.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DEFAULT_CAP_CENTS = 500.0
DEFAULT_WINDOW = "calendar_month_et"
# Price per 1M tokens in USD. 0.042 input is the rate the 8787 service used (jev_decide.PRICE);
# TypeSafe returns token counts only, never a price, so this is an estimate. Config: cost.usd_per_mtok_*.
DEFAULT_USD_PER_MTOK_IN = 0.042
DEFAULT_USD_PER_MTOK_OUT = 0.0


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_ts(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    s = ts.strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def window_start(window: str, now: datetime | None = None) -> datetime | None:
    now = (now or datetime.now(timezone.utc)).astimezone(ET)
    if window in ("calendar_month_et", "month"):
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if window == "rolling_30d":
        return now - timedelta(days=30)
    if window == "all":
        return None
    raise ValueError(f"unknown cost window {window!r}")


def spent_cents(dec_path: Path, window: str = DEFAULT_WINDOW, now: datetime | None = None) -> float:
    start = window_start(window, now)
    total = 0.0
    text = read_decisions_text(dec_path)   # r3 (Vet R2-M1): safe, non-blocking
    if text is None:
        return 0.0
    for line in text.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or r.get("event") == "correction":
            continue
        if start is not None:
            t = parse_ts(r.get("ts"))
            if t is None or t < start:
                continue
        n = _num(r.get("cost_cents"))
        if n and n > 0:
            total += n
    return total


def request_estimate_cents(state: dict[str, Any]) -> float | None:
    """The larger of the call's est_cost_cents and budget_cents_cap (top level or context)."""
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    vals = [_num(src.get(k)) for src in (state, ctx) for k in ("est_cost_cents", "budget_cents_cap")]
    vals = [v for v in vals if v is not None and v >= 0]
    return max(vals) if vals else None


def cost_from_usage(usage: Any, cfg: dict[str, Any]) -> tuple[float | None, dict | None, str]:
    """-> (cost_cents, usage_dict, reason). reason is '' when cost was computed."""
    if usage is None:
        return None, None, "no_usage_from_api"
    def g(name):
        v = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    tin, tout = g("input_tokens"), g("output_tokens")
    u = {"input_tokens": tin, "output_tokens": tout}
    if tin is None and tout is None:
        return None, u, "usage_has_no_token_counts"
    c = (cfg.get("cost") or {})
    rin = float(c.get("usd_per_mtok_input", DEFAULT_USD_PER_MTOK_IN))
    rout = float(c.get("usd_per_mtok_output", DEFAULT_USD_PER_MTOK_OUT))
    usd = (tin or 0) * rin / 1e6 + (tout or 0) * rout / 1e6
    return round(usd * 100, 6), u, ""



def committed_cents_for_row(cost_cents: Any) -> float:
    """Amount this row counts toward the cap: actual cost_cents, else 0. Never an estimate."""
    n = _num(cost_cents)
    return n if n and n > 0 else 0.0


def stamp_committed(row: dict[str, Any]) -> dict[str, Any]:
    """Write committed_cents on a ledger row before it is appended."""
    row["committed_cents"] = committed_cents_for_row(row.get("cost_cents"))
    return row


def cap_settings(cfg: dict[str, Any]) -> tuple[float, str]:
    c = cfg.get("cost") or {}
    return float(c.get("cap_cents", DEFAULT_CAP_CENTS)), str(c.get("window", DEFAULT_WINDOW))

DECISIONS_MAX_BYTES = 256 * 1024 * 1024


class DecisionsLogInvalid(OSError):
    """r3 (Vet R2-M1): decisions.jsonl is a symlink, FIFO, dir, other non-regular file, or over the size cap."""


def read_decisions_text(dec_path) -> str | None:
    """Safe read of decisions.jsonl: no symlink follow, no FIFO block, regular file only, size cap.
    -> text, or None when the path is missing (ENOENT, not a dangling symlink).
    Raises DecisionsLogInvalid otherwise. Never blocks."""
    import os
    import stat as _stat
    p = os.fspath(dec_path)
    try:
        lst = os.lstat(p)
    except FileNotFoundError:
        return None
    if _stat.S_ISLNK(lst.st_mode):
        raise DecisionsLogInvalid("decisions.jsonl is a symlink")
    if not _stat.S_ISREG(lst.st_mode):
        raise DecisionsLogInvalid("decisions.jsonl is not a regular file")
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise DecisionsLogInvalid(f"decisions.jsonl unreadable: {type(exc).__name__}") from exc
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            raise DecisionsLogInvalid("decisions.jsonl is not a regular file")
        if st.st_size > DECISIONS_MAX_BYTES:
            raise DecisionsLogInvalid("decisions.jsonl over size cap")
        chunks = []
        while True:
            c = os.read(fd, 1 << 20)
            if not c:
                break
            chunks.append(c)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="replace")
