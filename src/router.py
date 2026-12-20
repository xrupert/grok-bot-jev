from __future__ import annotations

from typing import Any

import hashlib
import math
import os
import json
import time
from datetime import datetime
from pathlib import Path

from src import history as _history
from src import hints as _hints
from src.config import gate_mode, load_config, resolve_decisions_path, resolve_log_path
from src.jev_client import DEFAULT_TIMEOUT_S, JevTimeout, system_one
from src import cost as _cost
from src import greens as _greens
from src.logger import log_run
from src import secrets as _secrets
from src.secrets import MissingKeyError
from src.callers import canonical_caller
from src.cost import stamp_committed


BYPASS_MARKERS = ("bypass jev", "bypass jev:", "no jev")
# Bound TypeSafe state strings so a huge goal/prior_error cannot trip HTTP 400
# max_tokens_exceeded (32k tokens for state + one question). 8000 chars is well
# under that and above any legitimate routing goal.
JEV_STATE_STR_MAX = 8000
JEV_ERROR_MAX = 400
_JEV_STATE_STR_FIELDS = ("goal", "cached_note", "prior_error", "constraints")


def _bypassed(state: dict[str, Any]) -> bool:
    raw = " ".join(
        str(state.get(k, ""))
        for k in ("goal", "raw", "user_message", "notes")
    ).lower()
    return any(m in raw for m in BYPASS_MARKERS)


def bound_jev_state(jstate: dict[str, Any]) -> dict[str, Any]:
    """Copy jstate and cap the string fields TypeSafe receives."""
    out = dict(jstate)
    for k in _JEV_STATE_STR_FIELDS:
        v = out.get(k)
        if isinstance(v, str) and len(v) > JEV_STATE_STR_MAX:
            out[k] = v[:JEV_STATE_STR_MAX]
    return out


def _redact_secrets(text: str) -> str:
    import re
    return re.sub(r"(?i)(api[_-]?key|token|secret|bearer|authorization)\s*[:=]\s*\S+", r"\1=***", text)


