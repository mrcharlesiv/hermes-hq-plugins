"""Restraint, quiet hours, deduplication, secret masking, and safety checks (0.6.0).

Pure logic (zero I/O, zero Hermes runtime imports) so every guardrail is deterministic,
fast, and exhaustively unit-testable. Tool fencing lives in ``fence.py``;
``is_tool_allowed_in_sweep`` delegates to it for backward compatibility.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

try:
    from . import fence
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

    fence = _load("hermes_hq_proactive_fence", "fence.py")

BETA_VERSION = "0.7.0-beta.1"   # keep in step with plugin.yaml and dashboard/manifest.json (test_versions_agree)
BETA_LABEL = "Beta"

AUTONOMY_MODES = ("observe", "prep", "full")
CHECKIN_DAYS = ("daily", "weekdays")

OFFER_CATEGORIES = (
    "next_step",
    "follow_up",
    "pre_event",
    "prepared_draft",
    "pattern_automation",
    "stale_check",
)

FIND_PLACES = ("chat", "ideas", "page")   # where a find goes; one that is not there falls back down the list

LOOP_KINDS = ("commitment", "waiting_on", "follow_up", "pre_event", "watch")
LOOP_OWNERS = ("user", "bot", "external")
LOOP_STATUSES = ("open", "snoozed", "resolved", "dropped")
OFFER_STATUSES = ("pending", "accepted", "edited_accepted", "snoozed", "dismissed", "expired")
MANUAL_WATCH_KINDS = ("deadline", "file_change", "custom_timer")
HORIZON_WATCH_KINDS = ("flight", "event_logistics", "shipment", "reply_watch")
WATCH_KINDS = MANUAL_WATCH_KINDS + HORIZON_WATCH_KINDS

VALID_TIERS = (0, 1, 2)

DEFAULT_THRESHOLD = 0.55
MIN_THRESHOLD = 0.40
MAX_THRESHOLD = 0.92
AUTO_PAUSE_CONSECUTIVE_DISMISSALS = 3
AUTO_PAUSE_DAYS = 7
THRESHOLD_DECAY_PER_DAY = 0.02
COOLDOWN_DECAY_PER_DAY = 0.10

# Legacy names retained for backward compatibility with callers & tests; real enforcement is in fence.py.
SWEEP_ALWAYS_ALLOWED_TOOLS = fence.HARD_ALLOW_TOOLS | frozenset({"proactive_task_deck"})
SWEEP_ALWAYS_BLOCKED_TOOLS = fence.HARD_DENY_TOOLS

CHAT_TURN_ALSO_ALLOWED = frozenset({"proactive_loop_resolve", "proactive_task_deck"})
CHAT_TURN_NOT_ALLOWED = frozenset({"proactive_offer", "proactive_loop_track", "proactive_watch_add"})
CHAT_TURN_NAME = "this Proactivity look-up"

_OUTSIDE_VERBS = r"send|pay|buy|book|post|delete|merge|push|purchase|order|publish|cancel|submit|email|reply|transfer"
_UNASKED_ACTION_RES = (
    re.compile(rf"\bauto(?:matically)?[- ]?(?:{_OUTSIDE_VERBS})", re.I),
    re.compile(rf"\b(?:{_OUTSIDE_VERBS})s?\b[^.!?\n]{{0,60}}\b(?:automatically|without\s+(?:asking|approval|confirm\w*|checking))", re.I),
    re.compile(r"\b(?:sends|pays|buys|books|posts|deletes|merges|pushes|purchases|orders|publishes|cancels|submits|emails|"
               r"transfers)\b[^.!?\n]{0,60}\b(?:for you|on your behalf|automatically)", re.I),
    re.compile(r"\b(?:i|we)(?:['’]ve|\s+have|\s+already)?\s+(?:already\s+)?(?:sent|paid|bought|booked|posted|deleted|merged|"
               r"pushed|purchased|ordered|published|cancell?ed|submitted|emailed|transferred)\b", re.I),
)
_NEGATION_RE = re.compile(r"\b(?:not|never|no|won['’]?t|don['’]?t|doesn['’]?t|didn['’]?t|nothing|without\s+your)\b", re.I)
_SENTENCE_RE = re.compile(r"[^.!?\n]+")

_STOP_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "could", "did", "do", "does", "for", "from", "get", "got", "had",
    "has", "have", "he", "her", "him", "his", "i", "if", "in", "into", "is",
    "it", "its", "just", "let", "me", "my", "need", "of", "on", "or", "our",
    "out", "should", "so", "some", "that", "the", "their", "them", "then",
    "there", "these", "they", "this", "to", "up", "us", "was", "we", "were",
    "what", "when", "will", "with", "would", "you", "your",
})

_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_TIME_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# Secret masking for local packet previews & digests (same rule as hermes-hq-push/ideas._mask).
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{32,}")
_SAID_SEP = r"(\s*(?:is\s*[:=]?|[:=])\s*)"
_SAID_SECRET_RE = re.compile(r"\b(password|passcode|passwd|passphrase|api[_ ]?key|secret|token)" + _SAID_SEP + r"\S+", re.I)
_SAID_CODE_RE = re.compile(r"\b(pin|otp|code)" + _SAID_SEP + r"(?=\S*\d)\S+", re.I)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")


def mask_secrets(text: str) -> str:
    """Mask likely API keys, tokens, passwords, and numeric codes in local text snippets."""
    if not text:
        return ""
    out = _SK_TOKEN_RE.sub("[hidden]", str(text))

    def _tok(match: re.Match[str]) -> str:
        val = match.group(0)
        looks_secret = bool(re.search(r"\d", val) and re.search(r"[A-Za-z]", val) and val.count("-") < 4)
        return "[hidden]" if looks_secret else val

    out = _LONG_TOKEN_RE.sub(_tok, out)
    for pat in (_SAID_SECRET_RE, _SAID_CODE_RE):
        out = pat.sub(lambda m: m.group(1) + m.group(2) + "[hidden]", out)
    return out


def is_tool_allowed_in_sweep(
    tool_name: str,
    args: Optional[Mapping[str, Any]] = None,
    *,
    run: str = "the Proactivity brief run",
    also_allowed: frozenset = frozenset(),
    not_allowed: frozenset = frozenset(),
    cli_read: bool = False,
) -> tuple[bool, str]:
    """Compatibility wrapper over ``fence.check``."""
    allow_resolve = "proactive_loop_resolve" in also_allowed or run == CHAT_TURN_NAME
    cfg = fence.FenceConfig(
        kind="nudge" if run == CHAT_TURN_NAME else "brief",
        cli_read=cli_read,
        max_calls=0,
        max_blocked=0,
        allow_deck=True,
        allow_resolve=allow_resolve,
        also_allowed=frozenset(also_allowed),
        not_allowed=frozenset(not_allowed),
    )
    verdict = fence.check(tool_name, args, cfg, run_override=run)
    return verdict.allowed, verdict.reason


def validate_offer_safety(title: str, summary: str, suggested_action: str = "") -> tuple[bool, str]:
    """A suggestion describes something to review. One that says it sends, pays, books or deletes
    with nobody asked (or already did) is refused; one that promises not to is fine."""
    for sentence in _SENTENCE_RE.findall(f"{title}\n{summary}\n{suggested_action}"):
        for pattern in _UNASKED_ACTION_RES:
            match = pattern.search(sentence)
            if match is None:
                continue
            if _NEGATION_RE.search(sentence[: match.start()]):
                continue
            return False, (
                "A suggestion has to stop for your OK. This one says it sends, pays, books or deletes "
                "something by itself."
            )
    return True, ""


# ── Normalization & Deduplication ──────────────────────────────────────────────

def significant_tokens(text: str) -> set[str]:
    """Lowercase alphanumeric content tokens with common stopwords stripped."""
    if not text:
        return set()
    return {t for t in _WORD_RE.findall(text.lower()) if t not in _STOP_WORDS}


def normalize_fingerprint(kind: str, text: str) -> str:
    """Stable short hash for exact/near-exact deduplication."""
    tokens = sorted(significant_tokens(text))
    base = f"{kind.strip().lower()}:{' '.join(tokens[:16])}" if tokens else f"{kind.strip().lower()}:{(text or '').strip().lower()[:80]}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]


def token_similarity(a: str, b: str) -> float:
    """Jaccard similarity over significant content tokens (0.0 to 1.0)."""
    ta = significant_tokens(a)
    tb = significant_tokens(b)
    if not ta or not tb:
        return 1.0 if (a or "").strip().lower() == (b or "").strip().lower() and (a or "").strip() else 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def is_duplicate_text(candidate: str, existing_texts: Iterable[str], *, threshold: float = 0.72) -> bool:
    """True when *candidate* overlaps an existing item above *threshold*."""
    cand_clean = (candidate or "").strip().lower()
    if not cand_clean:
        return False
    for other in existing_texts:
        other_clean = (other or "").strip().lower()
        if not other_clean:
            continue
        if cand_clean == other_clean:
            return True
        if token_similarity(cand_clean, other_clean) >= threshold:
            return True
    return False


# ── Quiet Hours & Timing ───────────────────────────────────────────────────────

def parse_hhmm(value: str, fallback: tuple[int, int]) -> tuple[int, int]:
    """Parse ``'HH:MM'`` into ``(hour, minute)``; invalid values return *fallback*."""
    if not isinstance(value, str):
        return fallback
    m = _TIME_HHMM_RE.match(value.strip())
    if not m:
        return fallback
    return int(m.group(1)), int(m.group(2))


def is_quiet_hours(now: datetime, quiet_start: str, quiet_end: str) -> bool:
    """True when *now*'s local wall-clock time falls inside ``[quiet_start, quiet_end)``."""
    sh, sm = parse_hhmm(quiet_start, (22, 0))
    eh, em = parse_hhmm(quiet_end, (8, 0))
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return False
    cur_min = now.hour * 60 + now.minute
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 string into an aware UTC datetime, or None."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: Optional[datetime] = None) -> str:
    return (dt or utc_now()).astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ── Legacy Calibration Helpers (kept read-only / for API compatibility) ────────

