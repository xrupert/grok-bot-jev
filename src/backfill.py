"""Additive backfill tags so weekly Jev counts can skip the 11/20 Abathur handoff backfill.

Never edits or deletes decisions.jsonl rows. Tags live in a sidecar (default:
config/backfill-tags.jsonl). 2026-11-23 Engineer, Karen healthcheck item 5.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from src.config import ROOT
from src.cost import parse_ts
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DEFAULT_TAGS_PATH = ROOT / "config" / "backfill-tags.jsonl"
# Inclusive window for the 307 handoff rows Abathur (and the Primo kickoff) wrote
# on 11/20 at 1:02-1:03 PM ET. The three live (non-handoff) gates in the same
# minute are not tagged.
BACKFILL_START = datetime(2026, 11, 20, 13, 2, 0, tzinfo=ET)
BACKFILL_END = datetime(2026, 11, 20, 13, 4, 0, tzinfo=ET)
TAG = "backfill"
SOURCE = "abathur-2026-11-20"


def is_20261120_backfill_handoff(row: dict[str, Any]) -> bool:
    if row.get("decision_type") != "handoff" or (row.get("action") or "handoff") != "handoff":
        return False
    t = parse_ts(row.get("ts"))
    if t is None:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return BACKFILL_START <= t <= BACKFILL_END


def fingerprint(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "ts": row.get("ts"),
        "caller": row.get("caller"),
        "decision_type": row.get("decision_type"),
        "action": row.get("action"),
        "job": (row.get("job") or "")[:200],
        "tag": TAG,
        "source": SOURCE,
    }


def _fp_key(row: dict[str, Any]) -> tuple:
    job = row.get("job") or ""
    if not isinstance(job, str):
        job = str(job)
    return (row.get("ts"), row.get("caller"), row.get("decision_type"), row.get("action"), job[:200])


def load_tags(path: Path | None = None) -> list[dict[str, Any]]:
    path = path or DEFAULT_TAGS_PATH
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def row_is_tagged(row: dict[str, Any], tags: Iterable[dict[str, Any]]) -> bool:
    key = _fp_key(row)
    for t in tags:
        if _fp_key(t) == key and (t.get("tag") or TAG) == TAG:
            return True
    return False


def iter_rows(ledger: Path, tags_path: Path | None = None, skip_backfill: bool = True
              ) -> Iterator[dict[str, Any]]:
    tags = load_tags(tags_path) if skip_backfill else []
    if not ledger.exists():
        return
    for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        if skip_backfill and row_is_tagged(r, tags):
            continue
        yield r


def tag_rows(ledger: Path, tags_path: Path, selector: Callable[[dict[str, Any]], bool] | None = None
             ) -> int:
    """Append sidecar tags for matching rows. Never writes the ledger. Returns new tag count."""
    selector = selector or is_20261120_backfill_handoff
    existing = load_tags(tags_path)
    seen = {_fp_key(t) for t in existing}
    new_rows = []
    if ledger.exists():
        for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or not selector(r):
                continue
            fp = fingerprint(r)
            key = _fp_key(fp)
            if key in seen:
                continue
            seen.add(key)
            new_rows.append(fp)
    if new_rows:
        tags_path.parent.mkdir(parents=True, exist_ok=True)
        with tags_path.open("a", encoding="utf-8") as f:
            for r in new_rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(new_rows)
