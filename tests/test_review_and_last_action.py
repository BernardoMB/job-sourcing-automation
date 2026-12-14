"""Replies offer every free day of the next 10 business days, the pipeline shows each position's last action, and the
position review drafts a check-in for every position nothing is pending on."""

from __future__ import annotations

from datetime import timedelta

from steward import briefing, decisions
from steward.db import loads
from steward.timeutil import parse_iso, to_iso, tz, utcnow

from .conftest import drafts_by_company, run, sandbox_json


def _schedule(d: dict) -> dict:
    return (loads(d["analysis_json"], {}) or {}).get("schedule") or {}


def test_replies_list_free_hours_for_each_of_the_next_ten_business_days(steward):
    from steward.agents.drafter import daily_lines

    run(steward.cycle(force=True))
    zone = tz(steward.cfg.profile.timezone)
    offering = [d for d in steward.db.query("SELECT * FROM drafts") if _schedule(d).get("slots")]
    assert {d["channel"] for d in offering} >= {"email"}
    for d in offering:  # every channel: email, LinkedIn and WhatsApp alike
        slots = _schedule(d)["slots"]
        days = sorted({parse_iso(s["start"]).astimezone(zone).date() for s in slots})
        assert all(s.get("daily") for s in slots) and 8 <= len(days) <= 10  # each working day, not three slots
        assert all(day.weekday() < 5 for day in days)
        assert sum((days[0] + timedelta(n)).weekday() < 5 for n in range((days[-1] - days[0]).days + 1)) <= 10
        lines = daily_lines(slots)
        assert lines[0].startswith("Times in ") and len(lines) == len(days) + 1  # one line per day, zone once
        assert lines[1].replace("\n", "") in loads(d["actions_json"], [])[0]["payload"].get("body", "") + \
            loads(d["actions_json"], [])[0]["payload"].get("text", "")
        assert "availability for the next 10 business days" in d["actions_json"]


def test_ten_business_days_skip_weekends(steward):
    from datetime import datetime

    from steward.agents.base import AgentContext
    from steward.agents.scheduler import availability_end

    zone = tz(steward.cfg.profile.timezone)
    ctx = AgentContext.__new__(AgentContext)
    ctx.cfg = steward.cfg
    steward.cfg.scheduling.min_notice_hours = 18
    thursday_noon = datetime(2026, 12, 3, 12, 0, tzinfo=zone)  # earliest offer: Friday morning
    assert availability_end(ctx, thursday_noon).date().isoformat() == "2026-12-17"  # Fri + 9 working days


def test_pipeline_shows_the_last_action_on_each_position(steward):
    run(steward.cycle(force=True))
    by = drafts_by_company(steward)
    opps = briefing.build(steward.cfg, steward.db)["pipeline"]["opportunities"]
    assert all(o.get("last_action") for o in opps)
    northwind = by["Northwind Payments"]
    assert steward.db.get_opportunity(northwind["opportunity_id"])["last_action"] == "Just received an email"
    decisions.stage(steward.db, northwind["id"], "approve")
    run(steward.go())
    assert steward.db.get_opportunity(northwind["opportunity_id"])["last_action"] == "Reply sent by email"


def test_review_follows_up_only_where_nothing_is_pending(steward):
    run(steward.cycle(force=True))
    by = drafts_by_company(steward)
    # Clear the briefing: Northwind and Quanta are answered, the rest you turned down.
    for company in ("Northwind Payments", "Quanta Systems"):
        decisions.stage(steward.db, by[company]["id"], "approve")
    for d in steward.db.query("SELECT * FROM drafts WHERE status = 'pending'"):
        decisions.stage(steward.db, d["id"], "reject")
    run(steward.go())
    quanta = steward.db.get_opportunity(by["Quanta Systems"]["opportunity_id"])
    steward.db.update("opportunities", quanta["id"], {"stage": "closed_lost"})

    # Everything just happened: nothing is stale yet.
    fresh = run(steward.review_positions())
    assert fresh["drafted"] == [] and all(x["reason"].startswith(("Not stale yet", "Closed", "You have an offer"))
                                          for x in fresh["skipped"])
    # Ten days of silence on every position except Cedar's.
    old = to_iso(utcnow() - timedelta(days=10))
    steward.db.execute("UPDATE opportunities SET last_inbound_at = ?, last_outbound_at = NULL WHERE company != ?",
                       (old, "Cedar Fintech"))

    res = run(steward.review_positions())
    drafted = {x["position"].split(" - ")[0]: x for x in res["drafted"]}
    skipped = {x["position"].split(" - ")[0]: x["reason"] for x in res["skipped"]}
    assert "Northwind Payments" in drafted
    assert skipped["Quanta Systems"].startswith("Closed")
    assert skipped["Cedar Fintech"].startswith("Not stale yet")
    # Cobalt's interview invitation is on the calendar: left alone.
    assert skipped["Cobalt Cloud"].startswith(("A meeting is on your calendar", "An invitation is waiting"))
    for x in res["drafted"]:
        d = steward.db.get_draft(x["draft_id"])
        assert d["status"] == "pending" and d["route"] == "ask"  # a decision item, nothing sent
        assert "still open" in d["actions_json"] and "update" in d["actions_json"]

    # They wait in the Follow-ups tab, out of the briefing.
    b = briefing.build(steward.cfg, steward.db)
    tab = {v["id"] for v in b["follow_ups"]}
    assert {x["draft_id"] for x in res["drafted"]} <= tab
    assert not tab & {v["id"] for v in b["high_priority"] + b["needs_decision"]}
    assert b["counts"]["follow_ups"] == len(tab) and b["counts"]["undecided"] == 0

    # Running it again adds nothing: the follow-ups are now waiting for you.
    again = run(steward.review_positions())
    assert again["drafted"] == []

    # Approving one sends it and updates the pipeline.
    follow = drafted["Northwind Payments"]
    sent_before = len(sandbox_json(steward, "outbox.json")["sent"])
    decisions.stage(steward.db, follow["draft_id"], "approve")
    run(steward.go())
    assert len(sandbox_json(steward, "outbox.json")["sent"]) == sent_before + 1
    opp = steward.db.get_opportunity(follow["id"])
    assert opp["last_action"].startswith("Follow-up sent by email (asked for an update")