@dataclass(frozen=True)
class CalibrationUpdate:
    accepted: int
    edited: int
    snoozed: int
    dismissed: int
    ignored: int
    consecutive_dismissals: int
    threshold: float
    cooldown_multiplier: float
    auto_paused_until: Optional[str]
    last_reason: str


def update_calibration(
    current: Mapping[str, Any],
    outcome: str,
    *,
    now: Optional[datetime] = None,
) -> CalibrationUpdate:
    now = now or utc_now()
    accepted = int(current.get("accepted", 0))
    edited = int(current.get("edited", 0))
    snoozed = int(current.get("snoozed", 0))
    dismissed = int(current.get("dismissed", 0))
    ignored = int(current.get("ignored", 0))
    consec = int(current.get("consecutive_dismissals", 0))
    threshold = float(current.get("threshold", DEFAULT_THRESHOLD))
    cooldown_mult = float(current.get("cooldown_multiplier", 1.0))
    auto_paused_until = current.get("auto_paused_until")
    reason = str(current.get("last_reason") or "")

    if outcome == "accepted":
        accepted += 1
        consec = 0
        threshold = max(MIN_THRESHOLD, round(threshold - 0.04, 3))
        cooldown_mult = max(1.0, round(cooldown_mult * 0.85, 2))
        auto_paused_until = None
        reason = "Kept responsive after accepted offer."
    elif outcome == "edited_accepted":
        edited += 1
        consec = 0
        threshold = max(MIN_THRESHOLD, round(threshold - 0.02, 3))
        cooldown_mult = max(1.0, round(cooldown_mult * 0.9, 2))
        auto_paused_until = None
        reason = "Accepted with edits; threshold held steady."
    elif outcome == "snoozed":
        snoozed += 1
        consec = 0
        reason = "Snoozed — timing feedback, no penalty."
    elif outcome == "dismissed":
        dismissed += 1
        consec += 1
        step = 0.07 if consec < 2 else 0.09
        threshold = min(MAX_THRESHOLD, round(threshold + step, 3))
        cooldown_mult = min(4.0, round(cooldown_mult * 1.45, 2))
        if consec >= AUTO_PAUSE_CONSECUTIVE_DISMISSALS:
            auto_paused_until = iso_utc(now + timedelta(days=AUTO_PAUSE_DAYS))
            reason = f"Auto-cooled for {AUTO_PAUSE_DAYS} days after {consec} consecutive dismissals."
        else:
            reason = f"Raised bar to {int(threshold * 100)}% after dismissal."
    elif outcome in ("ignored", "expired"):
        ignored += 1
        reason = reason or "A suggestion aged out untouched; nothing was changed."

    return CalibrationUpdate(
        accepted=accepted,
        edited=edited,
        snoozed=snoozed,
        dismissed=dismissed,
        ignored=ignored,
        consecutive_dismissals=consec,
        threshold=threshold,
        cooldown_multiplier=cooldown_mult,
        auto_paused_until=auto_paused_until,
        last_reason=reason,
    )


