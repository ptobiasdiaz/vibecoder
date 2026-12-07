"""Clocks and durable, non-authoritative temporal diagnostics."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from typing import Protocol


WARNING_OFFSET_SECONDS = 5.0
UNSAFE_OFFSET_SECONDS = 60.0


class Clock(Protocol):
    def utc_now(self) -> datetime: ...
    def monotonic(self) -> float: ...


class SystemClock:
    def utc_now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return monotonic()


@dataclass(frozen=True)
class ClockSample:
    utc: datetime
    monotonic: float


class TemporalDiagnostics:
    """Observes clock quality; it is deliberately not an authorization oracle."""

    def __init__(self, repository, clock: Clock | None = None, *, boot_id: str | None = None):
        self.repository = repository
        self.clock = clock or SystemClock()
        self.boot_id = boot_id or str(uuid.uuid4())
        self._previous: ClockSample | None = None
        self._stable_after_discontinuity = 0

    def observe_local(self) -> dict:
        current = ClockSample(self.clock.utc_now(), self.clock.monotonic())
        discontinuity = None
        if self._previous is not None:
            wall = (current.utc-self._previous.utc).total_seconds()
            mono = current.monotonic-self._previous.monotonic
            delta = wall-mono
            if abs(delta) >= WARNING_OFFSET_SECONDS:
                discontinuity = delta
        self._previous = current
        row = self.status()
        if discontinuity is not None:
            self._stable_after_discontinuity = 0
            severity = "UNSAFE" if abs(discontinuity) >= UNSAFE_OFFSET_SECONDS else "DEGRADED"
            self._persist(severity,"LOCAL_DISCONTINUITY",current.utc,None,None,discontinuity)
        elif row["status"] in {"DEGRADED","UNSAFE"}:
            # Two coherent intervals can clear the global discontinuity hold.
            # The result is UNKNOWN, never HEALTHY: only remote evidence can
            # establish synchronization.
            self._stable_after_discontinuity += 1
            if self._stable_after_discontinuity >= 2:
                self._persist("UNKNOWN","LOCAL_STABLE_AFTER_DISCONTINUITY",current.utc,None,None,None)
        elif row["status"] == "UNKNOWN":
            self._persist("UNKNOWN","LOCAL_ONLY",current.utc,None,None,None)
        return self.status()

    def observe_remote(self, remote_utc: datetime, *, local_before: datetime,
                       local_after: datetime) -> dict:
        if remote_utc.tzinfo is None or local_before.tzinfo is None or local_after.tzinfo is None:
            raise ValueError("las observaciones temporales deben incluir zona horaria")
        midpoint = local_before+(local_after-local_before)/2
        uncertainty = max(0.0,(local_after-local_before).total_seconds()/2)
        offset = (remote_utc-midpoint).total_seconds()
        magnitude = max(0.0,abs(offset)-uncertainty)
        state = "UNSAFE" if magnitude >= UNSAFE_OFFSET_SECONDS else "DEGRADED" if magnitude >= WARNING_OFFSET_SECONDS else "HEALTHY"
        self._stable_after_discontinuity = 0
        self._persist(state,"HTTP_DATE",local_after,offset,uncertainty,None)
        return self.status()

    def _persist(self,status,source,observed_at,offset,uncertainty,discontinuity):
        self.repository.execute("""INSERT INTO temporal_diagnostics
            (singleton,status,source,observed_at,offset_seconds,uncertainty_seconds,boot_id,last_discontinuity_seconds,updated_at)
            VALUES(1,?,?,?,?,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET
            status=excluded.status,source=excluded.source,observed_at=excluded.observed_at,
            offset_seconds=excluded.offset_seconds,uncertainty_seconds=excluded.uncertainty_seconds,
            boot_id=excluded.boot_id,last_discontinuity_seconds=excluded.last_discontinuity_seconds,
            updated_at=excluded.updated_at""",(status,source,observed_at.isoformat(),offset,uncertainty,self.boot_id,discontinuity,observed_at.isoformat()))

    def status(self) -> dict:
        row=self.repository.query_one("SELECT * FROM temporal_diagnostics WHERE singleton=1")
        if row:return row
        return {"status":"UNKNOWN","source":"UNAVAILABLE","observed_at":None,"offset_seconds":None,
                "uncertainty_seconds":None,"boot_id":self.boot_id,"last_discontinuity_seconds":None,"updated_at":None}
