"""Topic-level taste memory and zombie expiration for hermes-hq-proactive (0.6.0).

Replaces uncalibrated numeric LLM confidence gating with concrete topic memory driven
directly by user Start / Hide actions on task deck cards:
- Start: boosts topic ("do more like this" for 30 days) and clears consecutive hides.
- Hide: suppresses topic (7 days -> 30 days -> 30 days again). [proactivity-080] It is never
  permanent unless the person says "never" (``proactive_not_this(..., forever=True)``).
- Ignored (still pending at next check-in or >72h): marks card expired and applies a
  gentle 3-day cooldown without counting as a hide.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

try:
    from . import policy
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

GENERIC_WORDS = frozenset({
    "draft", "prepare", "prep", "review", "write", "plan", "follow", "up", "check",
    "compare", "research", "summarize", "summary", "get", "make", "send", "create",
    "update", "schedule", "look", "into", "note", "notes", "task", "tasks", "item",
    "items", "email", "message", "reply", "next", "step", "today", "tomorrow", "week",
    "your", "the", "for", "with", "and", "about", "from", "this", "that",
})

PERMANENT_UNTIL = "9999-12-31T23:59:59Z"
HIDE_FIRST_DAYS = 7
HIDE_SECOND_DAYS = 30
HIDE_MAX_DAYS = 30      # [proactivity-080] the ladder stops here; only an explicit "never" is permanent
IGNORED_COOLDOWN_DAYS = 3
START_MEMORY_DAYS = 30
SUPPRESSION_JACCARD = 0.5
CARD_EXPIRE_HOURS = 72.0

_WORD_RE = re.compile(r"[a-z0-9]{2,}")

# Explicit conversational feedback right after a proactive check-in or alert so taste memory
# learns even when no interactive card was tapped. Kept intentionally conservative.
# [proactivity-080] A bare "no need" is not a dislike ("No need, already done" means the item is
# settled), so it is only allowed as a lead-in to a real "stop telling me" phrase.
_NEG_FEEDBACK_RE = re.compile(
    r"^\s*(?:no\s+need[,.!\s]+)?(?:not\s+helpful\b|stop\s+(?:alerting|reminding|telling|bringing|flagging)\b|"
    r"don['’]?t\s+(?:alert|remind|bother|bring\s+this\s+up|flag|worry\s+about)\b|"
    r"skip\s+(?:this|these|that)\s+(?:next\s+time|going\s+forward)|never\s+mind\s+about\s+that|"
    r"please\s+(?:stop|don['’]?t)\s+(?:alert|remind|bring))",
    re.I,
)
_POS_FEEDBACK_RE = re.compile(
    r"^\s*(?:(?:thanks|thank\s+you|thx)[,!.\s]+(?:good|great|nice|helpful)\s+(?:catch|heads[- ]?up|call|reminder)|"
    r"(?:good|great|nice|helpful)\s+(?:catch|heads[- ]?up|call)\b|"
    r"yes[,!\s]+(?:go\s+ahead|please\s+do|do\s+that)\b)",
    re.I,
)


def detect_chat_feedback(user_message: str) -> Optional[str]:
    """Return ``'hidden'`` or ``'started'`` if *user_message* is clear direct feedback on a proactive alert."""
    text = " ".join(str(user_message or "").split()).strip()
    if not text or len(text) > 220 or text.endswith("?"):
        return None
    if _NEG_FEEDBACK_RE.search(text):
        return "hidden"
    if _POS_FEEDBACK_RE.search(text):
        return "started"
    return None


@dataclass(frozen=True)
class TasteDigest:
    started: tuple[str, ...]
    hidden: tuple[str, ...]
    recent_shown: tuple[str, ...]
    suppressed_count: int


def _stem(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def topic_tokens(text: str) -> set[str]:
    if not text:
        return set()
    raw = _WORD_RE.findall(text.lower())
    out = set()
    for w in raw:
        if w in policy._STOP_WORDS or w in GENERIC_WORDS:
            continue
        stemmed = _stem(w)
        if len(stemmed) >= 2 and stemmed not in policy._STOP_WORDS and stemmed not in GENERIC_WORDS:
            out.add(stemmed)
    return out


def topic_key(title: str, topic: str = "", category: str = "") -> str:
    """Stable short topic key from *topic* (else *title*), dropping generic action verbs."""
    src = (topic or "").strip() or (title or "").strip()
    toks = sorted(topic_tokens(src))
    if toks:
        return "|".join(toks[:4])
    digest = hashlib.sha1((src or "untitled").lower().encode("utf-8")).hexdigest()[:8]
    cat = (category or "general").strip().lower() or "general"
    return f"cat:{cat}:{digest}"


def topic_label(title: str, topic: str = "") -> str:
    lbl = " ".join(str(topic or title or "").split()).strip()
    return lbl[:80] or "Untitled topic"


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def record(
    store: Any,
    key: str,
    label: str,
    event: str,
    *,
    category: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Record one taste event (`shown`, `started`, `hidden`, `ignored`) into `store`."""
    now_dt = now or policy.utc_now()
    now_iso = policy.iso_utc(now_dt)
    clean_key = (key or "").strip()[:120]
    if not clean_key:
        clean_key = topic_key(label, category=category)
    clean_label = topic_label(label)
    ev = (event or "").strip().lower()
    if ev not in ("shown", "started", "hidden", "ignored"):
        raise ValueError("event must be shown, started, hidden, or ignored")

    cur = store.get_taste(clean_key) or {
        "topic_key": clean_key,
        "label": clean_label,
        "category": (category or "").strip()[:40],
        "shown": 0,
        "started": 0,
        "hidden": 0,
        "ignored": 0,
        "consecutive_hides": 0,
        "last_shown_at": None,
        "last_started_at": None,
        "last_hidden_at": None,
        "suppressed_until": None,
        "updated_at": now_iso,
    }
    shown = int(cur.get("shown") or 0)
    started = int(cur.get("started") or 0)
    hidden = int(cur.get("hidden") or 0)
    ignored = int(cur.get("ignored") or 0)
    consec = int(cur.get("consecutive_hides") or 0)
    last_shown = cur.get("last_shown_at")
    last_started = cur.get("last_started_at")
    last_hidden = cur.get("last_hidden_at")
    sup_until = cur.get("suppressed_until")

    if ev == "shown":
        shown += 1
        last_shown = now_iso
    elif ev == "started":
        started += 1
        consec = 0
        last_started = now_iso
        sup_until = None
    elif ev == "hidden":
        hidden += 1
        consec += 1
        last_hidden = now_iso
        sup_until = hide_until(consec, now_dt, current=sup_until)
    elif ev == "ignored":
        ignored += 1
        # Gentle cooldown without bumping consecutive_hides; never shortens an existing stronger suppression.
        soft_until = policy.iso_utc(now_dt + timedelta(days=IGNORED_COOLDOWN_DAYS))
        existing_dt = policy.parse_iso(sup_until)
        soft_dt = policy.parse_iso(soft_until)
        if existing_dt is None or (soft_dt is not None and soft_dt > existing_dt):
            sup_until = soft_until

    return store.upsert_taste(
        topic_key=clean_key,
        label=str(cur.get("label") or "").strip() or clean_label or clean_key,
        category=(category or str(cur.get("category") or "")).strip()[:40],
        shown=shown,
        started=started,
        hidden=hidden,
        ignored=ignored,
        consecutive_hides=consec,
        last_shown_at=last_shown,
        last_started_at=last_started,
        last_hidden_at=last_hidden,
        suppressed_until=sup_until,
        updated_at=now_iso,
    )


