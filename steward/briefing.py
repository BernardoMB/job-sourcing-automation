"""The briefing: what happened while you were away, and what needs your judgment.

Sections, in the order you see them:
  High priority            salary, offer stage, missing CV evidence, low confidence
  Needs your decision      everything else that waits for you
  Follow-ups               nudges on quiet threads and stale positions: their own tab, out of the briefing
  Handled automatically    actions taken under rules you activated (you can override)
  Suggested automation     rules and preferences the learner proposes
  Upcoming meetings        job-search meetings in the next 7 days, with join links
  Pipeline                 every opportunity by stage
"""

from __future__ import annotations

import re
from typing import Any

from steward import availability
from steward import tasks as tasks_mod
from steward import work_queue
from steward.agents.router import calibration
from steward.config import Config
from steward.db import Database, loads
from steward.modality import modality_in
from steward.rules import rule_view
from steward.taxonomy import STAGES, TIER_LABELS, stage_label
from steward.timeutil import ago, fmt_local, parse_iso, tz, utcnow

OPEN = ("pending", "approved", "edited", "rejected")
_MODALITY = re.compile(r"\b(?:100\s*%\s*)?(?:fully\s+)?(?:remote|remoto|hybrid|h[ií]brido|on-?site|presencial|"
                       r"in[- ]office|wfh|work from home)\b(?:\s*\((?:[^)]*)\))?", re.I)


def _place(text: str) -> str:
    """Where the company is, without the work arrangement ("Remote - Mexico City" -> "Mexico City")."""
    place = re.sub(r"\(\s*\)", "", _MODALITY.sub("", text or ""))
    return re.sub(r"^[\s,;:/|·–-]+|[\s,;:/|·–-]+$", "", re.sub(r"\s*[,;/|·–-]\s*(?=[,;/|·–-])", "", place)).strip()


def contact_date(when: str | None, tz_name: str) -> str:
    """When they reached out (the message behind a decision item), as "Thu Dec 3, 5:13 PM"; the year is added
    when it is not this year."""
    d = parse_iso(when)
    if d is None:
        return ""
    local, now = d.astimezone(tz(tz_name)), utcnow().astimezone(tz(tz_name))
    year = f", {local.year}" if local.year != now.year else ""
    return f"{local.strftime('%a %b')} {local.day}{year}, {local.strftime('%I:%M %p').lstrip('0')}"


def _person(name: Any) -> str:
    name = " ".join(str(name or "").split())
    return name if name and "@" not in name and not any(ch.isdigit() for ch in name) else ""


def known_people(db: Database, d: dict[str, Any], cls: dict[str, Any], event: dict[str, Any],
                 opp: dict[str, Any] | None, own_name: str = "") -> list[str]:
    """Full names (first and last) of the people in this conversation, from the opportunity, the message, and
    every earlier message in the same thread or about the same opportunity. A first name two known people share
    is left out: it cannot be completed safely. The candidate's own name is never included."""
    names = [(opp or {}).get("recruiter_name"), cls.get("recruiter_name"), event.get("sender_name")]
    names += [r["sender_name"] for r in db.query(
        "SELECT DISTINCT sender_name FROM events WHERE (thread_key = ? AND thread_key != '') OR "
        "(opportunity_id IS NOT NULL AND opportunity_id = ?) LIMIT 60",
        (event.get("thread_key") or "", d.get("opportunity_id")))]
    own = (own_name.split() or [""])[0].casefold()
    full: dict[str, set[str]] = {}
    for n in map(_person, names):
        if len(n.split()) >= 2 and n.split()[0].casefold() != own:
            full.setdefault(n.split()[0].casefold(), set()).add(n)
    out = []
    for first, found in full.items():
        longest = max(found, key=len)
        if all(longest.startswith(f) for f in found):  # "Dana Kimura" and "Dana Kimura Ross" agree
            out.append(longest)
    return out


def full_name(name: Any, people: list[str]) -> str:
    """A first name completed with the last name when this conversation knows it ("Dana" -> "Dana Kimura")."""
    name = _person(name) or str(name or "").strip()
    if len(name.split()) != 1:
        return name
    return next((p for p in people if p.split()[0].casefold() == name.casefold()), name)


