"""The title of a decision item: short, and without what the pills above it already say."""

from __future__ import annotations

import json

from steward.briefing import card_title

TZ = "America/Mexico_City"


def title(cls=None, raw=None, **event):
    return card_title({"summary": "Northwind: Dana Kimura pitches a role"}, cls or {},
                      {"raw_json": json.dumps(raw or {}), **event}, TZ)


def test_title_comes_from_the_classifier_kept_short():
    assert title({"title": "Asks when you're free this week.", "categories": ["role_pitch"]}) == "Asks when you're free this week"
    long = title({"title": "Wants " + "a very long explanation " * 8})
    assert len(long) <= 71 and long.endswith("…")


def test_older_items_get_a_title_from_their_categories():
    assert title({"categories": ["availability_request", "role_pitch"]}) == "New role, asks for your availability"
    assert title({"categories": ["status_update"]}) == "Update on the process"
    assert title({"categories": ["other"]}, subject="RE: Fwd: Quick question") == "Quick question"


def test_items_job_sourcer_wrote_itself():
    late = {"follow_up": True, "last_outbound": {"sent_at": "2026-11-29T03:00:00+00:00"}}
    assert title({"categories": ["follow_up"]}, late) == "No reply since Nov 28"  # your time zone
    assert title({"categories": ["follow_up"]}, {"follow_up": True}) == "No reply since your last message"
    assert title({"categories": ["follow_up"]}, {"follow_up": True, "review": True}) == "Ask if the position is still open"
    assert title({"categories": ["meeting_change"]}, {"change": "cancelled"}, subject="Cancelled: Tech interview") == \
        "Cancelled: Tech interview"
