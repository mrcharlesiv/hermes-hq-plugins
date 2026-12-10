"""Unified turn markers, bracket-safe headers, and store-backed read-only fence state (0.6.0).

Replaces 0.4/0.5's 1,500-char bracketed prompt headers (which broke Swift's `Deliveries.swift`
regex whenever `[SILENT]` or `]` appeared) and in-memory-only 64-entry fence tracking.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional, Tuple

CHECKIN_JOB_MORNING = "Proactivity"
CHECKIN_JOB_MIDDAY = "Proactivity midday"
EVENING_JOB_NAME = "Proactivity night-before look"
EVENING_MARK = "[hermes-hq-proactive:evening]"
RADAR_JOB_NAME = "Proactivity live radar"
RADAR_MARK = "[hermes-hq-proactive:radar]"

# Match Hermes's cron wrapper OR our direct manual check-in envelope.
# Neither first line contains an inner `]` or newline, so Swift's `Deliveries.swift` collapses it cleanly.
_CHECKIN_RE = re.compile(
    r'^\[Cronjob "(Proactivity(?: midday)?)" output\b[^\]\n]*\][ \t]*\n+'
    r'(?:Proactivity )?Check-in(?:\s*\((morning|midday|manual)\))?\s*$',
    re.I,
)
_RADAR_RE = re.compile(r'^\[hermes-hq-proactive:radar\]', re.I)
_RADAR_LINE_RE = re.compile(r'^\[hermes-hq-proactive:radar\]\s*$', re.I | re.M)
_EVENING_RE = re.compile(r'^\[hermes-hq-proactive:evening\]', re.I)
_EVENING_LINE_RE = re.compile(r'^\[hermes-hq-proactive:evening\]\s*$', re.I | re.M)
_CRON_WRAPPER_RE = re.compile(r'^\[IMPORTANT:\s+You are running as a scheduled cron job\.', re.I)
_NUDGE_RE = re.compile(
    r'^\[Cronjob "Proactivity" output\b[^\]\n]*From the Proactivity plugin:\s*nudge\s+([a-z0-9_-]{4,40})\.?\]',
    re.I,
)
_CARD_RE = re.compile(
    r'^\s*\[Hermes HQ proactive ([a-z0-9_-]{6,32}):\s*(start|hide)\]',
    re.I,
)
_BRACKET_SAFE_RE = re.compile(r'^\[[^\]\n]*\]$')

STALE_FENCE_SECONDS = 60 * 60.0


@dataclass(frozen=True)
class Marker:
    kind: Literal["checkin", "radar", "evening", "nudge", "card"]
    slot: str = ""      # morning | midday | evening | manual | radar
    ref: str = ""       # hand_off_id or card_id
    action: str = ""    # start | hide


@dataclass
class FencedTurn:
    turn_id: str
    session_id: str
    kind: Literal["checkin", "radar", "evening", "nudge"]
    ref: str            # checkin_id or hand_off_id
    opened_at: float
    last_active_at: float = 0.0
    allowed_calls: int = 0
    meta_calls: int = 0
    blocked_calls: int = 0
    deck_calls: int = 0
    deny_all: bool = False
    allow_deck: bool = True
    horizon_triggers: Tuple[Tuple[str, str], ...] = ()


def assert_bracket_safe(head: str) -> str:
    """Verify a first-line envelope matches Hermes HQ's `Deliveries.swift` single-bracket rule."""
    if not head or len(head) >= 220 or not _BRACKET_SAFE_RE.match(head):
        raise ValueError(f"Unsafe bracket header (must be single-line [..] <220 chars with no inner ']'): {head!r}")
    if "[SILENT]" in head:
        raise ValueError("Header must never contain literal [SILENT].")
    return head


def checkin_envelope(slot: str = "manual") -> str:
    """Short, bracket-safe Bot Chat turn envelope for manual/direct Chief-of-Staff check-ins."""
    clean_slot = slot if slot in ("morning", "midday", "manual") else "manual"
    job = CHECKIN_JOB_MIDDAY if clean_slot == "midday" else CHECKIN_JOB_MORNING
    head = assert_bracket_safe(f'[Cronjob "{job}" output — scheduled job, not the user.]')
    label = f"Check-in ({clean_slot})" if clean_slot == "manual" else "Check-in"
    return f"{head}\n\n{label}\n"


def nudge_head(hand_off_id: str) -> str:
    """Short, bracket-safe header for an urgent sweep nudge; full instructions live in `hand_offs.context`."""
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(hand_off_id or ""))[:32] or "n_0"
    return assert_bracket_safe(
        f'[Cronjob "{CHECKIN_JOB_MORNING}" output — scheduled job, not the user. '
        f"From the Proactivity plugin: nudge {safe_id}.]"
    )


