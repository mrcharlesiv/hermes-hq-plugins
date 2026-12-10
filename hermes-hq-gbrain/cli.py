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
    "profile",
    "salience",
    "propose",
    "value",
})

WRITE_SUBCOMMANDS = frozenset({
    "remember",
    "put",
    "sync",
})

DENY_READ_FLAGS = frozenset({
    "--fix",
    "--apply",
    "--yes",
    "--remediate",
    "--write",
    "--delete",
    "--remove",
    "--install",
    "--output",
    "-o",
    "--save",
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
    "GBRAIN_BRAIN_ID",
    "GBRAIN_CONFIG",
    "GBRAIN_DATABASE_URL",
    "GBRAIN_POSTGRES_URL",
    "DATABASE_URL",
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_ANON_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "VOYAGE_API_KEY",
    "GEMINI_API_KEY",
)

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,240}$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)
_TIMELINE_HEADING_RE = re.compile(r"(?m)^##\s+Timeline\b.*$")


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
        if candidate.is_file() and os.access(str(candidate), os.X_OK):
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
    if not s or not _SLUG_RE.match(s):
        return False
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return True


def _flag_token(arg: str) -> str:
    return arg.split("=", 1)[0].strip().lower()


def validate_read_args(args: Sequence[str]) -> Tuple[bool, str]:
    if not args:
        return False, "Missing gbrain subcommand."
    sub = str(args[0] or "").strip().lower()
    if sub not in READ_SUBCOMMANDS:
        return False, f"Subcommand '{sub}' is not allowed in read-only mode."
    if sub == "engine" and (len(args) < 2 or str(args[1]).strip().lower() != "status"):
        return False, "Only 'gbrain engine status' is allowed in read-only mode."
    for arg in args[1:]:
        tok = _flag_token(str(arg))
        if tok in DENY_READ_FLAGS:
            return False, f"Flag '{tok}' is not allowed in read-only mode."
    return True, ""


def _parse_json_output(text: str) -> Any:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        pass
    # Some CLI commands print warnings before the JSON object/array; scan from the first { or [.
    for idx, ch in enumerate(raw):
        if ch in "{[":
            try:
                return json.loads(raw[idx:])
            except ValueError:
                continue
    return None


