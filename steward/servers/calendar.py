"""Calendar MCP server: availability, conflict detection, slot finding, booking, RSVP.

Backends: Google Calendar (free API, OAuth on your own Google Cloud project)
or a local sandbox calendar. Availability checks and writes are separate calls,
so the executor re-checks availability immediately before every booking.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any

from steward.scheduling import availability_plan, conflicts, evaluate_slot, find_slots, free_windows, event_blocks
from steward.servers.common import READ_ONLY_REMOTE, WRITE, JsonStore, guarded, make_server, server_config
from steward.timeutil import parse_iso, to_iso, tz, utcnow

cfg = server_config()
cal_cfg = cfg.calendar
mcp = make_server(
    "steward-calendar",
    "Check availability, detect conflicts, find free slots, and (executor only) book meetings or RSVP.",
)
SCOPES = ["https://www.googleapis.com/auth/calendar"]


class SandboxCalendar:
    def __init__(self) -> None:
        self.store = JsonStore(cfg.sandbox_path / "calendar.json", {"events": []})

    def list(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        out = []
        for e in self.store.load()["events"]:
            s, f = parse_iso(e["start"]), parse_iso(e["end"])
            if s and f and s < end and start < f and e.get("status", "confirmed") != "cancelled":
                out.append(e)
        return sorted(out, key=lambda e: e["start"])

    def busy(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        return [
            {"id": e["id"], "title": e.get("title", ""), "start": e["start"], "end": e["end"]}
            for e in self.list(start, end)
            if not e.get("transparent") and e.get("my_response") != "declined"
        ]

    def create(self, body: dict[str, Any]) -> dict[str, Any]:
        data = self.store.load()
        event_id = f"stw-{uuid.uuid4().hex[:10]}"
        link = f"https://meet.example.com/{event_id}" if body.get("add_video_link") else ""
        event = {
            "id": event_id,
            "title": body["title"],
            "start": body["start"],
            "end": body["end"],
            "description": body.get("description", ""),
            "location": body.get("location", ""),
            "meeting_link": link,
            "attendees": [{"email": a, "name": "", "response": "needsAction"} for a in body.get("attendees", [])],
            "organizer": {"email": cfg.profile.email or "me@example.com", "name": cfg.profile.name},
            "my_response": "accepted",
            "created_by_steward": True,
        }
        data["events"].append(event)
        self.store.save(data)
        return {"id": event_id, "meeting_link": link, "html_link": ""}

    def sync_external(self, item: dict[str, Any]) -> dict[str, Any]:
        data = self.store.load()
        found = next((e for e in data["events"] if e.get("source_key") == item["source_key"]), None)
        fields = {k: item[k] for k in ("title", "start", "end", "all_day", "description")}
        fields["transparent"] = item["all_day"]
        if found is None:
            event = {"id": f"stw-{uuid.uuid4().hex[:10]}", "source_key": item["source_key"], "location": "",
                     "meeting_link": "", "attendees": [], "my_response": "accepted",
                     "organizer": {"email": cfg.profile.email or "me@example.com", "name": cfg.profile.name},
                     **fields}
            data["events"].append(event)
            self.store.save(data)
            return {"status": "added", "id": event["id"]}
        if found.get("status") == "cancelled":
            return {"status": "deleted_by_you", "id": found["id"]}
        if all(found.get(k) == v for k, v in fields.items()):
            return {"status": "unchanged", "id": found["id"]}
        changed = sorted(k for k, v in fields.items() if found.get(k) != v)
        found.update(fields)
        self.store.save(data)
        return {"status": "updated", "id": found["id"], "changed": changed}

    def rsvp(self, event_id: str, response: str) -> dict[str, Any]:
        data = self.store.load()
        for e in data["events"]:
            if e["id"] == event_id:
                e["my_response"] = response
                self.store.save(data)
                return {"status": "ok", "event_id": event_id, "response": response}
        raise ValueError(f"No event {event_id}")

    def by_uid(self, uid: str) -> list[dict[str, Any]]:
        return [e for e in self.store.load()["events"] if uid and e.get("ical_uid") == uid
                and e.get("status", "confirmed") != "cancelled"]

    def add_copy(self, body: dict[str, Any]) -> dict[str, Any]:
        data = self.store.load()
        event = {"id": f"inv-{uuid.uuid4().hex[:10]}", "ical_uid": body["uid"], "title": body["title"],
                 "start": body["start"], "end": body["end"], "description": body.get("description", ""),
                 "location": body.get("location", ""), "meeting_link": "", "attendees": [],
                 "organizer": {"email": body.get("organizer_email", ""), "name": body.get("organizer_name", "")},
                 "my_response": "accepted", "created_by_steward": True}
        data["events"].append(event)
        self.store.save(data)
        return {"id": event["id"]}

    def get(self, event_id: str) -> dict[str, Any] | None:
        return next((e for e in self.store.load()["events"] if e["id"] == event_id
                     and e.get("status", "confirmed") != "cancelled"), None)

    def remove_copy(self, event_id: str) -> None:
        data = self.store.load()
        data["events"] = [e for e in data["events"] if e["id"] != event_id]
        self.store.save(data)

    def move_copy(self, event_id: str, body: dict[str, Any]) -> None:
        data = self.store.load()
        for e in data["events"]:
            if e["id"] == event_id:
                e.update({k: body[k] for k in ("title", "start", "end", "description", "location")})
        self.store.save(data)

    # The Availability calendar: kept apart from your events (it never counts as busy itself).
    def find_calendar(self, name: str) -> str | None:
        return name if name else None

    def source_events(self, start: datetime, end: datetime, exclude: str) -> list[tuple[datetime, datetime]]:
        return [(parse_iso(e["start"]), parse_iso(e["end"])) for e in self.list(start, end)
                if not e.get("all_day") and len(e["start"]) > 10 and e.get("my_response") != "declined"]

    def availability_events(self, cal_id: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        return [e for e in self.store.load().get("availability", [])
                if parse_iso(e["start"]) < end and start < parse_iso(e["end"])]

    def availability_add(self, cal_id: str, start: datetime, end: datetime) -> None:
        data = self.store.load()
        data.setdefault("availability", []).append(
            {"id": f"av-{uuid.uuid4().hex[:10]}", "title": "Busy", "start": to_iso(start), "end": to_iso(end)})
        self.store.save(data)

    def availability_delete(self, cal_id: str, event_id: str) -> None:
        data = self.store.load()
        data["availability"] = [e for e in data.get("availability", []) if e["id"] != event_id]
        self.store.save(data)


class GoogleCalendar:
    def __init__(self) -> None:
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("Install the Google extra: pip install 'steward[google]'") from exc
        token_path = cfg.resolve(cal_cfg.token_file)
        if not token_path.exists():
            raise RuntimeError("No Google token yet. Run `steward google-auth` once.")
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if not creds.valid and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            token_path.write_text(creds.to_json(), encoding="utf-8")
        self.svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        self.cal = cal_cfg.calendar_id

    @staticmethod
    def _norm(item: dict[str, Any]) -> dict[str, Any]:
        start = item.get("start", {})
        end = item.get("end", {})
        link = item.get("hangoutLink", "")
        for ep in (item.get("conferenceData", {}) or {}).get("entryPoints", []) or []:
            if ep.get("entryPointType") == "video":
                link = ep.get("uri", link)
        attendees = item.get("attendees", []) or []
        me = next((a for a in attendees if a.get("self")), None)
        priv = ((item.get("extendedProperties") or {}).get("private") or {})
        return {
            "id": item["id"],
            "title": item.get("summary", "(no title)"),
            "start": start.get("dateTime") or start.get("date", ""),
            "end": end.get("dateTime") or end.get("date", ""),
            "all_day": "date" in start,
            "location": item.get("location", ""),
            "description": (item.get("description") or "")[:2000],
            "meeting_link": link,
            "attendees": [
                {"email": a.get("email", ""), "name": a.get("displayName", ""), "response": a.get("responseStatus", "")}
                for a in attendees
            ],
            "organizer": {"email": (item.get("organizer") or {}).get("email", ""),
                          "name": (item.get("organizer") or {}).get("displayName", "")},
            "my_response": me.get("responseStatus", "accepted") if me else "accepted",
            "transparent": item.get("transparency") == "transparent",
            "created_by_steward": priv.get("steward") == "1",
            "ical_uid": item.get("iCalUID", ""),
            "status": item.get("status", "confirmed"),
        }

    def list(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        res = self.svc.events().list(
            calendarId=self.cal, timeMin=to_iso(start), timeMax=to_iso(end), singleEvents=True,
            orderBy="startTime", maxResults=250,
        ).execute()
        return [self._norm(i) for i in res.get("items", []) if i.get("status") != "cancelled"]

    _NOT_BUSY = ("#holiday@", "#contacts@", "#weeknum@", "#weather@")

    def busy_calendars(self) -> dict[str, str]:
        """{calendar id: name} whose events make you busy: calendar.busy_calendars, where "all" means every
        calendar you own or can edit (your main one always included), read live from Google."""
        wanted = [c for c in (cal_cfg.busy_calendars or []) if c]
        if wanted and "all" not in wanted:
            return {c: c for c in dict.fromkeys([self.cal, *wanted])}
        found = {self.cal: "your calendar"}
        token = None
        while True:
            page = self.svc.calendarList().list(minAccessRole="writer", pageToken=token).execute()
            for c in page.get("items", []):
                if c.get("deleted") or any(tag in c.get("id", "") for tag in self._NOT_BUSY):
                    continue
                if self._is_availability(c):
                    continue  # only a time-only copy of the others
                found["primary" if c.get("primary") and self.cal == "primary" else c["id"]] = \
                    c.get("summaryOverride") or c.get("summary") or c["id"]
            token = page.get("nextPageToken")
            if not token:
                return found

    def busy(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Busy time across every calendar that counts (busy_calendars), straight from Google: nothing is cached."""
        names = self.busy_calendars()
        res = self.svc.freebusy().query(
            body={"timeMin": to_iso(start), "timeMax": to_iso(end), "items": [{"id": c} for c in names]}
        ).execute()
        titled = {(e["start"], e["end"]): e for e in self.list(start, end)}
        out = []
        for cal_id, info in (res.get("calendars") or {}).items():
            for b in info.get("busy", []):
                match = next((e for (s, f), e in titled.items()
                              if parse_iso(s) == parse_iso(b["start"]) and parse_iso(f) == parse_iso(b["end"])), None)
                other = names.get(cal_id, cal_id) if cal_id != self.cal else ""
                out.append({"id": match["id"] if match else "",
                            "title": match["title"] if match else (f"Busy ({other})" if other else "Busy"),
                            "start": b["start"], "end": b["end"], "calendar": cal_id})
        return sorted(out, key=lambda b: parse_iso(b["start"]) or start)

    def create(self, body: dict[str, Any]) -> dict[str, Any]:
        event = {
            "summary": body["title"],
            "description": body.get("description", ""),
            "location": body.get("location", ""),
            "start": {"dateTime": body["start"]},
            "end": {"dateTime": body["end"]},
            "attendees": [{"email": a} for a in body.get("attendees", [])],
            "extendedProperties": {"private": {"steward": "1"}},
        }
        if body.get("add_video_link"):
            event["conferenceData"] = {
                "createRequest": {"requestId": uuid.uuid4().hex, "conferenceSolutionKey": {"type": "hangoutsMeet"}}
            }
        res = self.svc.events().insert(
            calendarId=self.cal, body=event, sendUpdates="all" if body.get("send_updates", True) else "none",
            conferenceDataVersion=1,
        ).execute()
        norm = self._norm(res)
        return {"id": res["id"], "meeting_link": norm["meeting_link"], "html_link": res.get("htmlLink", "")}

    def sync_external(self, item: dict[str, Any]) -> dict[str, Any]:
        """Add or update one event mirrored from another source, found again by its private source key."""
        if item["all_day"]:
            start = {"date": item["start"][:10]}
            end = {"date": item["end"][:10]}
        else:
            start, end = {"dateTime": item["start"]}, {"dateTime": item["end"]}
        body = {"summary": item["title"], "description": item["description"], "start": start, "end": end,
                "transparency": "transparent" if item["all_day"] else "opaque"}
        res = self.svc.events().list(calendarId=self.cal, privateExtendedProperty=f"source_key={item['source_key']}",
                                     showDeleted=True, maxResults=5).execute()
        existing = res.get("items", [])
        if not existing:
            body["extendedProperties"] = {"private": {"steward": "notion", "source_key": item["source_key"]}}
            created = self.svc.events().insert(calendarId=self.cal, body=body, sendUpdates="none").execute()
            return {"status": "added", "id": created["id"], "html_link": created.get("htmlLink", "")}
        live = [e for e in existing if e.get("status") != "cancelled"]
        if not live:
            return {"status": "deleted_by_you", "id": existing[0]["id"]}
        cur = live[0]

        def same(a: dict[str, Any], b: dict[str, Any]) -> bool:
            if "date" in b:
                return a.get("date") == b["date"]
            return "dateTime" in a and parse_iso(a["dateTime"]) == parse_iso(b["dateTime"])

        changed = [k for k, ok in (("title", cur.get("summary", "") == body["summary"]),
                                   ("description", (cur.get("description") or "") == body["description"]),
                                   ("start", same(cur.get("start", {}), start)),
                                   ("end", same(cur.get("end", {}), end))) if not ok]
        if not changed:
            return {"status": "unchanged", "id": cur["id"]}
        if "date" in start:  # switching between timed and all-day needs the other key cleared
            body["start"], body["end"] = {**start, "dateTime": None}, {**end, "dateTime": None}
        else:
            body["start"], body["end"] = {**start, "date": None}, {**end, "date": None}
        self.svc.events().patch(calendarId=self.cal, eventId=cur["id"], body=body, sendUpdates="none").execute()
        return {"status": "updated", "id": cur["id"], "changed": changed}

    def rsvp(self, event_id: str, response: str) -> dict[str, Any]:
        item = self.svc.events().get(calendarId=self.cal, eventId=event_id).execute()
        attendees = item.get("attendees", []) or []
        found = False
        for a in attendees:
            if a.get("self"):
                a["responseStatus"] = response
                found = True
        if not found:
            raise ValueError("You are not an attendee of this event")
        self.svc.events().patch(calendarId=self.cal, eventId=event_id, body={"attendees": attendees},
                                sendUpdates="all").execute()
        return {"status": "ok", "event_id": event_id, "response": response}

    def by_uid(self, uid: str) -> list[dict[str, Any]]:
        if not uid:
            return []
        res = self.svc.events().list(calendarId=self.cal, iCalUID=uid, showDeleted=False).execute()
        return [self._norm(i) for i in res.get("items", []) if i.get("status") != "cancelled"]

    def add_copy(self, body: dict[str, Any]) -> dict[str, Any]:
        """Import the invitation as is: Google sends nothing to anyone, and the same iCalUID never appears twice."""
        event = {
            "summary": body["title"], "description": body.get("description", ""), "location": body.get("location", ""),
            "start": {"dateTime": body["start"]}, "end": {"dateTime": body["end"]},
            "extendedProperties": {"private": {"steward": "1"}},
        }
        if body.get("organizer_email"):
            event["organizer"] = {"email": body["organizer_email"], "displayName": body.get("organizer_name", "")}
        try:
            res = self.svc.events().import_(calendarId=self.cal,
                                            body={**event, "iCalUID": body["uid"] or f"{uuid.uuid4().hex}@jobsourcer"}
                                            ).execute()
        except Exception:  # noqa: BLE001 - e.g. the UID belongs to an event you deleted: add a plain copy
            event.pop("organizer", None)
            res = self.svc.events().insert(calendarId=self.cal, body=event, sendUpdates="none").execute()
        return {"id": res["id"]}

    def get(self, event_id: str) -> dict[str, Any] | None:
        try:
            item = self.svc.events().get(calendarId=self.cal, eventId=event_id).execute()
        except Exception:  # noqa: BLE001 - deleted for good, or never there
            return None
        return None if item.get("status") == "cancelled" else self._norm(item)

    def remove_copy(self, event_id: str) -> None:
        self.svc.events().delete(calendarId=self.cal, eventId=event_id, sendUpdates="none").execute()

    def move_copy(self, event_id: str, body: dict[str, Any]) -> None:
        self.svc.events().patch(calendarId=self.cal, eventId=event_id, sendUpdates="none", body={
            "summary": body["title"], "description": body.get("description", ""), "location": body.get("location", ""),
            "start": {"dateTime": body["start"]}, "end": {"dateTime": body["end"]}}).execute()

    # -- the Availability calendar: every event of every calendar, as "Busy" with the time only --------------------
    @staticmethod
    def _is_availability(c: dict[str, Any]) -> bool:
        name = (cal_cfg.availability_calendar or "").strip().lower()
        return bool(name) and name in {(c.get("summaryOverride") or "").strip().lower(),
                                       (c.get("summary") or "").strip().lower(), c.get("id", "").lower()}

    def find_calendar(self, name: str) -> str | None:
        """The id of your calendar called `name` (one you own or can edit)."""
        token = None
        while True:
            page = self.svc.calendarList().list(minAccessRole="writer", pageToken=token).execute()
            for c in page.get("items", []):
                if not c.get("deleted") and name.strip().lower() in {
                        (c.get("summaryOverride") or "").strip().lower(), (c.get("summary") or "").strip().lower(),
                        c.get("id", "").lower()}:
                    return c["id"]
            token = page.get("nextPageToken")
            if not token:
                return None

    def source_events(self, start: datetime, end: datetime, exclude: str) -> list[tuple[datetime, datetime]]:
        """The time of every event on every calendar that counts, each one on its own. All-day events are left out
        (they would cover whole days), and so are cancelled events and invitations you declined."""
        out: list[tuple[datetime, datetime]] = []
        for cal_id in [c for c in self.busy_calendars() if c != exclude]:
            token = None
            while True:
                res = self.svc.events().list(calendarId=cal_id, timeMin=to_iso(start), timeMax=to_iso(end),
                                             singleEvents=True, maxResults=2500, pageToken=token).execute()
                for i in res.get("items", []):
                    s_, e_ = i.get("start") or {}, i.get("end") or {}
                    me = next((a for a in i.get("attendees") or [] if a.get("self")), None)
                    if (i.get("status") == "cancelled" or "dateTime" not in s_ or "dateTime" not in e_
                            or (me and me.get("responseStatus") == "declined")):
                        continue
                    out.append((parse_iso(s_["dateTime"]), parse_iso(e_["dateTime"])))
                token = res.get("nextPageToken")
                if not token:
                    break
        return out

    def availability_events(self, cal_id: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """The "Busy" blocks Job Sourcer put on the Availability calendar (anything you add there yourself stays)."""
        out, token = [], None
        while True:
            res = self.svc.events().list(calendarId=cal_id, timeMin=to_iso(start), timeMax=to_iso(end),
                                         singleEvents=True, maxResults=2500, pageToken=token,
                                         privateExtendedProperty="steward=availability").execute()
            out += [{"id": i["id"], "start": i["start"].get("dateTime") or i["start"].get("date"),
                     "end": i["end"].get("dateTime") or i["end"].get("date")}
                    for i in res.get("items", []) if i.get("status") != "cancelled"]
            token = res.get("nextPageToken")
            if not token:
                return out

    def availability_add(self, cal_id: str, start: datetime, end: datetime) -> None:
        self.svc.events().insert(calendarId=cal_id, sendUpdates="none", body={
            "summary": "Busy", "start": {"dateTime": to_iso(start)}, "end": {"dateTime": to_iso(end)},
            "transparency": "opaque", "reminders": {"useDefault": False},
            "extendedProperties": {"private": {"steward": "availability"}}}).execute()

    def availability_delete(self, cal_id: str, event_id: str) -> None:
        self.svc.events().delete(calendarId=cal_id, eventId=event_id, sendUpdates="none").execute()


_backend: SandboxCalendar | GoogleCalendar | None = None


def backend() -> SandboxCalendar | GoogleCalendar:
    global _backend
    if _backend is None:
        if cal_cfg.backend == "google":
            _backend = GoogleCalendar()
        elif cal_cfg.backend == "sandbox":
            _backend = SandboxCalendar()
        else:
            raise RuntimeError("Calendar integration is disabled in steward.yaml")
    return _backend


def _dt(value: str, name: str) -> datetime:
    d = parse_iso(value, cfg.profile.timezone)
    if d is None:
        raise ValueError(f"Invalid ISO datetime for {name}: {value!r}")
    return d


@mcp.tool(annotations=READ_ONLY_REMOTE)
@guarded
def list_events(start: str, end: str) -> dict[str, Any]:
    """Events between two ISO datetimes, with meeting links and attendees."""
    return {"events": backend().list(_dt(start, "start"), _dt(end, "end"))}


@mcp.tool(annotations=READ_ONLY_REMOTE)
@guarded
def check_availability(start: str, end: str, buffer_minutes: int = 0) -> dict[str, Any]:
    """Whether [start, end] is free, honoring a buffer before and after. Lists any conflicts."""
    s, e = _dt(start, "start"), _dt(end, "end")
    pad = timedelta(minutes=buffer_minutes)
    busy = backend().busy(s - pad - timedelta(hours=1), e + pad + timedelta(hours=1))
    hits = conflicts(busy, s, e, buffer_minutes)
    sch = cfg.scheduling
    full = evaluate_slot(busy, s, e, tz_name=cfg.profile.timezone, working_days=sch.working_days,
                         work_start=sch.work_start, work_end=sch.work_end, buffer_minutes=buffer_minutes,
                         min_notice_hours=0, avoid=sch.avoid, now=utcnow())
    return {"free": not hits, "conflicts": hits, "problems": full["problems"], "start": to_iso(s), "end": to_iso(e)}


@mcp.tool(annotations=READ_ONLY_REMOTE)
@guarded
def find_free_slots(
    window_start: str,
    window_end: str,
    duration_minutes: int = 30,
    max_slots: int = 3,
    buffer_minutes: int = -1,
    min_notice_hours: int = -1,
) -> dict[str, Any]:
    """Free slots inside working hours, honoring buffers, minimum notice, and blocked windows.

    Negative buffer/notice values mean "use the configured default".
    """
    sch = cfg.scheduling
    ws, we = _dt(window_start, "window_start"), _dt(window_end, "window_end")
    busy = backend().busy(ws - timedelta(hours=2), we + timedelta(hours=2))
    slots = find_slots(
        busy, ws, we,
        duration_minutes=duration_minutes, tz_name=cfg.profile.timezone, working_days=sch.working_days,
        work_start=sch.work_start, work_end=sch.work_end,
        buffer_minutes=sch.buffer_minutes if buffer_minutes < 0 else buffer_minutes,
        min_notice_hours=sch.min_notice_hours if min_notice_hours < 0 else min_notice_hours,
        avoid=sch.avoid, max_slots=max_slots, now=utcnow(),
    )
    return {"slots": slots, "timezone": cfg.profile.timezone}


@mcp.tool(annotations=READ_ONLY_REMOTE)
@guarded
def find_free_windows(window_start: str, window_end: str, min_minutes: int = 30) -> dict[str, Any]:
    """Your free time day by day (inside working hours, honoring buffers, minimum notice, and blocked windows)."""
    sch = cfg.scheduling
    ws, we = _dt(window_start, "window_start"), _dt(window_end, "window_end")
    busy = backend().busy(ws - timedelta(hours=2), we + timedelta(hours=2))
    windows = free_windows(busy, ws, we, min_minutes=min_minutes, tz_name=cfg.profile.timezone,
                           working_days=sch.working_days, work_start=sch.work_start, work_end=sch.work_end,
                           buffer_minutes=sch.buffer_minutes, min_notice_hours=sch.min_notice_hours,
                           avoid=sch.avoid, now=utcnow())
    return {"windows": windows, "timezone": cfg.profile.timezone}


@mcp.tool(annotations=READ_ONLY_REMOTE)
@guarded
def pending_invites(days: int = 21) -> dict[str, Any]:
    """Upcoming invitations from other people that you have not answered yet."""
    now = utcnow()
    events = backend().list(now, now + timedelta(days=days))
    me = (cfg.profile.email or "").lower()
    invites = [e for e in events if e.get("my_response") == "needsAction"
               and (e.get("organizer", {}).get("email", "").lower() != me)]
    return {"invites": invites}


@mcp.tool(annotations=WRITE)
@guarded
def create_event(
    title: str,
    start: str,
    end: str,
    attendees: list[str] | None = None,
    description: str = "",
    location: str = "",
    add_video_link: bool = True,
    send_updates: bool = True,
) -> dict[str, Any]:
    """Book a meeting and invite attendees. Executor only; re-check availability first."""
    s, e = _dt(start, "start"), _dt(end, "end")
    if e <= s:
        raise ValueError("end must be after start")
    return backend().create(
        {
            "title": title, "start": to_iso(s), "end": to_iso(e), "attendees": attendees or [],
            "description": description, "location": location, "add_video_link": add_video_link,
            "send_updates": send_updates,
        }
    )


@mcp.tool(annotations=WRITE)
@guarded
def add_invite(
    title: str,
    start: str,
    end: str,
    uid: str = "",
    description: str = "",
    location: str = "",
    organizer_email: str = "",
    organizer_name: str = "",
) -> dict[str, Any]:
    """Put an invitation you received on your calendar as is: no reply to the organizer, nobody is invited,
    and never twice (same invitation UID, or the same time with the same title or organizer). Executor only."""
    s, e = _dt(start, "start"), _dt(end, "end")
    if e <= s:
        raise ValueError("end must be after start")
    b = backend()
    same = b.by_uid(uid)
    if not same:
        title_l, org_l = title.strip().lower(), organizer_email.strip().lower()
        same = [x for x in b.list(s - timedelta(minutes=1), e + timedelta(minutes=1))
                if parse_iso(x["start"]) == s and parse_iso(x["end"]) == e
                and (x.get("title", "").strip().lower() == title_l
                     or (org_l and (x.get("organizer") or {}).get("email", "").lower() == org_l))]
    if same:
        return {"status": "exists", "id": same[0]["id"], "title": same[0].get("title", "")}
    overlaps = [x["title"] for x in b.busy(s, e)]
    res = b.add_copy({"uid": uid, "title": title, "start": to_iso(s), "end": to_iso(e), "description": description,
                      "location": location, "organizer_email": organizer_email, "organizer_name": organizer_name})
    return {"status": "added", "id": res["id"], "overlaps": overlaps}


@mcp.tool(annotations=WRITE)
@guarded
def sync_copy(uid: str, title: str, start: str, end: str, description: str = "", location: str = "",
              event_id: str = "") -> dict[str, Any]:
    """Keep a copy of an entry from elsewhere (a work-calendar meeting) on your calendar: added once, moved or renamed when the
    entry changes, never duplicated. Nobody is invited or notified. Pass event_id when it was added before: if you
    deleted that copy, it is not added again. Executor only."""
    s, e = _dt(start, "start"), _dt(end, "end")
    if e <= s:
        raise ValueError("end must be after start")
    if not uid:
        raise ValueError("uid is required")
    b = backend()
    body = {"uid": uid, "title": title, "start": to_iso(s), "end": to_iso(e), "description": description,
            "location": location}
    same = b.by_uid(uid)
    if not same and event_id:
        mine = b.get(event_id)
        if mine is None:
            return {"status": "removed", "id": event_id}  # you deleted it from your calendar: leave it out
        same = [mine]
    if same:
        cur = same[0]
        if (parse_iso(cur["start"]), parse_iso(cur["end"]), cur.get("title", "")) == (s, e, title):
            return {"status": "unchanged", "id": cur["id"]}
        b.move_copy(cur["id"], body)
        return {"status": "updated", "id": cur["id"], "was": cur.get("start")}
    overlaps = [x["title"] for x in b.busy(s, e)]
    res = b.add_copy(body)
    return {"status": "added", "id": res["id"], "overlaps": overlaps}


@mcp.tool(annotations=WRITE)
@guarded
def remove_copy(event_id: str, uid: str) -> dict[str, Any]:
    """Remove a copy Job Sourcer itself made (its meeting was cancelled at the source). Only events whose
    invitation UID is the given Job Sourcer copy UID can be removed. Executor only."""
    if not uid.endswith("@jobsourcer"):
        raise ValueError("Only copies Job Sourcer made can be removed")
    b = backend()
    mine = [x for x in b.by_uid(uid) if x["id"] == event_id] or ([b.get(event_id)] if b.get(event_id) else [])
    if not mine:
        return {"status": "gone", "id": event_id}
    if not (mine[0].get("ical_uid") == uid or mine[0].get("created_by_steward")):
        raise ValueError("That event was not made by Job Sourcer")
    b.remove_copy(event_id)
    return {"status": "removed", "id": event_id}


@mcp.tool(annotations=WRITE)
@guarded
def sync_external_event(
    source_key: str,
    title: str,
    start: str,
    end: str = "",
    all_day: bool = False,
    description: str = "",
) -> dict[str, Any]:
    """Put one event from another of your own sources (Notion) on your calendar, without duplicates.

    The event is private to you: no attendees and no invitations are sent. It is found again by
    `source_key`, so calling this again updates it instead of adding a second copy. An event you
    deleted from your calendar is left deleted. Returns status added, updated, unchanged, or deleted_by_you.
    """
    if not source_key.strip():
        raise ValueError("source_key is required")
    if all_day:
        first = date.fromisoformat(start[:10])
        last = date.fromisoformat(end[:10]) if end else first
        if last < first:
            raise ValueError("end must not be before start")
        # Calendars store all-day events with an exclusive end date.
        s_val, e_val = first.isoformat(), (last + timedelta(days=1)).isoformat()
    else:
        s = _dt(start, "start")
        e = _dt(end, "end") if end else s + timedelta(hours=1)
        if e <= s:
            e = s + timedelta(hours=1)
        s_val, e_val = to_iso(s), to_iso(e)
    return backend().sync_external({"source_key": source_key.strip(), "title": (title or "(untitled)")[:500],
                                    "start": s_val, "end": e_val, "all_day": all_day,
                                    "description": description[:4000]})


@mcp.tool(annotations=WRITE)
@guarded
def sync_availability(calendar_name: str = "Availability", days: int = 60) -> dict[str, Any]:
    """Put a "Busy" block on your calendar called `calendar_name` for every event on your other calendars, from the
    start of today through `days` ahead, with the time only (no title, description, place, or guests). All-day
    events are left out. Blocks whose event is gone or moved are removed; events you added there yourself are never
    touched. Executor only."""
    b = backend()
    cal_id = b.find_calendar(calendar_name)
    if not cal_id:
        return {"status": "missing", "calendar": calendar_name}
    start = datetime.now(tz(cfg.profile.timezone)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=max(1, days))
    wanted = event_blocks(b.source_events(start, end, cal_id))
    add, delete = availability_plan(wanted, b.availability_events(cal_id, start, end))
    for event_id in delete:
        b.availability_delete(cal_id, event_id)
    for s, e in add:
        b.availability_add(cal_id, s, e)
    return {"status": "ok", "calendar": calendar_name, "busy_blocks": len(wanted), "added": len(add),
            "removed": len(delete)}


@mcp.tool(annotations=WRITE)
@guarded
def rsvp_event(event_id: str, response: str = "accepted") -> dict[str, Any]:
    """Answer an invitation: accepted, declined, or tentative. Executor only."""
    if response not in ("accepted", "declined", "tentative"):
        raise ValueError("response must be accepted, declined, or tentative")
    return backend().rsvp(event_id, response)


if __name__ == "__main__":
    mcp.run()
