"""Outbound answering-machine detection helpers.

Twilio Async AMD reports AnsweredBy on /twilio/amd. This module classifies
those results and keeps per-CallSid state so duplicate callbacks cannot leave
the same voicemail twice.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

HUMAN_RESULTS = frozenset({"human", "unknown"})
MACHINE_START_RESULTS = frozenset({"machine_start"})
MACHINE_END_RESULTS = frozenset(
    {"machine_end_beep", "machine_end_silence", "machine_end_other"}
)
FAX_RESULTS = frozenset({"fax"})
MACHINE_RESULTS = MACHINE_START_RESULTS | MACHINE_END_RESULTS | FAX_RESULTS

PHASE_HUMAN = "human"
PHASE_SUPPRESSED = "suppressed"
PHASE_LEFT_MESSAGE = "left_message"
PHASE_HUNG_UP = "hung_up"

ACTION_LEAVE_MESSAGE = "leave_message"
ACTION_HANGUP = "hangup"
ACTION_HUMAN = "human"


def normalize_answered_by(value: str | None) -> str:
    return str(value or "").strip().lower()


def classify_answered_by(value: str | None) -> str:
    """Return human, machine_start, machine_end, fax, or empty."""
    answered = normalize_answered_by(value)
    if not answered:
        return ""
    if answered in HUMAN_RESULTS:
        return "human"
    if answered in MACHINE_START_RESULTS:
        return "machine_start"
    if answered in MACHINE_END_RESULTS:
        return "machine_end"
    if answered in FAX_RESULTS:
        return "fax"
    return ""


def amd_action_label(answered_by: str | None, configured_action: str) -> str:
    kind = classify_answered_by(answered_by)
    if kind in {"", "human"}:
        return ACTION_HUMAN
    if kind == "fax":
        return ACTION_HANGUP
    if configured_action == ACTION_HANGUP:
        return ACTION_HANGUP
    if kind == "machine_start":
        return "suppress"
    return ACTION_LEAVE_MESSAGE


def voicemail_speech(alert) -> str:
    title = str(getattr(alert, "title", "") or "").strip()
    message = str(getattr(alert, "message", "") or "").strip()
    if title and title.casefold() != "alert" and message:
        return f"{title}. {message}"
    return message or title


def safe_call_sid(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw.startswith("CA"):
        return None
    if not raw[2:].isalnum():
        return None
    if len(raw) < 3 or len(raw) > 64:
        return None
    return raw


@dataclass
class AmdCall:
    call_sid: str
    alert_id: str = ""
    phase: str = ""
    updated: float = field(default_factory=time.time)


class AmdTracker:
    """In-memory AMD outcomes keyed by CallSid. Process restart drops state."""

    def __init__(self, ttl: float = 600):
        self.ttl = ttl
        self._calls: dict[str, AmdCall] = {}
        self._alerts: dict[str, str] = {}
        self._lock = asyncio.Lock()

    def remember_outbound(self, call_sid: str | None, alert_id: str | None) -> None:
        sid = safe_call_sid(call_sid)
        if sid is None:
            return
        self._purge()
        item = self._calls.get(sid) or AmdCall(call_sid=sid)
        if alert_id:
            item.alert_id = str(alert_id)
            self._alerts[str(alert_id)] = sid
        item.updated = time.time()
        self._calls[sid] = item

    def alert_id_for(self, call_sid: str | None) -> str:
        sid = safe_call_sid(call_sid)
        if sid is None:
            return ""
        self._purge()
        item = self._calls.get(sid)
        return item.alert_id if item is not None else ""

    def call_sid_for_alert(self, alert_id: str | None) -> str:
        if not alert_id:
            return ""
        self._purge()
        return self._alerts.get(str(alert_id), "")

    def phase(self, call_sid: str | None) -> str:
        sid = safe_call_sid(call_sid)
        if sid is None:
            return ""
        self._purge()
        item = self._calls.get(sid)
        return item.phase if item is not None else ""

    def already_finished(self, call_sid: str | None) -> bool:
        return self.phase(call_sid) in {PHASE_LEFT_MESSAGE, PHASE_HUNG_UP}

    async def claim(self, call_sid: str, phase: str, *, alert_id: str = "") -> bool:
        """Record a terminal or suppress phase. False means this CallSid already finished."""
        sid = safe_call_sid(call_sid)
        if sid is None:
            return False
        async with self._lock:
            self._purge()
            item = self._calls.get(sid) or AmdCall(call_sid=sid)
            if alert_id and not item.alert_id:
                item.alert_id = alert_id
                self._alerts[alert_id] = sid
            if item.phase in {PHASE_LEFT_MESSAGE, PHASE_HUNG_UP}:
                return False
            if phase == PHASE_SUPPRESSED and item.phase == PHASE_SUPPRESSED:
                return False
            if phase == PHASE_HUMAN and item.phase:
                return False
            item.phase = phase
            item.updated = time.time()
            self._calls[sid] = item
            return True

    def _purge(self) -> None:
        cutoff = time.time() - self.ttl
        stale = [key for key, item in self._calls.items() if item.updated < cutoff]
        for key in stale:
            item = self._calls.pop(key, None)
            if item is not None and item.alert_id:
                self._alerts.pop(item.alert_id, None)
