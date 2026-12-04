"""Scheduling subagent: checks proposed times against the calendar MCP server and proposes slots.

Time comes from your calendar: checked here, and checked again by the executor
right before anything is booked.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime, time, timedelta
from typing import Any

from steward.agents.base import AgentContext
from steward.mcp_hub import MCPToolError
from steward.timeutil import fmt_range, parse_iso, to_iso, tz, utcnow

SCHEDULING_CATEGORIES = {"availability_request", "interview_request"}
FREE_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
             "me.com", "proton.me", "protonmail.com", "aol.com"}


def unreadable(exc: Exception) -> dict[str, Any]:
    """The schedule when the calendar cannot be read (its sign-in expired, say): the reply is written without times."""
    return {"kind": "unknown", "checks": [], "slots": [], "booking": None, "rsvp": None, "calendar_error": str(exc)[:300],
            "notes": ["Your calendar could not be read, so no times were checked or offered. Reconnect Google "
                      "Calendar, then try again."]}


def label(ctx: AgentContext, start: str, end: str) -> str:
    return fmt_range(start, end, ctx.cfg.profile.timezone)


def meeting_title(ctx: AgentContext, cls: dict[str, Any], event: dict[str, Any]) -> str:
    return ctx.cfg.scheduling.meeting_title.format(
        company=cls.get("company") or "Recruiter",
        role=cls.get("role") or "intro call",
        recruiter=cls.get("recruiter_name") or event.get("sender_name") or "recruiter",
    )


async def slots_between(ctx: AgentContext, start, end, duration: int) -> list[dict[str, str]]:
    res = await ctx.hub.call("calendar", "find_free_slots", {
        "window_start": to_iso(start), "window_end": to_iso(end), "duration_minutes": duration,
        "max_slots": ctx.cfg.scheduling.max_slots,
    })
    return [{**s, "label": label(ctx, s["start"], s["end"])} for s in res.get("slots", [])]


def plain(text: str) -> str:
    """Lowercase letters and digits only, accents dropped: "Acme Labs" and "Acmelabs" read the same."""
    return "".join(ch for ch in unicodedata.normalize("NFKD", text or "").lower() if ch.isalnum())


def conversation_keys(ctx: AgentContext, event: dict[str, Any], cls: dict[str, Any]) -> set[str]:
    """What names the company this conversation is with: its name, the recruiter's address, their company domain."""
    opp = ctx.db.query_one("SELECT o.company, o.recruiter_email FROM opportunities o JOIN events e "
                           "ON e.opportunity_id = o.id WHERE e.id = ?", (event.get("id"),)) or {}
    emails = {a.lower() for a in (event.get("sender_address", ""), opp.get("recruiter_email") or "") if "@" in a}
    domains = {a.split("@", 1)[1] for a in emails} - FREE_MAIL
    keys = {plain(k) for k in (cls.get("company"), opp.get("company"), *emails, *domains) if k}
    return {k for k in keys if len(k) >= 3}


async def own_meetings(ctx: AgentContext, event: dict[str, Any], cls: dict[str, Any], start: str, end: str,
                       conflicts: list[dict[str, Any]]) -> set[str]:
    """The conflicts that are this company's own meeting (the one they booked or just moved there), not a clash."""
    keys = conversation_keys(ctx, event, cls) if conflicts else set()
    if not keys:
        return set()
    ids = {c.get("id") for c in conflicts}
    res = await ctx.hub.call("calendar", "list_events", {"start": start, "end": end})
    mine = set()
    for e in res.get("events", []):
        people = [e.get("organizer") or {}, *e.get("attendees", [])]
        text = plain(" ".join([e.get("title", ""), *(f"{p.get('name', '')} {p.get('email', '')}" for p in people)]))
        if e.get("id") in ids and any(k in text for k in keys):
            mine.add(e["id"])
    return mine


def replies_by_email(event: dict[str, Any]) -> bool:
    raw = event.get("raw") or {}
    return ((raw.get("reply_via") or {}).get("channel") or raw.get("channel") or event.get("source")) == "email"