def radar_prompt() -> str:
    """Cron prompt for the silent background daytime live-radar agent (`deliver='local'`)."""
    return f"{RADAR_MARK}\nSilent daytime live-radar check. Follow the Proactivity plugin instructions."


def evening_prompt() -> str:
    """Cron prompt for the silent night-before horizon lookahead (`deliver='local'`)."""
    return f"{EVENING_MARK}\nSilent night-before horizon lookahead. Follow the Proactivity plugin instructions."


def parse_marker(user_message: str) -> Optional[Marker]:
    """Identify whether *user_message* is a Proactivity check-in, daytime or night-before heads-up, nudge, or card tap.

    [proactivity-080] 0.4/0.5 hand-offs are no longer recognised: nothing has sent one since 0.6."""
    text = (user_message or "").lstrip()
    if not text:
        return None
    m_card = _CARD_RE.match(text)
    if m_card:
        return Marker(kind="card", ref=m_card.group(1), action=m_card.group(2).lower())

    if _RADAR_RE.match(text) or (_CRON_WRAPPER_RE.match(text) and _RADAR_LINE_RE.search(text)):
        return Marker(kind="radar", slot="radar")

    if _EVENING_RE.match(text) or (_CRON_WRAPPER_RE.match(text) and _EVENING_LINE_RE.search(text)):
        return Marker(kind="evening", slot="evening")

    m_chk = _CHECKIN_RE.match(text)
    if m_chk:
        job_name = (m_chk.group(1) or "").strip().lower()
        explicit_slot = (m_chk.group(2) or "").strip().lower()
        if explicit_slot:
            slot = explicit_slot
        elif "midday" in job_name:
            slot = "midday"
        else:
            slot = "morning"
        return Marker(kind="checkin", slot=slot)

    m_nudge = _NUDGE_RE.match(text)
    if m_nudge:
        return Marker(kind="nudge", ref=m_nudge.group(1))

    return None