def with_last_names(text: str, people: list[str]) -> str:
    """Every mention of a known person by first name alone gets the last name ("Recruiter Dana asks" ->
    "Recruiter Dana Kimura asks"). For what the candidate reads in the app, never for replies."""
    for p in people:
        first, rest = p.split(" ", 1)
        text = re.sub(rf"\b{re.escape(first)}\b(?!\s+{re.escape(rest.split()[0])})", p, text or "")
    return text


def facts(db: Database, d: dict[str, Any], cls: dict[str, Any], event: dict[str, Any],
          opp: dict[str, Any] | None, people: list[str] | None = None) -> dict[str, str]:
    """Company, sender, position, salary, company location and job modality for a decision item's pills. Salary,
    location and modality fall back to what earlier messages about the same opportunity said."""
    opp = opp or {}
    earlier: list[dict[str, Any]] = []
    if d.get("opportunity_id") and not all(cls.get(k) for k in ("salary", "location", "modality")):
        for row in db.query("SELECT analysis_json FROM drafts WHERE opportunity_id = ? AND id != ? ORDER BY id DESC",
                            (d["opportunity_id"], d["id"])):
            earlier.append((loads(row["analysis_json"], {}) or {}).get("classification", {}) or {})

    def first(*values: Any) -> str:
        return next((str(v).strip() for v in values if v and str(v).strip()), "")

    return {
        "company": first(opp.get("company"), cls.get("company")),
        "recruiter": full_name(first(cls.get("recruiter_name"), event.get("sender_name"), opp.get("recruiter_name")),
                               people or []),
        "position": first(opp.get("role"), cls.get("role"), *(c.get("role") for c in earlier)),
        "salary": first(cls.get("salary"), *(c.get("salary") for c in earlier)),
        "location": first(*(_place(x) for x in (cls.get("location"), opp.get("location"),
                                                *(c.get("location") for c in earlier)))),
        "modality": _modality(db, d, cls, event, earlier),
    }


def _modality(db: Database, d: dict[str, Any], cls: dict[str, Any], event: dict[str, Any],
              earlier: list[dict[str, Any]]) -> str:
    """remote, hybrid, onsite, or "" when nobody stated it: what the classifier read, else the words of this
    message, else those of earlier messages in the conversation (newest first)."""
    known = next((c["modality"] for c in (cls, *earlier) if c.get("modality")), "")
    if known:
        return known
    texts = [cls.get("role"), cls.get("location"), event.get("subject"), event.get("body_text")]
    found = next((m for m in map(modality_in, texts) if m), "")
    if found:
        return found
    for row in db.query(
            "SELECT subject, body_text FROM events WHERE id != ? AND ((thread_key = ? AND thread_key != '') OR "
            "(opportunity_id IS NOT NULL AND opportunity_id = ?)) ORDER BY id DESC LIMIT 30",
            (d.get("event_id") or 0, event.get("thread_key") or "", d.get("opportunity_id"))):
        found = modality_in(row["subject"]) or modality_in(row["body_text"])
        if found:
            return found
    return ""


_TITLE_MAX = 70
# A title for items whose message was read before titles existed (or without Claude), from its categories.
_TITLES = {
    "offer": "Sent you an offer", "negotiation": "Negotiating the terms", "rejection": "Not moving forward",
    "role_pitch": "New role", "interview_request": "Proposes a time to talk", "calendar_invite": "Invites you to a meeting",
    "meeting_change": "Meeting changed", "call_notification": "Called you",
    "availability_request": "Asks for your availability", "salary_question": "Asks about your salary expectations",
    "relocation_question": "Asks about relocation or on-site work", "work_authorization": "Asks about your work authorization",
    "notice_period": "Asks when you can start", "tech_question": "Asks about your skills",
    "experience_question": "Asks about your experience", "references_background": "Asks for references or documents",
    "status_update": "Update on the process", "logistics": "Interview logistics",
}


