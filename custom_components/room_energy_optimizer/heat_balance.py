"""Heat balance: the district heating meter against everything that explains it.

Power sensors are integrated over time into one-hour buckets (one row per hour
and part). The rolling last 24 hours of those buckets give the energy of each
part, and the part of the metered total that none of the parts explain.
"""

from __future__ import annotations

import math
from typing import Any

from homeassistant.util import slugify

from .const import (
    HEAT_BALANCE_MAX_GAP_SECONDS,
    HEAT_BALANCE_MIN_HOURS,
    HEAT_BALANCE_WINDOW_HOURS,
)

HOUR = 3600
PART_TOTAL = "total"
PART_RADIATORS = "radiators"
PART_HOT_WATER = "hot_water"
OTHER_PREFIX = "other:"

_UNIT_TO_WATT = {"W": 1.0, "kW": 1000.0}


def power_in_watts(state: Any) -> float | None:
    """Return a power state in W, or None when it cannot be used."""
    if state is None:
        return None
    factor = _UNIT_TO_WATT.get(state.attributes.get("unit_of_measurement"))
    if factor is None:
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value * factor


class HeatBalance:
    """Hourly energy buckets for the heat balance, kept as watt-seconds.

    A bucket maps a part to [watt_hours, seconds_with_data].
    """

    def __init__(self, other_entities: list[str] | None = None, hot_water: bool = False) -> None:
        self.other_entities = list(other_entities or [])
        self.hot_water = hot_water
        self.buckets: dict[int, dict[str, list[float]]] = {}
        self._previous: tuple[float, dict[str, float | None]] | None = None

    @property
    def parts(self) -> list[str]:
        parts = [PART_TOTAL, PART_RADIATORS]
        if self.hot_water:
            parts.append(PART_HOT_WATER)
        parts.extend(f"{OTHER_PREFIX}{entity}" for entity in self.other_entities)
        return parts

    def add_sample(self, ts: float, readings: dict[str, float | None]) -> None:
        """Add one reading of every part (watts, None when missing) taken at `ts`."""
        previous, self._previous = self._previous, (ts, dict(readings))
        if previous is None:
            return
        start, before = previous
        seconds = ts - start
        if seconds <= 0 or seconds > HEAT_BALANCE_MAX_GAP_SECONDS:
            return
        # No total at either end: the interval is skipped for every part.
        if before.get(PART_TOTAL) is None or readings.get(PART_TOTAL) is None:
            return
        for part in self.parts:
            first, last = before.get(part), readings.get(part)
            if first is None or last is None:
                continue
            self._add_interval(part, start, ts, (first + last) / 2.0)

    def _add_interval(self, part: str, start: float, end: float, watts: float) -> None:
        """Spread an interval of constant power over the hours it covers."""
        cursor = start
        while cursor < end:
            hour = int(cursor // HOUR) * HOUR
            stop = min(end, hour + HOUR)
            span = stop - cursor
            row = self.buckets.setdefault(hour, {}).setdefault(part, [0.0, 0.0])
            row[0] += watts * span / HOUR
            row[1] += span
            cursor = stop

    def prune(self, now: float) -> None:
        oldest = int(now // HOUR) * HOUR - HEAT_BALANCE_WINDOW_HOURS * HOUR
        for hour in [hour for hour in self.buckets if hour < oldest]:
            del self.buckets[hour]

    def _sum(self, part: str, now: float) -> tuple[float, float]:
        """Return (kWh, hours with data) of a part over the rolling window."""
        window_start = now - HEAT_BALANCE_WINDOW_HOURS * HOUR
        watt_hours = seconds = 0.0
        for hour, parts in self.buckets.items():
            row = parts.get(part)
            if row is None or hour + HOUR <= window_start or hour > now:
                continue
            # The oldest bucket only counts for the part that lies inside the window.
            weight = min(1.0, (hour + HOUR - window_start) / HOUR)
            watt_hours += row[0] * weight
            seconds += row[1] * weight
        return watt_hours / 1000.0, seconds / HOUR

    def summary(self, now: float, names: dict[str, str] | None = None) -> dict[str, Any]:
        """Energy of each part over the last 24 hours, and what is left unexplained."""
        names = names or {}
        total, coverage = self._sum(PART_TOTAL, now)
        radiators, radiator_hours = self._sum(PART_RADIATORS, now)
        hot_water, hot_water_hours = self._sum(PART_HOT_WATER, now) if self.hot_water else (None, 0)
        others: dict[str, float] = {}
        other_hours: list[float] = []
        for entity in self.other_entities:
            kwh, hours = self._sum(f"{OTHER_PREFIX}{entity}", now)
            label = names.get(entity) or entity
            if label in others:
                label = entity
            others[label] = round(kwh, 3)
            other_hours.append(hours)
        other = sum(others.values()) if self.other_entities else None
        known = radiators + (hot_water or 0.0) + (other or 0.0)
        exceeds = known > total
        unaccounted = max(0.0, total - known)
        ready = coverage >= HEAT_BALANCE_MIN_HOURS
        share = round(unaccounted / total * 100.0, 1) if total > 0 else None
        average = round(unaccounted * 1000.0 / coverage) if coverage > 0 else None

        def rounded(value: float | None) -> float | None:
            return None if value is None else round(value, 3)

        parts: list[dict[str, Any]] = [
            {"key": PART_RADIATORS, "kwh": rounded(radiators)},
        ]
        if hot_water is not None:
            parts.append({"key": PART_HOT_WATER, "kwh": rounded(hot_water)})
        if other is not None:
            parts.append({"key": "other", "kwh": rounded(other)})
        parts.append({"key": "unaccounted", "kwh": rounded(unaccounted)})
        for part in parts:
            kwh = part["kwh"]
            part["share_percent"] = round(kwh / total * 100.0, 1) if total > 0 else None
        reduced = {
            PART_RADIATORS: radiator_hours < coverage - 0.05,
            PART_HOT_WATER: self.hot_water and hot_water_hours < coverage - 0.05,
            "other": bool(other_hours) and min(other_hours) < coverage - 0.05,
        }
        return {
            "ready": ready,
            "coverage_hours": round(coverage, 2),
            "total": rounded(total),
            "radiators": rounded(radiators),
            "hot_water": rounded(hot_water),
            "other": rounded(other),
            "other_entities": others,
            "unaccounted": rounded(unaccounted),
            "share_percent": share,
            "average_w": average,
            "estimate_exceeds_meter": exceeds,
            "estimate_excess_kwh": rounded(known - total) if exceeds else 0.0,
            "reduced_coverage": [key for key, value in reduced.items() if value],
            "part_coverage_hours": {
                PART_RADIATORS: round(radiator_hours, 2),
                **({PART_HOT_WATER: round(hot_water_hours, 2)} if self.hot_water else {}),
                **({"other": round(min(other_hours), 2)} if other_hours else {}),
            },
            "breakdown": parts,
        }

    def to_dict(self, signature: str) -> dict[str, Any]:
        return {
            "signature": signature,
            "buckets": {
                str(hour): {
                    part: [round(row[0], 4), round(row[1], 1)] for part, row in parts.items()
                }
                for hour, parts in sorted(self.buckets.items())
            },
        }

    def restore(self, data: Any, signature: str, now: float) -> None:
        """Load saved buckets; ones saved for other entities are discarded."""
        if not isinstance(data, dict) or data.get("signature") != signature:
            return
        valid = set(self.parts)
        for key, parts in (data.get("buckets") or {}).items():
            try:
                hour = int(key)
                restored = {
                    part: [float(row[0]), float(row[1])]
                    for part, row in parts.items()
                    if part in valid
                }
            except (TypeError, ValueError, AttributeError, IndexError):
                continue
            if restored:
                self.buckets[hour] = restored
        self.prune(now)


def signature(total: str, hot_water: str, others: list[str]) -> str:
    """Identify the configured entities, so saved energy is not reused for others."""
    return slugify("|".join([total, hot_water, *others]))
