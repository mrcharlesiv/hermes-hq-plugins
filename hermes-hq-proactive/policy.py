"""Restraint, quiet hours, deduplication, secret masking, and safety checks (0.6.0).

Pure logic (zero I/O, zero Hermes runtime imports) so every guardrail is deterministic,
fast, and exhaustively unit-testable. Tool fencing lives in ``fence.py``.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Tuple

BETA_VERSION = "0.9.0-beta.1"   # keep in step with plugin.yaml and dashboard/manifest.json (test_one_version_everywhere)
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

DEFAULT_THRESHOLD = 0.55   # the neutral bar the page's per-kind rows still report (nothing is held to it)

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
# Every run is bounded: this reads whole mails, and an unbounded one can take minutes on a long line of spaces.
_SAID_START = r"(?:\b|(?<=\\[nrt]))"      # also right after a line break written as \n, as in JSON
_SAID_SEP = r"([\s*_`]{0,20}(?:is(?:\s{0,5}[:=])?|[:=])[\s*_`]{0,20})"
_SAID_END = r"(?=(?:\\?\"[\]},]*|,)?(?:\s|$))"   # a closing quote stays, so masked JSON is still JSON
_SAID_SECRET_RE = re.compile(_SAID_START + r"(password|passcode|passwd|passphrase|api[_ ]?key|secret|token)" + _SAID_SEP + r"\S+?" + _SAID_END, re.I)
_SAID_CODE_RE = re.compile(_SAID_START + r"(pin|otp|code)" + _SAID_SEP + r"(?=\S{0,200}\d)\S+?" + _SAID_END, re.I)
_SK_TOKEN_RE = re.compile(_SAID_START + r"sk-[A-Za-z0-9_\-]{8,}\b")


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


# What you do about a thing is not the thing: "Pay the water bill" and "Review the new water bill" are one item.
_DOING_WORDS = frozenset(
    "accept address answer approve ask attend check complete confirm decide deny finish fix follow get handle "
    "look make new next open pay prepare re read reply request resolve respond review schedule see send set step "
    "still update waiting whether about before after "
    # when, and whose: it says nothing about what the thing is
    "today tonight tomorrow soon due past date your yours need needed any anything detail prep "
    "mon tue wed thu fri sat sun jan feb mar apr may jun jul aug sep oct nov dec".split()
)


def _thing_tokens(text: str) -> set[str]:
    words = {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in significant_tokens(text)}
    return (words - _DOING_WORDS) or words


_NAME_RE = re.compile(r"(?<=\s)[A-Z][A-Za-z0-9]*|\b[A-Za-z]*\d\w*")
# A title's first word has a capital either way. It is a name ("Water bill", "Gas bill") unless it is one of these.
_FIRST_WORDS = _DOING_WORDS | frozenset(
    "add annual arrange bill book bring buy call cancel change choose claim clean clear collect compare contact create "
    "deliver discuss dispute draft email enroll file fill final forward install invoice late missing monthly nudge order "
    "finalize grab organize outstanding overdue pack payment pick ping plan print provide pull purchase push put quarterly "
    "quote rebook record refund register remind reminder remove renew repair replace report reschedule research reserve return revise settle share ship sign start submit switch take "
    "tell text turn unpaid upcoming upload urgent use verify weekly write yearly".split()
)
# "Bill needs", "Bill's": a name whatever the word is. "Compile the", "Refund for": never one.
_WHO_RE = re.compile(r"^\W*\w+(?:['’]s\b|\s+(?:needs|wants|asks|asked|is|has|sent)\b)")
_VERB_RE = re.compile(r"^\W*\w+\s+(?:the|an?|my|your|our|this|that|for|about|with|to|up|from|on|in|out|off|back)\b", re.I)


def _names(text: str) -> set[str]:
    """Words that tell two like things apart: a name, or anything with a digit."""
    first = set() if _VERB_RE.match(text) else _thing_tokens("".join(re.findall(r"^\W*(\w+)", text)))
    return (first - (_DOING_WORDS if _WHO_RE.match(text) else _FIRST_WORDS)) | (_thing_tokens(" ".join(_NAME_RE.findall(text))) - _DOING_WORDS)


def same_thing(a: str, b: str) -> bool:
    """True when two titles are about the same thing in different words. Two that differ only in a
    name, a place or a number are two things."""
    ta, tb = _thing_tokens(a), _thing_tokens(b)
    if min(len(ta), len(tb)) < 2:
        return token_similarity(a, b) >= 0.72
    if ta - tb and tb - ta and ta ^ tb <= _names(a) | _names(b):
        return False
    if ta == tb:
        return True
    na, nb = {t for t in ta if t.isdigit()}, {t for t in tb if t.isdigit()}
    if na and nb and not (na & nb):
        return False
    shared = len(ta & tb)
    return shared / len(ta | tb) >= 0.6 or (shared >= 3 and shared / min(len(ta), len(tb)) >= 0.75)


def loop_rank(loop: Mapping[str, Any], now: datetime) -> Tuple[int, float]:
    """Sort key for open items: a date within two weeks, just gone by or ahead (nearest first), then the
    rest by how lately they came up."""
    due = parse_iso(loop.get("due_at"))
    if due is not None and abs(due - now) <= timedelta(days=14):
        return 0, abs(due - now).total_seconds()
    return 1, (now - (parse_iso(loop.get("updated_at")) or now)).total_seconds()


# ── The one rule for speaking between check-ins ───────────────────────────────

LEAD_MINUTES = 20.0        # less than this and there is nothing left to do about it
GAP_MINUTES = 60.0         # the usual pause between two messages
CHECKIN_SOON_MINUTES = 45.0
URGENT_DUE_HOURS = 3.0
_CHANGED_RE = re.compile(
    r"\b(cancel|delay|move|reschedul|postpon|fail|declin|gate\b|earlier|(?:hours?|minutes?)\s+later|later\b(?!\s+(?:today|tonight|this|on)\b))", re.I
)


def says_change(text: str, line: str) -> bool:
    """This says that something changed and the line does not: a cancelled flight is news."""
    return bool({w.lower() for w in _CHANGED_RE.findall(text)} - {w.lower() for w in _CHANGED_RE.findall(line)})


def already_told(text: str, line: str) -> bool:
    return not says_change(text, line) and same_thing(text, line)


def teammate_of(loop: Mapping[str, Any]) -> str:
    """The teammate bot an open item was found with, or ''."""
    bot = re.search(r"(?<!\w)@([\w-]+)", str(loop.get("detail") or "")) if loop.get("source_session") == "teammate_scan" else None
    return bot.group(1) if bot else ""


def why_not_now(
    text: str,
    *,
    now: datetime,
    when: Optional[datetime] = None,
    raised: Iterable[str] = (),
    last_said: Optional[datetime] = None,
    next_checkin: Optional[datetime] = None,
) -> str:
    """Why this may not interrupt the user right now, or ''. ``too_late`` and ``already_raised`` are final;
    ``just_spoke`` and ``checkin_soon`` only ask it to wait, and only when there is time to: the next try is
    the next hourly check."""
    lead = timedelta(minutes=LEAD_MINUTES)
    if when is not None and when - now < lead:
        return "too_late"
    if any(already_told(text, line) for line in raised):
        return "already_raised"
    if last_said is not None and 0 <= (now - last_said).total_seconds() < GAP_MINUTES * 60:
        if when is None or when - now >= timedelta(minutes=GAP_MINUTES + 60) + lead:
            return "just_spoke"
    if next_checkin is not None and 0 <= (next_checkin - now).total_seconds() < CHECKIN_SOON_MINUTES * 60:
        if when is None or when - next_checkin >= lead:
            return "checkin_soon"
    return ""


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
    """Parse an ISO-8601 string into an aware UTC datetime, or None. A date with no time is the end of
    that work day: at midnight something due today would already be late."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if len(raw) == 10:
        raw += "T17:00"
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # [proactivity-080] A time with no offset is the person's wall clock (the model is told the
        # Hermes clock and asked for offsets), not UTC. Rows saved before 0.8 were already stored
        # with a Z, so this does not change them.
        dt = dt.replace(tzinfo=_local_zone())
    return dt.astimezone(timezone.utc)