def availability_end(ctx: AgentContext, now: datetime) -> datetime:
    """The end of the last of your next N working days (scheduling.availability_business_days). The first day that
    can still be offered (after the minimum notice) counts as day one when it is a working day."""
    sch, zone = ctx.cfg.scheduling, tz(ctx.cfg.profile.timezone)
    day = (now + timedelta(hours=sch.min_notice_hours)).astimezone(zone).date()
    counted = 1 if day.weekday() in sch.working_days else 0
    while counted < max(1, sch.availability_business_days):
        day += timedelta(days=1)
        counted += day.weekday() in sch.working_days
    return datetime.combine(day, time(23, 59), tzinfo=zone)


def _clock(d: datetime) -> str:
    return d.strftime("%I:%M %p").lstrip("0")


async def offer(ctx: AgentContext, event: dict[str, Any], start, end, duration: int) -> list[dict[str, str]]:
    """The times a reply offers, on every channel: your free hours for each of your next N working days
    (scheduling.availability_business_days), so the recruiter can pick any day."""
    now, zone = utcnow(), tz(ctx.cfg.profile.timezone)
    res = await ctx.hub.call("calendar", "find_free_windows", {
        "window_start": to_iso(now), "window_end": to_iso(availability_end(ctx, now)), "min_minutes": duration})
    out = []
    for w in res.get("windows", []):
        s, e = parse_iso(w["start"]).astimezone(zone), parse_iso(w["end"]).astimezone(zone)
        out.append({**w, "label": label(ctx, w["start"], w["end"]), "daily": True,
                    "day": f"{s.strftime('%a %b')} {s.day}", "hours": f"{_clock(s)} - {_clock(e)}",
                    "zone": s.strftime("%Z")})
    return out


async def plan(ctx: AgentContext, event: dict[str, Any], cls: dict[str, Any]) -> dict[str, Any]:
    try:
        return await _plan(ctx, event, cls)
    except MCPToolError as exc:
        return unreadable(exc)


