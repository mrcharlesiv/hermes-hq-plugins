"""Safe, shell-free CLI bridge to the local ``gbrain`` binary.

Every invocation uses ``shell=False``, an explicit argv list, a resolved absolute
binary path, bounded timeouts, output byte caps, and strict subcommand guards.
Read-only operations use ``run_read`` which refuses every mutating subcommand.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from . import store as _store_mod
except ImportError:  # pragma: no cover - loaded via spec_from_file_location
    import importlib.util
    import sys

    _existing = sys.modules.get("hermes_hq_gbrain_store")
    if _existing is not None:
        _store_mod = _existing
    else:
        _spec = importlib.util.spec_from_file_location("hermes_hq_gbrain_store", Path(__file__).with_name("store.py"))
        _store_mod = importlib.util.module_from_spec(_spec)
        sys.modules["hermes_hq_gbrain_store"] = _store_mod
        _spec.loader.exec_module(_store_mod)

READ_TIMEOUT_SECONDS = 15.0
FAST_TIMEOUT_SECONDS = 5.0
WRITE_TIMEOUT_SECONDS = 25.0
SYNC_TIMEOUT_SECONDS = 45.0
MAX_READ_BYTES = 512_000

READ_SUBCOMMANDS = frozenset({
    "version",
    "engine",
    "doctor",
    "stats",
    "health",
    "list",
    "find",
    "search",
    "query",
    "get",
    "backlinks",
    "graph",
    "timeline",
    "recall",
})

WRITE_SUBCOMMANDS = frozenset({
    "remember",
    "put",
    "sync",
})

READ_FLAGS = frozenset({
    "--json", "--limit", "--source-id", "--types", "--type", "--tag",
    "--match", "--include-content", "--include-timeline-entries", "--question",
    "--entity", "--depth", "--by", "--tier", "--fast", "--snippet-chars",
})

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

_SAFE_ENV_KEYS: Tuple[str, ...] = (
    "HOME",
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "USER",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "GBRAIN_DIR",
    "GBRAIN_HOME",
    "GBRAIN_SOURCE",
    "GBRAIN_ENFORCED_MEMBER",
    "GBRAIN_BRAIN_ID",
    "GBRAIN_CONFIG",
    "GBRAIN_DATABASE_URL",
    "GBRAIN_POSTGRES_URL",
    "DATABASE_URL",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "VOYAGE_API_KEY",
    "GEMINI_API_KEY",
)

_SOURCE_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)
_TIMELINE_HEADING_RE = re.compile(r"(?m)^##\s+Timeline\b.*$")
_FACT_TABLE = re.compile(
    r"(?:^## Facts[ \t]*\n\s*)?<!---?\s*gbrain:facts:begin\s*-->(.*?)(?:<!---?\s*gbrain:facts:end\s*-->|\Z)",
    re.S | re.M,
)


@dataclass(frozen=True)
class CommandResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    data: Any = None
    error: str = ""


RunnerFn = Callable[[Sequence[str], Optional[str], float], CommandResult]


def augmented_path(extra_dir: Optional[str] = None) -> str:
    """Build a PATH that finds bun/homebrew/local installs even under launchd."""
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
    home = os.environ.get("HOME") or str(Path.home())
    if home:
        for rel in _FALLBACK_HOME_BIN_REL_DIRS:
            cand = os.path.join(home, rel)
            if os.path.isdir(cand):
                _add(cand)
    return os.pathsep.join(parts)


def resolve_binary(configured: str = "") -> Optional[str]:
    """Return an absolute executable path to ``gbrain``, or None when absent."""
    raw = str(configured or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if (candidate.is_absolute() and candidate.name in ("gbrain", "gbrain.exe")
                and candidate.is_file() and os.access(str(candidate), os.X_OK)):
            return str(candidate.resolve())
        return None
    found = shutil.which("gbrain", path=augmented_path())
    if not found:
        return None
    try:
        resolved = str(Path(found).resolve())
    except OSError:
        resolved = found
    return resolved if os.access(resolved, os.X_OK) else None


def is_valid_slug(slug: str) -> bool:
    s = str(slug or "").strip()
    if not 0 < len(s) <= 255:
        return False
    # GBrain supports multilingual slugs, leading underscores and names
    # like calendar:event-1. Each part must be nonempty and non-dot-led.
    for part in re.split(r"[:/]", s):
        if not part or part[0] in ".-":
            return False
        if any(c not in "._-" and unicodedata.category(c)[0] not in "LMN" for c in part):
            return False
    return True


def _bad_value(*values: str) -> bool:
    """Never let dynamic text be interpreted as a CLI option, including global flags."""
    return any(v.strip().startswith("-") or "\0" in v for v in values)


def validate_read_args(args: Sequence[str]) -> Tuple[bool, str]:
    if not args:
        return False, "Missing gbrain subcommand."
    sub = str(args[0] or "").strip().lower()
    if sub not in READ_SUBCOMMANDS:
        return False, f"Subcommand '{sub}' is not allowed in read-only mode."
    if sub == "engine" and (len(args) < 2 or str(args[1]).strip().lower() != "status"):
        return False, "Only 'gbrain engine status' is allowed in read-only mode."
    for arg in args[1:]:
        if str(arg).startswith("-") and arg not in READ_FLAGS:
            return False, "Unsupported flag in read-only mode."
    return True, ""


def _parse_json_output(text: str) -> Any:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        pass
    # An older CLI can print a warning line before its result. Never treat a
    # nested array inside a malformed or truncated response as the result.
    for line in raw.splitlines()[:5]:
        if line.strip().startswith(("{", "[")):
            return None
        raw = raw[len(line):].lstrip()
        if raw.startswith(("{", "[")):
            try:
                return json.loads(raw)
            except ValueError:
                return None
    return None


def _build_env(binary: str, brain_dir: str = "") -> Dict[str, str]:
    env: Dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["PATH"] = augmented_path(str(Path(binary).parent))
    if brain_dir.strip():
        # GBRAIN_HOME names the parent of .gbrain. GBRAIN_DIR is not a GBrain
        # config override and silently reading the default brain is unsafe.
        home = Path(brain_dir).expanduser()
        env["GBRAIN_HOME"] = str(home.parent if home.name == ".gbrain" else home)
        env.pop("DATABASE_URL", None)
        env.pop("GBRAIN_DATABASE_URL", None)
    env.setdefault("NO_COLOR", "1")
    return env


def _default_run(
    binary: str,
    args: Sequence[str],
    *,
    brain_dir: str = "",
    stdin_text: Optional[str] = None,
    timeout: float = READ_TIMEOUT_SECONDS,
) -> CommandResult:
    argv = [binary, *[str(a) for a in args]]
    env = _build_env(binary, brain_dir=brain_dir)
    try:
        with (tempfile.TemporaryDirectory(prefix="hermes-gbrain-cwd-") as cwd,
              tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err):
            proc = subprocess.run(
                argv,
                input=(stdin_text or "").encode("utf-8"),
                stdout=out,
                stderr=err,
                timeout=timeout,
                cwd=cwd,
                env=env,
                shell=False,
                check=False,
            )
            out.seek(0)
            err.seek(0)
            output = out.read(MAX_READ_BYTES + 1)
            stderr = err.read(32_000).decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return CommandResult(ok=False, returncode=124, stdout="", stderr="", error=f"gbrain timed out after {int(timeout)}s.")
    except (OSError, ValueError) as exc:
        return CommandResult(ok=False, returncode=127, stdout="", stderr="", error=f"Could not run gbrain: {exc}")

    if len(output) > MAX_READ_BYTES:
        return CommandResult(False, 1, "", "", error="This result is too large to display. Try a narrower search or open it in GBrain.")
    stdout = output.decode("utf-8", errors="replace")
    parsed = _parse_json_output(stdout)
    if proc.returncode != 0:
        err_msg = ""
        if isinstance(parsed, dict):
            err_msg = str(parsed.get("message") or parsed.get("error") or "")
            if parsed.get("code") == "sync_not_applicable":
                err_msg = "This brain has no Git repository to sync. Your GBrain pages and facts are already saved."
            elif parsed.get("code") == "no_brain":
                err_msg = "GBrain is installed, but no brain is configured on this bot’s host."
        if not err_msg:
            first_line = next((ln.strip() for ln in (stderr or stdout).splitlines() if ln.strip()), "")
            err_msg = first_line or f"gbrain exited with status {proc.returncode}."
        return CommandResult(
            ok=False,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            data=parsed,
            error=_store_mod.mask_secrets(err_msg)[:300],
        )
    if "--json" in args and parsed is None and args[0] != "sync":
        return CommandResult(False, 1, "", "", error="GBrain returned an unreadable result. Check the CLI version on the bot’s host.")
    return CommandResult(ok=True, returncode=0, stdout=stdout, stderr=stderr, data=parsed)


def split_page_markdown(markdown: str) -> Dict[str, Any]:
    """Split a GBrain page into frontmatter dict, compiled truth, and timeline section."""
    text = str(markdown or "")
    frontmatter: Dict[str, str] = {}
    body = text
    m_fm = _FRONTMATTER_RE.match(text)
    if m_fm:
        for line in m_fm.group(1).splitlines():
            if ":" in line and not line.lstrip().startswith("-"):
                k, v = line.split(":", 1)
                key = k.strip()
                val = v.strip().strip("\"'")
                if key:
                    frontmatter[key] = val
        body = text[m_fm.end():]
    m_tl = _TIMELINE_HEADING_RE.search(body)
    if m_tl:
        compiled_truth = body[:m_tl.start()].strip()
        timeline_md = body[m_tl.start():].strip()
    else:
        compiled_truth = body.strip()
        timeline_md = ""
    return {
        "frontmatter": frontmatter,
        "compiled_truth": compiled_truth,
        "timeline_markdown": timeline_md,
    }


def _extract_rows(data: Any, keys: Sequence[str]) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in keys:
            val = data.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
    return []


def _restricted(row: Mapping[str, Any]) -> bool:
    """CLI versions can expose the page's access fields directly or under frontmatter."""
    return any(isinstance(meta, Mapping) and (meta.get("visibility") == "private" or meta.get("readable_by"))
               for meta in (row, row.get("frontmatter")))


