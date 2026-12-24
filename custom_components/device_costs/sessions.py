"""Find charging sessions in a power reading, and price them.

Nothing here touches Home Assistant, so live readings, readings replayed from the
recorder and tests all go through exactly the same code.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .prices import PriceHistory

SLOT = 300  # seconds
# Readings missing for longer than this aren't filled in.
MAX_GAP = 3600
# A dip shorter than this still shows as charging.
DIP = 60

Slots = dict[int, float]  # slot start (Unix time) -> kWh


@dataclass
class Session:
    start: float
    end: float
    use: Slots
    approx: bool = False

    @property
    def id(self) -> str:
        return str(int(self.start))


def _add(slots: Slots, start: float, end: float, kw: float) -> None:
    """Share out a steady power over the slots it spans."""
    while start < end:
        slot = int(start // SLOT) * SLOT
        stop = min(end, slot + SLOT)
        slots[slot] = slots.get(slot, 0.0) + kw * (stop - start) / 3600
        start = stop


@dataclass
class Detector:
    """Each reading holds until the next. Times are Unix seconds."""

    min_kw: float
    start_after: float
    end_after: float
    t: float = 0.0
    kw: float | None = None
    gap_from: float | None = None
    gap_kw: float = 0.0
    start: float | None = None
    is_open: bool = False
    low_from: float | None = None
    use: Slots = field(default_factory=dict)
    tail: Slots = field(default_factory=dict)  # Use since it dropped, kept only if charging resumes

    def feed(self, t: float, kw: float | None) -> list[Session]:
        """Take a reading (None: unavailable) and return any session that has now ended."""
        if t < self.t:
            return []
        done = self.advance(t)
        if kw is None:
            if self.kw is not None:
                self.gap_from, self.gap_kw, self.kw = t, self.kw, None
            return done
        if self.gap_from is not None:
            if self.start is not None and self.low_from is None:
                if self.gap_kw >= self.min_kw <= kw and t - self.gap_from <= MAX_GAP:
                    _add(self.use, self.gap_from, t, self.gap_kw)
                elif self.is_open:
                    self.low_from = self.gap_from
                    done += self._check_end()
                else:
                    self._reset()
            self.gap_from = None
        self.kw = max(kw, 0.0)
        if kw >= self.min_kw:
            if self.start is None:
                self.start = t
            for slot, kwh in self.tail.items():
                self.use[slot] = self.use.get(slot, 0.0) + kwh
            self.tail, self.low_from = {}, None
        elif self.is_open:
            self.low_from = t if self.low_from is None else self.low_from
        else:
            self._reset()
        return done

    def advance(self, t: float) -> list[Session]:
        """Let time pass with no new reading."""
        if t <= self.t:
            return []
        before, self.t = self.t, t
        if self.start is None:
            return []
        if self.kw is None:
            if self.low_from is None and self.gap_from is not None and t - self.gap_from > MAX_GAP:
                if not self.is_open:
                    self._reset()
                    return []
                self.low_from = self.gap_from
        else:
            _add(self.use if self.low_from is None else self.tail, before, t, self.kw)
            if self.low_from is None and t - self.start >= self.start_after:
                self.is_open = True
        return self._check_end()

    def _check_end(self) -> list[Session]:
        if not self.is_open or self.low_from is None or self.t - self.low_from < self.end_after:
            return []
        done = [Session(self.start, self.low_from, self.use)]
        self._reset()
        return done

    def _reset(self) -> None:
        self.start, self.is_open, self.low_from, self.use, self.tail = None, False, None, {}, {}

    @property
    def charging(self) -> bool:
        return self.is_open and (self.low_from is None or self.t - self.low_from < DIP)

    @property
    def current(self) -> Session | None:
        """The session so far, if there is one."""
        if not self.is_open:
            return None
        end = self.low_from if self.low_from is not None else self.t
        return Session(self.start, end, dict(self.use))

    def dump(self) -> dict[str, Any]:
        keys = ("t", "kw", "gap_from", "gap_kw", "start", "is_open", "low_from")
        return {k: getattr(self, k) for k in keys} | {
            "use": [[s, k] for s, k in self.use.items()],
            "tail": [[s, k] for s, k in self.tail.items()],
        }

    def restore(self, saved: dict[str, Any]) -> None:
        for key, value in saved.items():
            setattr(self, key, {int(s): k for s, k in value} if key in ("use", "tail") else value)


def hourly_sessions(hours: Iterable[tuple[datetime, float]], min_kw: float) -> list[Session]:
    """Sessions from hourly kWh, for the time before detailed readings begin.

    Start and end are estimated from how full the first and last hours are.
    """
    runs: list[list[tuple[float, float]]] = []
    for hour, kwh in hours:
        t = hour.timestamp()
        if kwh < 0.1 * min_kw:
            continue
        if runs and runs[-1][-1][0] == t - 3600:
            runs[-1].append((t, kwh))
        else:
            runs.append([(t, kwh)])
    found = []
    for run in runs:
        level = max(max(kwh for _, kwh in run), min_kw)
        if sum(kwh for _, kwh in run) < 0.25 * min_kw:
            continue
        use: Slots = {}
        first, last = run[0], run[-1]
        start = first[0] if len(run) == 1 else first[0] + 3600 * (1 - first[1] / level)
        end = last[0] + 3600 * last[1] / level
        for t, kwh in run:
            begin, stop = max(t, start), min(t + 3600, end)
            if stop > begin:
                _add(use, begin, stop, kwh * 3600 / (stop - begin))
        found.append(Session(start, end, use, approx=True))
    return found


def price_use(use: Slots, prices: PriceHistory) -> dict[str, Any] | None:
    """Cost of a session, rounded to pence, or None if part of it has no known price."""
    totals = {"peak": [0.0, 0.0], "off_peak": [0.0, 0.0]}
    rates: dict[tuple[float, bool], float] = {}
    for slot, kwh in sorted(use.items()):
        price = prices.at(dt_util.utc_from_timestamp(slot))
        if price is None:
            return None
        band = totals["off_peak" if price.off_peak else "peak"]
        band[0] += kwh
        band[1] += kwh * price.value
        key = (price.value, bool(price.off_peak))
        rates[key] = rates.get(key, 0.0) + kwh
    peak, off = round(totals["peak"][1], 2), round(totals["off_peak"][1], 2)
    return {
        "cost": round(peak + off, 2),
        "peak_cost": peak,
        "off_peak_cost": off,
        "peak_kwh": round(totals["peak"][0], 3),
        "off_peak_kwh": round(totals["off_peak"][0], 3),
        "rates": [{"price": p, "off_peak": o, "kwh": round(k, 3)} for (p, o), k in rates.items()],
    }


NO_PRICE = dict.fromkeys(("cost", "peak_cost", "off_peak_cost", "peak_kwh", "off_peak_kwh"))


def to_record(session: Session, mark: str | None = None) -> dict[str, Any]:
    """What is kept for good. `use` lists kWh for each 5 minutes from `use_from`."""
    slots = sorted(session.use)
    first = slots[0] if slots else int(session.start // SLOT) * SLOT
    count = (slots[-1] - first) // SLOT + 1 if slots else 0
    return {
        "id": session.id,
        "start": session.start,
        "end": session.end,
        "kwh": round(sum(session.use.values()), 3),
        "mark": mark,
        "approx": session.approx,
        "final": False,
        **NO_PRICE,
        "rates": [],
        "use_from": first,
        "use": [round(session.use.get(first + i * SLOT, 0.0), 4) for i in range(count)],
    }


def record_use(record: dict[str, Any]) -> Slots:
    return {record["use_from"] + i * SLOT: kwh for i, kwh in enumerate(record["use"]) if kwh}