def _typesafe_detail(exc: BaseException) -> str:
    """Pull a short, non-secret reason out of a TypeSafe API error body."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict) and isinstance(detail.get("error_type"), str):
            return detail["error_type"].strip()[:200]
        for key in ("error", "message"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:200]
    return ""


def format_jev_error(exc: BaseException) -> str:
    """Ledger/CLI error tag. Timeouts stay jev_timeout; API errors keep the class and a short reason."""
    if isinstance(exc, MissingKeyError):
        return "key_missing"
    timed_out = isinstance(exc, (JevTimeout, TimeoutError)) or "timeout" in type(exc).__name__.lower()
    if timed_out:
        return "jev_timeout"
    parts = [f"jev_error:{type(exc).__name__}"]
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        parts.append(str(status))
    detail = _typesafe_detail(exc)
    if detail and detail not in " ".join(parts):
        parts.append(detail)
    rid = getattr(exc, "request_id", None)
    if isinstance(rid, str) and rid.strip():
        parts.append(f"request_id={rid.strip()[:80]}")
    return _redact_secrets(" ".join(parts))[:JEV_ERROR_MAX]


def _jev_route(state: dict[str, Any], cfg: dict[str, Any], log_path) -> dict[str, Any]:
    """Original Jev routing (one system_one call). Expects state["goal"] already normalized."""

    # Keep the kill-switch path dependency-free so it works during incidents.
    from typesafe_sdk import Choice, Noul, Score

    thr = cfg.get("thresholds") or {}
    limits = cfg.get("limits") or {}
    model = cfg.get("model") or "jev-latest"

    # Normalize state for Jev
    jstate = {
        "goal": state.get("goal") or state.get("raw") or "",
        "kind_hint": state.get("kind") or state.get("kind_hint") or "unknown",
        "has_cached_artifact": bool(state.get("cached_artifact")),
        "cached_note": state.get("cached_note") or "",
        "prior_error": state.get("prior_error") or "",
        "same_error_count": int(state.get("same_error_count") or 0),
        "sources_found": int(state.get("sources_found") or 0),
        "constraints": state.get("constraints") or "",
    }
    jstate = bound_jev_state(jstate)

    questions = {
        "intent": Choice(
            instructions="What kind of work does this request mainly need?",
            criteria={
                "chat": "Short answer or conversation; no tools needed",
                "lookup": "Known file/API/status check; mostly deterministic",
                "research": "Need web/search and synthesis",
                "browser": "Need interactive browser clicks",
                "coding": "Edit code / tests / repo work",
                "write": "Draft long prose/email/doc",
                "account": "Send, publish, pay, delete, change permissions",
            },
        ),
        "reuse_cache": Noul(
            instructions="Is there already a fresh enough cached result that should be reused instead of doing new heavy work?"
        ),
        "needs_subagent": Noul(
            instructions="Does this clearly need an extra specialized bot (research/browser/coding) beyond one Grok Bot turn?"
        ),
        "stop_retry": Noul(
            instructions="Given prior_error and same_error_count, should we STOP retrying the same approach?"
        ),
        "complexity": Score(
            instructions="How much Grok Bot effort is justified?",
            criteria=[
                "Trivial — one step or cached",
                "Normal — short tool use",
                "Heavy — multi-step research/browser/coding",
            ],
        ),
    }

    timeout_s = float(limits.get("jev_timeout_s", DEFAULT_TIMEOUT_S))
    result = system_one(jstate, questions, model=model, timeout_s=timeout_s)
    intent = result.choices["intent"]
    reuse = result.nouls["reuse_cache"]
    sub = result.nouls["needs_subagent"]
    stop = result.nouls["stop_retry"]
    complexity = result.scores["complexity"]

    reuse_n = float(reuse.noul)
    sub_n = float(sub.noul)
    stop_n = float(stop.noul)
    # Score 0..2 → normalize
    comp = float(complexity.score) / 2.0

    action = "proceed_full"
    reason = "default full Grok Bot work"

    if jstate["has_cached_artifact"] and reuse_n >= float(thr.get("reuse_min", 0.65)):
        action = "reuse_cache"
        reason = f"reuse_cache noul={reuse_n:.2f}"
    elif jstate["same_error_count"] >= int(limits.get("max_retries_same_error", 1)) and stop_n >= 0.55:
        action = "stop_retry"
        reason = f"stop_retry noul={stop_n:.2f} same_error_count={jstate['same_error_count']}"
    elif intent.choice == "lookup" and float(intent.confidence) >= float(thr.get("min_choice_confidence", 0.55)):
        action = "run_deterministic"
        reason = "intent=lookup"
    elif intent.choice == "chat" and float(intent.confidence) >= float(thr.get("min_choice_confidence", 0.55)):
        action = "chat_only"
        reason = "intent=chat"
    elif intent.choice == "account":
        action = "ask_human"
        reason = "account/irreversible class — require approval"
    elif sub_n >= float(thr.get("subagent_min", 0.75)):
        action = "allow_subagent"
        reason = f"needs_subagent noul={sub_n:.2f}"
    elif intent.choice in {"research", "browser"}:
        action = "research_capped"
        reason = f"cap sources at {limits.get('max_browser_sources', 5)}"

    details = {
        "intent": intent.choice,
        "intent_confidence": round(float(intent.confidence), 4),
        "intent_probs": {k: round(float(v), 4) for k, v in (intent.probabilities or {}).items()},
        "reuse_cache": round(reuse_n, 4),
        "needs_subagent": round(sub_n, 4),
        "stop_retry": round(stop_n, 4),
        "complexity_0_1": round(comp, 4),
        "max_browser_sources": int(limits.get("max_browser_sources", 5)),
    }

    out = {
        "action": action,
        "reason": reason,
        "mode": cfg.get("mode"),
        "jev_used": True,
        "details": details,
        "policy": {
            "honor_in_active_mode": True,
            "shadow_mode_is_advisory": cfg.get("mode") == "shadow",
        },
        # 2026-11-16 Engineer (t3082s12374): r.model and r.usage on every call.
        "meta": {"model": getattr(result, "model", None), "usage": getattr(result, "usage", None)},
    }
    log_run(
        log_path,
        {
            "event": "route",
            "caller": state.get("caller") or "unknown",
            "goal": jstate["goal"][:300],
            "action": action,
            "reason": reason,
            "mode": cfg.get("mode"),
            "details": details,
        },
    )
    return out


# ---- 2026-11-12 Engineer: gate modes, goal check, decisions ledger (jev-router skill) ----
# ---- 2026-11-16 Engineer, jevfix2 (Chris green t3082s12374): 0.5 floor, real green check,
#      $5 cap, cost tracking (cost_cents, model, usage), 3 s timeout, CLI writes every row. ----

class GoalError(ValueError):
    pass


class InputError(ValueError):
    """Missing caller or (in enforce mode) action. .error is the ledger/CLI error code."""

    def __init__(self, error: str, message: str = ""):
        super().__init__(message or error)
        self.error = error


ACTION_TO_CHOICE = {
    "proceed_full": "proceed", "allow_subagent": "proceed",
    "reuse_cache": "cheaper_lane", "run_deterministic": "cheaper_lane",
    "chat_only": "cheaper_lane", "research_capped": "cheaper_lane",
    "stop_retry": "hold", "ask_human": "ask_chris",
}
CAUTION = ["proceed", "cheaper_lane", "hold", "ask_chris"]
DECISION_TYPES = ("costly_action_gate", "needs_approval", "creative_qc")
DEFAULT_FLOOR = 0.5       # below: ask_chris ("ask me when it's really unsure (below 0.5)")
DEFAULT_GATE_MIN = 0.70   # 0.5 to 0.70: proceed steps down to cheaper_lane
NOT_A_GREEN = _greens.NOT_A_GREEN
GREEN_OK = ("valid", "standing")

# ---- 2026-12-03 Engineer, hole 4 (Fleet Rules v2, standing-t4014u-fleet-rules-v2): action_class ----
# Staged only. Missing class defaults to per-item. Do not infer Free from wording.
ACTION_CLASS_ALIASES = {
    "free": "free",
    "auto-post": "auto-post", "auto_post": "auto-post", "autopost": "auto-post",
    "per-item": "per-item", "per_item": "per-item", "peritem": "per-item",
    "hard-rail": "hard-rail", "hard_rail": "hard-rail", "hardrail": "hard-rail",
    "hard rail": "hard-rail",
}
NEVER_FREE_ACTIONS = frozenset({"send", "publish", "schedule", "spend", "delete", "pay"})
HARD_RAIL_ON_FREE_CLAIM = frozenset({"spend", "delete", "pay"})
LIKE_HEART_ACTIONS = frozenset({"like", "heart", "likes", "hearts"})


def extract_action_class(state: dict[str, Any]) -> Any:
    """Raw action_class from context or top-level JSON. Empty or missing -> None. Never inferred."""
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    for v in (ctx.get("action_class"), state.get("action_class")):
        if v is not None and str(v).strip():
            return v
    return None


def extract_gate_pass(state: dict[str, Any]) -> Any:
    """Explicit gate_pass only. False, empty, and placeholder words do not count."""
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    for v in (ctx.get("gate_pass"), state.get("gate_pass")):
        if v is None or v is False or v == 0:
            continue
        if isinstance(v, str) and v.strip().lower() in {"", "none", "null", "false", "no", "0", "n/a", "na"}:
            continue
        return v
    return None


def class_is_explicit(raw: Any) -> bool:
    return raw is not None and bool(str(raw).strip())


def normalize_action_class(raw: Any) -> str:
    """Map a raw class string to free | auto-post | per-item | hard-rail. Unknown -> per-item."""
    if raw is None or not str(raw).strip():
        return "per-item"
    key = " ".join(str(raw).strip().lower().replace("_", "-").split())
    if key in ACTION_CLASS_ALIASES:
        return ACTION_CLASS_ALIASES[key]
    key_nospace = key.replace(" ", "-")
    return ACTION_CLASS_ALIASES.get(key_nospace, "per-item")


def resolve_action_class(raw: Any, action: Any = "") -> tuple[str, str]:
    """-> (effective_class, override_reason). Send/publish/schedule/spend/delete can never be Free.
    Likes or hearts on simple fan comments stay Free. Do not infer Free from wording."""
    effective = normalize_action_class(raw)
    act = str(action or "").strip().lower()
    if effective == "free" and act in NEVER_FREE_ACTIONS and act not in LIKE_HEART_ACTIONS:
        if act in HARD_RAIL_ON_FREE_CLAIM:
            return "hard-rail", "never_free_action"
        return "per-item", "never_free_action"
    return effective, ""


DEFAULT_OPS_LEDGER_DIR = "/workspace/fleet-ops/p0-ledger-2026-10-22/gate-2244"


def _boot_cfg(cfg: Any) -> dict[str, Any]:
    bc = (cfg or {}).get("boot_check") if isinstance(cfg, dict) else None
    return bc if isinstance(bc, dict) else {}


def _read_only_flag(state: dict[str, Any]) -> Any:
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    for v in (ctx.get("read_only"), state.get("read_only")):
        if v is not None:
            return v
    return None


def _session_id(state: dict[str, Any]) -> str:
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    for v in (ctx.get("session_id"), state.get("session_id")):
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _ops_ledger_module(ledger_dir: str):
    """The ops ledger tooling in gate-2244. Jev does not copy its checksum or seq code: it imports it."""
    import importlib, sys as _sys
    if ledger_dir not in _sys.path:
        _sys.path.insert(0, ledger_dir)
    return importlib.import_module("ops_ledger")


def boot_check_hook(state: dict[str, Any] | None, action_class: str = "", cfg: Any = None,
                    caller: str = "") -> dict[str, Any] | None:
    """Rule 8.1 / hole 5 optional boot check (amendment 2). OFF unless config boot_check.mode is
    log_only or enforce, so the hole 4 behavior is unchanged without it. Returns None when off, else
    {status, reason, block, mode}. A Free run that says read_only=true skips boot; anything that builds,
    creates or claims an asset missing, and every other class, needs a booted row for this caller and
    session_id. A down or unreadable ops ledger (or missing tooling) lets Free read-only work through and
    blocks the rest. Never raises, never writes a booted row. Read-only is never inferred from wording."""
    bc = _boot_cfg(cfg)
    mode = str(bc.get("mode") or "off").strip().lower()
    if mode not in ("log_only", "enforce") or not isinstance(state, dict):
        return None
    sid = _session_id(state)
    try:
        ops = _ops_ledger_module(str(bc.get("ledger_dir") or DEFAULT_OPS_LEDGER_DIR))
        if not sid:
            status = "not_booted"
        else:
            status, _row = ops.booted_status(caller or state.get("caller") or "", sid, path=bc.get("ledger_path") or None)
        ok, reason = ops.may_act(status, action_class, _read_only_flag(state))
    except Exception:
        status = "ledger_down"
        free_ro = str(action_class or "").strip().lower() == "free" and _read_only_flag(state) is True
        ok, reason = (True, "free_read_only_ledger_down") if free_ro else (False, "boot_ledger_down")
    shown = reason if (ok and status == "not_booted") else status   # read_only_skips_boot is shown as such
    return {"status": shown, "reason": reason, "block": not ok, "mode": mode}


# ---- 2026-12-11 Engineer ENG-177: budget check, LOG_ONLY ONLY (Chris card t4201s17640 package item 5;
# chris-20261211-1347-usage-package-reversible; Vet B1, B2, B3, L1-L4). There is NO enforce path in this code:
# the check only adds budget_* fields to the decisions row. Moving any lever to enforce needs separate words
# from Chris and a new code change; no config value turns it on (mode accepts off or log_only, anything else
# is log_only). It runs BEFORE the "no jev" bypass branch (B1), so a bypass marker cannot hide it, and a
# would-hold is recorded even when a recorded green exists (B3: budget_outranks_green). One exemption list:
# config budget_check.exemptions. The repeat counter counts decisions.jsonl rows itself and never reads the
# caller's same_error_count (B2). Usage numbers come from usage-state.json written by usage_reader.py.
BUDGET_STATE_PATH = "/workspace/fleet-ops/usage-meter/state/usage-state.json"
BUDGET_APPROVED_POST_ACTIONS = frozenset({"publish", "schedule", "post"})


def _budget_cfg(cfg: Any) -> dict[str, Any]:
    bc = (cfg or {}).get("budget_check") if isinstance(cfg, dict) else None
    return bc if isinstance(bc, dict) else {}


def _budget_mode(bc: dict[str, Any]) -> tuple[str, str]:
    """-> (mode, requested). mode is 'off', 'log_only', 'enforce' or 'invalid'.
    r2 (Vet M1): only the exact strings off, log_only, enforce are valid. YAML bare off (False) stays off.
    Anything else (missing handled by caller, bool True, typos, wrong case) is 'invalid' -> fail closed."""
    if "mode" not in bc:
        return "invalid", "missing"
    raw = bc.get("mode")
    if raw is False:
        return "off", ""
    if type(raw) is str and raw in ("off", "log_only", "enforce"):
        return raw, ""
    return "invalid", ("bool" if isinstance(raw, bool) else type(raw).__name__ + ":" + str(raw)[:30])


def _bnum(v: Any) -> float | None:
    return None if isinstance(v, bool) or v is None or not isinstance(v, (int, float)) else float(v)


def _bname(n: Any) -> str:
    s = str(n or "").strip()
    return (canonical_caller(s) or s).lower()


BUDGET_USAGE_STATE_MAX_BYTES = 1 * 1024 * 1024
BUDGET_DECISIONS_MAX_BYTES = 256 * 1024 * 1024


def _budget_safe_read(path: Any, max_bytes: int, tail: int | None = None) -> tuple[str, bytes]:
    """r2 (Vet M3, L1): read a file without following a symlink, without blocking on a FIFO, and only if it
    is a regular file no larger than max_bytes. -> (status, data); status: ok | missing | symlink |
    not_regular | too_large | unreadable. tail: read only the last `tail` bytes. Never raises."""
    import errno
    import stat as _stat
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return "missing", b""
    except OSError:
        return "unreadable", b""
    if _stat.S_ISLNK(lst.st_mode):
        return "symlink", b""
    if not _stat.S_ISREG(lst.st_mode):
        return "not_regular", b""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "missing", b""
    except OSError as exc:
        return ("symlink" if exc.errno == errno.ELOOP else "unreadable"), b""
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            return "not_regular", b""
        if st.st_size > max_bytes:
            return "too_large", b""
        start = 0 if tail is None else max(0, st.st_size - tail)
        os.lseek(fd, start, os.SEEK_SET)
        data = b""
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            data += chunk
    except OSError:
        return "unreadable", b""
    finally:
        os.close(fd)
    if tail is not None and start > 0:
        data = data.split(b"\n", 1)[1] if b"\n" in data else b""
    return "ok", data


def _budget_state_path(bc: dict[str, Any]) -> Path:
    p = bc.get("state_path") if isinstance(bc.get("state_path"), str) and bc.get("state_path") else BUDGET_STATE_PATH
    path = Path(p)
    return path if path.is_absolute() else Path(__file__).resolve().parent.parent / path


def _budget_snapshot(bc: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """-> (status, state). status: ok | missing | stale | unreadable | symlink | not_regular | too_large.
    Never raises. r2: safe open (no symlink follow, no FIFO block, regular file, size cap)."""
    from datetime import timezone
    try:
        status, raw = _budget_safe_read(_budget_state_path(bc), BUDGET_USAGE_STATE_MAX_BYTES)
        if status != "ok":
            return status, {}
        data = json.loads(raw.decode("utf-8"))
        snap = data.get("snapshot") if isinstance(data, dict) else None
        if data.get("schema") != "usage-state/1" or not isinstance(snap, dict):
            return "unreadable", {}
        if data.get("status") != "ok" or data.get("mode") != "ok":
            return "stale", {}
        at = _cost.parse_ts(snap.get("snapshot_at_et"))
        if at is None:
            return "unreadable", {}
        age_h = (datetime.now(timezone.utc) - at).total_seconds() / 3600.0
        max_h = _bnum(bc.get("snapshot_max_age_hours")) or 16.0
        if age_h > max_h or age_h < -5 / 60:
            return "stale", {}
        return "ok", snap
    except Exception:
        return "unreadable", {}


BUDGET_LEVERS = ("bot_cap", "fleet_ceiling", "repeat")
BUDGET_PROFILES_DIR = "/home/box/agent-data/agents"
BUDGET_SCAN_TAIL_BYTES = 2 * 1024 * 1024   # bound on the decisions.jsonl tail read per call (F5)
BUDGET_SCAN_TAIL_MAX = 8 * 1024 * 1024     # R1: hard maximum for scan_tail_bytes, whatever config says


class _BudgetNotRegular(OSError):
    """R1: the decisions path exists but is not a regular file."""
BUDGET_GOAL_KEY_MAX = 300


def _budget_lever_modes(bc: dict[str, Any]) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """F7: one mode per lever. -> ({lever: off|log_only|enforce}, {lever: requested enforce not in effect},
    [config errors]). budget_check.mode is the master switch (off turns every lever off).
    r2 (Vet M1): levers, when present, must be a dict; each lever value must be an exact string in
    off | log_only | enforce (YAML bare off = False counts as off). The old {mode: ...} dict form is
    accepted only with a valid exact mode. Missing levers key or missing lever = log_only."""
    master, mreq = _budget_mode(bc)
    errors: list[str] = []
    if master == "invalid":
        errors.append("mode:" + mreq)
    levers = bc.get("levers", {})
    if master == "enforce" and ("levers" not in bc or levers == {} or levers is None):
        errors.append("levers:missing_under_enforce")   # r3 (Vet R2-L2)
    if not isinstance(levers, dict):
        errors.append("levers:not_dict")
        levers = {}
    modes, requested = {}, {}
    for lv in BUDGET_LEVERS:
        raw = levers.get(lv, "log_only")
        if isinstance(raw, dict):
            raw = raw.get("mode", "log_only")
        if raw is False:
            val = "off"
        elif type(raw) is str and raw in ("off", "log_only", "enforce"):
            val = raw
        else:
            errors.append(f"levers.{lv}:invalid")
            val = "log_only"
        if master == "off":
            modes[lv] = "off"
        elif val == "enforce" and master != "enforce":
            modes[lv] = "log_only"
            requested[lv] = "enforce"
        else:
            modes[lv] = val
    return modes, requested, errors


def _budget_finite(v: Any) -> bool:
    return type(v) in (int, float) and math.isfinite(float(v))


def _budget_threshold_errors(bc: dict[str, Any]) -> list[str]:
    """r2 (Vet M2): strict threshold validation. Missing keys keep their documented defaults."""
    errs: list[str] = []
    if "repeat_would_hold_at" in bc:
        v = bc["repeat_would_hold_at"]
        if type(v) is not int or not (1 <= v <= 1000):
            errs.append("repeat_would_hold_at")
    if "repeat_window_hours" in bc:
        v = bc["repeat_window_hours"]
        if not _budget_finite(v) or not (0 < float(v) <= 168):
            errs.append("repeat_window_hours")
    if bc.get("fleet_ceiling_pct") is not None:
        v = bc["fleet_ceiling_pct"]
        if not _budget_finite(v) or not (0 < float(v) <= 100):
            errs.append("fleet_ceiling_pct")
    if "per_bot_cap_pct" in bc and bc["per_bot_cap_pct"] is not None:
        caps = bc["per_bot_cap_pct"]
        if not isinstance(caps, dict):
            errs.append("per_bot_cap_pct")
        else:
            for k, v in caps.items():
                if v is None:
                    continue   # null cap = no cap for that seat (existing documented behaviour)
                if not _budget_finite(v) or not (0 < float(v) <= 100):
                    errs.append(f"per_bot_cap_pct.{k}")
    return errs


def _budget_known_bots(bc: dict[str, Any]) -> set[str] | None:
    """Server-side list of seat names: the 'name' of every profile.json under the agents dir (F1).
    -> None when the list cannot be read (then no caller exemption is granted)."""
    d = bc.get("profiles_dir") if isinstance(bc.get("profiles_dir"), str) and bc.get("profiles_dir") else BUDGET_PROFILES_DIR
    names: set[str] = set()
    try:
        entries = os.listdir(d)
    except OSError:
        return None
    for e in entries:
        p = os.path.join(d, e, "profile.json")
        try:
            fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)   # r3: never block on a FIFO profile
            try:
                import stat as _stat
                if not _stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                with os.fdopen(fd, encoding="utf-8") as f:
                    fd = None
                    n = json.load(f).get("name")
            finally:
                if fd is not None:
                    os.close(fd)
            if isinstance(n, str) and n.strip():
                names.add(_bname(n))
        except Exception:
            continue
    return names or None


def _budget_task_key(row: dict[str, Any], goal: str) -> str:
    """F2: stable task key = caller + action + normalised goal (creative_qc: item id + text hash).
    Notes, exempt_class, same_error_count and other side fields do not change it."""
    import re as _re
    caller = _bname(row.get("caller"))
    if row.get("decision_type") == "creative_qc":
        core = "creative_qc|" + str(row.get("item_id") or "") + "|" + str(row.get("input_hash") or "")
    else:
        g = _re.sub(r"\s+", " ", str(goal or "")).strip().lower()[:BUDGET_GOAL_KEY_MAX]
        core = str(row.get("action") or "").strip().lower() + "|" + g
    return hashlib.sha256((caller + "|" + core).encode("utf-8")).hexdigest()[:16]


def _budget_tail_lines(path: Any, max_bytes: int) -> list[str]:
    """Last max_bytes of a file as complete lines (F5). Never follows a symlink. R1: opens non-blocking and
    refuses anything that is not a regular file (FIFO, device, directory), so the scan cannot hang."""
    import stat as _stat
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        regular = _stat.S_ISREG(os.fstat(fd).st_mode)
    except Exception:
        os.close(fd)
        raise
    if not regular:
        os.close(fd)
        raise _BudgetNotRegular("decisions path is not a regular file")
    try:
        size = os.fstat(fd).st_size
        start = max(0, size - max_bytes)
        os.lseek(fd, start, os.SEEK_SET)
        data = b""
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[1:] if start > 0 and lines else lines


def _budget_decisions_status(path: Any) -> str:
    """r2 (Vet M3): ok | missing | symlink | not_regular | too_large | unreadable, without blocking."""
    import stat as _stat
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if _stat.S_ISLNK(lst.st_mode):
        return "symlink"
    if not _stat.S_ISREG(lst.st_mode):
        return "not_regular"
    if lst.st_size > BUDGET_DECISIONS_MAX_BYTES:
        return "too_large"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return "unreadable"
    try:
        return "ok" if _stat.S_ISREG(os.fstat(fd).st_mode) else "not_regular"
    finally:
        os.close(fd)


def _budget_repeat_prior_task(task_key: str, row: dict[str, Any], dec_path: Any, bc: dict[str, Any]):
    """Prior decisions rows with this caller and budget_task_key inside the window, counted from the log itself."""
    from datetime import timezone, timedelta
    hours = _bnum(bc.get("repeat_window_hours")) or 24.0
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    tail = int(_bnum(bc.get("scan_tail_bytes")) or BUDGET_SCAN_TAIL_BYTES)
    tail = min(max(tail, 1), BUDGET_SCAN_TAIL_MAX)   # R1 clamp
    needle = f'"budget_task_key": "{task_key}"'
    n = 0
    # r2 (Vet M3): safe read. Missing (ENOENT, not a symlink) counts 0 prior rows. A symlink now reports
    # "symlink" (was silently 0); FIFO, device, dir report not_regular_file; too large / unreadable reported.
    status = _budget_decisions_status(dec_path)
    if status == "missing":
        return 0, None
    if status == "not_regular":
        return 0, "not_regular_file"
    if status != "ok":
        return 0, status
    try:
        lines = _budget_tail_lines(dec_path, tail)
    except _BudgetNotRegular:
        return 0, "not_regular_file"
    except OSError:
        return 0, "unreadable"
    for line in lines:
        if needle not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        ts = _cost.parse_ts(r.get("ts"))
        if r.get("caller") == row.get("caller") and r.get("budget_task_key") == task_key and ts is not None and ts >= since:
            n += 1
    return n, None


def _budget_eval2(state: dict[str, Any], row: dict[str, Any], bc: dict[str, Any], dec_path: Any,
                  gstatus: str | None, goal: str, modes: dict[str, str]) -> dict[str, Any]:
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    caller = str(row.get("caller") or "")
    out: dict[str, Any] = {"would_hold": False, "reasons": []}
    raw_list = bc.get("exemptions")
    ex = {str(x).strip().lower() for x in raw_list} if isinstance(raw_list, list) else set()
    if not isinstance(raw_list, list):
        out["exempt_list"] = "missing"
    # F1: the caller's own exempt_class is only logged, never trusted for an exemption.
    claimed = str(ctx.get("exempt_class") or state.get("exempt_class") or "").strip().lower()
    if claimed:
        out["claimed"] = claimed[:40]
    action = str(row.get("action") or "").strip().lower()
    exempt = None
    # caller exemption: name must be on the server-side seat list (still self-named: see receipt, residual)
    if f"caller:{_bname(caller)}" in ex:
        known = _budget_known_bots(bc)
        if known is None:
            out["caller_list"] = "unavailable"
        elif _bname(caller) in known:
            exempt = "caller:" + caller
        else:
            out["caller_list"] = "not_listed"
    # approved post: derived in code from the action and a recorded green, never from a claimed class
    if exempt is None and "class:approved_post" in ex and action in BUDGET_APPROVED_POST_ACTIONS and gstatus in GREEN_OK:
        exempt = "class:approved_post"
    # N2 (Vet), t4341s18248: the only urgent class the router can establish itself is jev_down, and only
    # when the TypeSafe key is absent (router-side fact, not caller text). shell_down, urgent_primo, stop,
    # pause_restore and eight_am_list have no trusted source, so a claimed class still exempts nothing.
    if "class:jev_down" in ex:
        try:
            if not key_present():
                exempt = "router:jev_down"   # router-derived; outranks caller-typed exemptions
        except Exception:
            pass
    if exempt:
        out["exempt"] = exempt
    snap_status, snap = _budget_snapshot(bc)
    out["snapshot"] = snap_status
    reasons: list[str] = []
    enforcing = any(m == "enforce" for m in modes.values())
    # N3 / N5 (Vet): while any lever enforces, exemptions that rest on caller-typed facts do not
    # exempt an enforced hold: caller:<name> (the caller types its own name) and class:approved_post
    # (caller-stated action plus any id-matched green). They stay in force for log_only levers.
    enforce_exempt = exempt
    if enforcing and exempt and not str(exempt).startswith("router:"):
        out["exempt_unenforced"] = exempt
        enforce_exempt = None
    out["enforcing"] = enforcing
    out["enforce_exempt"] = enforce_exempt
    if snap_status == "ok":
        if modes.get("bot_cap") in ("log_only", "enforce"):
            caps = bc.get("per_bot_cap_pct") if isinstance(bc.get("per_bot_cap_pct"), dict) else {}
            caps_n = {_bname(k): _bnum(v) for k, v in caps.items()}
            cap = caps_n.get(_bname(caller))
            if cap is None:
                cap = caps_n.get("default")
            bots = snap.get("top_bots") if isinstance(snap.get("top_bots"), list) else []
            mine = next((b for b in bots if isinstance(b, dict) and _bname(b.get("name")) == _bname(caller)), None)
            if cap is not None and mine is not None and (_bnum(mine.get("pct")) or 0.0) >= cap:
                reasons.append("bot_cap")
        if modes.get("fleet_ceiling") in ("log_only", "enforce"):
            ceiling = _bnum(bc.get("fleet_ceiling_pct"))
            lim = _bnum(snap.get("limit_pct"))
            if ceiling is not None and lim is not None and lim >= ceiling:
                reasons.append("fleet_ceiling")
    task_key = _budget_task_key(row, goal)
    out["task_key"] = task_key
    if modes.get("repeat") in ("log_only", "enforce"):
        at = int(_bnum(bc.get("repeat_would_hold_at")) or 3)
        prior, scan_flag = _budget_repeat_prior_task(task_key, row, dec_path, bc)
        if scan_flag:
            out["scan_flag"] = scan_flag
        out["repeat_scan"] = scan_flag
        out["repeat_prior"] = prior
        if prior + 1 >= at:
            reasons.append("repeat")
    # Per-lever exemption: a log_only lever keeps the old exemptions; an enforce lever ignores
    # caller-typed exemptions (see above). would_hold keeps its old meaning.
    logged = [x for x in reasons if not (exempt if modes.get(x) != "enforce" else enforce_exempt)]
    out["reasons"] = logged
    out["would_hold"] = bool(logged)
    enforced = [x for x in logged if modes.get(x) == "enforce"]
    out["enforced"] = enforced
    out["outranks_green"] = bool(logged) and gstatus in GREEN_OK
    out["bypass_marker"] = _bypassed({**state, "goal": goal})
    return out


def _budget_apply(row: dict[str, Any], state: dict[str, Any], cfg: Any, dec_path: Any,
                  gstatus: str | None, goal: str) -> dict[str, Any] | None:
    """Add budget_* fields to the decisions row. Never raises.
    Returns {"reason": ..., "levers": [...]} when the call must be held by the budget check:
    an enforced lever triggered (budget_hold_<lever>), invalid config (budget_config_invalid),
    a bad decisions log while repeat enforces (budget_decisions_log_invalid), a bad usage-state while
    fleet_ceiling or bot_cap enforces (budget_usage_state_invalid), or an internal error while any lever
    enforces or while the config cannot be read as log_only (budget_internal_error). Otherwise None."""
    try:
        return _budget_apply_inner(row, state, cfg, dec_path, gstatus, goal)
    except Exception as exc:
        row["budget_error"] = exc.__class__.__name__
        # r2 (Vet M2): an internal error must not switch enforcement off.
        if _budget_enforce_intended(cfg):
            row["budget_hold_reason"] = "budget_internal_error"
            return {"reason": "budget_internal_error", "levers": []}
        return None


def _budget_enforce_intended(cfg: Any) -> bool:
    """True when the raw config asks for enforce anywhere, or cannot be read as a plain log_only/off config."""
    try:
        bc = (cfg or {}).get("budget_check") if isinstance(cfg, dict) else None
        if bc is None:
            return False
        if not isinstance(bc, dict):
            return True
        vals = [bc.get("mode")]
        lv = bc.get("levers")
        if isinstance(lv, dict):
            vals += [v.get("mode") if isinstance(v, dict) else v for v in lv.values()]
        if any(v == "enforce" for v in vals):
            return True
        master, _ = _budget_mode(bc)
        _, _, errs = _budget_lever_modes(bc)
        return master not in ("off", "log_only") or bool(errs)
    except Exception:
        return True


def _budget_apply_inner(row, state, cfg, dec_path, gstatus, goal):
    bc_raw = (cfg or {}).get("budget_check") if isinstance(cfg, dict) else None
    if bc_raw is not None and not isinstance(bc_raw, dict):
        row["budget_mode"] = "invalid"
        row["budget_config_errors"] = ["budget_check:not_dict"]
        row["budget_hold_reason"] = "budget_config_invalid"
        return {"reason": "budget_config_invalid", "levers": []}
    bc = _budget_cfg(cfg)
    modes, requested, errors = _budget_lever_modes(bc)
    errors = errors + _budget_threshold_errors(bc)
    if bc_raw is None:
        errors = [e for e in errors if e != "mode:missing"]
    if errors:
        # r2 (Vet M1, M2): invalid mode, lever or threshold fails closed, in every mode.
        row["budget_mode"] = "invalid"
        row["budget_config_errors"] = errors[:10]
        row["budget_hold_reason"] = "budget_config_invalid"
        row["budget_would_hold"] = True
        return {"reason": "budget_config_invalid", "levers": []}
    if all(m == "off" for m in modes.values()):
        return None
    enforcing = any(m == "enforce" for m in modes.values())
    row["budget_mode"] = "enforce" if enforcing else "log_only"
    row["budget_lever_modes"] = modes
    if requested:
        row["budget_mode_requested"] = requested
    row["budget_would_hold"] = False
    try:
        r = _budget_eval2(state, row, bc, dec_path, gstatus, goal, modes)
    except Exception as exc:
        row["budget_error"] = exc.__class__.__name__
        if enforcing:
            row["budget_hold_reason"] = "budget_internal_error"
            return {"reason": "budget_internal_error", "levers": []}
        return None
    row["budget_would_hold"] = r["would_hold"]
    row["budget_snapshot"] = r["snapshot"]
    row["budget_task_key"] = r["task_key"]
    if r["reasons"]:
        row["budget_reasons"] = r["reasons"]
    if r.get("exempt"):
        row["budget_exempt"] = r["exempt"]
    if r.get("claimed"):
        row["budget_exempt_claimed"] = r["claimed"]
    if r.get("caller_list"):
        row["budget_caller_list"] = r["caller_list"]
    if r.get("exempt_list"):
        row["budget_exempt_list"] = r["exempt_list"]
    if r["outranks_green"]:
        row["budget_outranks_green"] = True
    if r["bypass_marker"]:
        row["budget_bypass_marker"] = True
    if "repeat_prior" in r:
        row["budget_repeat_prior"] = r["repeat_prior"]
    if r.get("scan_flag"):
        row["budget_scan_flag"] = r["scan_flag"]
    if r.get("exempt_unenforced"):
        row["budget_exempt_unenforced"] = r["exempt_unenforced"]
    # r2 (Vet M3): repeat enforce needs a trustworthy decisions log.
    if modes.get("repeat") == "enforce" and r.get("repeat_scan") in (
            "symlink", "not_regular_file", "too_large", "unreadable"):
        row["budget_hold_reason"] = "budget_decisions_log_invalid"
        return {"reason": "budget_decisions_log_invalid", "levers": ["repeat"]}
    # r2 (Vet L1): usage levers enforce only on a good snapshot.
    if (modes.get("fleet_ceiling") == "enforce" or modes.get("bot_cap") == "enforce") and r["snapshot"] != "ok":
        row["budget_hold_reason"] = "budget_usage_state_invalid"
        return {"reason": "budget_usage_state_invalid", "levers": [x for x in ("fleet_ceiling", "bot_cap")
                                                                  if modes.get(x) == "enforce"]}
    enforced = r.get("enforced") or []
    if enforced:
        primary = next(x for x in BUDGET_HOLD_ORDER if x in enforced)
        row["budget_enforced_levers"] = enforced
        row["budget_hold_reason"] = "budget_hold_" + primary
        return {"reason": "budget_hold_" + primary, "levers": enforced}
    return None


BUDGET_HOLD_ORDER = ("repeat", "fleet_ceiling", "bot_cap")


# Hole 14 (Fleet Rules v2, REVIEW.md edit 14), narrowed 2026-12-04 to Chris's literal green t4046s16817 item 7
# and t191s625 (9:30 AM ET 12/4): "Yes, let scheduling go ahead when Jev is down."
# When Jev errors or cannot be reached, a named recorded green (valid or standing) may proceed only if the
# action is send, publish, schedule, spend or delete. Each such proceed writes a jev_down decision row
# (log_run) and queues one same-day notice line for Primo to relay to Chris (no direct send). Schedule is
# allowed as itself; the existing action mapping still does not class schedule as publish or pay as spend.
# Pay, profile_edit, launch_bot, laptop_write, deploy, browser, paid_call, and other classes fail closed.
# Not changed: no recorded green still fails closed, and an explicit Hard rail class still fails closed.
DEFAULT_JEV_DOWN_NOTICE_PATH = "/workspace/fleet-ops/jev-down-notices/QUEUE.jsonl"


# Chris named send, publish, spend and delete (t4046s16817 item 7), then added schedule (t191s625).
# Do not fold pay into spend: extract_action returns the raw verb, and NEVER_FREE_ACTIONS lists
# pay as a distinct member.
JEV_DOWN_MAY_PROCEED_ACTIONS = frozenset({"send", "publish", "schedule", "spend", "delete"})


def jev_down_may_proceed(row: dict[str, Any], gstatus: str) -> bool:
    if gstatus not in GREEN_OK:
        return False
    if (row.get("action_class_effective") or "") == "hard-rail":
        return False
    action = str(row.get("action") or "").strip().lower()
    return action in JEV_DOWN_MAY_PROCEED_ACTIONS


def queue_jev_down_notice(cfg: dict[str, Any], row: dict[str, Any], error: str) -> dict[str, Any]:
    """Append one same-day notice line for Primo. Never raises: -> fields for the decision row."""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/New_York"))
        raw = (cfg.get("logging") or {}).get("jev_down_notice_path") or DEFAULT_JEV_DOWN_NOTICE_PATH
        path = Path(raw)
        if not path.is_absolute():
            path = Path(__file__).resolve().parent.parent / path
        path.parent.mkdir(parents=True, exist_ok=True)
        action = str(row.get("action") or "")
        gid = row.get("green_id") or row.get("green") or ""
        line = (f"Jev was down ({error}) at {now.strftime('%-I:%M %p')} ET {now.strftime('%-m/%-d')}: "
                f"{row.get('caller') or '?'} {action or 'action'} proceeded on green {gid} (rule hole 14, "
                f"Chris t4046s16817). Primo: tell Chris today.")
        rec = {"kind": "jev_down_notice", "status": "queued", "to": "Chris", "via": "Primo", "due": "same_day",
               "date_et": now.strftime("%Y-%m-%d"), "at": now.isoformat(timespec="seconds"),
               "caller": row.get("caller"), "action": action, "decision_type": row.get("decision_type"),
               "green_id": gid, "error": error, "input_hash": row.get("input_hash"), "line": line}
        log_run(path, rec)
        return {"notice_queued": True, "notice_path": str(path)}
    except Exception as exc:  # the action still proceeds (Chris's choice); the row says the notice failed
        return {"notice_queued": False, "notice_error": f"{type(exc).__name__}: {exc}"[:200]}


def extract_goal(state: dict[str, Any]) -> str:
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    for v in (state.get("goal"), ctx.get("goal"), state.get("raw")):
        if isinstance(v, str) and v.strip():
            return v.strip()
    seen = sorted(k for k in state if k not in ("context",))
    extra = [h for h in _hints.schema_hints(state) if "goal field" in h]
    raise GoalError("goal is required: set context.goal (or goal) to a non-empty string under 300 chars. "
                    f"Fields seen: {', '.join(seen) or 'none'}." + ((" " + extra[0]) if extra else ""))


def extract_action(state: dict[str, Any]) -> str:
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    for v in (ctx.get("action"), state.get("action")):
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def required_fields_mode(cfg: dict[str, Any] | None) -> str:
    """soft (default): warn on missing action, still run. enforce: reject missing action.
    caller and goal are always required on costly_action_gate and needs_approval."""
    v = str((cfg or {}).get("required_fields") or "soft").strip().lower()
    return v if v in ("soft", "enforce") else "soft"


def _more_cautious(a: str, b: str) -> str:
    return a if CAUTION.index(a) >= CAUTION.index(b) else b


def _step_down(choice: str) -> str:
    # 0.5 to 0.70: proceed steps to cheaper_lane only; never makes a choice less cautious.
    return _more_cautious(choice, "cheaper_lane")


def thresholds(cfg: dict[str, Any]) -> tuple[float, float]:
    thr = cfg.get("thresholds") or {}
    return (float(thr.get("ask_chris_below", DEFAULT_FLOOR)),
            float(thr.get("gate_confidence_min", DEFAULT_GATE_MIN)))


def green_status(green: Any, registry: "_greens.Registry | None" = None) -> str:
    return (registry or _greens.load()).check(green)[0]


def valid_green(green: Any, registry: "_greens.Registry | None" = None) -> bool:
    """A real green: an id in it is recorded in config/greens.yaml (green or standing)."""
    return green_status(green, registry) in GREEN_OK


def decide_ex(dtype: str, green: Any, jev_action: str, conf: Any, conf_min: float = DEFAULT_GATE_MIN,
              floor: float = DEFAULT_FLOOR, registry: "_greens.Registry | None" = None, *,
              action_class: Any = None, action: Any = "", gate_pass: Any = None) -> tuple[str, str]:
    """Pure gate rule -> (choice, reason). action_class is read first (Part 2 / hole 4).

    Classes: Free, Auto-post, Per-item, Hard rail. Missing or unknown defaults to Per-item.
    Free: proceed and log; an unrecorded cited green must not block; confidence bands still apply.
    Per-item and Hard rail: require a recorded green id.
    Auto-post: a standing green or an explicit gate_pass, not a fresh per-item green.
    Send, publish, schedule, spend and delete can never be Free. Do not infer Free from wording.

    A missing (omitted) class keeps today's no-green path for costly_action_gate so existing
    callers and test_jevfix2 keep their confidence-band behavior; unrecorded greens still
    ask_chris (Per-item default). An explicit Per-item or Hard rail requires a green even
    on costly_action_gate.

    Then, same as before:
    1. green recorded (or standing): proceed at any confidence (Chris: "my named green is enough");
       stop_retry stays hold. A valid green beats the 0.5 floor. Auto-post accepts standing
       (or a gate_pass) only, not a fresh per-item green.
    2. a green was given but is not recorded: ask_chris, green_not_recorded, except Free.
    3. needs_approval, or an explicit Per-item / Hard rail, with no green: ask_chris, no_green.
    4. confidence below floor (0.5): ask_chris, low_confidence.
    5. floor to conf_min (0.70): proceed steps to cheaper_lane.
    6. otherwise Jev's choice. (The $5 cap is checked before Jev runs, in route_task.)"""
    choice = ACTION_TO_CHOICE.get(jev_action, "hold")
    # r2 (Vet L2): a non-finite or non-numeric confidence on costly_action_gate is treated as below the
    # floor, even with a green. needs_approval is unchanged (a green there proceeds at any confidence).
    if dtype == "costly_action_gate" and conf is not None:
        try:
            _c = float(conf)
            _bad = isinstance(conf, bool) or not math.isfinite(_c)
        except (TypeError, ValueError):
            _bad = True
        if _bad or not (0.0 <= _c <= 1.0):   # r3 (Vet R2-L5): out of range
            return "ask_chris", "invalid_confidence"
    if dtype == "costly_action_gate" and conf is None:
        # r3 (Vet R2-L5): no confidence with a green no longer proceeds on costly_action_gate
        return "ask_chris", "invalid_confidence"
    status = green_status(green, registry)
    explicit = class_is_explicit(action_class)
    effective, _override = resolve_action_class(action_class, action)

    if status in GREEN_OK:
        if effective == "auto-post" and status != "standing" and not gate_pass:
            return "ask_chris", "auto_post_needs_standing_or_gate_pass"
        if choice == "hold":
            return "hold", "green_but_stop_retry"
        # t4341s18248 (Chris): a valid or standing green no longer skips the confidence bands on
        # costly_action_gate: below the floor -> ask_chris, floor to conf_min -> cheaper_lane (or cache
        # reuse). needs_approval keeps the green in force at any confidence.
        if dtype == "costly_action_gate":
            if conf is not None and float(conf) < floor:
                return "ask_chris", "low_confidence"
            if conf is not None and float(conf) < conf_min:
                stepped = _step_down(choice)
                return stepped, ("step_down" if stepped != choice else f"green_{status}")
        return "proceed", f"green_{status}"
    if status == "registry_unreadable":
        return "ask_chris", "green_registry_unreadable"

    if effective == "auto-post":
        if gate_pass:
            return ("hold", "green_but_stop_retry") if choice == "hold" else ("proceed", "auto_post_gate_pass")
        return "ask_chris", "auto_post_needs_standing_or_gate_pass"

    if effective != "free":
        if status == "not_recorded":
            return "ask_chris", "green_not_recorded"
        # no green: explicit Per-item / Hard rail always require a recorded id;
        # a missing class keeps today's needs_approval-only no_green rule.
        if dtype == "needs_approval" or explicit:
            return "ask_chris", "no_green"

    # Free (or missing-class costly_action_gate with no green): confidence / Jev choice.
    if conf is not None and float(conf) < floor:
        return "ask_chris", "low_confidence"
    if conf is not None and float(conf) < conf_min:
        stepped = _step_down(choice)
        return stepped, ("step_down" if stepped != choice else f"jev:{jev_action}")
    return choice, f"jev:{jev_action}"


