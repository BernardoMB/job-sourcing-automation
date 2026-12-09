"""Every timed event of every calendar copied to the Availability calendar as a "Busy" block, time only."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from steward import setup as setup_mod
from steward.config import load_config
from steward.mcp_hub import ExecutorCapability, MCPHub
from steward.scheduling import availability_plan, event_blocks
from steward.timeutil import to_iso, utcnow

from .conftest import run, sandbox_json


def _t(h: int, m: int = 0) -> datetime:
    return datetime(2026, 12, 7, h, m, tzinfo=timezone.utc)


def test_every_event_keeps_its_own_block():
    blocks = [(_t(10), _t(11)), (_t(10, 30), _t(11, 30)), (_t(10), _t(11)), (_t(14), _t(15)), (_t(9), _t(9))]
    assert event_blocks(blocks) == [(_t(10), _t(11)), (_t(10, 30), _t(11, 30)), (_t(14), _t(15))]


def test_plan_keeps_matches_adds_missing_and_removes_stale_and_duplicates():
    existing = [{"id": "keep", "start": "2026-12-07T04:00:00-06:00", "end": "2026-12-07T05:00:00-06:00"},  # 10-11 UTC
                {"id": "dup", "start": to_iso(_t(10)), "end": to_iso(_t(11))},
                {"id": "stale", "start": to_iso(_t(16)), "end": to_iso(_t(17))}]
    add, delete = availability_plan([(_t(10), _t(11)), (_t(14), _t(15))], existing)
    assert add == [(_t(14), _t(15))]
    assert sorted(delete) == ["dup", "stale"]


def _add_event(steward, title: str, start: datetime, minutes: int = 60, **extra) -> None:
    path = steward.cfg.sandbox_path / "calendar.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["events"].append({"id": f"e-{len(data['events'])}", "title": title, "start": to_iso(start),
                           "end": to_iso(start + timedelta(minutes=minutes)), "description": "secret agenda",
                           "location": "HQ", "attendees": [{"email": "x@example.com"}], **extra})
    path.write_text(json.dumps(data), encoding="utf-8")


def test_sync_copies_time_only_follows_changes_and_can_be_turned_off(steward):
    assert steward.cfg.calendar.availability_sync  # on by default
    assert steward.cfg.calendar.availability_sync_minutes == 30
    path = steward.cfg.sandbox_path / "calendar.json"
    path.write_text(json.dumps({"events": []}), encoding="utf-8")
    base = (utcnow() + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    _add_event(steward, "Interview with Acme", base)
    _add_event(steward, "Dentist", base + timedelta(minutes=30))                     # overlaps: its own block
    _add_event(steward, "Focus", base + timedelta(hours=5), transparent=True)        # marked free: still copied
    _add_event(steward, "Declined sync", base + timedelta(hours=7), my_response="declined")  # declined: left out

    async def sync() -> int:
        async with MCPHub(steward.cfg) as hub:
            return await steward.sync_availability_calendar(hub)

    def blocks() -> list[tuple[str, str]]:
        found = sandbox_json(steward, "calendar.json")["availability"]
        assert all(b["title"] == "Busy" and set(b) == {"id", "title", "start", "end"} for b in found)  # time only
        return sorted((b["start"], b["end"]) for b in found)

    expected = [(to_iso(base), to_iso(base + timedelta(hours=1))),
                (to_iso(base + timedelta(minutes=30)), to_iso(base + timedelta(minutes=90))),
                (to_iso(base + timedelta(hours=5)), to_iso(base + timedelta(hours=6)))]
    assert run(sync()) == 3
    assert blocks() == expected
    assert run(sync()) == 0  # nothing changed: nothing rewritten

    # An all-day event gets no block and takes none of the others away.
    data = json.loads(path.read_text(encoding="utf-8"))
    day = base.date().isoformat()
    data["events"].append({"id": "allday", "title": "Vacation", "start": day,
                           "end": (base.date() + timedelta(days=1)).isoformat(), "all_day": True})
    path.write_text(json.dumps(data), encoding="utf-8")
    assert run(sync()) == 0
    assert blocks() == expected

    data = json.loads(path.read_text(encoding="utf-8"))
    data["events"] = [e for e in data["events"] if e["title"] != "Dentist"]
    path.write_text(json.dumps(data), encoding="utf-8")
    assert run(sync()) == 1  # the cancelled event's block goes; the others stay
    assert blocks() == [expected[0], expected[2]]

    # Executor only: the reasoning agents can't write to it.
    async def direct():
        async with MCPHub(steward.cfg) as hub:
            return await hub.call("calendar", "sync_availability", {})
    try:
        run(direct())
        raise AssertionError("sync_availability must need the executor capability")
    except PermissionError:
        pass

    cfg = setup_mod.update_config(steward.cfg, {"calendar.availability_sync": False})
    steward.cfg = cfg
    summary = run(steward.cycle(force=True))
    assert not any("availability" in e for e in summary["errors"])
    assert "availability" not in summary["ingested"]


def test_setup_edits_every_interval(workspace):
    cfg = load_config(workspace)
    values = setup_mod.editable_values(cfg)
    for key in ("mail.poll_minutes", "calendar.poll_minutes", "linkedin.poll_minutes", "whatsapp.poll_minutes",
                "calendar.availability_sync_minutes", "calendar.availability_sync"):
        assert key in values
    cfg = setup_mod.update_config(cfg, {"mail.poll_minutes": 3, "calendar.poll_minutes": 4,
                                        "linkedin.poll_minutes": 12, "whatsapp.poll_minutes": 7,
                                        "calendar.availability_sync_minutes": 45})
    assert (cfg.mail.poll_minutes, cfg.calendar.poll_minutes, cfg.linkedin.poll_minutes, cfg.whatsapp.poll_minutes,
            cfg.calendar.availability_sync_minutes) == (3, 4, 12, 7, 45)
    try:
        setup_mod.update_config(cfg, {"calendar.availability_sync_minutes": 0})
        raise AssertionError("an interval of 0 minutes must be refused")
    except ValueError:
        pass
