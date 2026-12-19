"""Per-call and daily minute caps, persisted under the add-on data directory."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def day_key(timezone_name: str, now: datetime | None = None) -> str:
    try:
        zone = ZoneInfo(timezone_name or "UTC")
    except Exception:
        zone = ZoneInfo("UTC")
    moment = now or datetime.now(zone)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(zone).date().isoformat()


def mask_e164(number: str | None) -> str:
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    if len(digits) < 4:
        return "unknown"
    return f"+***{digits[-4:]}"


def mask_peer(value: str | None) -> str:
    if value in {"browser", "panel"}:
        return value
    return mask_e164(value)


@dataclass
class CallReservation:
    seconds: float


@dataclass
class CallRecord:
    direction: str
    peer: str
    started_at: str
    seconds: float
    outcome: str
    provider: str

    def masked(self) -> dict:
        return {
            "direction": self.direction,
            "peer": mask_peer(self.peer),
            "started_at": self.started_at,
            "seconds": round(self.seconds, 1),
            "outcome": self.outcome,
            "provider": self.provider,
        }


class UsageLedger:
    """Shared call budget for browser sessions and phone calls.

    Reservations are in-memory so a crash cannot pin the daily budget.
    Committed seconds and the last call are written to disk.
    """

    def __init__(
        self,
        path: Path,
        *,
        per_call_seconds: float,
        daily_seconds: float,
        timezone_name: str = "UTC",
        now=None,
        audit_path: Path | None = None,
    ):
        self.path = Path(path)
        self.per_call_seconds = float(per_call_seconds)
        self.daily_seconds = float(daily_seconds)
        self.timezone_name = timezone_name or "UTC"
        self._now = now or datetime.now
        self.audit_path = Path(audit_path) if audit_path else None
        self._lock = threading.Lock()
        self._day = ""
        self._used = 0.0
        self._reserved = 0.0
        self.last_call: CallRecord | None = None
        self._load()

    def _clock(self) -> datetime:
        return self._now()

    def _today(self) -> str:
        return day_key(self.timezone_name, self._clock())

    def _load(self) -> None:
        if not self.path.is_file():
            self._day = self._today()
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._day = self._today()
            return
        self._day = str(raw.get("day") or "")
        self._used = float(raw.get("used_seconds") or 0)
        last = raw.get("last_call")
        if isinstance(last, dict):
            self.last_call = CallRecord(
                direction=str(last.get("direction") or ""),
                peer=str(last.get("peer") or ""),
                started_at=str(last.get("started_at") or ""),
                seconds=float(last.get("seconds") or 0),
                outcome=str(last.get("outcome") or ""),
                provider=str(last.get("provider") or ""),
            )
        self._rollover_locked()

    def _rollover_locked(self) -> None:
        today = self._today()
        if self._day != today:
            self._day = today
            self._used = 0.0

    def _remaining_locked(self) -> float:
        self._rollover_locked()
        return max(0.0, self.daily_seconds - self._used - self._reserved)

    def remaining_seconds(self) -> float:
        with self._lock:
            return self._remaining_locked()

    def has_budget(self) -> bool:
        return self.remaining_seconds() > 0

    def reserve_call(self) -> CallReservation | None:
        with self._lock:
            remaining = self._remaining_locked()
            if remaining <= 0 or self.per_call_seconds <= 0:
                return None
            budget = min(self.per_call_seconds, remaining)
            self._reserved += budget
            return CallReservation(seconds=budget)

    def commit(self, reservation: CallReservation | None, actual_seconds: float, record: CallRecord | None) -> None:
        with self._lock:
            self._rollover_locked()
            if reservation is not None:
                self._reserved = max(0.0, self._reserved - reservation.seconds)
            self._used += max(0.0, float(actual_seconds))
            if record is not None:
                self.last_call = record
            self._write_locked()
            if record is not None and self.audit_path is not None:
                self._audit_locked(record)

    def snapshot(self) -> dict:
        with self._lock:
            self._rollover_locked()
            last = self.last_call.masked() if self.last_call else None
            return {
                "day": self._day,
                "used_seconds": round(self._used, 1),
                "reserved_seconds": round(self._reserved, 1),
                "daily_seconds": self.daily_seconds,
                "per_call_seconds": self.per_call_seconds,
                "remaining_seconds": round(self._remaining_locked(), 1),
                "last_call": last,
            }

    def _write_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "day": self._day,
            "used_seconds": self._used,
            "last_call": None
            if self.last_call is None
            else {
                "direction": self.last_call.direction,
                "peer": self.last_call.peer,
                "started_at": self.last_call.started_at,
                "seconds": self.last_call.seconds,
                "outcome": self.last_call.outcome,
                "provider": self.last_call.provider,
            },
        }
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(self.path)

    def _audit_locked(self, record: CallRecord) -> None:
        assert self.audit_path is not None
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        line = {
            "direction": record.direction,
            "peer": record.peer,
            "started_at": record.started_at,
            "seconds": round(record.seconds, 2),
            "outcome": record.outcome,
            "provider": record.provider,
        }
        with self.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
