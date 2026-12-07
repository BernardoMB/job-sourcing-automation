"""The times a reply offers always come from your live calendar: re-checked on every cycle and right before the
reply is sent. Something booked over them since the reply was written makes Job Sourcer write it again."""

from __future__ import annotations

import json
from datetime import timedelta

from steward import availability, decisions
from steward.timeutil import parse_iso, to_iso, utcnow

from .conftest import run


def _offering_draft(steward) -> dict:
    for d in steward.db.query("SELECT * FROM drafts WHERE status = 'pending' ORDER BY id"):
        slots = availability.offered(d)
        if slots and availability.mentions(d, slots):
            return d
    raise AssertionError("no draft offers times")


def _book_over(steward, slot: dict) -> tuple[str, str]:
    """Something new lands on the calendar in the middle of an offered time."""
    start = parse_iso(slot["start"]) + (parse_iso(slot["end"]) - parse_iso(slot["start"])) / 2
    path = steward.cfg.sandbox_path / "calendar.json"
    cal = json.loads(path.read_text(encoding="utf-8"))
    busy = (to_iso(start), to_iso(start + timedelta(minutes=30)))
    cal["events"].append({"id": "booked-later", "title": "Dentist", "start": busy[0], "end": busy[1],
                          "attendees": [], "organizer": {"email": steward.cfg.profile.email, "name": ""},
                          "my_response": "accepted", "meeting_link": ""})
    path.write_text(json.dumps(cal), encoding="utf-8")
    return busy


def _overlaps(slots: list[dict], busy: tuple[str, str]) -> bool:
    bs, be = parse_iso(busy[0]), parse_iso(busy[1])
    return any(parse_iso(s["start"]) < be and bs < parse_iso(s["end"]) for s in slots)


class _Call:
    def __init__(self, result):
        self.result = result

    def execute(self):
        return self.result


class _FakeGoogle:
    """Just enough of the Calendar API: a calendar list, free/busy, and events on the main calendar."""

    def __init__(self, start):
        self.asked: list[str] = []
        self.start = start

    def calendarList(self):  # noqa: N802 - Google's name
        return self

    def list(self, minAccessRole=None, pageToken=None):  # noqa: N803
        return _Call({"items": [
            {"id": "me@example.com", "primary": True, "summary": "me@example.com", "accessRole": "owner"},
            {"id": "work123@group.calendar.google.com", "summary": "Work (Synced)", "accessRole": "owner"},
            {"id": "en.usa#holiday@group.v.calendar.google.com", "summary": "Holidays", "accessRole": "writer"},
        ]})

    def freebusy(self):
        return self

    def query(self, body):
        self.asked = [i["id"] for i in body["items"]]
        hour = lambda h: to_iso(self.start + timedelta(hours=h))  # noqa: E731
        return _Call({"calendars": {"primary": {"busy": [{"start": hour(1), "end": hour(2)}]},
                                    "work123@group.calendar.google.com": {"busy": [{"start": hour(3), "end": hour(4)}]}}})


def test_busy_time_comes_from_every_calendar_you_own(monkeypatch):
    from steward.servers import calendar as cal

    start = utcnow().replace(microsecond=0)
    g = cal.GoogleCalendar.__new__(cal.GoogleCalendar)
    g.svc, g.cal = _FakeGoogle(start), "primary"
    monkeypatch.setattr(g, "list", lambda s, e: [])
    busy = g.busy(start, start + timedelta(hours=6))
    assert g.svc.asked == ["primary", "work123@group.calendar.google.com"]  # holidays never make you busy
    assert [b["title"] for b in busy] == ["Busy", "Busy (Work (Synced))"]


def test_a_translated_reply_still_counts_as_offering_the_times():
    slot = {"start": "2026-12-07T15:45:00+00:00", "end": "2026-12-07T18:30:00+00:00", "daily": True,
            "day": "Mon Dec 7", "hours": "9:45 AM - 12:30 PM", "label": "Mon Dec 7, 9:45 AM - 12:30 PM CST"}
    draft = {"actions_json": json.dumps([{"type": "send_whatsapp", "payload": {
        "text": "¡Hola! Mi disponibilidad:\nLun 7 dic: 9:45 AM - 12:30 PM"}}])}
    assert availability.mentions(draft, [slot])
    draft["actions_json"] = json.dumps([{"type": "send_whatsapp", "payload": {"text": "Gracias, te escribo pronto."}}])
    assert not availability.mentions(draft, [slot])


def test_offered_times_must_still_fit_a_free_stretch():
    now = utcnow()
    window = [(now + timedelta(days=1), now + timedelta(days=1, hours=4))]
    inside = {"start": to_iso(now + timedelta(days=1, hours=1)), "end": to_iso(now + timedelta(days=1, hours=2))}
    across = {"start": to_iso(now + timedelta(days=1, hours=3)), "end": to_iso(now + timedelta(days=1, hours=5))}
    assert availability.no_longer_free([inside, across], window) == [across]


def test_a_reply_is_rewritten_when_its_offered_times_get_booked(steward):
    run(steward.cycle(force=True))
    old = _offering_draft(steward)
    busy = _book_over(steward, availability.offered(old)[-1])
    run(steward.cycle(force=True))
    old = steward.db.get_draft(old["id"])
    assert old["status"] == "superseded" and "Google Calendar changed" in old["status_reason"]
    new = steward.db.query_one("SELECT * FROM drafts WHERE event_id = ? AND id > ? ORDER BY id DESC",
                               (old["event_id"], old["id"]))
    assert new is not None and new["status"] == "pending"
    assert availability.offered(new) and not _overlaps(availability.offered(new), busy)
    assert steward.db.kv_get(availability.CHECKED_KEY)


def test_a_reply_is_never_sent_with_times_that_are_no_longer_free(steward):
    run(steward.cycle(force=True))
    d = _offering_draft(steward)
    decisions.stage(steward.db, d["id"], "approve")
    _book_over(steward, availability.offered(d)[-1])
    run(steward.go())  # pressing Go: the executor re-checks the calendar before sending
    d = steward.db.get_draft(d["id"])
    assert d["status"] == "superseded" and "no longer free" in d["status_reason"]
    assert steward.db.query_one("SELECT * FROM outbound WHERE draft_id = ?", (d["id"],)) is None


def test_a_booking_only_invites_real_email_addresses():
    from steward.executor import invitable

    assert invitable(["https://www.linkedin.com/in/ACoAAB/", "ana@example.com", "5215512345678@s.whatsapp.net ",
                      " Bob@Corp.io "]) == ["ana@example.com", "Bob@Corp.io"]
