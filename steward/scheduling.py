"""Scheduling brain: working hours, buffers, notice, avoid-windows, slot finding."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

from steward.timeutil import parse_iso, tz

DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
PREFERRED_TIMES = [time(10, 0), time(14, 0), time(11, 0), time(15, 30), time(9, 30)]


def parse_hhmm(text: str) -> time:
    h, m = text.strip().split(":")
    return time(int(h), int(m))


def parse_avoid(spec: str) -> tuple[int | None, time, time] | None:
    """'Fri 15:00-18:00' or '12:00-13:00' (every day)."""
    parts = spec.strip().split()
    try:
        if len(parts) == 2:
            day = DAY_NAMES.index(parts[0][:3].lower())
            rng = parts[1]
        else:
            day, rng = None, parts[0]
        a, b = rng.split("-")
        return day, parse_hhmm(a), parse_hhmm(b)
    except (ValueError, IndexError):
        return None


def _overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def conflicts(busy: list[dict[str, Any]], start: datetime, end: datetime, buffer_minutes: int = 0) -> list[dict[str, Any]]:
    pad = timedelta(minutes=buffer_minutes)
    out = []
    for b in busy:
        bs, be = parse_iso(b["start"]), parse_iso(b["end"])
        if bs is None or be is None:
            continue
        if _overlaps(start - pad, end + pad, bs, be):
            out.append(b)
    return out


def within_working_hours(start: datetime, end: datetime, tz_name: str, working_days: list[int],
                         work_start: str, work_end: str) -> bool:
    zone = tz(tz_name)
    ls, le = start.astimezone(zone), end.astimezone(zone)
    if ls.weekday() not in working_days or ls.date() != le.date():
        return False
    return parse_hhmm(work_start) <= ls.time() and le.time() <= parse_hhmm(work_end)


def in_avoid_window(start: datetime, end: datetime, tz_name: str, avoid: list[str]) -> bool:
    zone = tz(tz_name)
    ls, le = start.astimezone(zone), end.astimezone(zone)
    for spec in avoid:
        parsed = parse_avoid(spec)
        if not parsed:
            continue
        day, a, b = parsed
        if day is not None and ls.weekday() != day:
            continue
        win_s = ls.replace(hour=a.hour, minute=a.minute, second=0, microsecond=0)
        win_e = ls.replace(hour=b.hour, minute=b.minute, second=0, microsecond=0)
        if _overlaps(ls, le, win_s, win_e):
            return True
    return False


def evaluate_slot(busy: list[dict[str, Any]], start: datetime, end: datetime, *, tz_name: str,
                  working_days: list[int], work_start: str, work_end: str, buffer_minutes: int,
                  min_notice_hours: int, avoid: list[str], now: datetime) -> dict[str, Any]:
    problems = []
    hits = conflicts(busy, start, end, buffer_minutes)
    if hits:
        problems.append("calendar conflict")
    if not within_working_hours(start, end, tz_name, working_days, work_start, work_end):
        problems.append("outside working hours")
    if in_avoid_window(start, end, tz_name, avoid):
        problems.append("inside a blocked window")
    if start < now + timedelta(hours=min_notice_hours):
        problems.append("too short notice")
    if start < now:
        problems = ["in the past"]
    return {"ok": not problems, "problems": problems, "conflicts": hits}


def find_slots(busy: list[dict[str, Any]], window_start: datetime, window_end: datetime, *, duration_minutes: int,
               tz_name: str, working_days: list[int], work_start: str, work_end: str, buffer_minutes: int,
               min_notice_hours: int, avoid: list[str], max_slots: int, now: datetime,
               step_minutes: int = 30, spread_days: bool = True) -> list[dict[str, str]]:
    zone = tz(tz_name)
    duration = timedelta(minutes=duration_minutes)
    earliest = max(window_start, now + timedelta(hours=min_notice_hours))
    day = earliest.astimezone(zone).date()
    last_day = window_end.astimezone(zone).date()
    ws, we = parse_hhmm(work_start), parse_hhmm(work_end)
    per_day: list[list[datetime]] = []
    while day <= last_day:
        if day.weekday() in working_days:
            cursor = datetime.combine(day, ws, tzinfo=zone)
            end_of_day = datetime.combine(day, we, tzinfo=zone)
            free: list[datetime] = []
            while cursor + duration <= end_of_day:
                if cursor >= earliest and cursor + duration <= window_end:
                    check = evaluate_slot(busy, cursor, cursor + duration, tz_name=tz_name, working_days=working_days,
                                          work_start=work_start, work_end=work_end, buffer_minutes=buffer_minutes,
                                          min_notice_hours=min_notice_hours, avoid=avoid, now=now)
                    if check["ok"]:
                        free.append(cursor)
                cursor += timedelta(minutes=step_minutes)
            if free:
                per_day.append(free)
        day += timedelta(days=1)

    chosen: list[datetime] = []
    if spread_days:
        for i, free in enumerate(per_day):
            if len(chosen) >= max_slots:
                break
            pref = PREFERRED_TIMES[i % len(PREFERRED_TIMES)]
            pick = next((f for f in free if f.time() >= pref), free[0])
            chosen.append(pick)
    for free in per_day:
        for f in free:
            if len(chosen) >= max_slots:
                break
            if f not in chosen and all(abs((f - c).total_seconds()) >= 3600 for c in chosen):
                chosen.append(f)
    chosen.sort()
    return [{"start": c.isoformat(), "end": (c + duration).isoformat()} for c in chosen[:max_slots]]


def free_windows(busy: list[dict[str, Any]], window_start: datetime, window_end: datetime, *, min_minutes: int,
                 tz_name: str, working_days: list[int], work_start: str, work_end: str, buffer_minutes: int,
                 min_notice_hours: int, avoid: list[str], now: datetime) -> list[dict[str, str]]:
    """Every free stretch inside working hours, day by day: busy time (with its buffer) and blocked windows cut out.

    Stretches shorter than min_minutes are left out; starts are rounded up to the half hour."""
    zone = tz(tz_name)
    earliest = max(window_start, now + timedelta(hours=min_notice_hours))
    pad = timedelta(minutes=buffer_minutes)
    taken = [(bs - pad, be + pad) for bs, be in ((parse_iso(b["start"]), parse_iso(b["end"])) for b in busy)
             if bs is not None and be is not None]
    ws, we = parse_hhmm(work_start), parse_hhmm(work_end)
    out: list[dict[str, str]] = []
    day = earliest.astimezone(zone).date()
    while day <= window_end.astimezone(zone).date():
        if day.weekday() in working_days:
            blocks = list(taken)
            for spec in avoid:
                parsed = parse_avoid(spec)
                if parsed and parsed[0] in (None, day.weekday()):
                    blocks.append((datetime.combine(day, parsed[1], tzinfo=zone), datetime.combine(day, parsed[2], tzinfo=zone)))
            start = max(datetime.combine(day, ws, tzinfo=zone), earliest.astimezone(zone))
            if start.minute % 30 or start.second or start.microsecond:
                start = start.replace(minute=start.minute // 30 * 30, second=0, microsecond=0) + timedelta(minutes=30)
            end_of_day = datetime.combine(day, we, tzinfo=zone)  # whole days, up to the last one
            for bs, be in sorted(b for b in blocks if b[1] > start and b[0] < end_of_day):
                if bs > start and bs - start >= timedelta(minutes=min_minutes):
                    out.append({"start": start.isoformat(), "end": bs.isoformat()})
                start = max(start, be)
            if end_of_day - start >= timedelta(minutes=min_minutes):
                out.append({"start": start.isoformat(), "end": end_of_day.isoformat()})
        day += timedelta(days=1)
    return out


# -- the Availability calendar (time only, every block titled "Busy") -----------------------------------------------
def merge_busy(blocks: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Busy time from every calendar as one list: overlapping or touching blocks become one."""
    out: list[tuple[datetime, datetime]] = []
    for s, e in sorted((s, e) for s, e in blocks if e > s):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def availability_plan(wanted: list[tuple[datetime, datetime]], existing: list[dict[str, Any]]
                      ) -> tuple[list[tuple[datetime, datetime]], list[str]]:
    """What turns the Availability calendar into `wanted`: (blocks to add, event ids to delete). An existing block
    that matches a wanted one exactly is kept; a duplicate of it is deleted."""
    want = {(s, e) for s, e in wanted}
    seen: set[tuple[datetime, datetime]] = set()
    delete: list[str] = []
    for ev in existing:
        key = (parse_iso(ev["start"]), parse_iso(ev["end"]))
        if key in want and key not in seen:
            seen.add(key)
        else:
            delete.append(ev["id"])
    return sorted(want - seen), delete