def _local_zone():
    """The Hermes clock's zone (``clock.zone()``), loaded lazily so this module stays import-light."""
    try:
        try:
            from . import clock as _clock
        except ImportError:
            import importlib.util as _ilu
            import sys as _sys

            _clock = _sys.modules.get("hermes_hq_proactive_clock")
            if _clock is None:
                spec = _ilu.spec_from_file_location("hermes_hq_proactive_clock", Path(__file__).with_name("clock.py"))
                _clock = _ilu.module_from_spec(spec)
                _sys.modules["hermes_hq_proactive_clock"] = _clock
                spec.loader.exec_module(_clock)
        return _clock.zone()
    except Exception:
        return timezone.utc


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: Optional[datetime] = None) -> str:
    return (dt or utc_now()).astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ── Per-kind counts (the page's "calibration" rows) ─────────────────────────────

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
    offers_last_24h: int = 0,
    interrupts_last_24h: int = 0,
    now_utc: Optional[datetime] = None,
    now_local: Optional[datetime] = None,
) -> GateDecision:
    """Decide whether a sweep offer may be surfaced, downgraded, or suppressed.

    Topic taste memory governs what comes up less (0.6.0); [proactivity-080] the per-kind bar and
    pause are gone. Explicit `disabled_categories`, quiet hours, autonomy mode, and daily budgets hold.
    """
    now_utc = now_utc or utc_now()
    if now_local is None:
        now_local = now_utc.astimezone()

    if not settings.get("enabled", False):
        return GateDecision(False, 0, "Proactivity (Beta) is turned off.")

    disabled_cats = set(settings.get("disabled_categories") or [])
    if category in disabled_cats:
        return GateDecision(False, 0, f"Category '{category}' is disabled in settings.")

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
