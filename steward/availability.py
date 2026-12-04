"""Are the times a reply offers still free? Checked against your live Google Calendar (every calendar that makes
you busy), on every check and again right before a reply goes out, so a reply never offers stale availability.

A reply's offered times (its schedule's slots: whole free windows per day, or a few slots) are still good when
each one, from now on, still fits inside a free stretch of your calendar. Anything booked over them since the
reply was written, or offered time that is now too close (minimum notice) or past, makes the reply stale: it is
then written again with fresh availability, and you approve the new version.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from steward.config import Config
from steward.db import loads
from steward.timeutil import fmt_range, parse_iso, to_iso, utcnow

CHECKED_KEY = "availability:checked_at"


def offered(draft: dict[str, Any]) -> list[dict[str, Any]]:
    """The times a draft's reply offers (from the schedule it was written with)."""
    sched = (loads(draft.get("analysis_json"), {}) or {}).get("schedule", {}) or {}
    return [s for s in sched.get("slots", []) or [] if s.get("start") and s.get("end")]


def mentions(draft: dict[str, Any], slots: list[dict[str, Any]]) -> bool:
    """Whether the reply text (possibly edited by you) still offers these times."""
    actions = loads(draft.get("final_actions_json"), None) or loads(draft.get("actions_json"), []) or []
    text = " ".join((a.get("payload") or {}).get("body") or (a.get("payload") or {}).get("text") or ""
                    for a in actions if a.get("type") in ("send_email", "send_linkedin", "send_whatsapp"))
    if not text:
        return False
    # A reply in another language translates the day names ("Lun 7 dic"), never the time ranges.
    return any((s.get("day") and s["day"] in text) or (s.get("hours") and s["hours"] in text)
               or (s.get("label") and s["label"] in text) for s in slots)


async def free_windows(hub: Any, cfg: Config, until: datetime) -> list[tuple[datetime, datetime]]:
    """Your free stretches from now until `until`, read live from Google Calendar."""
    res = await hub.call("calendar", "find_free_windows", {
        "window_start": to_iso(utcnow()), "window_end": to_iso(until), "min_minutes": 15})
    return [(s, e) for s, e in ((parse_iso(w["start"]), parse_iso(w["end"])) for w in res.get("windows", []))
            if s and e]


def no_longer_free(slots: list[dict[str, Any]], windows: list[tuple[datetime, datetime]]) -> list[dict[str, Any]]:
    """The offered times that no longer fit inside a free stretch (booked over, too close, or past)."""
    bad = []
    for s in slots:
        start, end = parse_iso(s["start"]), parse_iso(s["end"])
        if start is None or end is None:
            continue
        if not any(ws <= start and end <= we for ws, we in windows):
            bad.append(s)
    return bad


def horizon(slots: list[dict[str, Any]]) -> datetime:
    ends = [e for e in (parse_iso(s.get("end")) for s in slots) if e]
    return max(ends, default=utcnow()) + timedelta(hours=1)


def stale_reason(cfg: Config, bad: list[dict[str, Any]]) -> str:
    if not bad:
        return ""
    now = utcnow()
    labels = [s.get("label") or fmt_range(s["start"], s["end"], cfg.profile.timezone) for s in bad[:2]]
    more = f" and {len(bad) - 2} more" if len(bad) > 2 else ""
    if all((parse_iso(s["start"]) or now) <= now + timedelta(hours=cfg.scheduling.min_notice_hours) for s in bad):
        return f"Some of the times this reply offers are now too close or past ({'; '.join(labels)}{more})."
    return (f"Your Google Calendar changed since this reply was written: {'; '.join(labels)}{more} "
            "is no longer free.")


async def recheck(hub: Any, cfg: Config, draft: dict[str, Any]) -> str:
    """Right before a reply is sent: "" when every time it offers is still free, else why it is stale."""
    slots = offered(draft)
    if not slots or not hub.enabled("calendar") or not mentions(draft, slots):
        return ""
    return stale_reason(cfg, no_longer_free(slots, await free_windows(hub, cfg, horizon(slots))))
