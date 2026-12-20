from __future__ import annotations

import json
import sys

from src import hints as _hints
from src.router import CreativeQCError, GoalError, InputError, format_jev_error, route_task, write_error_row
from src.secrets import MissingKeyError

# Exit codes (2026-11-12 Engineer): nonzero never means proceed.
EXIT_OK = 0
EXIT_USAGE = 2        # no input, bad JSON, empty/whitespace goal
EXIT_KEY_MISSING = 4  # TYPESAFE_API_KEY not in env or box keyring: FAIL CLOSED
EXIT_JEV_ERROR = 5    # Jev/API error or timeout

GREENS_USAGE = """Usage:
  python -m src.cli greens add <id> --source "<where Chris said it>" --by <bot> [--standing]
  python -m src.cli greens revoke <id> --source "<why>" --by <bot>
  python -m src.cli greens check "<green text>"
Ids: t123u, t123s456, chris-YYYYMMDD-HHMM-slug, logan-..., standing-t123u-..., t123u-standard-vN.
Appends one line to config/greens.yaml (append-only). Free text and placeholders are rejected."""


REQUIRED_FIELDS = "required fields: caller, action, goal"
# Hole 4 (staged): optional action_class on the JSON (top-level or context): Free, Auto-post,
# Per-item, Hard rail. Missing defaults to Per-item. Read first in router.decide_ex.
# Optional gate_pass (top-level or context) clears Auto-post with a standing green.
INPUT_ERRORS = ("bad_input", "goal_required", "caller_required", "action_required")


def _fail(code: int, error: str, msg: str, state: dict | None = None, extra: dict | None = None) -> int:
    dtype = (state or {}).get("decision_type")
    choice = {"needs_approval": "ask_chris", "creative_qc": "human"}.get(dtype, "hold")
    print(f"jev-cli: {msg}", file=sys.stderr)
    if error in INPUT_ERRORS:
        print(f"jev-cli: {REQUIRED_FIELDS}", file=sys.stderr)
        print(f"jev-cli: example: {_hints.EXAMPLE}", file=sys.stderr)
    payload = {"error": error, "choice": choice, "jev_used": False, "exit_code": code}
    hints = _hints.schema_hints(state) if state else []
    if hints:
        payload["hints"] = hints
        for h in hints:
            print(f"jev-cli: hint: {h}", file=sys.stderr)
    if error in INPUT_ERRORS:
        payload["example"] = _hints.EXAMPLE
    if extra:
        payload.update(extra)
    if dtype == "creative_qc":
        payload.update(decision="human", reason=error.split(":")[0], decision_type="creative_qc")
    print(json.dumps(payload))
    return code


def _opt(args: list[str], name: str) -> str:
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return ""