def decide(dtype: str, green: Any, jev_action: str, conf: Any, conf_min: float = DEFAULT_GATE_MIN,
           floor: float = DEFAULT_FLOOR, registry: "_greens.Registry | None" = None, **kwargs: Any) -> str:
    """Choice only (kept for the 11/16 replay scripts)."""
    return decide_ex(dtype, green, jev_action, conf, conf_min, floor, registry, **kwargs)[0]


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def key_present() -> bool:
    """True if TYPESAFE_API_KEY is in env or the box keyring. Bool only; never returns,
    prints or logs the value."""
    try:
        return bool(_secrets.ensure_typesafe_api_key())
    except MissingKeyError:
        return False
    except Exception:
        return False


def caller_present(state: dict[str, Any]) -> bool:
    c = state.get("caller")
    return isinstance(c, str) and bool(c.strip()) and c.strip().lower() != "unknown"


def _input_hash(state: dict[str, Any]) -> str:
    raw = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_test(state: dict[str, Any]) -> bool:
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    return bool(state.get("test") or ctx.get("test"))


def base_row(state: dict[str, Any], gate: str = "") -> dict[str, Any]:
    """Ledger row with the pre-11/16 fields (unchanged names) plus the jevfix2 fields."""
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    dtype = state.get("decision_type") or "costly_action_gate"
    if dtype not in DECISION_TYPES:
        dtype = "costly_action_gate"
    row = {
        "caller": canonical_caller(state.get("caller")) or "unknown", "decision_type": dtype,
        "action": ctx.get("action") or state.get("action") or "", "input_hash": _input_hash(state),
        "choice": None, "confidence": None, "mode": gate, "acted_on": None,
        "green": str(ctx.get("green") or state.get("green") or "").strip(), "outcome": None,
        "cost_cents": None, "latency_ms": None, "error": "",
        # jevfix2
        "reason": "", "green_status": None, "green_id": None, "model": None, "usage": None,
        "cost_reason": "no_jev_call", "est_cost_cents": _cost.request_estimate_cents(state),
        "committed_cents": 0, "written_by": "jev-cli",
        # hole 4 (action_class)
        "action_class": "", "action_class_effective": "per-item",
        "class_override": None, "gate_pass": None,
    }
    raw_class = extract_action_class(state)
    act = row["action"]
    effective, override = resolve_action_class(raw_class, act)
    row["action_class"] = "" if raw_class is None else str(raw_class).strip()
    row["action_class_effective"] = effective
    row["class_override"] = override or None
    gp = extract_gate_pass(state)
    row["gate_pass"] = None if gp is None else (gp if isinstance(gp, (str, bool, int)) else str(gp))
    if _is_test(state):
        row["test"] = True
    return row