def _norm_page_hit(row: Mapping[str, Any]) -> Dict[str, Any]:
    slug = str(row.get("slug") or row.get("page_slug") or row.get("path") or "").strip()
    title = str(row.get("title") or row.get("name") or slug.split("/")[-1].replace("-", " ").title()).strip()
    snippet = str(
        row.get("snippet")
        or row.get("content")
        or row.get("excerpt")
        or row.get("summary")
        or row.get("chunk_text")
        or ""
    ).strip()
    # A search excerpt may start halfway through the ledger, after its opening marker.
    prose = _FACT_TABLE.sub("", snippet).strip()
    if "gbrain:facts:end" in prose or re.search(r"\|\s*private\s*\|", prose):
        prose = ""
    raw_score = row.get("score") if row.get("score") is not None else row.get("rrf_score")
    score: Optional[float] = None
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        score = round(float(raw_score), 4)
    tags_raw = row.get("tags")
    tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
    return {
        "slug": slug,
        "title": title,
        "type": str(row.get("type") or row.get("page_type") or "").strip(),
        "snippet": _store_mod.mask_secrets(prose)[:600],
        "score": score,
        "tags": tags,
        "updated_at": str(row.get("updated_at") or row.get("modified_at") or "").strip() or None,
        "source_id": str(row.get("source_id") or "").strip() or None,
    }