def effective_calibration(row: Optional[Mapping[str, Any]], *, now: Optional[datetime] = None) -> dict:
    cal = dict(row or {})
    threshold = float(cal.get("threshold", DEFAULT_THRESHOLD))
    cooldown = float(cal.get("cooldown_multiplier", 1.0))
    since = parse_iso(cal.get("updated_at"))
    days = max(0.0, ((now or utc_now()) - since).total_seconds() / 86400.0) if since is not None else 0.0
    if threshold > DEFAULT_THRESHOLD:
        threshold = max(DEFAULT_THRESHOLD, round(threshold - THRESHOLD_DECAY_PER_DAY * days, 3))
    if cooldown > 1.0:
        cooldown = max(1.0, round(cooldown - COOLDOWN_DECAY_PER_DAY * days, 2))
    cal["threshold"] = threshold
    cal["cooldown_multiplier"] = cooldown
    return cal


def acceptance_rate(row: Mapping[str, Any]) -> Optional[float]:
    pos = int(row.get("accepted", 0)) + int(row.get("edited", 0))
    neg = int(row.get("dismissed", 0))
    total = pos + neg
    if total == 0:
        return None
    return round(pos / total, 3)


# ── Offer Admission Gate (0.6.0: budget + quiet hours + explicit disabled_categories) ──