def write_error_row(state: dict[str, Any], error: str, choice: str | None = None, extra: dict[str, Any] | None = None) -> None:
    """For CLI paths that fail before route_task can build a row (bad goal, bad input)."""
    try:
        cfg = load_config()
        dec_path = resolve_decisions_path(cfg)
        row = base_row(state if isinstance(state, dict) else {}, "")
        row.update(error=error, reason=error, acted_on="fail_closed", choice=choice, latency_ms=0)
        if extra:
            row.update({k: v for k, v in extra.items() if k in ("hint_code", "input_chars", "hints")})
        stamp_committed(row)
        log_run(dec_path, row)
    except Exception:
        pass  # never mask the original error


def route_task(state: dict[str, Any]) -> dict[str, Any]:
    """Validate goal, apply gate mode (off | log_only | enforce), check the $5 cap, run Jev when
    needed, and write one row to the decisions ledger on every path. Raises GoalError on an empty
    goal and re-raises Jev errors after logging a fail-closed row."""
    cfg = load_config()
    dec_path = resolve_decisions_path(cfg)
    if state.get("decision_type") == "creative_qc":
        return route_creative_qc(state, cfg, dec_path)
    try:
        goal = extract_goal(state)
    except GoalError:
        write_error_row(state, "goal_required",
                        "ask_chris" if state.get("decision_type") == "needs_approval" else "hold",
                        {"hints": _hints.schema_hints(state)[:3]})
        raise
    fields_mode = required_fields_mode(cfg)
    if not caller_present(state):
        write_error_row(state, "caller_required",
                        "ask_chris" if state.get("decision_type") == "needs_approval" else "hold")
        raise InputError("caller_required",
                         "caller is required: set caller to your bot name (not empty or 'unknown')")
    action_val = extract_action(state)
    missing_action = not action_val
    if missing_action and fields_mode == "enforce":
        write_error_row(state, "action_required",
                        "ask_chris" if state.get("decision_type") == "needs_approval" else "hold")
        raise InputError("action_required",
                         "action is required: set context.action (or action)")
    log_path = resolve_log_path(cfg)
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    floor, conf_min = thresholds(cfg)
    cap_cents, window = _cost.cap_settings(cfg)
    registry = _greens.load(cfg=cfg)

    row = base_row(state)
    dtype, green = row["decision_type"], row["green"]
    gstatus, gid = registry.check(green)
    row.update(green_status=gstatus, green_id=gid)
    # ENG-177 budget check, log_only: BEFORE the no-jev / gate-off branch below (Vet B1); never blocks.
    budget_hold = _budget_apply(row, state, cfg, dec_path, gstatus, goal)
    gate = gate_mode(cfg, dtype)
    if not cfg.get("enabled", True) or _bypassed({**state, "goal": goal}):
        gate = "off"
    row["mode"] = gate

    # needs_approval code rule runs before Jev, in every mode: only a recorded green proceeds.
    if dtype == "needs_approval":
        baseline = "proceed" if gstatus in GREEN_OK else "ask_chris"
    else:
        baseline = "proceed"
    t0 = time.monotonic()

    def _write(acted: str | None = None, **kw):
        row.update(kw)
        # Stamp ts from the same clock the history check uses, so a hold row written
        # after a missing-log hold is visible to the next retry (not treated as future).
        row.setdefault("ts", _now().isoformat())
        row["latency_ms"] = int((time.monotonic() - t0) * 1000)
        # t3123s12587: estimates are a pre-check only; committed_cents is the actual cost
        # this row counts toward the cap (0 when there was no Jev cost).
        if missing_action:
            row["warning"] = "missing_action"
        stamp_committed(row)
        log_run(dec_path, dict(row))

    def _out(**kw):
        base = {"mode": cfg.get("mode"), "gate": gate, "jev_used": False, "details": {},
                "jev_choice": None, "confidence": None, "green_status": gstatus}
        base.update(kw)
        if missing_action:
            base["warning"] = "missing_action"
        return base

    # t4341s18248 budget enforce: an enforced lever holds the call in every gate mode, including the
    # "no jev" bypass and gate off (Vet B1), before any Jev call ($0). Budget holds outrank a green (B3).
    if budget_hold:
        b_reason = budget_hold["reason"]
        out = _out(action="skipped", reason=b_reason, choice="hold", jev_choice="hold",
                   acted_on="budget_enforce", gate_reason=b_reason,
                   budget_hold_levers=list(budget_hold["levers"]))
        _write(choice="hold", acted_on="budget_enforce", reason=b_reason, cost_reason="no_jev_call")
        return out

    if gate == "off":
        out = _out(action="proceed_full", reason="gate off / disabled / bypass jev", choice=baseline,
                   acted_on="code_rule" if dtype == "needs_approval" else "old")
        _write(choice=baseline, acted_on=out["acted_on"], reason="gate_off")
        log_run(log_path, {"event": "route", "caller": row["caller"], "goal": goal[:300],
                           **{k: out[k] for k in ("action", "reason", "gate")}})
        return out

    # Rule 8.1 / hole 5 boot check (optional, own green, default off). After the gate-off bypass, before
    # the cap and any Jev call. Amendment 2 hook point from hole 4.
    boot = boot_check_hook(state, row.get("action_class_effective") or "", cfg, caller=row["caller"])
    if boot:
        row["boot_status"] = boot["status"]
        if boot["block"] and boot["mode"] == "enforce":
            choice = "ask_chris" if dtype == "needs_approval" else "hold"
            out = _out(action="skipped", reason=boot["reason"], choice=choice, acted_on="boot_check",
                       gate_reason=boot["reason"], boot_status=boot["status"])
            _write(choice=choice, acted_on="boot_check", reason=boot["reason"])
            return out
        if boot["block"]:
            row["boot_would_block"] = boot["reason"]

    # Hard cap (t3082s12374; $15 per t3122u; actual cost only per t3123s12587): before any Jev call, every
    # decision type, beats a green. The estimate still pre-checks against what is left.
    try:
        spent = _cost.spent_cents(dec_path, window)
    except _cost.DecisionsLogInvalid as exc:
        # r3 (Vet R2-M1): a symlink/FIFO/dir/oversize decisions log fails closed instead of hanging or
        # undercounting the cap.
        choice = "ask_chris" if dtype == "needs_approval" else "hold"
        out = _out(action="skipped", reason="decisions_log_invalid", choice=choice, acted_on="fail_closed",
                   gate_reason="decisions_log_invalid", error=f"decisions_log_invalid: {exc}")
        _write(choice=choice, acted_on="fail_closed", reason="decisions_log_invalid",
               error=f"decisions_log_invalid: {exc}")
        return out
    est = row["est_cost_cents"] or 0.0
    remaining = cap_cents - spent
    if spent >= cap_cents or est > remaining:
        detail = (f"spent {spent:.4f}c of {cap_cents:.0f}c this {window}" if spent >= cap_cents
                  else f"estimate {est:.2f}c over remaining {remaining:.4f}c ({window})")
        acted = "jev" if gate == "enforce" else "old"
        choice = "ask_chris" if gate == "enforce" else baseline
        out = _out(action="skipped", reason=f"cost_cap: {detail}", choice=choice,
                   jev_choice="ask_chris", acted_on=acted, error="cost_cap")
        _write(choice, choice="ask_chris", acted_on=acted, reason="cost_cap", error=f"cost_cap: {detail}")
        return out

    # precheck key + caller before any Jev call. On a miss: skip, log, no raise.
    miss = "" if caller_present(state) else "precheck:caller_missing"
    if not miss and not key_present():
        miss = "precheck:key_missing"
    if miss:
        if miss == "precheck:key_missing" and jev_down_may_proceed(row, gstatus):
            out = _out(action="skipped", reason="jev_down", choice="proceed",
                       acted_on="jev_down", error=miss, gate_reason="jev_down")
            _write(choice="proceed", acted_on="jev_down", error=miss, reason="jev_down",
                   **queue_jev_down_notice(cfg, row, miss))
            return out
        if gate == "enforce":
            choice, acted_on = (baseline if dtype == "needs_approval" else "hold"), "precheck_skip"
        else:
            choice, acted_on = baseline, "old"
        out = _out(action="skipped", reason=miss, choice=choice, acted_on=acted_on, error=miss)
        _write(choice=choice, acted_on=acted_on, error=miss, reason=miss)
        return out

    # A3 (2026-12-03, t4033u sandbox, R2): stop-retry reads its own history. Placement is after
    # the cost-cap and key/caller precheck and before the Jev call. When this green already has a
    # stop_retry hold in the window, any action is held except the terminal allowlist (publish,
    # schedule, first render). Action text is normalised before the allowlist compare. A missing
    # decisions.jsonl fails closed under enforce for non-terminal calls (stop_retry_history_missing).
    # Unreadable files fail closed (stop_retry_history_unreadable). 0 or negative
    # max_retries_same_error is invalid and treated as 1, with a warning. No Jev call, $0.
    hist_hold = []
    hist_unreadable = ""
    hist_missing = ""
    _act = extract_action(state)
    _hkey = _history.retry_key({"action": _act, "green_id": gid or "", "green": green})
    consult = gate != "off" and bool(_hkey[1])
    if consult:
        try:
            _hwin = _history.window_hours((cfg.get("limits") or {}).get(
                "stop_retry_window_hours", _history.DEFAULT_WINDOW_HOURS))
            hist_hold = _history.prior_stop_holds(dec_path, _hkey, _now(), _hwin)
        except _history.HistoryUnreadable as exc:
            hist_unreadable = str(exc)
        except _history.HistoryMissing as exc:
            hist_missing = str(exc)
        except _history.HistoryConfigError as exc:
            hist_unreadable = str(exc)
    _threshold = _history.hold_threshold((cfg.get("limits") or {}).get("max_retries_same_error", 1))
    _blocked = False
    _reason = ""
    if hist_missing or hist_unreadable:
        if not _history.is_unambiguous_terminal(_act):
            _blocked = True
            _reason = "stop_retry_history_missing" if hist_missing else "stop_retry_history_unreadable"
    elif consult and len(hist_hold) >= _threshold and not _history.is_terminal_action(_act, hist_hold):
        _blocked = True
        _reason = "stop_retry_history"
    if _blocked:
        n_prior = len(hist_hold)
        if _reason == "stop_retry_history_missing":
            detail = f"stop_retry_history: decisions.jsonl is missing ({hist_missing}); fail closed"
        elif _reason == "stop_retry_history_unreadable":
            detail = f"stop_retry_history: decisions.jsonl unreadable ({hist_unreadable}); fail closed"
        else:
            detail = (f"stop_retry_history: {n_prior} prior hold(s) for this green in the window; "
                      "send a new recorded green or change the approach")
        if gate == "enforce":
            choice, acted_on = "hold", "history"
        else:
            choice, acted_on = baseline, "old"
        out = _out(action="stop_retry", reason=detail, choice=choice, jev_choice="hold", acted_on=acted_on,
                   gate_reason=_reason, prior_holds=n_prior)
        _write(choice, choice="hold", acted_on=acted_on, reason=_reason, cost_reason="no_jev_call")
        return out

    jstate = dict(state)
    jstate["goal"] = goal
    for k in ("cached_artifact", "prior_error", "same_error_count"):
        if k not in jstate and k in ctx:
            jstate[k] = ctx[k]
    fail_choice = "ask_chris" if dtype == "needs_approval" else "hold"
    try:
        out = _jev_route(jstate, cfg, log_path)
    except MissingKeyError:
        if jev_down_may_proceed(row, gstatus):
            out = _out(action="skipped", reason="jev_down", choice="proceed",
                       acted_on="jev_down", error="key_missing", gate_reason="jev_down")
            _write(choice="proceed", acted_on="jev_down", error="key_missing", reason="jev_down",
                   cost_reason="jev_call_failed", **queue_jev_down_notice(cfg, row, "key_missing"))
            return out
        _write(error="key_missing", acted_on="fail_closed", choice=fail_choice, reason="key_missing")
        raise
    except Exception as exc:
        err = format_jev_error(exc)
        if jev_down_may_proceed(row, gstatus):
            out = _out(action="skipped", reason="jev_down", choice="proceed",
                       acted_on="jev_down", error=err, gate_reason="jev_down")
            _write(choice="proceed", acted_on="jev_down", error=err, reason="jev_down",
                   cost_reason="jev_call_failed", **queue_jev_down_notice(cfg, row, err))
            return out
        _write(error=err, acted_on="fail_closed", choice=fail_choice, reason=err.split(":")[0],
               cost_reason="jev_call_failed")
        raise

    meta = out.pop("meta", {}) or {}
    cents, usage, creason = _cost.cost_from_usage(meta.get("usage"), cfg)
    conf = out["details"].get("intent_confidence")
    jev_choice, reason = decide_ex(
        dtype, green, out["action"], conf, conf_min, floor, registry,
        action_class=extract_action_class(state), action=row.get("action") or "",
        gate_pass=extract_gate_pass(state),
    )

    if gate == "enforce":
        choice, acted_on = jev_choice, "jev"
    else:  # log_only
        choice, acted_on = baseline, "old"
    out.update({"gate": gate, "choice": choice, "jev_choice": jev_choice, "confidence": conf,
                "acted_on": acted_on, "gate_reason": reason, "green_status": gstatus,
                "action_class": row.get("action_class") or "",
                "action_class_effective": row.get("action_class_effective") or "per-item"})
    if missing_action:
        out["warning"] = "missing_action"
    _write(choice, choice=jev_choice, confidence=conf, acted_on=acted_on, reason=reason,
           model=meta.get("model"), usage=usage, cost_cents=cents, cost_reason=creason or "")
    return out