def card_title(d: dict[str, Any], cls: dict[str, Any], event: dict[str, Any], tz_name: str) -> str:
    """The short title of a decision item: what they want or what happened. The company, person, position and the
    rest are pills right above it, so they are not repeated here; the full summary is inside the card."""
    raw = loads(event.get("raw_json"), {}) or {}
    cats = [c for c in cls.get("categories", []) or [] if c in _TITLES]
    subject = re.sub(r"^((re|fwd?|rv)\s*:\s*)+", "", (event.get("subject") or "").strip(), flags=re.I)
    if raw.get("review"):
        title = "Ask if the position is still open"
    elif raw.get("follow_up"):
        sent = parse_iso((raw.get("last_outbound") or {}).get("sent_at"))
        title = "No reply" + (f" since {sent.astimezone(tz(tz_name)).strftime('%b')} {sent.astimezone(tz(tz_name)).day}"
                              if sent else " since your last message")
    elif cls.get("title"):
        title = cls["title"]
    elif raw.get("change") and subject:
        title = subject  # "Cancelled: Technical interview"
    elif cats:
        cats.sort(key=lambda c: c != "role_pitch")  # the new role first, then what they ask, in the order read
        title = _TITLES[cats[0]]
        if len(cats) > 1:
            title += ", " + _TITLES[cats[1]][0].lower() + _TITLES[cats[1]][1:]
    else:
        title = subject or d.get("summary") or "Message"
    title = " ".join(title.split()).rstrip(".")
    return title if len(title) <= _TITLE_MAX else title[:_TITLE_MAX].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"


def draft_view(cfg: Config, db: Database, d: dict[str, Any]) -> dict[str, Any]:
    event = db.get_event(d["event_id"]) or {}
    analysis = loads(d["analysis_json"], {}) or {}
    cls = analysis.get("classification", {}) or {}
    sched = analysis.get("schedule", {}) or {}
    review = analysis.get("review", {}) or {}
    evidence = analysis.get("evidence", {}) or {}
    actions = loads(d["final_actions_json"], None) or loads(d["actions_json"], []) or []
    opp = db.get_opportunity(d["opportunity_id"])
    hard = set(cfg.autonomy.hard_escalate_categories) | {"offer", "negotiation"}
    blocked = sorted(set(cls.get("categories", [])) & hard)
    rule = db.get_rule(d["matched_rule_id"]) if d["matched_rule_id"] else None
    people = known_people(db, d, cls, event, opp, cfg.profile.name)  # full names for what you read, not replies
    return {
        "id": d["id"],
        "channel": d["channel"],
        "title": with_last_names(card_title(d, cls, event, cfg.profile.timezone), people),
        "summary": with_last_names(d["summary"], people),
        "status": d["status"],
        "status_reason": d.get("status_reason"),
        "priority": d["priority"],
        "priority_score": d.get("priority_score") or 0,
        "priority_why": loads(d.get("priority_why_json"), []) or [],
        "route": d["route"],
        "route_label": TIER_LABELS.get(d["route"], d["route"]),
        "band": d["routing_band"],
        "confidence": d["confidence"],
        "job_advancement": d["job_advancement"],
        "risk": d["risk_level"],
        "reasons": loads(d["route_reasons_json"], []),
        "created_ago": ago(d["created_at"]),
        "created_at": d["created_at"],
        "executed_at": d.get("executed_at"),
        "event": {
            "source": event.get("source"),
            "sender_name": full_name(event.get("sender_name"), people),
            "sender_address": event.get("sender_address"),
            "subject": event.get("subject"),
            "body": event.get("body_text"),
            "received": fmt_local(event.get("received_at"), cfg.profile.timezone),
            "received_at": event.get("received_at"),
            "contacted": contact_date(event.get("received_at"), cfg.profile.timezone),
            "contacted_ago": ago(event.get("received_at")) if event.get("received_at") else "",
        },
        "actions": actions,
        "original_actions": loads(d["actions_json"], []),
        "categories": cls.get("categories", []),
        # A follow-up Job Sourcer wrote itself (a quiet thread, a stale position), not a recruiter's message.
        "follow_up": bool((loads(event.get("raw_json"), {}) or {}).get("follow_up")),
        "questions": cls.get("questions", []),
        "technologies": cls.get("technologies", []),
        "evidence": evidence.get("items", []),
        "fit": evidence.get("fit", []),
        "schedule": {
            "kind": sched.get("kind"),
            "slots": [s.get("label") for s in sched.get("slots", [])],
            "checks": sched.get("checks", []),
            "accepted": sched.get("accepted_label"),
            # When the offered times were last confirmed free on your live Google Calendar.
            "calendar_checked": ago(max(filter(None, [db.kv_get(availability.CHECKED_KEY, ""), d["created_at"]])))
            if sched.get("slots") else "",
        },
        "review": {"verdict": review.get("verdict"), "issues": review.get("issues", []), "risks": review.get("risks", [])},
        "preferences_used": analysis.get("preferences_used", []),
        "examples_used": analysis.get("examples_used", 0),
        "rule": {"id": rule["id"], "name": rule["name"], "tier": rule["tier"]} if rule else None,
        "shadow_rules": loads(d["shadow_rule_ids_json"], []),
        "opportunity": {"id": opp["id"], "company": opp["company"], "role": opp["role"],
                        "stage": stage_label(opp["stage"])} if opp else None,
        "facts": facts(db, d, cls, event, opp, people),
        "tasks": tasks_mod.for_event(cfg, db, d["event_id"]),
        "revised": bool(d.get("revised_from")),
        "instruction": analysis.get("instruction", ""),
        "dont_ask": {
            "allowed": not blocked,
            "blocked_reason": ("Job Sourcer always asks you about " + ", ".join(b.replace("_", " ") for b in blocked))
            if blocked else "",
            "categories": [c for c in cls.get("categories", []) if c != "not_recruiter"],
            "technologies": cls.get("technologies", []),
            "sender": event.get("sender_address", ""),
            "company": cls.get("company", ""),
        },
    }