@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    effective_tier: int
    reason: str


def evaluate_offer_gate(
    *,
    settings: Mapping[str, Any],
    category: str,
    requested_tier: int,
    confidence: float = 0.75,
    calibration: Optional[Mapping[str, Any]] = None,
    offers_last_24h: int = 0,
    interrupts_last_24h: int = 0,
    now_utc: Optional[datetime] = None,
    now_local: Optional[datetime] = None,
    use_legacy_calibration: bool = False,
) -> GateDecision:
    """Decide whether a sweep offer may be surfaced, downgraded, or suppressed.

    0.6.0 drops pseudo-math numeric confidence thresholds on normal paths (taste memory
    governs topic suppression instead). Explicit `disabled_categories`, quiet hours,
    autonomy mode, and daily budgets still hold.
    """
    now_utc = now_utc or utc_now()
    if now_local is None:
        now_local = now_utc.astimezone()

    if not settings.get("enabled", False):
        return GateDecision(False, 0, "Proactivity (Beta) is turned off.")

    disabled_cats = set(settings.get("disabled_categories") or [])
    if category in disabled_cats:
        return GateDecision(False, 0, f"Category '{category}' is disabled in settings.")

    if use_legacy_calibration and calibration is not None:
        cal = effective_calibration(calibration, now=now_utc)
        paused_until = parse_iso(cal.get("auto_paused_until"))
        if paused_until is not None and paused_until > now_utc:
            return GateDecision(
                False,
                0,
                f"'{category}' is paused until {str(cal.get('auto_paused_until'))[:10]} after repeated dismissals.",
            )
        threshold = float(cal.get("threshold", DEFAULT_THRESHOLD))
        if confidence < threshold:
            return GateDecision(
                False,
                0,
                f"Sureness {int(confidence * 100)}% is under the {int(threshold * 100)}% needed for '{category}'.",
            )

    mode = str(settings.get("autonomy_mode") or "prep").lower()
    tier = max(0, min(2, int(requested_tier)))

    if mode == "observe" and tier > 0:
        tier = 0
    elif mode == "prep" and tier > 1:
        tier = 1

    quiet = is_quiet_hours(now_local, str(settings.get("quiet_start") or "22:00"), str(settings.get("quiet_end") or "08:00"))
    if quiet and tier >= 2:
        tier = 1

    offer_budget = max(0, int(settings.get("daily_offer_budget", 6)))
    interrupt_budget = max(0, int(settings.get("daily_interrupt_budget", 2)))

    if tier >= 2 and interrupts_last_24h >= interrupt_budget:
        tier = 1

    if tier >= 1 and offers_last_24h >= offer_budget:
        if mode in ("prep", "full") and category in ("pre_event", "prepared_draft"):
            return GateDecision(True, 0, "Today's limit is reached, so this is kept quietly on the page.")
        return GateDecision(
            False,
            0,
            f"Today's limit is reached ({offers_last_24h} of {offer_budget} in the last 24 hours).",
        )

    return GateDecision(True, tier, "Admitted.")