# ---- 2026-11-16 Engineer (Chris green t3082s12374, "retire the second door"): creative_qc ----
# process-gate's QA.md judgment, moved off the retired 127.0.0.1:8787 service. Same question set
# (jev-decision-layer/questions.py), same state ({"review", "facts_from_code"}), same policy
# (jev_decide.policy, non-destructive): conf < 0.5 -> human; pass with blocking >= 0.5 -> human;
# else the verdict choice. Every miss (gate off, empty text, no caller, no key, $5 cap, timeout,
# API error) is decision "human" = BLOCK for human review. gate log_only and enforce act the same
# here (the caller only lets "pass" through).

QC_TEXT_MAX = 3500
QC_FAIL = "human"
QC_PRICE_USD_PER_TOKEN = 0.042 / 1e6  # 8787 estimate rate (jev_decide.PRICE)


class CreativeQCError(Exception):
    """Jev call failed for creative_qc; the row is already written. .out is the CLI payload."""

    def __init__(self, exc: BaseException, err: str, out: dict[str, Any]):
        super().__init__(f"{err} ({type(exc).__name__})")
        self.cause, self.err, self.out = exc, err, out


def qc_code_facts(text: str) -> dict[str, Any]:
    """Math/dates/counts done in code, never asked of Jev (copied from jev_decide.code_facts)."""
    import re
    m = re.search(r"(\d+)/10", text)
    return {"numbered_fixes": len(re.findall(r"(?:^|\s)\d\.\s", text)),
            "timecodes": len(re.findall(r"\d:\d\d", text)),
            "score_10": int(m.group(1)) if m else None}


