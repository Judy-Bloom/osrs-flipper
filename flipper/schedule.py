"""Wall-clock daily mode schedule for unattended live operation.

Default profile (local machine time, every day):

* 10:00-16:00 ACTIVE (6h)
* 06:00-10:00 AFK before ACTIVE (4h)
* 16:00-20:00 AFK after ACTIVE (4h)
* 20:00-06:00 SLEEP (remaining 10h; wraps midnight)

The schedule is a pure clock calculation.  It does not read or write
files and does not send input; Supervisor owns the safe-boundary
transitions (sleep prep/pause, auto-wake, mode switches, client
recovery).  Times are local wall-clock minutes; seconds are ignored.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .modes import MODE_ACTIVE, MODE_AFK, MODE_SLEEP

MINUTES_PER_DAY = 24 * 60


@dataclass(frozen=True)
class ScheduleTransition:
    """One next mode boundary."""

    at: datetime
    mode: str
    label: str


class DailySchedule:
    """Validated 24h active/AFK/sleep wall-clock schedule."""

    def __init__(self, *, active_start_hour: int = 10,
                 active_end_hour: int = 16,
                 afk_before_hours: int = 4,
                 afk_after_hours: int = 4):
        for name, value in (
                ("active_start_hour", active_start_hour),
                ("active_end_hour", active_end_hour),
                ("afk_before_hours", afk_before_hours),
                ("afk_after_hours", afk_after_hours)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name} must be an int")
        if not 0 <= active_start_hour <= 23:
            raise ValueError("active_start_hour must be in 0..23")
        if not 1 <= active_end_hour <= 24:
            raise ValueError("active_end_hour must be in 1..24")
        if active_end_hour <= active_start_hour:
            raise ValueError("active_end_hour must be after active_start_hour")
        if afk_before_hours < 0 or afk_after_hours < 0:
            raise ValueError("AFK hours must be non-negative")
        active_min = (active_end_hour - active_start_hour) * 60
        before_min = afk_before_hours * 60
        after_min = afk_after_hours * 60
        sleep_min = MINUTES_PER_DAY - active_min - before_min - after_min
        if active_min <= 0 or sleep_min <= 0:
            raise ValueError("schedule must leave positive ACTIVE and SLEEP time")
        self.active_start_min = active_start_hour * 60
        self.active_end_min = active_end_hour * 60
        self.afk_before_start_min = (self.active_start_min - before_min) % MINUTES_PER_DAY
        self.afk_before_end_min = self.active_start_min
        self.afk_after_end_min = (self.active_end_min + after_min) % MINUTES_PER_DAY
        self.sleep_start_min = self.afk_after_end_min
        self.sleep_end_min = self.afk_before_start_min
        self.active_hours = active_min // 60
        self.afk_before_hours = afk_before_hours
        self.afk_after_hours = afk_after_hours
        self.sleep_hours = sleep_min / 60.0

    @classmethod
    def from_config(cls, cfg) -> "DailySchedule":
        return cls(
            active_start_hour=int(getattr(cfg, "daily_schedule_active_start_hour", 10)),
            active_end_hour=int(getattr(cfg, "daily_schedule_active_end_hour", 16)),
            afk_before_hours=int(getattr(cfg, "daily_schedule_afk_before_hours", 4)),
            afk_after_hours=int(getattr(cfg, "daily_schedule_afk_after_hours", 4)),
        )

    @staticmethod
    def _minute_of_day(dt: datetime) -> int:
        return int(dt.hour) * 60 + int(dt.minute)

    @staticmethod
    def _in_window(minute: int, start: int, end: int) -> bool:
        if start < end:
            return start <= minute < end
        return minute >= start or minute < end

    def mode_at(self, dt: datetime) -> str:
        """Canonical mode for local wall-clock ``dt``."""
        m = self._minute_of_day(dt)
        if self._in_window(m, self.active_start_min, self.active_end_min):
            return MODE_ACTIVE
        if self._in_window(m, self.afk_before_start_min,
                            self.afk_before_end_min):
            return MODE_AFK
        if self._in_window(m, self.active_end_min % MINUTES_PER_DAY,
                            self.afk_after_end_min):
            return MODE_AFK
        return MODE_SLEEP

    def _boundaries(self) -> list[tuple[int, str, str]]:
        """Sorted (minute_of_day, mode, label) boundary starts."""
        out = [
            (self.afk_before_start_min, MODE_AFK, "AFK before ACTIVE"),
            (self.active_start_min, MODE_ACTIVE, "ACTIVE"),
            (self.active_end_min % MINUTES_PER_DAY, MODE_AFK, "AFK after ACTIVE"),
            (self.sleep_start_min, MODE_SLEEP, "SLEEP"),
        ]
        # Collapse duplicate boundaries (e.g. zero-hour AFK) by keeping
        # the latest definition in the order above, then sort.
        dedup = {}
        for minute, mode, label in out:
            dedup[int(minute)] = (int(minute), mode, label)
        return sorted(dedup.values(), key=lambda t: t[0])

    def next_transition(self, dt: datetime) -> ScheduleTransition:
        """Next boundary strictly after ``dt`` (local wall-clock)."""
        base = dt.replace(second=0, microsecond=0)
        cur_min = self._minute_of_day(base)
        candidates = []
        for minute, mode, label in self._boundaries():
            if minute > cur_min:
                at = base + timedelta(minutes=minute - cur_min)
            else:
                at = base + timedelta(days=1, minutes=minute - cur_min)
            candidates.append(ScheduleTransition(at=at, mode=mode, label=label))
        return min(candidates, key=lambda t: t.at)

    def seconds_until_next_transition(self, dt: datetime) -> float:
        nxt = self.next_transition(dt)
        return max(0.0, (nxt.at - dt).total_seconds())

    def summary(self) -> str:
        def hhmm(minute: int) -> str:
            m = int(minute) % MINUTES_PER_DAY
            return f"{m // 60:02d}:{m % 60:02d}"
        # Derive the SLEEP end as the AFK-before start; handle full-day wrap.
        return (
            f"SLEEP {hhmm(self.sleep_start_min)}-{hhmm(self.sleep_end_min)}, "
            f"AFK {hhmm(self.afk_before_start_min)}-{hhmm(self.active_start_min)}, "
            f"ACTIVE {hhmm(self.active_start_min)}-{hhmm(self.active_end_min)}, "
            f"AFK {hhmm(self.active_end_min)}-{hhmm(self.afk_after_end_min)}"
        )