async def _plan(ctx: AgentContext, event: dict[str, Any], cls: dict[str, Any]) -> dict[str, Any]:
    sch = ctx.cfg.scheduling
    now = utcnow()
    cats = set(cls.get("categories", []))
    result: dict[str, Any] = {"kind": "none", "checks": [], "slots": [], "booking": None, "rsvp": None, "notes": []}
    if not ctx.hub.enabled("calendar"):
        if cats & SCHEDULING_CATEGORIES:
            result["notes"].append("Calendar integration is disabled; cannot check availability.")
            result["kind"] = "unknown"
        return result

    raw = event.get("raw", {})
    # 0) A job meeting changed: check the new time, or offer new times if it was dropped.
    if raw.get("kind") == "meeting_change":
        if raw.get("change") == "rescheduled":
            check = await ctx.hub.call("calendar", "check_availability", {
                "start": raw["start"], "end": raw["end"], "buffer_minutes": 0})
            others = [c for c in check.get("conflicts", []) if c.get("id") != raw.get("id")]
            mine = await own_meetings(ctx, event, cls, raw["start"], raw["end"], others)
            others = [c for c in others if c.get("id") not in mine]
            result["checks"].append({"start": raw["start"], "end": raw["end"], "free": not others,
                                     "label": label(ctx, raw["start"], raw["end"]), "conflicts": others,
                                     "problems": check.get("problems", [])})
            if others:
                result["kind"] = "invite_conflict"
                s = parse_iso(raw["start"]) or now
                result["slots"] = await offer(ctx, event, max(now, s - timedelta(days=1)),
                                               s + timedelta(days=sch.lookahead_days), sch.default_duration_minutes)
        else:
            result["kind"] = "propose_slots"
            result["slots"] = await offer(ctx, event, now, now + timedelta(days=sch.lookahead_days),
                                           sch.default_duration_minutes)
        return result

    # 1) Calendar invitation sent by someone else.
    if event["source"] == "calendar":
        start, end = raw.get("start"), raw.get("end")
        check = await ctx.hub.call("calendar", "check_availability", {
            "start": start, "end": end, "buffer_minutes": 0})
        others = [c for c in check.get("conflicts", []) if c.get("id") != raw.get("id")]
        mine = await own_meetings(ctx, event, cls, start, end, others)
        others = [c for c in others if c.get("id") not in mine]
        result["checks"].append({"start": start, "end": end, "label": label(ctx, start, end),
                                 "free": not others, "conflicts": others, "problems": check.get("problems", [])})
        if not others:
            result["kind"] = "invite_accept"
            result["rsvp"] = {"event_id": raw.get("id"), "response": "accepted"}
            result["accepted_label"] = label(ctx, start, end)
        else:
            result["kind"] = "invite_conflict"
            s = parse_iso(start) or now
            result["slots"] = await offer(ctx, event, max(now, s - timedelta(days=1)), s + timedelta(days=sch.lookahead_days),
                                           int(((parse_iso(end) or s) - s).total_seconds() // 60) or 30)
        return result

    # 2) The recruiter proposed concrete times.
    proposed = cls.get("proposed_times") or []
    if proposed:
        accepted = None
        for t in proposed:
            check = await ctx.hub.call("calendar", "check_availability", {
                "start": t["start"], "end": t["end"], "buffer_minutes": sch.buffer_minutes})
            if await own_meetings(ctx, event, cls, t["start"], t["end"], check.get("conflicts", [])):
                # Their meeting is already there (they booked or moved it): nothing to check, book, or decline.
                result["kind"] = "invite_added"
                result["accepted_label"] = label(ctx, t["start"], t["end"])
                result["checks"] = [{**t, "label": result["accepted_label"], "free": True, "conflicts": [],
                                     "problems": [], "ok": True, "already_booked": True}]
                return result
            s = parse_iso(t["start"])
            problems = list(check.get("problems", []))
            if s and s < now + timedelta(hours=sch.min_notice_hours):
                problems.append("too short notice")
            ok = check.get("free") and not problems
            result["checks"].append({**t, "label": label(ctx, t["start"], t["end"]), "free": bool(check.get("free")),
                                     "conflicts": check.get("conflicts", []), "problems": problems, "ok": ok})
            if ok and accepted is None:
                accepted = t
        if accepted:
            result["kind"] = "accept_proposed"
            result["accepted_label"] = label(ctx, accepted["start"], accepted["end"])
            if sch.book_on_accept and event.get("sender_address"):
                result["booking"] = {
                    "title": meeting_title(ctx, cls, event),
                    "start": accepted["start"], "end": accepted["end"],
                    "attendees": [event["sender_address"]],
                    "description": f"Scheduled by Job Sourcer. {cls.get('summary', '')}".strip(),
                    "add_video_link": sch.add_video_link and not cls.get("meeting_link"),
                    "location": cls.get("meeting_link", ""),
                }
        else:
            first = min(parse_iso(t["start"]) for t in proposed)
            duration = int(((parse_iso(proposed[0]["end"]) or first) - first).total_seconds() // 60) or \
                sch.default_duration_minutes
            window_start = max(now, first - timedelta(days=1))
            result["kind"] = "conflict_counter"
            result["slots"] = await offer(ctx, event, window_start, window_start + timedelta(days=sch.lookahead_days),
                                           duration)
        return result

    # 3) The recruiter asked for availability (or called and you missed it: offer times to talk).
    if cats & (SCHEDULING_CATEGORIES | {"call_notification"}) or \
            any(q["type"] == "availability" for q in cls.get("questions", [])):
        result["kind"] = "propose_slots"
        result["slots"] = await offer(ctx, event, now, now + timedelta(days=sch.lookahead_days), sch.default_duration_minutes)
        if not result["slots"]:
            result["notes"].append("No free slots found in the lookahead window.")
    return result