def qc_questions():
    from typesafe_sdk import Choice, Noul, Score
    return {
        "verdict": Choice(
            instructions="Read this QC review of a video draft. What verdict does the reviewer's content support?",
            criteria={
                "pass": "No remaining defects block shipping; notes are optional polish.",
                "conditional": "Mostly approved; one or two contained fixes remain before shipping.",
                "fail": "Multiple visible defects (frozen shots, mask errors, warping) block shipping.",
            }),
        "blocking": Noul(instructions="Does the review list at least one defect a viewer would clearly notice that must be fixed before shipping?"),
        "severity": Score(
            instructions="How severe are the remaining defects overall?",
            criteria=["Cosmetic only, a viewer would not notice",
                      "Minor polish a careful viewer might notice",
                      "Noticeable defects that hurt quality",
                      "Severe defects; looks broken or amateur"]),
    }


def qc_policy(verdict: str | None, conf: Any, blocking: Any, floor: float = DEFAULT_FLOOR) -> tuple[str, str]:
    if conf is None or float(conf) < floor:
        return QC_FAIL, "low_confidence"
    if verdict == "pass" and blocking is not None and float(blocking) >= 0.5:
        return QC_FAIL, "pass_with_blocking_defect"
    if verdict not in ("pass", "conditional", "fail"):
        return QC_FAIL, "unknown_verdict"
    return verdict, f"jev:{verdict}"