def greens_main(args: list[str]) -> int:
    """Append-only way for Primo to record a Chris green. Hole 8: --by must be Primo."""
    from src import greens
    if not args or args[0] not in ("add", "revoke", "check") or len(args) < 2:
        print(GREENS_USAGE, file=sys.stderr)
        return EXIT_USAGE
    cmd, gid = args[0], args[1]
    if cmd == "check":
        status, matched = greens.load().check(gid)
        print(json.dumps({"green": gid, "status": status, "matched_id": matched,
                          "valid": status in ("valid", "standing")}))
        return EXIT_OK
    kind = "revoke" if cmd == "revoke" else ("standing" if "--standing" in args else "green")
    try:
        entry = greens.append(gid, kind, _opt(args, "--source"), _opt(args, "--by"))
    except ValueError as exc:
        print(f"jev-cli greens: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(json.dumps({"appended": entry, "path": str(greens.registry_path())}))
    return EXIT_OK


HANDOFF_USAGE = """Usage:
  python -m src.cli handoff --from <your bot> --to <target bot> --job "<what you handed off>" [--path <file>]
Logging only (Chris standing green t3294s13298): writes one decisions row, never blocks, no Jev call, $0."""


def handoff_main(args: list[str]) -> int:
    """2026-11-20 Engineer: log a bot-to-bot handoff. Logging only, never an approval gate."""
    from datetime import datetime, timezone
    from src.config import resolve_decisions_path
    from src.logger import log_run
    vals = {k: _opt(args, f"--{k}").strip() for k in ("from", "to", "job", "path")}
    missing = [f"--{k}" for k in ("from", "to", "job") if not vals[k]]
    if missing:
        print(f"jev-cli handoff: missing {', '.join(missing)}\n{HANDOFF_USAGE}", file=sys.stderr)
        return EXIT_USAGE
    from src.callers import canonical_caller
    from src.cost import stamp_committed
    row = {"ts": datetime.now(timezone.utc).isoformat(), "caller": canonical_caller(vals["from"]),
           "decision_type": "handoff",
           "action": "handoff", "target": canonical_caller(vals["to"]), "job": vals["job"][:500],
           "path": vals["path"],
           "choice": "logged", "acted_on": "log_only", "mode": "log_only", "green": "t3294s13298",
           "cost_cents": 0, "latency_ms": 0, "error": "", "written_by": "jev-cli"}
    stamp_committed(row)
    log_run(resolve_decisions_path(router_load_config()), row)
    print(json.dumps({"logged": True, "decision_type": "handoff", "caller": row["caller"],
                      "target": row["target"], "ts": row["ts"]}))
    return EXIT_OK


def router_load_config():
    from src import router
    return router.load_config()


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv:
        print("Usage: python -m src.cli '<json state>'   |   python -m src.cli greens ...", file=sys.stderr)
        return EXIT_USAGE
    if argv[0] == "greens":
        return greens_main(argv[1:])
    if argv[0] == "handoff":
        return handoff_main(argv[1:])
    try:
        state = json.loads(argv[0])
        if not isinstance(state, dict):
            raise ValueError("top-level JSON must be an object")
    except ValueError as exc:
        code, hint = _hints.classify_bad_input(argv[0])
        write_error_row({}, "bad_input", "hold", {"hint_code": code, "input_chars": len(argv[0])})
        return _fail(EXIT_USAGE, "bad_input", f"invalid JSON input ({exc}). Hint [{code}]: {hint}",
                     extra={"hint_code": code, "hint": hint, "example": _hints.EXAMPLE})
    try:
        out = route_task(state)
    except GoalError as exc:
        return _fail(EXIT_USAGE, "goal_required", str(exc), state)
    except InputError as exc:
        return _fail(EXIT_USAGE, exc.error, str(exc), state)
    except CreativeQCError as exc:  # row already written; decision human (fail closed)
        code = EXIT_KEY_MISSING if exc.err == "key_missing" else EXIT_JEV_ERROR
        print(f"jev-cli: creative_qc Jev call failed ({type(exc.cause).__name__}); decision human", file=sys.stderr)
        print(json.dumps(exc.out | {"exit_code": code}, default=str))
        return code
    except MissingKeyError as exc:
        return _fail(EXIT_KEY_MISSING, "key_missing",
                     f"{exc}. Failing closed; do not treat as proceed. "
                     "Fix: export TYPESAFE_API_KEY or restore it to the box keyring.", state)
    except Exception as exc:  # API error, timeout
        tagged = format_jev_error(exc)
        err = "jev_timeout" if tagged == "jev_timeout" else ("key_missing" if tagged == "key_missing" else "jev_error")
        msg = f"Jev call failed ({type(exc).__name__})"
        if tagged not in ("jev_timeout", "key_missing", f"jev_error:{type(exc).__name__}"):
            suffix = tagged.removeprefix(f"jev_error:{type(exc).__name__}").strip()
            if suffix:
                msg = f"{msg}: {suffix}"
        return _fail(EXIT_JEV_ERROR, err, msg, state)
    _h = _hints.schema_hints(state)
    if _h:
        out["hints"] = _h
        for h in _h:
            print(f"jev-cli: hint: {h}", file=sys.stderr)
    if out.get("warning") == "missing_action":
        print(f"jev-cli: warning: missing action ({REQUIRED_FIELDS}); soft mode, not rejected",
              file=sys.stderr)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
