"""Opt-in strictly read-only CLI wrapper for Chief-of-Staff check-ins (0.6.0).

Never invokes a shell (`shell=False`, explicit argv list, resolved absolute binary path,
minimal environment, temporary working directory, strict subcommand allowlist, deny-flag
enforcement including `--flag=value` forms, 20 s timeout, 12 KB output cap, redaction).

Registered as `proactive_cli_read` only when `cli_read_enabled` is true in settings.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

MAX_ARGS = 24
MAX_ARG_LEN = 200
MAX_OUTPUT_CHARS = 12_000
TIMEOUT_SECONDS = 20.0

# Built-in strictly read-only presets. Every allowed prefix is a known read-only command;
# mutating subcommands (e.g. `gh api`, `spark event`, `gws ... send/create/delete`) are refused.
PRESETS: Dict[str, Dict[str, Any]] = {
    "gh": {
        "mode": "prefix",
        "allow": (
            ("issue", "list"),
            ("issue", "view"),
            ("issue", "status"),
            ("pr", "list"),
            ("pr", "view"),
            ("pr", "status"),
            ("pr", "checks"),
            ("pr", "diff"),
            ("run", "list"),
            ("run", "view"),
            ("repo", "view"),
            ("search", "issues"),
            ("search", "prs"),
            ("release", "list"),
            ("release", "view"),
        ),
        "deny_flags": frozenset({"--web", "-w", "--exec", "-e", "--editor", "--clobber"}),
    },
    "gws": {
        "mode": "gws_grammar",
        "services": frozenset({"calendar", "gmail", "drive", "docs", "sheets", "tasks", "people"}),
        "methods": frozenset({"list", "get"}),
        "read_helpers": frozenset({
            ("calendar", "+agenda"),
            ("gmail", "+triage"),
        }),
        "deny_flags": frozenset({
            "--upload", "--output", "-o", "--json", "--body", "--data", "-d",
            "--file", "-f", "--patch", "--delete", "--update", "--create",
        }),
    },
    "spark": {
        "mode": "prefix",
        "allow": (
            ("folders",),
            ("accounts",),
            ("emails",),
            ("search",),
            ("thread",),
            ("email",),
            ("meetings",),
            ("meeting",),
            ("events",),
            ("availability",),
            ("contacts",),
            ("contact",),
            ("team",),
        ),
        "deny_flags": frozenset({
            "--output", "-o", "--save", "--download", "--download-attachments",
            "--save-attachments", "--delete", "--send", "--reply", "--edit",
        }),
    },
    "gbrain": {
        "mode": "prefix",
        "allow": (
            ("query",),
            ("search",),
            ("get",),
            ("list",),
            ("find",),
            ("backlinks",),
            ("graph",),
            ("timeline",),
            ("recall",),
            ("stats",),
            ("health",),
            ("version",),
        ),
        "read_flags": frozenset({
            "--json", "--limit", "--match", "--question", "--entity", "--type", "--types",
            "--tag", "--depth", "--include-content", "--snippet-chars", "--by",
        }),
        "deny_flags": frozenset({
            "--fix", "--apply", "--yes", "--remediate", "--write", "--delete",
            "--remove", "--install", "--output", "-o", "--save", "--execute", "--eval",
        }),
    },
}

DEFAULT_PROGRAMS: Tuple[str, ...] = ("gh", "gws", "spark")
MAX_READ_BYTES = 400_000   # a full week of meetings, before it is slimmed

_SAFE_ENV_PASSTHROUGH = (
    "HOME",
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "USER",
    "TMPDIR",
    "GH_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "GWS_CONFIG_DIR",
    "GOOGLE_WORKSPACE_CLI_CONFIG_DIR",
    "GBRAIN_DIR",
    "GBRAIN_HOME",
    "GBRAIN_SOURCE",
    "GBRAIN_ENFORCED_MEMBER",
    "GBRAIN_BRAIN_ID",
    "GBRAIN_CONFIG",
)


def enabled_programs(configured: Optional[Sequence[str]] = None) -> Tuple[str, ...]:
    """Normalized tuple of enabled preset names.

    ``None`` falls back to ``DEFAULT_PROGRAMS``; an explicit empty sequence ``[]``
    means NO programs are enabled (never broadened back to all presets).
    """
    if configured is None:
        return DEFAULT_PROGRAMS
    out: List[str] = []
    for raw in configured:
        name = str(raw or "").strip().lower()
        if name in PRESETS and name not in out:
            out.append(name)
    return tuple(out)


_FALLBACK_SYSTEM_BIN_DIRS: Tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
)

_FALLBACK_HOME_BIN_REL_DIRS: Tuple[str, ...] = (
    ".bun/bin",
    ".local/bin",
    "local/node/bin",
    ".npm-global/bin",
    ".volta/bin",
    ".asdf/shims",
    ".mise/shims",
)


def _augmented_path(extra_dir: Optional[str] = None) -> str:
    """Build a search PATH that survives stripped launchd/systemd environments.

    Preserves ``os.environ["PATH"]`` order first, then appends existing standard
    Homebrew / local-user binary directories (and ``extra_dir`` if given).
    """
    parts: List[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        clean = str(entry or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            parts.append(clean)

    for raw in (os.environ.get("PATH") or "").split(os.pathsep):
        _add(raw)
    if extra_dir:
        _add(extra_dir)
    for sys_dir in _FALLBACK_SYSTEM_BIN_DIRS:
        if os.path.isdir(sys_dir):
            _add(sys_dir)
    home = Path.home()
    for rel in _FALLBACK_HOME_BIN_REL_DIRS:
        cand = home / rel
        if cand.is_dir():
            _add(str(cand))
    return os.pathsep.join(parts)


def _resolve_binary(
    prog: str,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    if which_fn is not None:
        return which_fn(prog)
    return shutil.which(prog, path=_augmented_path())


def available_programs(
    configured: Optional[Sequence[str]] = None,
    *,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> List[str]:
    """Enabled preset names whose binary exists on PATH or standard user bin dirs."""
    return [prog for prog in enabled_programs(configured) if _resolve_binary(prog, which_fn)]


def _flag_head(arg: str) -> str:
    if not arg.startswith("-"):
        return ""
    return arg.split("=", 1)[0].strip().lower()


def validate_invocation(
    program: str,
    args: Any,
    *,
    allowed_programs: Optional[Sequence[str]] = None,
) -> Tuple[bool, str, List[str]]:
    """Validate `(program, args)` strictly before execution. Returns `(ok, error, clean_args)`."""
    prog = str(program or "").strip().lower()
    allowed_set = set(enabled_programs(allowed_programs))
    if not prog or prog not in PRESETS:
        return False, f"Program '{prog or '(empty)'}' is not a supported read-only CLI preset.", []
    if prog not in allowed_set:
        return False, f"Program '{prog}' is not enabled in cli_read_programs.", []
    if not isinstance(args, list) or not args:
        return False, "args must be a non-empty list of strings.", []
    if len(args) > MAX_ARGS:
        return False, f"Too many arguments ({len(args)} > {MAX_ARGS}).", []

    clean: List[str] = []
    for idx, raw in enumerate(args):
        if not isinstance(raw, str):
            return False, f"Argument {idx} must be a string.", []
        if "\x00" in raw or "\n" in raw or "\r" in raw:
            return False, f"Argument {idx} contains disallowed control characters.", []
        if len(raw) > MAX_ARG_LEN:
            return False, f"Argument {idx} exceeds {MAX_ARG_LEN} characters.", []
        clean.append(raw)

    preset = PRESETS[prog]
    deny_flags: frozenset[str] = preset["deny_flags"]

    # Check every flag (including --flag=value and short flag clusters like -we).
    for arg in clean:
        head = _flag_head(arg)
        if not head:
            continue
        if head in deny_flags or ("read_flags" in preset and head not in preset["read_flags"]):
            return False, f"Flag '{head}' is not allowed in read-only '{prog}' mode.", []
        if head.startswith("-") and not head.startswith("--") and len(head) > 2:
            # Combined short flags such as -wX: deny if any short char is in deny_flags.
            for ch in head[1:]:
                if f"-{ch}" in deny_flags:
                    return False, f"Flag '-{ch}' in '{head}' is not allowed in read-only '{prog}' mode.", []

    # Positional tokens before the first flag determine the subcommand.
    positionals: List[str] = []
    for arg in clean:
        if arg.startswith("-"):
            break
        positionals.append(arg.lower())
    if not positionals:
        return False, f"'{prog}' requires an allowlisted read-only subcommand.", []

    mode = preset["mode"]
    if mode == "prefix":
        matched = any(
            len(positionals) >= len(prefix) and tuple(positionals[: len(prefix)]) == prefix
            for prefix in preset["allow"]
        )
        if not matched:
            return False, f"Subcommand '{' '.join(positionals[:2])}' is not in the read-only allowlist for '{prog}'.", []
    elif mode == "gws_grammar":
        # Allow explicit read-only `+` helpers (`gws calendar +agenda`, `gws gmail +triage`)
        # as well as `gws <service> <resource...> <list|get>`.
        read_helpers = preset.get("read_helpers") or frozenset()
        if len(positionals) == 2 and (positionals[0], positionals[1]) in read_helpers:
            pass
        else:
            if len(positionals) < 3:
                return False, "gws read calls must follow `gws <service> <resource...> <list|get>` or an allowlisted read helper (e.g. `gws calendar +agenda`).", []
            service = positionals[0]
            method = positionals[-1]
            if service not in preset["services"]:
                return False, f"gws service '{service}' is not in the read-only allowlist.", []
            if method not in preset["methods"]:
                return False, f"gws method '{method}' is not read-only (only list/get are allowed).", []
            # Reject any suspicious write verbs inside middle resource segments.
            if any(seg in {"send", "delete", "create", "update", "patch", "insert", "import", "batchdelete", "batchmodify"}
                   for seg in positionals[1:-1]):
                return False, f"gws resource path '{' '.join(positionals)}' is not allowed in read-only mode.", []
    else:  # pragma: no cover
        return False, "Unsupported preset mode.", []

    return True, "", clean


def _minimal_env(*, extra_bin_dir: Optional[str] = None) -> Dict[str, str]:
    env = {k: os.environ[k] for k in _SAFE_ENV_PASSTHROUGH if k in os.environ}
    env["PATH"] = _augmented_path(extra_bin_dir)
    env.update({
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "NO_COLOR": "1",
        "PAGER": "cat",
        "GH_PAGER": "cat",
        "BROWSER": "/usr/bin/false",
    })
    return env


def _read_bounded_stream(pipe: Any, limit: int, out_buf: bytearray, overflow_flag: List[bool], proc: Any) -> None:
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            remaining = limit - len(out_buf)
            if remaining > 0:
                out_buf.extend(chunk[:remaining])
            if len(out_buf) >= limit:
                overflow_flag[0] = True
                try:
                    proc.terminate()
                except OSError:
                    pass
                break
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _run_bounded(argv: List[str], *, cwd: str, env: Dict[str, str], timeout: float) -> Tuple[int, str, str, bool]:
    """Run subprocess in binary mode with strict memory cap (`MAX_READ_BYTES`) and timeout."""
    proc = subprocess.Popen(
        argv,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
    )
    out_buf = bytearray()
    err_buf = bytearray()
    out_over = [False]
    err_over = [False]
    t_out = threading.Thread(target=_read_bounded_stream, args=(proc.stdout, MAX_READ_BYTES, out_buf, out_over, proc), daemon=True)
    t_err = threading.Thread(target=_read_bounded_stream, args=(proc.stderr, 16_384, err_buf, err_over, proc), daemon=True)
    t_out.start()
    t_err.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=2.0)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        raise
    t_out.join(timeout=1.0)
    t_err.join(timeout=1.0)
    rc = 0 if out_over[0] else int(proc.returncode or 0)
    return rc, out_buf.decode("utf-8", errors="replace"), err_buf.decode("utf-8", errors="replace"), out_over[0]


def _slim_events(text: str) -> str:
    """Spark's calendar JSON without the invite boilerplate. One busy day of guest lists and dial-in notes
    is longer than the output cap, so the end of the day used to be cut off."""
    try:
        events = json.loads(text)["events"]
        rows = []
        for ev in events:
            guests = [g for g in ev.get("attendees") or [] if g.get("email")]
            row = {k: ev.get(k) for k in ("title", "start", "end", "all_day", "attending_status")}
            row["calendar"] = (ev.get("calendar") or {}).get("title")
            row["organizer"] = (ev.get("organizer") or {}).get("email")
            row["location"] = str(ev.get("location") or "")[:120]
            row["notes"] = " ".join(str(ev.get("notes") or "").split())[:160]
            if len(guests) <= 8:
                row["guests"] = ", ".join(f"{g['email']} ({g.get('status') or 'no answer'})" for g in guests)
            else:
                yes = sum(g.get("status") == "accepted" for g in guests)
                row["guests"] = f"{len(guests)} invited, {yes} accepted"
            rows.append({k: v for k, v in row.items() if v})
        return json.dumps({"events": rows}, ensure_ascii=False)
    except (ValueError, KeyError, TypeError, AttributeError):
        return text


def run(
    program: str,
    args: Any,
    *,
    allowed_programs: Optional[Sequence[str]] = None,
    redact_fn: Optional[Callable[[str], str]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
    runner: Any = None,
    timeout: float = TIMEOUT_SECONDS,
    max_chars: int = MAX_OUTPUT_CHARS,
) -> Dict[str, Any]:
    """Validate and execute one read-only CLI command with `shell=False` and bounded memory.
    *max_chars* is for our own pre-fetch, which parses the answer: cut-off JSON cannot be parsed."""
    ok, err, clean_args = validate_invocation(program, args, allowed_programs=allowed_programs)
    if not ok:
        return {"ok": False, "error": err}

    prog = str(program).strip().lower()
    binary = _resolve_binary(prog, which_fn)
    if not binary or not Path(binary).is_file():
        return {"ok": False, "error": f"'{prog}' is not installed on this machine."}

    resolved_bin = Path(binary).resolve()
    argv = [str(resolved_bin), *clean_args]
    child_env = _minimal_env(extra_bin_dir=str(resolved_bin.parent))
    stream_truncated = False
    try:
        with tempfile.TemporaryDirectory(prefix="hq-proactive-cli-") as tmpdir:
            if runner is None:
                returncode, stdout, stderr, stream_truncated = _run_bounded(
                    argv, cwd=tmpdir, env=child_env, timeout=timeout
                )
            else:
                proc = runner(
                    argv,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    timeout=timeout,
                    cwd=tmpdir,
                    env=child_env,
                )
                stdout = str(getattr(proc, "stdout", "") or "")
                stderr = str(getattr(proc, "stderr", "") or "")
                returncode = int(getattr(proc, "returncode", 0) or 0)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"'{prog}' timed out after {int(timeout)}s."}
    except OSError as exc:
        return {"ok": False, "error": f"Could not run '{prog}': {exc}"}

    if prog == "spark" and clean_args[0] == "events":
        stdout = _slim_events(stdout)
    truncated = stream_truncated or (len(stdout) > max_chars)
    if len(stdout) > max_chars:
        stdout = stdout[:max_chars].rstrip() + "\n… [truncated]"
    elif stream_truncated:
        stdout = stdout.rstrip() + "\n… [truncated]"
    stderr = stderr[:2000]
    if redact_fn is None:
        try:
            from . import policy as _pol
        except ImportError:
            import sys
            _pol = sys.modules.get("hermes_hq_proactive_policy")  # type: ignore[assignment]
        if _pol is not None and hasattr(_pol, "mask_secrets"):
            redact_fn = _pol.mask_secrets
    if redact_fn is not None:
        stdout = redact_fn(stdout)
        stderr = redact_fn(stderr)
    return {
        "ok": returncode == 0,
        "program": prog,
        "exit_code": returncode,
        "output": stdout,
        "stderr": stderr if returncode != 0 else "",
        "truncated": truncated,
    }


def tool_schema(programs: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Tool schema for `proactive_cli_read`, scoped to the enabled presets."""
    progs = list(enabled_programs(programs)) or list(DEFAULT_PROGRAMS)
    return {
        "name": "proactive_cli_read",
        "description": (
            "Run one allowlisted, strictly read-only CLI command during a Proactivity check-in "
            "(no shell, no writes). Examples: program='spark' args=['events','--json','--today'] or "
            "['events','--json','--tomorrow'] or ['events','--json','--week'] or "
            "['events','--json','--start','2026-03-04','--end','2026-03-08'] or "
            "['emails','--json','--filter','is:unreplied newer_than:7d','--limit','20']; "
            "program='gh' args=['pr','list','--limit','10']; "
            "program='gws' args=['calendar','+agenda','--days','2'] or ['calendar','events','list']."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "program": {
                    "type": "string",
                    "enum": progs,
                    "description": "Allowlisted read-only CLI program.",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": MAX_ARGS,
                    "description": "Argument vector (passed directly with shell=False; no pipes or chaining).",
                },
            },
            "required": ["program", "args"],
        },
    }