def _qc_receipt_ok(ctx: dict[str, Any]) -> tuple[bool, list[str]]:
    """Validate the reviewer full-watch receipt named in context (review_receipt.py)."""
    import sys as _sys
    _tools = "/workspace/dirt-canon-x/daily-stat-drop/tools"  # live validator (Chris t3560s14712, 11/25)
    if _tools not in _sys.path:
        _sys.path.insert(0, _tools)
    try:
        import review_receipt as _rr
    except Exception as exc:  # noqa: BLE001
        return False, [f"receipt validator unavailable: {exc}"]
    from pathlib import Path as _P
    video, gate_out, rec = ctx.get("video"), ctx.get("gate_out"), ctx.get("review_receipt")
    if not (video and gate_out and rec):
        return False, ["context needs video, gate_out and review_receipt"]
    def _f(k):
        try:
            return float(ctx[k]) if ctx.get(k) is not None else None
        except (TypeError, ValueError):
            return None
    scope = str(ctx.get("receipt_scope") or "") or None  # team_full (default) | chris_original
    try:
        return _rr.validate(str(rec), _P(str(video)), _P(str(gate_out)), scope=scope,
                            intro_end=_f("intro_end"), outro_start=_f("outro_start"))
    except Exception as exc:  # noqa: BLE001  any validator error fails closed
        return False, [f"receipt validation error: {exc}"]