def _norm_fact(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(row.get("id") or row.get("fact_id") or "").strip(),
        "fact": _store_mod.mask_secrets(str(row.get("fact") or row.get("text") or row.get("claim") or "").strip()),
        "entity": str(row.get("entity") or row.get("entity_slug") or "").strip(),
        "kind": str(row.get("kind") or "fact").strip(),
        "provenance": _store_mod.mask_secrets(str(row.get("provenance") or row.get("source") or "").strip()),
        "visibility": str(row.get("visibility") or "").strip(),
        "created_at": str(row.get("created_at") or row.get("valid_from") or "").strip() or None,
    }


def _page_facts(match: re.Match[str], slug: str) -> List[Dict[str, Any]]:
    """Render the CLI's generated facts table separately from the page prose."""
    rows = [
        [v.strip().replace(r"\|", "|") for v in re.split(r"(?<!\\)\|", line.strip()[1:-1])]
        for line in match.group(1).splitlines() if line.strip().startswith("|") and line.strip().endswith("|")
    ]
    if not rows or "claim" not in rows[0]:
        return []
    return [
        _norm_fact({**dict(zip(rows[0], row)), "entity": slug, "id": row[0]})
        for row in rows[2:] if len(row) == len(rows[0])
    ]


def _write_result(res: CommandResult) -> Dict[str, Any]:
    """A successful process can still be returning a pending write receipt."""
    if not res.ok:
        return {"ok": False, "error": res.error}
    data = res.data if isinstance(res.data, dict) else {}
    if data.get("state") in ("queued", "running") or data.get("status") == "write_pending":
        return {"ok": False, "error": "GBrain is still processing this change. Refresh before trying again."}
    if (data.get("state") not in (None, "committed") or data.get("status") in ("error", "refused", "failed")
            or data.get("error") or data.get("ok") is False or not data):
        return {"ok": False, "error": "GBrain didn’t confirm the change. Refresh to check the current version."}
    return {"ok": True, "result": data}


