"""Optional strictly read-only GBrain context helper for Proactivity check-ins (0.8.0-beta.3).

Never writes, never invokes a shell, and never raises. Runs only when ``gbrain_enabled``
is true in settings and ``gbrain`` is installed on the host.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable, List, Mapping, Optional, Sequence

try:
    from . import cli_read, policy
except ImportError:  # pragma: no cover - loaded via spec_from_file_location
    import importlib.util
    import sys

    def _load(mod_name: str, filename: str):
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        spec = importlib.util.spec_from_file_location(mod_name, Path(__file__).with_name(filename))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod

    policy = _load("hermes_hq_proactive_policy", "policy.py")
    cli_read = _load("hermes_hq_proactive_cli_read", "cli_read.py")

GBRAIN_TIMEOUT_SECONDS = 4.0
MAX_GBRAIN_CHARS = 900
MAX_TOPICS = 2


def is_available() -> bool:
    """True when the local ``gbrain`` binary is resolvable on this host."""
    try:
        return bool(cli_read._resolve_binary("gbrain"))
    except Exception:
        return False


def _candidate_topics(
    loops: Sequence[Mapping[str, Any]],
    tasks: Sequence[Any],
    events: Sequence[Any],
) -> List[str]:
    topics: List[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        text = " ".join(str(raw or "").split()).strip()
        text = policy.mask_secrets(text)
        if len(text) < 3 or text.startswith("-"):
            return
        key = text.lower()
        if key in seen:
            return
        seen.add(key)
        topics.append(text[:80])

    for lp in loops[:6]:
        if lp.get("counterparty"):
            _add(lp.get("counterparty"))
        if lp.get("title"):
            _add(lp.get("title"))
    for ev in events[:4]:
        _add(getattr(ev, "title", ""))
    for t in tasks[:4]:
        _add(getattr(t, "title", ""))
    return topics[:MAX_TOPICS]


def _parse_json(raw: str) -> Any:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        for i, ch in enumerate(text):
            if ch in "{[":
                try:
                    return json.loads(text[i:])
                except ValueError:
                    continue
    return None


def _extract_lines(data: Any) -> List[str]:
    lines: List[str] = []
    if isinstance(data, list):
        data = {"results": data}
    if not isinstance(data, dict):
        return lines
    for fact in (data.get("facts") or data.get("memories") or [])[:3]:
        if not isinstance(fact, dict) or fact.get("visibility") != "world":
            continue
        text = policy.mask_secrets(str(fact.get("fact") or fact.get("text") or "").strip())
        ent = policy.mask_secrets(str(fact.get("entity") or fact.get("entity_slug") or "").strip())
        if text:
            lines.append(f"- {text[:160]}" + (f" ({ent})" if ent else ""))
    for hit in (data.get("results") or data.get("pages") or [])[:2]:
        if not isinstance(hit, dict):
            continue
        # CLI query interleaves fact rows (including personal facts with
        # no visibility metadata) and pages. Only use page snippets here.
        if hit.get("result_type") == "fact" or hit.get("fact_id") is not None:
            continue
        if any(isinstance(meta, Mapping) and (meta.get("visibility") == "private" or meta.get("readable_by"))
               for meta in (hit, hit.get("frontmatter"))):
            continue
        title = policy.mask_secrets(str(hit.get("title") or hit.get("slug") or "").strip())
        raw = str(hit.get("snippet") or hit.get("summary") or hit.get("chunk_text") or "")
        prose = re.split(r"<!---?\s*gbrain:facts:begin", raw, maxsplit=1)[0].rstrip().removesuffix("## Facts")
        if "gbrain:facts:end" in prose or re.search(r"\|\s*private\s*\|", prose):
            continue
        snippet = policy.mask_secrets(" ".join(prose.split()))
        if title and snippet:
            lines.append(f"- {title}: {snippet[:150]}")
        elif title and not raw.strip():
            lines.append(f"- {title}")
    return lines


def collect_context(
    *,
    loops: Sequence[Mapping[str, Any]] = (),
    tasks: Sequence[Any] = (),
    events: Sequence[Any] = (),
    max_chars: int = MAX_GBRAIN_CHARS,
    runner: Optional[Callable[[str, Sequence[str]], Mapping[str, Any]]] = None,
) -> str:
    """Gather bounded, read-only GBrain background for check-in topics. Never raises."""
    topics = _candidate_topics(loops, tasks, events)
    if not topics:
        return ""
    if runner is None and not is_available():
        return ""

    exec_fn = runner or (
        lambda prog, argv: cli_read.run(
            prog,
            list(argv),
            allowed_programs=("gbrain",),
            timeout=GBRAIN_TIMEOUT_SECONDS,
        )
    )

    gathered: List[str] = []
    seen_lines: set[str] = set()
    for topic in topics:
        try:
            # Check-in topics come from private tasks and events. Use keyword
            # lookup so an automatic lookup never asks for embeddings.
            res = exec_fn("gbrain", ["search", "--match", "keyword", topic, "--limit", "2", "--snippet-chars", "240", "--json"])
        except Exception:
            continue
        if not isinstance(res, Mapping) or not res.get("ok"):
            continue
        parsed = _parse_json(str(res.get("output") or res.get("stdout") or ""))
        for line in _extract_lines(parsed):
            norm = line.lower()
            if norm not in seen_lines:
                seen_lines.add(norm)
                gathered.append(line)

    if not gathered:
        return ""
    header = "Background from GBrain (read-only):"
    out = [header]
    used = len(header)
    for line in gathered:
        if used + len(line) + 1 > max_chars:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out) if len(out) > 1 else ""