def is_follow_up(view: dict[str, Any]) -> bool:
    """A follow-up Job Sourcer drafted itself on a quiet thread or a stale position. A recruiter's own message
    stays in the briefing even when it is itself a follow-up ("just checking in, when are you free?")."""
    return bool(view.get("follow_up"))


def build(cfg: Config, db: Database, meetings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    last_go = db.kv_get("last_go_at")
    open_drafts = db.query(f"SELECT * FROM drafts WHERE status IN {OPEN} ORDER BY id")
    views = [draft_view(cfg, db, d) for d in open_drafts]
    views.sort(key=lambda v: (-(v["priority_score"] or 0), v["id"]))
    # Follow-ups Job Sourcer wrote itself (a quiet thread, a stale position) wait in their own tab.
    follow_ups = [v for v in views if is_follow_up(v)]
    briefing = [v for v in views if not is_follow_up(v)]
    high = [v for v in briefing if v["priority"] == "high"]
    normal = [v for v in briefing if v["priority"] != "high"]
    auto_rows = db.query("SELECT * FROM drafts WHERE status = 'executed' AND route != 'ask' "
                         "AND acknowledged_at IS NULL ORDER BY executed_at DESC")
    handled = [draft_view(cfg, db, d) for d in auto_rows if d["route"] == "auto_approve"]
    silent = [draft_view(cfg, db, d) for d in auto_rows if d["route"] == "auto_send"]
    in_flight = [draft_view(cfg, db, d) for d in db.query(
        "SELECT * FROM drafts WHERE status IN ('queued', 'executing', 'deferred', 'failed') ORDER BY id")]
    proposals = db.query("SELECT * FROM proposals WHERE status IN ('open', 'info') ORDER BY id DESC")
    for p in proposals:
        p["payload"] = loads(p.pop("payload_json"), {})
    fyi = db.query("SELECT id, source, sender_name, subject, classification_json, received_at FROM events "
                   "WHERE status = 'info' AND (processed_at > ? OR ? IS NULL) ORDER BY received_at DESC LIMIT 20",
                   (last_go or "", last_go))
    for f in fyi:
        f["summary"] = (loads(f.pop("classification_json"), {}) or {}).get("summary") or f["subject"]
        f["received"] = fmt_local(f.pop("received_at"), cfg.profile.timezone)
    # Personal WhatsApp chats are ignored completely: not even counted.
    ignored = db.scalar("SELECT COUNT(*) FROM events WHERE status = 'ignored' AND source != 'whatsapp'") or 0
    opps = db.query("SELECT * FROM opportunities ORDER BY updated_at DESC")
    by_stage = {s: 0 for s in STAGES}
    for o in opps:
        by_stage[o["stage"]] = by_stage.get(o["stage"], 0) + 1
        o["stage_label"] = stage_label(o["stage"])
        o["last_contact"] = ago(max(o.get("last_inbound_at") or "", o.get("last_outbound_at") or "") or None)
        if not o.get("last_action"):  # positions from before the Last action column: best guess from the dates
            sent = (o.get("last_outbound_at") or "") > (o.get("last_inbound_at") or "")
            o["last_action"] = ("Rejected: they are not moving forward" if o["stage"] == "closed_lost"
                                else "Reply sent" if sent else "Message received" if o.get("last_inbound_at") else "")
            o["last_action_at"] = max(o.get("last_inbound_at") or "", o.get("last_outbound_at") or "") or None
        o["last_action_ago"] = ago(o.get("last_action_at")) if o.get("last_action_at") else ""
    rules = [rule_view(r) for r in db.query("SELECT * FROM rules WHERE status != 'retired' ORDER BY id")]
    last_cycle = db.kv_get("last_cycle", {}) or {}
    deadlines = tasks_mod.deadlines(cfg, db)
    staged = sum(1 for v in views if v["status"] in ("approved", "edited", "rejected"))
    return {
        "generated_for": cfg.profile.name,
        "timezone": cfg.profile.timezone,
        "last_go_at": last_go,
        "last_go_ago": ago(last_go) if last_go else "never",
        "last_cycle": last_cycle,
        "counts": {
            "waiting": len(views),
            "undecided": sum(1 for v in briefing if v["status"] == "pending"),
            "follow_ups": sum(1 for v in follow_ups if v["status"] == "pending"),
            "staged": staged,
            "high_priority": len(high),
            "handled_automatically": len(handled),
            "handled_silently": len(silent),
            "in_flight": len(in_flight),
            **work_queue.go_counts(db),  # what Go runs now, what waits, what failed
            "tasks_open": db.scalar("SELECT COUNT(*) FROM tasks WHERE status = 'open'") or 0,
            "tasks_suggested": db.scalar("SELECT COUNT(*) FROM tasks WHERE status = 'suggested'") or 0,
            "tasks_due_soon": sum(1 for t in deadlines if t["due_soon"] or t["overdue"]),
            "suggestions": sum(1 for p in proposals if p["status"] == "open"),
            "ignored": ignored,
        },
        "high_priority": high,
        "needs_decision": normal,
        "follow_ups": follow_ups,
        "handled_automatically": handled,
        "handled_silently": silent,
        "in_flight": in_flight,
        "suggestions": proposals,
        "fyi": fyi,
        "upcoming": meetings or [],
        "deadlines": deadlines,
        "pipeline": {"by_stage": by_stage, "opportunities": opps, "stale_days": cfg.autonomy.follow_up_after_days},
        "rules": rules,
        "calibration": calibration(db, cfg),
        "llm": {
            "provider": {"claude-code": "Claude subscription (via Claude Code)", "anthropic": "Claude API",
                         "grok": "Grok", "offline": "offline demo"}.get(cfg.llm.provider, cfg.llm.provider),
            "model": {"claude-code": cfg.llm.claude_code_model, "anthropic": cfg.llm.model,
                      "grok": cfg.llm.grok_model}.get(cfg.llm.provider, "heuristics"),
            "paused": _paused(db),
        },
    }


def _paused(db: Database) -> dict[str, Any] | None:
    pause = db.kv_get("llm_paused")
    until = parse_iso((pause or {}).get("until"))
    return pause if until and until > utcnow() else None