def route_creative_qc(state: dict[str, Any], cfg: dict[str, Any], dec_path) -> dict[str, Any]:
    ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
    text = str(ctx.get("text") if ctx.get("text") is not None else state.get("text") or "")[-QC_TEXT_MAX:]
    item = str(ctx.get("item_id") or state.get("item_id") or "")
    goal = (ctx.get("goal") or state.get("goal") or f"creative_qc verdict for {item or 'item'}")
    goal = str(goal).strip()[:300]
    log_path = resolve_log_path(cfg)
    floor, _ = thresholds(cfg)
    cap_cents, window = _cost.cap_settings(cfg)
    jstate = {"review": text, "facts_from_code": qc_code_facts(text)}

    # Ledger row: no review text in it (input_hash only).
    row = base_row({k: v for k, v in state.items() if k != "context"} | {"context": {
        k: v for k, v in ctx.items() if k != "text"} | {"text_sha256": hashlib.sha256(text.encode()).hexdigest()[:16]}})
    row.update(action="creative_qc", item_id=item, verdict=None, answers=None,
               input_hash=hashlib.sha256(text.encode()).hexdigest()[:12])
    if row["est_cost_cents"] is None:
        row["est_cost_cents"] = round((len(json.dumps(jstate)) / 3.5 + 400) * QC_PRICE_USD_PER_TOKEN * 100, 6)
    try:   # hardening F1: approved_post needs a recorded green; creative_qc rows carry their own green field
        _qc_gstatus = _greens.load(cfg=cfg).check(row.get("green"))[0]
    except Exception:
        _qc_gstatus = None
    t0 = time.monotonic()
    budget_hold = _budget_apply(row, state, cfg, dec_path, _qc_gstatus, goal)   # ENG-177, before the bypass branch
    gate = gate_mode(cfg, "creative_qc")
    if not cfg.get("enabled", True) or _bypassed({**state, "goal": goal}):
        gate = "off"
    if budget_hold:   # t4341s18248: enforced budget hold blocks creative_qc too (human = block)
        row.update(choice=QC_FAIL, reason=budget_hold["reason"], acted_on="budget_enforce")
        row["latency_ms"] = int((time.monotonic() - t0) * 1000)
        stamp_committed(row)
        log_run(dec_path, dict(row))
        return {"decision_type": "creative_qc", "decision": QC_FAIL, "reason": budget_hold["reason"],
                "acted_on": "budget_enforce", "gate": gate, "jev_used": False}
    row["mode"] = gate

    def _done(decision: str, reason: str, acted: str, jev_used: bool = False, **kw) -> dict[str, Any]:
        row.update(choice=decision, reason=reason, acted_on=acted, **kw)
        row["latency_ms"] = int((time.monotonic() - t0) * 1000)
        stamp_committed(row)
        log_run(dec_path, dict(row))
        log_run(log_path, {"event": "creative_qc", "caller": row["caller"], "goal": goal,
                           "item_id": item, "decision": decision, "reason": reason, "gate": gate})
        return {"decision_type": "creative_qc", "decision": decision, "choice": decision, "reason": reason,
                "verdict": row.get("verdict"), "answers": row.get("answers"), "jev_used": jev_used,
                "gate": gate, "model": row.get("model"), "usage": row.get("usage"),
                "cost_cents": row.get("cost_cents"), "error": row.get("error") or ""}

    if gate == "off":
        return _done(QC_FAIL, "gate_off", "fail_closed")
    if not text.strip():
        return _done(QC_FAIL, "empty_text", "fail_closed", error="empty_text")
    # FAIL-CLOSED LIVE (Abathur 2026-11-25, Chris t3560s14712): a creative_qc pass is judged only on a
    # review that proves full coverage. Context must carry video, gate_out and review_receipt; the
    # receipt must validate (md5-bound, full-duration segments, watch time >= duration, contact sheet).
    r_ok, r_errs = _qc_receipt_ok(ctx)
    if not r_ok:
        return _done(QC_FAIL, "no_full_watch_receipt", "fail_closed", error="; ".join(r_errs)[:300])
    try:
        spent = _cost.spent_cents(dec_path, window)
    except _cost.DecisionsLogInvalid as exc:   # r3 (Vet R2-M1)
        return _done(QC_FAIL, "decisions_log_invalid", "fail_closed", error=f"decisions_log_invalid: {exc}")
    est = row["est_cost_cents"] or 0.0
    if spent >= cap_cents or est > cap_cents - spent:
        detail = f"spent {spent:.4f}c of {cap_cents:.0f}c this {window}, estimate {est:.4f}c"
        return _done(QC_FAIL, "cost_cap", "fail_closed", error=f"cost_cap: {detail}")
    miss = "" if caller_present(state) else "precheck:caller_missing"
    if not miss and not key_present():
        miss = "precheck:key_missing"
    if miss:
        return _done(QC_FAIL, miss, "precheck_skip", error=miss)

    limits = cfg.get("limits") or {}
    timeout_s = float(limits.get("jev_timeout_s", DEFAULT_TIMEOUT_S))
    try:
        r = system_one(jstate, qc_questions(), model=cfg.get("model") or "jev-latest", timeout_s=timeout_s)
    except Exception as exc:
        err = format_jev_error(exc)
        out = _done(QC_FAIL, err.split(":")[0], "fail_closed", error=err, cost_reason="jev_call_failed")
        raise CreativeQCError(exc, err, out) from exc

    v = r.choices["verdict"]
    conf = None if v.confidence is None else round(float(v.confidence), 4)
    blocking = round(float(r.nouls["blocking"].noul), 4)
    severity = r.scores["severity"].score
    verdict = {"choice": v.choice, "confidence": conf}
    decision, reason = qc_policy(v.choice, conf, blocking, floor)
    cents, usage, creason = _cost.cost_from_usage(getattr(r, "usage", None), cfg)
    return _done(decision, reason, "jev", jev_used=True, confidence=conf, verdict=verdict,
                 answers={"verdict": verdict, "blocking": blocking, "severity": severity},
                 model=getattr(r, "model", None), usage=usage, cost_cents=cents, cost_reason=creason or "")
