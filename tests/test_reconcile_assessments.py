"""Assessments become tasks with deadlines; reconciliation with what you did yourself; Re-execute and Discard."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from steward import activity, briefing, decisions
from steward import tasks as tasks_mod
from steward.config import load_config
from steward.db import loads
from steward.orchestrator import Steward
from steward.timeutil import now_iso, tz, utcnow
from steward.web.app import create_app

from .conftest import run, run_paced, sandbox_json

FAKE = Path(__file__).with_name("fake_linkedin_toolkit.py")

HACKERRANK_HTML = """<p>We are pleased to invite you to participate in the assessment for the open position at Velozient.</p>
<p>Duration: 75 min</p><p>End Login Date/Time: 23 Oct 2030 01:50 PM -03 (America - Buenos Aires, Argentina)</p>
<a href="https://www.hackerrank.com/tests/abc123/login?b=xyz">Start Test</a>
<a href="https://candidatesupport.hackerrank.com/hc/en-us">FAQ</a>"""


def _write(steward, name: str, data) -> None:
    (steward.cfg.sandbox_path / name).write_text(json.dumps(data), encoding="utf-8")


def _deliver(steward, uid: int, sender: str, subject: str, body: str, **extra) -> None:
    box = sandbox_json(steward, "mailbox.json")
    box["messages"].append({"uid": uid, "message_id": f"<m{uid}@example.test>", "from_name": "", "from_email": sender,
                            "to": [steward.cfg.profile.email], "cc": [], "date": now_iso(), "in_reply_to": "",
                            "references": [], "subject": subject, "body_text": body, **extra})
    _write(steward, "mailbox.json", box)


# -- assessments --------------------------------------------------------------------
def test_an_online_assessment_is_never_missed(steward):
    run(steward.cycle(force=True))
    body = ("[2026] Cloud Engineer (Azure) - powered by HackerRank\nHello,\nWe are pleased to invite you to participate "
            "in the assessment for the open position at Velozient.\nDuration: 75 min\nEnd Login Date/Time: 23 Oct 2030 "
            "01:50 PM -03\n(America - Buenos Aires, Argentina)\nStart Test")
    _deliver(steward, 600, "support@hackerrankforwork.com", "Your HackerRank [2026] Cloud Engineer (Azure) Invitation",
             body, html=HACKERRANK_HTML)
    _deliver(steward, 601, "support@hackerrankforwork.com",
             "Your invite to [2026] Cloud Engineer (Azure) expires in 7 days",
             body.replace("We are pleased to invite you to participate in the assessment for the open position at "
                          "Velozient.", "This is a friendly reminder that you were previously invited."),
             html=HACKERRANK_HTML)
    run(steward.cycle(force=True))
    [task] = steward.db.query("SELECT * FROM tasks WHERE kind = 'assessment' AND title LIKE '%Cloud Engineer%'")
    assert task["status"] == "open" and task["origin"] == "steward"  # a task you tick off yourself, not a suggestion
    assert task["title"] == "Take the Velozient [2026] Cloud Engineer (Azure) assessment (HackerRank)"
    assert task["link"] == "https://www.hackerrank.com/tests/abc123/login?b=xyz"  # the button, not the FAQ
    assert task["due_at"] == "2030-10-23T16:50:00+00:00" and "duration 75 min" in task["details"]
    # Not answered by email (the platform's no-reply address), and listed with the deadlines.
    for d in steward.db.query("SELECT d.* FROM drafts d JOIN events e ON e.id = d.event_id WHERE e.sender_address "
                              "LIKE '%hackerrank%'"):
        assert not any(a["type"] == "send_email" for a in loads(d["actions_json"], []))
    log = [e["message"] for e in activity.recent(steward.db)]
    assert any(m.startswith("Assessment found: Take the Velozient") for m in log)
    assert any(m.startswith("Reminder for an assessment already in your tasks") for m in log)
    assert task["id"] in [t["id"] for t in tasks_mod.deadlines(steward.cfg, steward.db, days=3650)]


# -- reconciliation -----------------------------------------------------------------
def _pending(steward, channel: str) -> dict:
    return steward.db.query_one("SELECT * FROM drafts WHERE channel = ? AND status = 'pending' ORDER BY id",
                                (channel,))


def test_items_you_answered_yourself_are_closed(steward):
    run(steward.cycle(force=True))
    li, mail = _pending(steward, "linkedin"), _pending(steward, "email")
    li_event, mail_event = steward.db.get_event(li["event_id"]), steward.db.get_event(mail["event_id"])

    # You replied in LinkedIn itself, and from your own mailbox.
    data = sandbox_json(steward, "linkedin.json")
    conv = next(c for c in data["conversations"] if c["id"] == li_event["thread_key"])
    conv["messages"].append({"id": "m-mine", "from": "me", "text": "Thanks! Talk tomorrow.", "sent_at": now_iso()})
    _write(steward, "linkedin.json", data)
    box = sandbox_json(steward, "mailbox.json")
    box["sent_by_me"] = [{"uid": 1, "message_id": "<my-own-reply@example.test>", "to": [mail_event["sender_address"]],
                          "subject": f"Re: {mail_event['subject']}", "date": now_iso(),
                          "in_reply_to": loads(mail_event["raw_json"], {})["message_id"], "references": []}]
    _write(steward, "mailbox.json", box)

    summary = run(steward.cycle(force=True))
    assert summary["reconciled"] >= 2
    li_now, mail_now = steward.db.get_draft(li["id"]), steward.db.get_draft(mail["id"])
    assert li_now["status"] == "superseded" and li_now["status_reason"].startswith("You already replied on LinkedIn")
    assert mail_now["status"] == "superseded" and mail_now["status_reason"].startswith("You already replied by email")
    assert sandbox_json(steward, "linkedin.json")["sent"] == [] and sandbox_json(steward, "outbox.json")["sent"] == []
    assert steward.db.query_one("SELECT 1 FROM outbound WHERE external_id = '<my-own-reply@example.test>'")
    assert {e["payload"]["status"] for e in steward.ledger.entries("reconcile")} == {"superseded"}
    assert briefing.build(steward.cfg, steward.db)["counts"]["undecided"] == \
        steward.db.scalar("SELECT COUNT(*) FROM drafts WHERE status = 'pending'")

    # A reply Job Sourcer drafted that shows up in the conversation (sent by hand, or late by the toolkit) is done.
    other = _pending(steward, "linkedin")
    text = next(a for a in loads(other["actions_json"], []) if a["type"] == "send_linkedin")["payload"]["text"]
    steward.db.update("drafts", other["id"], {"status": "failed", "status_reason": "toolkit failed"})
    data = sandbox_json(steward, "linkedin.json")
    conv = next(c for c in data["conversations"] if c["id"] == steward.db.get_event(other["event_id"])["thread_key"])
    conv["messages"].append({"id": "m-ours", "from": "me", "text": text, "sent_at": now_iso()})
    _write(steward, "linkedin.json", data)
    run(steward.cycle(force=True))
    done = steward.db.get_draft(other["id"])
    assert done["status"] == "executed" and done["status_reason"].startswith("Sent: it is in the LinkedIn conversation")


# -- Re-execute and Discard ----------------------------------------------------------
def _app(workspace, hours_closed: bool):
    data = yaml.safe_load(workspace.read_text(encoding="utf-8"))
    if hours_closed:
        closed = (utcnow().astimezone(tz(data["profile"]["timezone"])).hour + 2) % 24
        data["linkedin"]["business_hours"] = f"{closed:02d}:00-{closed:02d}:01"
        workspace.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    client = TestClient(create_app(load_config(workspace), watch=False), base_url="http://127.0.0.1:8765")
    return client


def test_discard_and_reexecute_from_the_queue(workspace):
    with _app(workspace, hours_closed=True) as client:
        token = client.get("/").text.split('const TOKEN = "')[1].split('"')[0]
        h = {"X-Steward-Token": token}
        client.post("/api/poll", headers=h)
        b = client.get("/api/briefing").json()
        li = [v for v in b["needs_decision"] + b["high_priority"] if v["channel"] == "linkedin"]
        for v in li[:2]:
            # Fill in any [NEEDS YOUR INPUT] part first, as you would: approving with it left in is refused.
            actions = [{"payload": {"text": re.sub(r"\[NEEDS YOUR INPUT[^\]]*\]", "next month", a["payload"]["text"])}}
                       if a["type"] == "send_linkedin" else {} for a in v["actions"]]
            res = client.post(f"/api/drafts/{v['id']}/decision", json={"decision": "approve", "actions": actions},
                              headers=h)
            assert res.status_code == 200, res.text
        run_paced(workspace, [v["id"] for v in li[:2]])  # run by a rule (no Go): deferred until business hours
        keep, drop = li[0]["id"], li[1]["id"]
        q = {x["id"]: x for x in client.get("/api/queue").json()["items"]}
        assert q[keep]["can_reexecute"] and q[keep]["can_discard"] and q[keep]["status"] == "deferred"

        assert client.post(f"/api/drafts/{drop}/discard").status_code == 403  # needs the page token
        res = client.post(f"/api/drafts/{drop}/discard", headers=h).json()
        assert res["status"] == "discarded"
        q = {x["id"]: x for x in client.get("/api/queue").json()["items"]}
        assert q[drop]["status_label"] == "Discarded" and not q[drop]["can_reexecute"] and not q[drop]["can_discard"]
        assert client.post(f"/api/drafts/{drop}/reexecute", headers=h).status_code == 400

        res = client.post(f"/api/drafts/{keep}/reexecute", headers=h).json()
        assert res["status"] == "executed"
        q = {x["id"]: x for x in client.get("/api/queue").json()["items"]}
        assert q[keep]["status_label"] == "Done" and not q[keep]["can_discard"]
        sent = json.loads((load_config(workspace).sandbox_path / "linkedin.json").read_text(encoding="utf-8"))["sent"]
        assert len(sent) == 1  # the discarded one never went out
        cfg = load_config(workspace)
        s = Steward(cfg)
        assert [e["draft_id"] for e in s.ledger.entries("discard")] == [drop]
        s.db.close()


def test_replies_with_a_placeholder_are_never_sent(steward):
    run(steward.cycle(force=True))
    d = next(d for d in steward.db.query("SELECT * FROM drafts WHERE status = 'pending'")
             if "[NEEDS YOUR INPUT" in d["actions_json"])
    try:
        decisions.stage(steward.db, d["id"], "approve")
        raise AssertionError("approving a reply with a placeholder must be refused")
    except decisions.DecisionError as exc:
        assert "Fill in [NEEDS YOUR INPUT" in str(exc)
    # Even if one got queued some other way, the executor will not send it.
    steward.db.update("drafts", d["id"], {"status": "queued"})
    run(steward.go())
    assert steward.db.get_draft(d["id"])["status"] == "failed"
    assert "still contains [NEEDS YOUR INPUT" in steward.db.get_draft(d["id"])["status_reason"]
    assert sandbox_json(steward, "outbox.json")["sent"] == [] or all(
        "[NEEDS YOUR INPUT" not in m["body"] for m in sandbox_json(steward, "outbox.json")["sent"])
    assert all("[NEEDS YOUR INPUT" not in m.get("text", "") for m in sandbox_json(steward, "linkedin.json")["sent"])


def test_toolkit_queue_is_followed_and_reexecuted(workspace, tmp_path, monkeypatch):
    state = tmp_path / "toolkit_sends.json"
    queue = tmp_path / "toolkit_sends_queue.json"
    data = yaml.safe_load(workspace.read_text(encoding="utf-8"))
    data["profile"]["linkedin_url"] = "https://www.linkedin.com/in/alex-rivera-example/"
    data["linkedin"]["backend"] = "upstream"
    data["linkedin"]["upstream"] = {"command": sys.executable, "args": [str(FAKE)],
                                    "env": {"FAKE_LI_STATE": str(state), "FAKE_LI_MODE": "copilot"}, "tools": {}}
    workspace.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    s = Steward(load_config(workspace))
    run(s.cycle(force=True))
    draft = s.db.query_one("SELECT * FROM drafts WHERE channel = 'linkedin'")
    decisions.stage(s.db, draft["id"], "approve")
    run(s.go())
    assert s.db.get_draft(draft["id"])["status"] == "executed"  # handed to the toolkit (Copilot: waiting there)

    # Copilot mode: Re-execute cannot approve it for you, and says so.
    res = run(s.execute_now(draft["id"]))
    assert res["status"] == "waiting" and "Copilot" in res["reason"]

    # The toolkit failed it (outside its hours): the queue shows why, and Re-execute sends it again.
    queue.write_text(json.dumps({"q_1": {"status": "failed", "code": "OUTSIDE_BUSINESS_HOURS",
                                         "error": "Outside the configured window (9:00-18:00, weekdays only)."}}))
    s.db.kv_set("last_poll:linkedin", None)
    run(s.cycle())
    failed = s.db.get_draft(draft["id"])
    assert failed["status"] == "failed" and "its own business hours" in failed["status_reason"]
    res = run(s.execute_now(draft["id"]))
    assert res["status"] == "executed" and len(json.loads(state.read_text())) == 2

    # Later the toolkit reports it sent: Done.
    queue.write_text(json.dumps({"q_1": {"status": "failed"}, "q_2": {"status": "sent"}}))
    s.db.kv_set("last_poll:linkedin", None)
    run(s.cycle())
    done = s.db.get_draft(draft["id"])
    assert done["status"] == "executed" and done["status_reason"] == "Sent by the LinkedIn toolkit."
    s.db.close()


def test_items_the_position_moved_past_leave_the_briefing(steward):
    """Handled elsewhere: once they write again, you write to them on any channel, or the position closes,
    the item waiting for you is closed, whichever channel it came in on."""
    from steward import reconcile
    from steward.db import dumps
    from steward.timeutil import now_iso

    run(steward.cycle(force=True))
    pending = steward.db.query("SELECT * FROM drafts WHERE status = 'pending' AND opportunity_id IS NOT NULL "
                               "ORDER BY id")
    newer, closed = pending[0], next(d for d in pending if d["opportunity_id"] != pending[0]["opportunity_id"])
    steward.db.insert("events", {"source": "email", "external_id": "later-news", "thread_key": "<other-thread>",
                                 "received_at": now_iso(), "created_at": now_iso(), "status": "info", "raw_json": dumps({}),
                                 "opportunity_id": newer["opportunity_id"]})
    steward.db.update("opportunities", closed["opportunity_id"], {"stage": "withdrawn"})
    assert reconcile.overtaken(steward) >= 2
    assert "wrote again since" in steward.db.get_draft(newer["id"])["status_reason"]
    assert "position is closed" in steward.db.get_draft(closed["id"])["status_reason"]
    assert reconcile.overtaken(steward) == 0


def test_items_you_handled_yourself_elsewhere_leave_the_briefing(steward):
    """You answered a position yourself somewhere other than the item's own thread: in another conversation about
    the same position, or by email to its recruiter (new subject). The item leaves the briefing; nothing is sent."""
    run(steward.cycle(force=True))
    li = steward.db.query_one("SELECT * FROM drafts WHERE channel = 'linkedin' AND status = 'pending' AND "
                              "opportunity_id IS NOT NULL ORDER BY id")
    mail = steward.db.query_one("SELECT d.* FROM drafts d JOIN opportunities o ON o.id = d.opportunity_id WHERE "
                                "d.channel = 'email' AND d.status = 'pending' AND ifnull(o.recruiter_email, '') != '' "
                                "AND d.opportunity_id != ? ORDER BY d.id", (li["opportunity_id"],))
    assert li and mail

    # LinkedIn: a second conversation about the same position, where you wrote after their message.
    data = sandbox_json(steward, "linkedin.json")
    own = next(c for c in data["conversations"] if c["id"] == steward.db.get_event(li["event_id"])["thread_key"])
    data["conversations"].append({**own, "id": "conv-other-thread", "messages": [
        {"id": "m-mine-elsewhere", "from": "me", "text": "Answered you over here instead.", "sent_at": now_iso()}]})
    _write(steward, "linkedin.json", data)
    steward.db.execute("INSERT OR IGNORE INTO opportunity_threads (source, thread_key, opportunity_id) VALUES "
                       "('linkedin', 'conv-other-thread', ?)", (li["opportunity_id"],))
    # Email: a new message (new subject, no thread headers) to that position's recruiter.
    recruiter = steward.db.get_opportunity(mail["opportunity_id"])["recruiter_email"]
    box = sandbox_json(steward, "mailbox.json")
    box["sent_by_me"] = [{"uid": 1, "message_id": "<fresh-subject@example.test>", "to": [recruiter],
                          "subject": "Quick question", "date": now_iso(), "in_reply_to": "", "references": []}]
    _write(steward, "mailbox.json", box)

    run(steward.cycle(force=True))
    li_now, mail_now = steward.db.get_draft(li["id"]), steward.db.get_draft(mail["id"])
    assert li_now["status"] == "superseded", li_now["status_reason"]
    assert "another conversation about the same position" in li_now["status_reason"]
    assert mail_now["status"] == "superseded" and mail_now["status_reason"].startswith("You already replied by email")
    assert sandbox_json(steward, "linkedin.json")["sent"] == [] and sandbox_json(steward, "outbox.json")["sent"] == []
    waiting = {v["id"] for v in briefing.build(steward.cfg, steward.db)["needs_decision"] +
               briefing.build(steward.cfg, steward.db)["high_priority"]}
    assert li["id"] not in waiting and mail["id"] not in waiting


def test_a_chat_item_answered_by_email_leaves_the_briefing(steward):
    run(steward.cycle(force=True))
    li = steward.db.query_one("SELECT * FROM drafts WHERE channel = 'linkedin' AND status = 'pending' AND "
                              "opportunity_id IS NOT NULL ORDER BY id")
    steward.db.update("opportunities", li["opportunity_id"], {"recruiter_email": "recruiter@li-company.test"})
    box = sandbox_json(steward, "mailbox.json")
    box["sent_by_me"] = [{"uid": 1, "message_id": "<by-mail@example.test>", "to": ["recruiter@li-company.test"],
                          "subject": "Following up", "date": now_iso(), "in_reply_to": "", "references": []}]
    _write(steward, "mailbox.json", box)
    run(steward.cycle(force=True))
    now = steward.db.get_draft(li["id"])
    assert now["status"] == "superseded" and now["status_reason"].startswith("You already answered this yourself by email")