class GBrainClient:
    """High-level typed client around the local ``gbrain`` CLI."""

    def __init__(
        self,
        *,
        gbrain_bin: str = "",
        brain_dir: str = "",
        runner: Optional[RunnerFn] = None,
    ) -> None:
        self.configured_bin = str(gbrain_bin or "").strip()
        self.brain_dir = str(brain_dir or "").strip()
        self._runner = runner

    @property
    def binary(self) -> Optional[str]:
        if self._runner is not None:
            return self.configured_bin or "/usr/local/bin/gbrain"
        return resolve_binary(self.configured_bin)

    def run_read(self, args: Sequence[str], *, timeout: float = READ_TIMEOUT_SECONDS) -> CommandResult:
        ok, reason = validate_read_args(args)
        if not ok:
            return CommandResult(ok=False, returncode=2, stdout="", stderr="", error=reason)
        if self._runner is not None:
            return self._runner(list(args), None, timeout)
        binary = self.binary
        if not binary:
            return CommandResult(
                ok=False,
                returncode=127,
                stdout="",
                stderr="",
                error="GBrain CLI is not installed on this machine.",
            )
        return _default_run(binary, args, brain_dir=self.brain_dir, timeout=timeout)

    def run_write(
        self,
        args: Sequence[str],
        *,
        stdin_text: Optional[str] = None,
        timeout: float = WRITE_TIMEOUT_SECONDS,
    ) -> CommandResult:
        if not args or str(args[0]).strip().lower() not in WRITE_SUBCOMMANDS:
            return CommandResult(ok=False, returncode=2, stdout="", stderr="", error="Write subcommand not allowed.")
        if self._runner is not None:
            return self._runner(list(args), stdin_text, timeout)
        binary = self.binary
        if not binary:
            return CommandResult(
                ok=False,
                returncode=127,
                stdout="",
                stderr="",
                error="GBrain CLI is not installed on this machine.",
            )
        return _default_run(binary, args, brain_dir=self.brain_dir, stdin_text=stdin_text, timeout=timeout)

    def status_snapshot(self) -> Dict[str, Any]:
        """Verify database access, not just a successful executable/config probe."""
        binary = self.binary
        if not binary:
            return {
                "installed": False,
                "binary": None,
                "cli_version": None,
                "ready": False,
                "engine": None,
                "stats": None,
                "health": None,
                "error": "GBrain CLI was not found on this machine.",
            }
        ver_res = self.run_read(["version"], timeout=FAST_TIMEOUT_SECONDS)
        cli_version = (ver_res.stdout or "").strip().splitlines()[0] if ver_res.ok and ver_res.stdout.strip() else None

        eng_res = self.run_read(["engine", "status", "--json"], timeout=FAST_TIMEOUT_SECONDS)
        # Engine status includes host paths, environment and database URLs.
        engine = None
        if eng_res.ok and isinstance(eng_res.data, dict):
            engine = {k: eng_res.data[k] for k in ("effective_engine", "engine", "thin_client") if k in eng_res.data}

        stats_res = self.run_read(["stats", "--json"])
        stats = stats_res.data if stats_res.ok and isinstance(stats_res.data, dict) else {}
        page_count = stats.get("total_pages", stats.get("page_count"))
        ready = bool(ver_res.ok and isinstance(page_count, int))
        error = None if ready else stats_res.error or ver_res.error or "Could not read this brain. Check the GBrain configuration."
        return {
            "installed": True,
            "cli_version": cli_version,
            "ready": ready,
            "engine": engine,
            "stats": {"total_pages": page_count} if ready else None,
            "error": error,
        }

    def search(
        self,
        query: str,
        *,
        mode: str = "hybrid",
        page_type: str = "",
        limit: int = 8,
        for_bot: bool = False,
    ) -> Dict[str, Any]:
        q = str(query or "").strip()
        if not q:
            return {"ok": True, "query": "", "mode": mode, "results": [], "facts": []}
        lim = max(1, min(30, int(limit or 8)))
        cmd = "search" if str(mode).strip().lower() == "keyword" else "query"
        if _bad_value(q, page_type):
            return {"ok": False, "error": "Search text and filters cannot start with a dash."}
        # Put flags first: 'search modes', 'search stats' and 'search tune'
        # are separate administrative subcommands, not literal queries.
        args: List[str] = [cmd, "--limit", str(lim), "--snippet-chars", "600", "--json", q]
        if cmd == "search":
            args.extend(["--match", "keyword"])
        if page_type.strip():
            args.extend(["--types", page_type.strip()])
        res = self.run_read(args, timeout=READ_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "query": q, "mode": mode, "results": [], "facts": [], "error": res.error}
        rows = _extract_rows(res.data, ("results", "pages", "hits", "rows", "items"))
        facts_rows = _extract_rows(res.data, ("facts", "memories")) if isinstance(res.data, dict) else []
        results = []
        for row in rows:
            if row.get("result_type") == "fact" or row.get("fact_id") is not None:
                # Some versions return fact hits in the page array. page_slug
                # is their entity, not a page result. Visibility can be absent.
                facts_rows.append({**row, "fact": row.get("fact") or row.get("chunk_text"), "entity": row.get("page_slug")})
            elif row.get("slug") or row.get("page_slug") or row.get("path"):
                if not for_bot or not _restricted(row):
                    results.append(_norm_page_hit(row))
        facts = [_norm_fact(f) for f in facts_rows if (f.get("fact") or f.get("text") or f.get("claim"))
                 and (not for_bot or f.get("visibility") == "world")]
        return {"ok": True, "query": q, "mode": cmd, "results": results, "facts": facts}

    def list_pages(
        self,
        *,
        page_type: str = "",
        tag: str = "",
        query: str = "",
        limit: int = 40,
    ) -> Dict[str, Any]:
        lim = max(1, min(100, int(limit or 40)))
        q = str(query or "").strip()
        if _bad_value(q, page_type, tag):
            return {"ok": False, "pages": [], "error": "Filters cannot start with a dash."}
        if q:
            args = ["find", q, "--limit", str(lim), "--json"]
            if page_type.strip():
                args.extend(["--type", page_type.strip()])
        else:
            args = ["list", "--limit", str(lim), "--json"]
            if page_type.strip():
                args.extend(["--type", page_type.strip()])
            if tag.strip():
                args.extend(["--tag", tag.strip()])
        res = self.run_read(args, timeout=READ_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "pages": [], "error": res.error}
        rows = _extract_rows(res.data, ("pages", "results", "rows", "items"))
        pages = [_norm_page_hit(r) for r in rows if r.get("slug") or r.get("page_slug") or r.get("path")]
        return {"ok": True, "pages": pages}

    def get_page(self, slug: str, *, source_id: str = "", for_bot: bool = False) -> Dict[str, Any]:
        clean = str(slug or "").strip()
        if not is_valid_slug(clean):
            return {"ok": False, "error": "Invalid page slug."}
        if source_id and not _SOURCE_RE.fullmatch(source_id):
            return {"ok": False, "error": "Invalid GBrain source."}
        scope = ["--source-id", source_id] if source_id else []
        res = self.run_read(["get", clean, "--include-content", "--include-timeline-entries", "--json", *scope])
        if not res.ok:
            return {"ok": False, "slug": clean, "error": res.error}
        raw = res.data if isinstance(res.data, dict) else {}
        if raw.get("truncated"):
            return {"ok": False, "error": "This page is too large to display in HQ. Open it in GBrain to read it in full."}
        content = str(raw.get("content") or raw.get("markdown") or raw.get("compiled_truth") or raw.get("body") or "")
        split = split_page_markdown(content)
        frontmatter = raw.get("frontmatter") if isinstance(raw.get("frontmatter"), dict) else split["frontmatter"]
        if for_bot and (_restricted(raw) or _restricted(frontmatter)):
            return {"ok": False, "error": "This page is restricted."}
        truth = str(raw.get("compiled_truth", split["compiled_truth"]) or "")
        timeline_md = str(raw.get("timeline") or split["timeline_markdown"])
        # CLI markdown embeds a copy of the local fact ledger. Bot reads
        # always exclude it and use shared-only recall instead.
        facts = []
        for text in (truth, timeline_md):
            for match in _FACT_TABLE.finditer(text):
                if not for_bot:
                    facts.extend(_page_facts(match, clean))
        if for_bot or facts:
            truth, timeline_md = (_FACT_TABLE.sub("", text).strip() for text in (truth, timeline_md))
        if for_bot:
            content = _FACT_TABLE.sub("", content).strip()
        title = str(
            raw.get("title")
            or split["frontmatter"].get("title")
            or clean.split("/")[-1].replace("-", " ").title()
        ).strip()
        page_type = str(raw.get("type") or split["frontmatter"].get("type") or "").strip()
        revision = raw.get("revision")

        warnings = []
        backlinks_res = self.run_read(["backlinks", clean, "--limit", "50", "--json", *scope], timeout=FAST_TIMEOUT_SECONDS)
        if not backlinks_res.ok:
            warnings.append("Couldn’t load backlinks.")
        backlinks_raw = _extract_rows(backlinks_res.data, ("backlinks", "links", "rows", "results")) if backlinks_res.ok else []
        backlinks = [
            {
                "slug": str(b.get("from_slug") or b.get("source_slug") or b.get("slug") or "").strip(),
                "source_id": b.get("from_source_id") or b.get("source_id") or source_id or None,
                "title": str(b.get("title") or b.get("from_title") or b.get("from_slug") or b.get("slug") or "").strip(),
                "link_type": str(b.get("link_type") or b.get("type") or "mentions").strip(),
            }
            for b in backlinks_raw
            if (b.get("from_slug") or b.get("source_slug") or b.get("slug")) and not (for_bot and _restricted(b))
        ]

        graph_res = self.run_read(["graph", clean, "--depth", "1", "--json", *scope], timeout=FAST_TIMEOUT_SECONDS)
        neighbors: List[Dict[str, Any]] = []
        if not graph_res.ok:
            warnings.append("Couldn’t load connected pages.")
        else:
            for n in _extract_rows(graph_res.data, ("nodes", "neighbors"))[:31]:
                nslug = str(n.get("slug") or n.get("id") or "").strip()
                if nslug and nslug != clean and not (for_bot and _restricted(n)):
                    neighbors.append({
                        "slug": nslug,
                        "source_id": n.get("source_id") or source_id or None,
                        "title": str(n.get("title") or nslug.split("/")[-1].replace("-", " ").title()).strip(),
                        "type": str(n.get("type") or "").strip(),
                        "link_type": str(n.get("link_type") or "").strip(),
                    })

        tl_rows = _extract_rows(raw, ("timeline_entries",))
        if "timeline_entries" not in raw:
            tl_res = self.run_read(["timeline", clean, "--limit", "30", "--json", *scope], timeout=FAST_TIMEOUT_SECONDS)
            if not tl_res.ok and not timeline_md:
                warnings.append("Couldn’t load the timeline.")
            tl_rows = _extract_rows(tl_res.data, ("entries", "timeline", "rows", "items")) if tl_res.ok else []
        timeline = [
            {
                "date": str(t.get("date") or t.get("entry_date") or "").strip(),
                "text": _store_mod.mask_secrets(str(t.get("text") or t.get("summary") or t.get("content") or "").strip()),
            }
            for t in tl_rows[:30]
            if (t.get("text") or t.get("summary") or t.get("content")) and not (for_bot and _restricted(t))
        ]

        tags_raw = raw.get("tags")
        tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
        return {
            "ok": True,
            "slug": clean,
            "source_id": raw.get("source_id") or source_id or None,
            "warnings": warnings,
            "facts": facts,
            "title": title,
            "type": page_type,
            "revision": revision,
            "tags": tags,
            "updated_at": str(raw.get("updated_at") or "").strip() or None,
            "frontmatter": frontmatter,
            "compiled_truth": truth,
            "timeline_markdown": timeline_md,
            "content": content,
            "backlinks": backlinks,
            "neighbors": neighbors,
            "timeline": timeline,
        }

    def recall(self, *, entity: str = "", query: str = "", limit: int = 20, for_bot: bool = False) -> Dict[str, Any]:
        args: List[str] = ["recall"]
        ent = str(entity or "").strip()
        q = str(query or "").strip()
        if _bad_value(ent, q):
            return {"ok": False, "facts": [], "error": "The entity and question cannot start with a dash."}
        if ent:
            args.extend(["--entity", ent])
        if q:
            args.extend(["--question", q])
        args.extend(["--limit", str(max(1, min(50, int(limit or 20)))), "--json"])
        res = self.run_read(args, timeout=READ_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "facts": [], "error": res.error}
        rows = _extract_rows(res.data, ("facts", "memories", "results", "rows", "items"))
        facts = [_norm_fact(r) for r in rows if (r.get("fact") or r.get("text") or r.get("claim"))
                 and (not for_bot or r.get("visibility") == "world")]
        return {"ok": True, "facts": facts}

    def remember(
        self,
        fact: str,
        *,
        entity: str = "",
        provenance: str = "Hermes HQ",
        kind: str = "fact",
        visibility: Optional[str] = None,
    ) -> Dict[str, Any]:
        text = str(fact or "").strip()
        if not text:
            return {"ok": False, "error": "Fact text cannot be empty."}
        if _bad_value(text, entity, kind, provenance) or visibility not in (None, "private", "world"):
            return {"ok": False, "error": "Check the fact and entity. They cannot start with a dash."}
        if len(text) > 2000:
            return {"ok": False, "error": "A fact can be up to 2,000 characters."}
        args: List[str] = [
            "remember",
            text,
            "--provenance",
            str(provenance or "Hermes HQ")[:300],
            "--content-origin",
            "user_said",
            "--json",
        ]
        if visibility is not None:
            args.extend(["--visibility", visibility])
        if entity.strip():
            args.extend(["--entity", entity.strip()[:160]])
        if kind.strip():
            args.extend(["--kind", kind.strip()[:60]])
        return _write_result(self.run_write(args, timeout=WRITE_TIMEOUT_SECONDS))

    def put_page(
        self,
        slug: str,
        content: str,
        *,
        reason: str = "Updated from Hermes HQ",
        expected_revision: Optional[Any] = None,
    ) -> Dict[str, Any]:
        clean = str(slug or "").strip()
        if not is_valid_slug(clean):
            return {"ok": False, "error": "Invalid page slug."}
        if not content.strip() or _bad_value(reason, str(expected_revision or "")):
            return {"ok": False, "error": "Check the page text, reason and revision before saving."}
        args: List[str] = [
            "put",
            clean,
            "--content-origin",
            "user_said",
            "--reason",
            str(reason or "Updated from Hermes HQ")[:300],
            "--json",
        ]
        if expected_revision is not None and str(expected_revision).strip():
            args.extend(["--expected-revision", str(expected_revision).strip()])
        res = self.run_write(args, stdin_text=content, timeout=WRITE_TIMEOUT_SECONDS)
        return {"slug": clean, **_write_result(res)}

    def sync(self) -> Dict[str, Any]:
        res = self.run_write(["sync", "--json"], timeout=SYNC_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "error": res.error}
        return {"ok": True}

    def doctor(self) -> Dict[str, Any]:
        res = self.run_read(["doctor", "--tier", "ops", "--json"], timeout=READ_TIMEOUT_SECONDS)
        if not res.ok and res.data is None:
            res = self.run_read(["doctor", "--fast", "--json"], timeout=READ_TIMEOUT_SECONDS)
        if not res.ok and res.data is None:
            return {"ok": False, "error": res.error, "checks": []}
        data = res.data if isinstance(res.data, dict) else {}
        checks = [
            {k: _store_mod.mask_secrets(str(row.get(k) or ""))[:500] for k in ("name", "status", "message")}
            for row in _extract_rows(data, ("checks",))
        ]
        return {
            "ok": res.ok or bool(checks),
            "score": data.get("health_score", data.get("score")),
            "checks": checks,
            "error": None if res.ok or checks else res.error,
        }
