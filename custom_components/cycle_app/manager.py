"""State manager: owns period/intercourse data and persists it."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import engine
from .const import (
    DEFAULT_LUTEAL_LENGTH,
    LEGACY_INTERCOURSE_FILE,
    LEGACY_PERIOD_FILE,
    MAX_PERIOD_DATES,
    NOT_SELECTED,
    PERIOD_DAYS,
    SELECTS,
    STORAGE_KEY,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)


def _read_legacy(path: str) -> list[dict[str, Any]]:
    """Read NDJSON/JSON legacy files; returns a list of parsed objects."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return []
    out: list[dict[str, Any]] = []
    for line in (l.strip() for l in raw.splitlines()):
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    if not out:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            pass
    return out


def _legacy_periods(objs: list[dict[str, Any]]) -> list[date]:
    found: list[date] = []
    for obj in objs:
        for part in str(obj.get("content", "")).split(","):
            parsed = engine.parse_date(part)
            if parsed:
                found.append(parsed)
    return found


def _legacy_intercourse(objs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for obj in objs:
        if "timestamp" in obj:
            records.append(obj)
        elif obj.get("content"):
            try:
                inner = json.loads(obj["content"])
            except (TypeError, ValueError):
                inner = None
            if isinstance(inner, dict) and "timestamp" in inner:
                records.append(inner)
    return records


class CycleManager:
    """Holds all Cycle App state."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._listeners: list[Callable[[], None]] = []
        self.periods: list[date] = []
        self.luteal: int = DEFAULT_LUTEAL_LENGTH
        self.intercourse: list[dict[str, Any]] = []
        # Solo sessions: [{"timestamp": ISO}]; kept apart so they never count as intercourse or earn points.
        self.solo: list[dict[str, Any]] = []
        # Point history: [{"kind": "bamboo"|"viking", "date": "YYYY-MM-DD"}], one entry = 1 point.
        self.point_log: list[dict[str, str]] = []
        self.selections: dict[str, str] = {key: NOT_SELECTED for key in SELECTS}
        # Optional moment of the next logged intercourse (None = now)
        self.log_time: datetime | None = None
        self.stats: engine.CycleStats = engine.compute(
            [], self.luteal, dt_util.now().date()
        )

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if data is None:
            await self._async_migrate_legacy()
        else:
            self.periods = sorted(
                {d for d in map(engine.parse_date, data.get("periods", [])) if d}
            )
            self.luteal = int(data.get("luteal", DEFAULT_LUTEAL_LENGTH))
            self.intercourse = list(data.get("intercourse", []))
            self.solo = list(data.get("solo", []))
            if "points" in data:
                self.point_log = list(data["points"])
            else:
                self._backfill_viking()
        self._recompute()

    async def _async_migrate_legacy(self) -> None:
        """Import data from the old YAML-package file persistence."""
        period_objs = await self.hass.async_add_executor_job(
            _read_legacy, self.hass.config.path(LEGACY_PERIOD_FILE)
        )
        inter_objs = await self.hass.async_add_executor_job(
            _read_legacy, self.hass.config.path(LEGACY_INTERCOURSE_FILE)
        )
        self.periods = sorted(set(_legacy_periods(period_objs)))[-MAX_PERIOD_DATES:]
        self.intercourse = _legacy_intercourse(inter_objs)
        self._backfill_viking()
        if self.periods or self.intercourse:
            _LOGGER.info(
                "Imported %d period dates and %d intercourse records from legacy files",
                len(self.periods),
                len(self.intercourse),
            )
        await self._async_save()

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "periods": [d.isoformat() for d in self.periods],
                "luteal": self.luteal,
                "intercourse": self.intercourse,
                "solo": self.solo,
                "points": self.point_log,
            }
        )

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def async_refresh(self) -> None:
        """Recompute (e.g. at midnight) and notify entities."""
        self._recompute()
        for listener in list(self._listeners):
            listener()

    def _recompute(self) -> None:
        today = dt_util.now().date()
        self.stats = engine.compute(self.periods, self.luteal, today)
        if self._award_bamboo(today) | self._award_rabbit():
            self.hass.async_create_task(self._async_save())

    def _intercourse_dates(self) -> list[date]:
        days = {engine.parse_date(str(r.get("timestamp", ""))[:10]) for r in self.intercourse}
        return sorted(d for d in days if d)

    def _add_point(self, kind: str, day: date) -> bool:
        entry = {"kind": kind, "date": day.isoformat()}
        if kind == "bamboo" and entry in self.point_log:
            return False
        self.point_log.append(entry)
        return True

    def _award_bamboo(self, today: date) -> bool:
        """1 point per full 5 days without intercourse; points are never removed."""
        days = self._intercourse_dates()
        changed = False
        for i, start in enumerate(days):
            end = days[i + 1] if i + 1 < len(days) else None
            k = 1
            while True:
                day = start + timedelta(days=5 * k)
                if (end is not None and day >= end) or (end is None and day > today):
                    break
                changed |= self._add_point("bamboo", day)
                k += 1
        return changed

    def _award_rabbit(self) -> bool:
        """1 point per group of 3 intercourses within 7 days (groups never overlap)."""
        days = sorted(
            d
            for d in (
                engine.parse_date(str(r.get("timestamp", ""))[:10])
                for r in self.intercourse
            )
            if d
        )
        expected: list[str] = []
        i = 0
        while i + 2 < len(days):
            if (days[i + 2] - days[i]).days <= 6:
                expected.append(days[i + 2].isoformat())
                i += 3
            else:
                i += 1
        have = [p["date"] for p in self.point_log if p.get("kind") == "rabbit"]
        changed = False
        for d in set(expected):
            for _ in range(expected.count(d) - have.count(d)):
                self.point_log.append({"kind": "rabbit", "date": d})
                changed = True
        return changed

    def _backfill_viking(self) -> None:
        for r in self.intercourse:
            day = engine.parse_date(str(r.get("timestamp", ""))[:10])
            try:
                in_period = int(r.get("cycle_day", 99)) <= PERIOD_DAYS
            except (TypeError, ValueError):
                in_period = False
            if day and in_period:
                self._add_point("viking", day)

    def points_of(self, kind: str) -> list[str]:
        return sorted(p["date"] for p in self.point_log if p.get("kind") == kind)

    def _events(self) -> list[tuple[datetime, bool, dict[str, Any]]]:
        """Every ejaculation moment (intercourse and solo) as (time, is_solo, record), oldest first."""
        events: list[tuple[datetime, bool, dict[str, Any]]] = []
        for solo, rows in ((False, self.intercourse), (True, self.solo)):
            for r in rows:
                try:
                    ts = datetime.strptime(str(r["timestamp"])[:19], "%Y-%m-%dT%H:%M:%S")
                except (ValueError, KeyError):
                    continue
                events.append((ts, solo, r))
        events.sort(key=lambda e: e[0])
        return events

    def volume_entries(self, mode: str) -> list[dict[str, Any]]:
        """Estimated ml per event as [{"date", "ml"}]; mode is "creampie" (intercourse only), "all" (intercourse + solo) or "solo".

        Rest time always counts from the previous event of any kind.
        """
        ov_day = max(1, self.stats.preferred_length - self.luteal)
        out: list[dict[str, Any]] = []
        prev: datetime | None = None
        for ts, solo, r in self._events():
            hours = None if prev is None else (ts - prev).total_seconds() / 3600
            prev = ts
            if solo:
                if mode == "creampie":
                    continue
                day = ts.date()
                past = [d for d in self.periods if d <= day]
                cd = engine.compute(past, self.luteal, day).cycle_day if past else 0
            else:
                if mode in ("solo", "creampie") and (
                    mode == "solo" or r.get("intercourse_creampie") not in ("Yes", "Partially")
                ):
                    continue
                try:
                    cd = int(r.get("cycle_day", 0))
                except (TypeError, ValueError):
                    cd = 0
            out.append({"date": ts.date().isoformat(), "ml": engine.ejaculate_ml(hours, cd, ov_day)})
        return out

    def vasect_timestamps(self) -> list[str]:
        """Moments of every F2M, Together and MSolo log, oldest first."""
        out = [
            ts.strftime("%Y-%m-%dT%H:%M:%S")
            for ts, solo, r in self._events()
            if solo or r.get("intercourse_type") in ("F2M", "Together")
        ]
        return out

    def hours_since_last_event(self) -> float | None:
        events = self._events()
        if not events:
            return None
        now = dt_util.now().replace(tzinfo=None)
        return max(0.0, (now - events[-1][0]).total_seconds() / 3600)

    def next_load_ml(self) -> float:
        """Probable size of the next load, based on rest time and the current cycle day."""
        ov_day = max(1, self.stats.preferred_length - self.luteal)
        return engine.ejaculate_ml(self.hours_since_last_event(), self.stats.cycle_day, ov_day)

    @property
    def points(self) -> list[dict[str, int]]:
        return engine.intercourse_points(self.intercourse)

    async def _async_changed(self) -> None:
        await self._async_save()
        self.async_refresh()

    # Period history
    async def async_set_periods(self, dates: list[date]) -> None:
        self.periods = sorted(set(dates))[-MAX_PERIOD_DATES:]
        await self._async_changed()

    async def async_add_period(self, day: date | None = None) -> None:
        await self.async_set_periods(
            self.periods + [day or dt_util.now().date()]
        )

    async def async_remove_period(self, day: date) -> None:
        await self.async_set_periods([d for d in self.periods if d != day])

    async def async_set_luteal(self, value: int) -> None:
        self.luteal = int(value)
        await self._async_changed()

    # Intercourse logging
    @callback
    def async_select(self, key: str, option: str) -> None:
        self.selections[key] = option
        self.async_refresh()

    async def async_log_intercourse(self) -> None:
        sel = self.selections
        when = dt_util.as_local(self.log_time) if self.log_time else dt_util.now()
        when_day = when.date()
        past = [d for d in self.periods if d <= when_day]
        cycle_day = engine.compute(past, self.luteal, when_day).cycle_day if past else 0
        kind = sel["intercourse_type"]
        if kind == "MSolo":
            self.solo.append({"timestamp": when.strftime("%Y-%m-%dT%H:%M:%S")})
            self.solo.sort(key=lambda r: str(r.get("timestamp", "")))
            self.selections = {key: NOT_SELECTED for key in SELECTS}
            self.log_time = None
            await self._async_changed()
            return
        raw = sel["intercourse_raw"]
        needs_creampie = raw in ("Yes", "Partially")
        needs_ending = kind == "F2M" and sel["intercourse_subtype1"] == "Blowjob"
        self.intercourse.append(
            {
                "timestamp": when.strftime("%Y-%m-%dT%H:%M:%S"),
                "cycle_day": cycle_day,
                "intercourse_type": kind,
                "intercourse_subtype1": (
                    "" if kind == "Together" else sel["intercourse_subtype1"]
                ),
                "intercourse_subtype2": sel["intercourse_subtype2"],
                "intercourse_raw": raw,
                "intercourse_ending": (
                    sel["intercourse_ending"] if needs_ending else ""
                ),
                "intercourse_creampie": (
                    sel["intercourse_creampie"] if needs_creampie else ""
                ),
            }
        )
        self.intercourse.sort(key=lambda r: str(r.get("timestamp", "")))
        if past and 0 < cycle_day <= PERIOD_DAYS:
            self._add_point("viking", when_day)
        self.selections = {key: NOT_SELECTED for key in SELECTS}
        self.log_time = None
        await self._async_changed()

    @callback
    def async_set_log_time(self, value: datetime | None) -> None:
        self.log_time = value
        self.async_refresh()

    async def async_remove_last_intercourse(self) -> None:
        """Remove only the most recent logged entry (and its Viking point)."""
        last_inter = str(self.intercourse[-1].get("timestamp", "")) if self.intercourse else ""
        last_solo = str(self.solo[-1].get("timestamp", "")) if self.solo else ""
        if not last_inter and not last_solo:
            return
        if last_solo > last_inter:
            self.solo.pop()
            await self._async_changed()
            return
        last = self.intercourse.pop()
        day = str(last.get("timestamp", ""))[:10]
        try:
            was_period = int(last.get("cycle_day", 99)) <= PERIOD_DAYS
        except (TypeError, ValueError):
            was_period = False
        if was_period:
            for i in range(len(self.point_log) - 1, -1, -1):
                p = self.point_log[i]
                if p.get("kind") == "viking" and p.get("date") == day:
                    del self.point_log[i]
                    break
        await self._async_changed()

    async def async_clear_intercourse(self) -> None:
        self.intercourse = []
        await self._async_changed()

    @property
    def last_intercourse_text(self) -> str:
        if not self.intercourse:
            return ""
        last = self.intercourse[-1]
        return f"{last.get('timestamp', '')}|{last.get('cycle_day', 0)}"