def hide_until(consecutive_hides: int, now: datetime, *, current: Optional[str] = None) -> str:
    """When a hidden topic may come back: 7 days, then 30, then 30 again. [proactivity-080]

    An explicit "never" already on the row (``PERMANENT_UNTIL``) is kept as it is."""
    if str(current or "").startswith("9999-"):
        return str(current)
    days = HIDE_FIRST_DAYS if int(consecutive_hides) <= 1 else min(HIDE_SECOND_DAYS, HIDE_MAX_DAYS)
    return policy.iso_utc(now + timedelta(days=days))


def not_this(
    store: Any,
    topic: str,
    *,
    forever: bool = False,
    category: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """[proactivity-080] The person said "not this" about *topic* in chat: hide it like a card's Hide
    (7 days, then 30), or for good when they said "never". Returns the saved taste row."""
    now_dt = now or policy.utc_now()
    label = topic_label(topic)
    key = topic_key("", topic=topic, category=category)
    row = record(store, key, label, "hidden", category=category, now=now_dt)
    if forever:
        row = store.upsert_taste(
            topic_key=str(row["topic_key"]),
            label=str(row.get("label") or label),
            category=str(row.get("category") or category or ""),
            shown=int(row.get("shown") or 0),
            started=int(row.get("started") or 0),
            hidden=int(row.get("hidden") or 0),
            ignored=int(row.get("ignored") or 0),
            consecutive_hides=int(row.get("consecutive_hides") or 0),
            last_shown_at=row.get("last_shown_at"),
            last_started_at=row.get("last_started_at"),
            last_hidden_at=row.get("last_hidden_at"),
            suppressed_until=PERMANENT_UNTIL,
            updated_at=policy.iso_utc(now_dt),
        )
    return row


def suppressed(
    store: Any,
    key: str,
    title: str = "",
    *,
    topic: str = "",
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Return a plain reason string if *key*/*title* is currently suppressed, else None."""
    now_dt = now or policy.utc_now()
    cand_tokens = topic_tokens(topic or title)
    if not cand_tokens and key:
        if "|" in key and not key.startswith("cat:"):
            cand_tokens = set(key.split("|"))
        else:
            cand_tokens = topic_tokens(key)

    for row in store.list_taste(limit=200):
        until = policy.parse_iso(row.get("suppressed_until"))
        if until is None or until <= now_dt:
            continue
        rkey = str(row.get("topic_key") or "")
        matched = bool(key and rkey == key)
        if not matched and cand_tokens:
            rtoks = set(rkey.split("|")) if "|" in rkey and not rkey.startswith("cat:") else topic_tokens(str(row.get("label") or ""))
            inter = cand_tokens & rtoks
            # Avoid 1-word hidden topics suppressing unrelated 2-word topics (1/2 = 0.5):
            # require exact token equality OR at least 2 shared tokens with Jaccard >= 0.5.
            if cand_tokens == rtoks or (len(inter) >= 2 and _jaccard(cand_tokens, rtoks) >= SUPPRESSION_JACCARD):
                matched = True
        if matched:
            lbl = str(row.get("label") or rkey)
            if str(row.get("suppressed_until") or "").startswith("9999-"):
                return f"topic '{lbl}' was hidden for good and stays suppressed until cleared"
            if int(row.get("hidden") or 0) > 0:
                return f"topic '{lbl}' was hidden recently (cooling down until {str(row['suppressed_until'])[:10]})"
            return f"topic '{lbl}' went unanswered recently (cooling down until {str(row['suppressed_until'])[:10]})"
    return None


def digest(store: Any, *, now: Optional[datetime] = None) -> TasteDigest:
    """Compact taste summary for the Chief-of-Staff context packet (<= 20 titles total)."""
    now_dt = now or policy.utc_now()
    start_cutoff = now_dt - timedelta(days=START_MEMORY_DAYS)
    shown_cutoff = now_dt - timedelta(days=7)

    rows = store.list_taste(limit=200)
    started_labels: List[str] = []
    hidden_labels: List[str] = []
    suppressed_count = 0

    # Sort started by most recently started, hidden by most recently hidden.
    for row in sorted(rows, key=lambda r: str(r.get("last_started_at") or ""), reverse=True):
        st_at = policy.parse_iso(row.get("last_started_at"))
        if int(row.get("started") or 0) > 0 and st_at is not None and st_at >= start_cutoff:
            lbl = str(row.get("label") or row.get("topic_key") or "").strip()
            if lbl and lbl not in started_labels:
                started_labels.append(lbl)
            if len(started_labels) >= 6:
                break

    recent_shown: List[str] = []
    for row in sorted(rows, key=lambda r: str(r.get("last_hidden_at") or r.get("updated_at") or ""), reverse=True):
        until = policy.parse_iso(row.get("suppressed_until"))
        if until is not None and until > now_dt:
            suppressed_count += 1
            lbl = str(row.get("label") or row.get("topic_key") or "").strip()
            if int(row.get("hidden") or 0) > 0:
                if lbl and lbl not in hidden_labels and len(hidden_labels) < 8:
                    hidden_labels.append(lbl)
            elif lbl and lbl not in recent_shown and len(recent_shown) < 6:
                # Ignored-only cooldowns belong under "Shown recently", never "Hidden / do NOT re-pitch".
                recent_shown.append(lbl)

    # Recently shown cards (avoid repeating verbatim).
    for card in store.list_recent_deck_tasks(days=7, limit=25, now=now_dt):
        title = str(card.get("title") or "").strip()
        if title and title not in recent_shown:
            recent_shown.append(title)
        if len(recent_shown) >= 6:
            break

    return TasteDigest(
        started=tuple(started_labels),
        hidden=tuple(hidden_labels),
        recent_shown=tuple(recent_shown),
        suppressed_count=suppressed_count,
    )


def expire_unanswered(
    store: Any,
    *,
    before_checkin_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    """Expire stale unanswered deck cards and clean up zombie offers.

    - Pending `deck_tasks` older than 72h, OR from an earlier check-in (when *before_checkin_id*
      is supplied), are marked `expired` and given a gentle 3-day topic cooldown (`ignored`).
    - Pending legacy offers with `delivered_to IN ('', 'deck')` older than 24h (or from before
      a new check-in) are closed quietly so they stop polluting briefs.
    """
    now_dt = now or policy.utc_now()
    expired_cards = store.expire_stale_deck_tasks(
        before_checkin_id=before_checkin_id,
        max_age_hours=CARD_EXPIRE_HOURS,
        now=now_dt,
    )
    for card in expired_cards:
        tkey = str(card.get("topic_key") or "") or topic_key(
            str(card.get("title") or ""),
            category=str(card.get("category") or ""),
        )
        record(
            store,
            tkey,
            str(card.get("title") or tkey),
            "ignored",
            category=str(card.get("category") or ""),
            now=now_dt,
        )
    zombies = store.expire_zombie_offers(now=now_dt)
    return {"expired_cards": len(expired_cards), "expired_zombies": zombies}