class Fence:
    """Tracks active fenced Proactivity turns in memory AND persisted in `store`.

    Keyed primarily by `turn_id` (survives mid-turn session compaction and >64 turns) with
    a bounded `session_id` fallback when a host omits `turn_id`. Persisting `turn_id` onto
    `checkins` / `hand_offs` ensures a process restart or isolated hook dispatch cannot
    drop an active read-only fence.
    """

    def __init__(self, store: Any) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._by_turn: Dict[str, FencedTurn] = {}
        self._by_session: Dict[str, FencedTurn] = {}

    def _prune_locked(self, now: float) -> None:
        cutoff = now - STALE_FENCE_SECONDS
        for tid in [k for k, v in self._by_turn.items() if max(v.opened_at, v.last_active_at) < cutoff]:
            self._by_turn.pop(tid, None)
        for sid in [k for k, v in self._by_session.items() if max(v.opened_at, v.last_active_at) < cutoff]:
            self._by_session.pop(sid, None)

    def open(
        self,
        *,
        turn_id: str,
        session_id: str,
        kind: Literal["checkin", "radar", "evening", "nudge"],
        ref: str,
        deny_all: bool = False,
        allow_deck: bool = True,
        horizon_triggers: Tuple[Tuple[str, str], ...] = (),
    ) -> FencedTurn:
        now = time.monotonic()
        tid = (turn_id or "").strip()
        sid = (session_id or "").strip()
        ft = FencedTurn(
            turn_id=tid,
            session_id=sid,
            kind=kind,
            ref=ref,
            opened_at=now,
            last_active_at=now,
            deny_all=deny_all,
            allow_deck=allow_deck,
            horizon_triggers=tuple(horizon_triggers),
        )
        with self._lock:
            self._prune_locked(now)
            if tid:
                self._by_turn[tid] = ft
            if sid:
                self._by_session[sid] = ft
        return ft

    def lookup_memory(self, *, turn_id: str = "", session_id: str = "") -> Optional[FencedTurn]:
        """Fast in-memory-only active fence check (zero SQLite I/O)."""
        now = time.monotonic()
        tid = (turn_id or "").strip()
        sid = (session_id or "").strip()
        with self._lock:
            self._prune_locked(now)
            if tid and tid in self._by_turn:
                hit = self._by_turn[tid]
                hit.last_active_at = now
                return hit
            if sid and sid in self._by_session:
                cand = self._by_session[sid]
                if not tid or not cand.turn_id or cand.turn_id == tid:
                    cand.last_active_at = now
                    return cand
        return None

    def has_active(self, kinds: Tuple[str, ...]) -> bool:
        """[proactivity-080] True while an in-memory fence of one of *kinds* (and not deny-all) is open."""
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            fences = list(self._by_turn.values()) + list(self._by_session.values())
        return any(ft.kind in kinds and not ft.deny_all for ft in fences)

    def clear_session(self, session_id: str, *, turn_id: str = "") -> None:
        """Called when a new non-fenced user turn begins on *session_id*.

        Never removes `_by_turn[old_tid]` so an overlapping fenced turn with its own `turn_id`
        stays fenced, and only clears `_by_session` when *turn_id* differs from any active fenced
        turn or matches no turn-keyed fence.
        """
        sid = (session_id or "").strip()
        tid = (turn_id or "").strip()
        if not sid:
            return
        with self._lock:
            existing = self._by_session.get(sid)
            if existing is None:
                return
            if tid and existing.turn_id and existing.turn_id == tid:
                return
            self._by_session.pop(sid, None)

    def lookup(self, *, turn_id: str = "", session_id: str = "") -> Optional[FencedTurn]:
        hit = self.lookup_memory(turn_id=turn_id, session_id=session_id)
        if hit is not None:
            return hit
        now = time.monotonic()
        tid = (turn_id or "").strip()
        sid = (session_id or "").strip()

        def _restore_kind(raw_kind: str) -> Literal["checkin", "radar", "evening", "nudge"]:
            if raw_kind in ("radar", "evening", "checkin"):
                return raw_kind  # type: ignore[return-value]
            return "nudge"

        # Store-backed fallback (survives cross-process hook execution, restart, or session compaction).
        if tid and hasattr(self._store, "find_active_fence_by_turn"):
            row = self._store.find_active_fence_by_turn(tid)
            if row is not None:
                restored_kind = _restore_kind(str(row.get("kind") or "nudge"))
                ft = FencedTurn(
                    turn_id=tid,
                    session_id=str(row.get("session_id") or sid),
                    kind=restored_kind,
                    ref=str(row.get("ref") or ""),
                    opened_at=now,
                    last_active_at=now,
                    allowed_calls=int(row.get("tool_calls") or 0),
                    blocked_calls=int(row.get("blocked_calls") or 0),
                    deck_calls=int(row.get("deck_calls") or 0),
                    deny_all=bool(row.get("deny_all")),
                )
                with self._lock:
                    self._by_turn[tid] = ft
                    if ft.session_id:
                        self._by_session[ft.session_id] = ft
                return ft
        if not tid and sid and hasattr(self._store, "find_active_fence_by_session"):
            row = self._store.find_active_fence_by_session(sid)
            if row is not None:
                restored_kind = _restore_kind(str(row.get("kind") or "nudge"))
                ft = FencedTurn(
                    turn_id=str(row.get("turn_id") or ""),
                    session_id=sid,
                    kind=restored_kind,
                    ref=str(row.get("ref") or ""),
                    opened_at=now,
                    last_active_at=now,
                    allowed_calls=int(row.get("tool_calls") or 0),
                    blocked_calls=int(row.get("blocked_calls") or 0),
                    deck_calls=int(row.get("deck_calls") or 0),
                    deny_all=bool(row.get("deny_all")),
                )
                with self._lock:
                    if ft.turn_id:
                        self._by_turn[ft.turn_id] = ft
                    self._by_session[sid] = ft
                return ft
        return None

    def note_call(
        self,
        ft: FencedTurn,
        *,
        allowed: bool,
        is_deck: bool = False,
        is_meta: bool = False,
        is_budget: bool = False,
    ) -> Tuple[int, int, int]:
        now = time.monotonic()
        with self._lock:
            ft.last_active_at = now
            if allowed:
                if is_meta:
                    ft.meta_calls += 1
                else:
                    ft.allowed_calls += 1
                    if is_deck:
                        ft.deck_calls += 1
            elif not is_budget:
                ft.blocked_calls += 1
            counts = (ft.allowed_calls, ft.blocked_calls, ft.deck_calls)
        if is_meta or is_budget:
            return counts
        if ft.kind in ("checkin", "radar", "evening") and ft.ref and hasattr(self._store, "increment_checkin_calls"):
            try:
                self._store.increment_checkin_calls(ft.ref, allowed=allowed)
            except Exception:
                pass
        elif ft.kind == "nudge" and ft.ref and hasattr(self._store, "increment_hand_off_calls"):
            try:
                self._store.increment_hand_off_calls(ft.ref, allowed=allowed, is_deck=is_deck)
            except Exception:
                pass
        return counts

    def close(self, *, turn_id: str = "", session_id: str = "") -> Optional[FencedTurn]:
        tid = (turn_id or "").strip()
        sid = (session_id or "").strip()
        found: Optional[FencedTurn] = None
        with self._lock:
            if tid:
                found = self._by_turn.pop(tid, None)
            if sid:
                sess_ft = self._by_session.get(sid)
                if sess_ft is not None and (not tid or not sess_ft.turn_id or sess_ft.turn_id == tid):
                    self._by_session.pop(sid, None)
                    if found is None:
                        found = sess_ft
        return found