def _build_env(binary: str, brain_dir: str = "") -> Dict[str, str]:
    env: Dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["PATH"] = augmented_path(str(Path(binary).parent))
    if brain_dir.strip():
        env["GBRAIN_DIR"] = str(Path(brain_dir).expanduser())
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
        with tempfile.TemporaryDirectory(prefix="hermes-gbrain-cwd-") as cwd:
            proc = subprocess.run(
                argv,
                input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                capture_output=True,
                timeout=timeout,
                cwd=cwd,
                env=env,
                shell=False,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return CommandResult(ok=False, returncode=124, stdout="", stderr="", error=f"gbrain timed out after {int(timeout)}s.")
    except OSError as exc:
        return CommandResult(ok=False, returncode=127, stdout="", stderr="", error=f"Could not run gbrain: {exc}")

    stdout = proc.stdout[:MAX_READ_BYTES].decode("utf-8", errors="replace")
    stderr = proc.stderr[:32_000].decode("utf-8", errors="replace")
    parsed = _parse_json_output(stdout)
    if proc.returncode != 0:
        err_msg = ""
        if isinstance(parsed, dict) and parsed.get("error"):
            err_msg = str(parsed.get("error"))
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
        "snippet": _store_mod.mask_secrets(snippet)[:600],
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
        "provenance": _store_mod.mask_secrets(str(row.get("provenance") or "").strip()),
        "visibility": str(row.get("visibility") or "world").strip(),
        "created_at": str(row.get("created_at") or row.get("valid_from") or "").strip() or None,
    }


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
        """Collect binary detection, engine state, stats, and health without ever throwing."""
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
        engine = eng_res.data if isinstance(eng_res.data, dict) else None

        stats_res = self.run_read(["stats", "--by", "type", "--json"], timeout=READ_TIMEOUT_SECONDS)
        stats = stats_res.data if isinstance(stats_res.data, dict) else None

        health_res = self.run_read(["health", "--json"], timeout=READ_TIMEOUT_SECONDS)
        health = health_res.data if isinstance(health_res.data, dict) else None

        ready = bool(ver_res.ok and (stats_res.ok or health_res.ok or (engine and not engine.get("error"))))
        error = ""
        if not ready:
            error = stats_res.error or health_res.error or eng_res.error or ver_res.error
        return {
            "installed": True,
            "binary": binary,
            "cli_version": cli_version,
            "ready": ready,
            "engine": engine,
            "stats": stats,
            "health": health,
            "error": error or None,
        }

    def search(
        self,
        query: str,
        *,
        mode: str = "hybrid",
        page_type: str = "",
        limit: int = 8,
    ) -> Dict[str, Any]:
        q = str(query or "").strip()
        if not q:
            return {"ok": True, "query": "", "mode": mode, "results": [], "facts": []}
        lim = max(1, min(30, int(limit or 8)))
        cmd = "search" if str(mode).strip().lower() == "keyword" else "query"
        args: List[str] = [cmd, q, "--limit", str(lim), "--json"]
        if cmd == "search":
            args.extend(["--match", "keyword"])
        if page_type.strip():
            args.extend(["--types", page_type.strip()])
        res = self.run_read(args, timeout=READ_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "query": q, "mode": mode, "results": [], "facts": [], "error": res.error}
        rows = _extract_rows(res.data, ("results", "pages", "hits", "rows", "items"))
        facts_rows = _extract_rows(res.data, ("facts", "memories")) if isinstance(res.data, dict) else []
        results = [_norm_page_hit(r) for r in rows if r.get("slug") or r.get("page_slug") or r.get("path")]
        facts = [_norm_fact(f) for f in facts_rows if f.get("fact") or f.get("text") or f.get("claim")]
        if not results and not facts and res.stdout.strip() and res.data is None:
            results = [{
                "slug": "",
                "title": "Result",
                "type": "note",
                "snippet": _store_mod.mask_secrets(res.stdout.strip())[:600],
                "score": None,
                "tags": [],
                "updated_at": None,
                "source_id": None,
            }]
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

    def get_page(self, slug: str) -> Dict[str, Any]:
        clean = str(slug or "").strip()
        if not is_valid_slug(clean):
            return {"ok": False, "error": "Invalid page slug."}
        res = self.run_read(["get", clean, "--include-content", "--json"], timeout=READ_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "slug": clean, "error": res.error}
        raw = res.data if isinstance(res.data, dict) else {}
        content = str(raw.get("content") or raw.get("markdown") or raw.get("body") or res.stdout or "")
        split = split_page_markdown(content)
        title = str(
            raw.get("title")
            or split["frontmatter"].get("title")
            or clean.split("/")[-1].replace("-", " ").title()
        ).strip()
        page_type = str(raw.get("type") or split["frontmatter"].get("type") or "").strip()
        revision = raw.get("revision")

        backlinks_res = self.run_read(["backlinks", clean, "--limit", "50", "--json"], timeout=FAST_TIMEOUT_SECONDS)
        backlinks_raw = _extract_rows(backlinks_res.data, ("backlinks", "links", "rows", "results")) if backlinks_res.ok else []
        backlinks = [
            {
                "slug": str(b.get("from_slug") or b.get("source_slug") or b.get("slug") or "").strip(),
                "title": str(b.get("title") or b.get("from_title") or b.get("from_slug") or b.get("slug") or "").strip(),
                "link_type": str(b.get("link_type") or b.get("type") or "mentions").strip(),
            }
            for b in backlinks_raw
            if b.get("from_slug") or b.get("source_slug") or b.get("slug")
        ]

        graph_res = self.run_read(["graph", clean, "--depth", "1", "--json"], timeout=FAST_TIMEOUT_SECONDS)
        neighbors: List[Dict[str, Any]] = []
        if graph_res.ok and isinstance(graph_res.data, dict):
            raw_nodes = graph_res.data.get("nodes") or graph_res.data.get("neighbors") or []
            if isinstance(raw_nodes, list):
                for n in raw_nodes[:30]:
                    if not isinstance(n, dict):
                        continue
                    nslug = str(n.get("slug") or n.get("id") or "").strip()
                    if nslug and nslug != clean:
                        neighbors.append({
                            "slug": nslug,
                            "title": str(n.get("title") or nslug.split("/")[-1].replace("-", " ").title()).strip(),
                            "type": str(n.get("type") or "").strip(),
                            "link_type": str(n.get("link_type") or "").strip(),
                        })

        tl_res = self.run_read(["timeline", clean, "--limit", "30", "--json"], timeout=FAST_TIMEOUT_SECONDS)
        tl_rows = _extract_rows(tl_res.data, ("entries", "timeline", "rows", "items")) if tl_res.ok else []
        timeline = [
            {
                "date": str(t.get("date") or t.get("entry_date") or "").strip(),
                "text": _store_mod.mask_secrets(str(t.get("text") or t.get("summary") or t.get("content") or "").strip()),
            }
            for t in tl_rows
            if t.get("text") or t.get("summary") or t.get("content")
        ]

        tags_raw = raw.get("tags")
        tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
        return {
            "ok": True,
            "slug": clean,
            "title": title,
            "type": page_type,
            "revision": revision,
            "tags": tags,
            "updated_at": str(raw.get("updated_at") or "").strip() or None,
            "frontmatter": split["frontmatter"],
            "compiled_truth": split["compiled_truth"],
            "timeline_markdown": split["timeline_markdown"],
            "content": content,
            "backlinks": backlinks,
            "neighbors": neighbors,
            "timeline": timeline,
        }

    def recall(self, *, entity: str = "", query: str = "", limit: int = 20) -> Dict[str, Any]:
        args: List[str] = ["recall"]
        ent = str(entity or "").strip()
        q = str(query or "").strip()
        if ent:
            args.append(ent)
        if q:
            args.extend(["--question", q])
        args.extend(["--limit", str(max(1, min(50, int(limit or 20)))), "--json"])
        res = self.run_read(args, timeout=READ_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "facts": [], "error": res.error}
        rows = _extract_rows(res.data, ("facts", "memories", "results", "rows", "items"))
        facts = [_norm_fact(r) for r in rows if r.get("fact") or r.get("text") or r.get("claim")]
        return {"ok": True, "facts": facts}

    def remember(
        self,
        fact: str,
        *,
        entity: str = "",
        provenance: str = "Hermes HQ",
        kind: str = "fact",
    ) -> Dict[str, Any]:
        text = str(fact or "").strip()
        if not text:
            return {"ok": False, "error": "Fact text cannot be empty."}
        args: List[str] = [
            "remember",
            text[:2000],
            "--provenance",
            str(provenance or "Hermes HQ")[:300],
            "--content-origin",
            "user_said",
            "--json",
        ]
        if entity.strip():
            args.extend(["--entity", entity.strip()[:160]])
        if kind.strip():
            args.extend(["--kind", kind.strip()[:60]])
        res = self.run_write(args, timeout=WRITE_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "error": res.error}
        return {"ok": True, "result": res.data if res.data is not None else {"saved": True}}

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
        res = self.run_write(args, stdin_text=str(content or ""), timeout=WRITE_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "error": res.error}
        return {"ok": True, "slug": clean, "result": res.data if res.data is not None else {"saved": True}}

    def sync(self) -> Dict[str, Any]:
        res = self.run_write(["sync", "--json"], timeout=SYNC_TIMEOUT_SECONDS)
        if not res.ok:
            return {"ok": False, "error": res.error}
        return {"ok": True, "result": res.data if res.data is not None else {"output": res.stdout.strip()[:1000]}}

    def doctor(self) -> Dict[str, Any]:
        res = self.run_read(["doctor", "--tier", "ops", "--json"], timeout=READ_TIMEOUT_SECONDS)
        if not res.ok and res.data is None:
            res = self.run_read(["doctor", "--fast", "--json"], timeout=READ_TIMEOUT_SECONDS)
        if not res.ok and res.data is None:
            return {"ok": False, "error": res.error, "checks": []}
        data = res.data if isinstance(res.data, dict) else {}
        return {
            "ok": res.ok,
            "score": data.get("score"),
            "checks": data.get("checks") if isinstance(data.get("checks"), list) else [],
            "findings": data.get("findings") if isinstance(data.get("findings"), list) else [],
            "raw": data,
            "error": None if res.ok else (res.error or None),
        }
