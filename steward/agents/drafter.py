"""Drafting subagent: writes the reply in your voice, optimized for landing the job."""

from __future__ import annotations

import re
from typing import Any

from steward.agents.base import AgentContext, block, call_llm, clamp
from steward.agents.classifier import render_thread
from steward.agents.prompts import CRITIQUE_SYSTEM, DRAFT_SYSTEM
from steward.llm.schemas import CRITIQUE_SCHEMA, DRAFT_SCHEMA
from steward.taxonomy import stage_label


def contact_details(cfg: Any) -> tuple[str, str]:
    """Your email and phone, as Setup has them; the phone falls back to the linked WhatsApp account's number."""
    phone = (cfg.profile.phone or "").strip()
    if not phone and cfg.whatsapp.backend == "upstream":
        from steward import whatsapp_link

        phone = whatsapp_link.own_number(whatsapp_link.folder_of(cfg))
    return (cfg.profile.email or "").strip(), phone


_EMAIL_ASK = re.compile(r"e-?mail|correo", re.I)
_PHONE_ASK = re.compile(r"phone|tel[eé]fono|celular|m[oó]vil|mobile|whats\s?app\s+number|n[uú]mero\s+(?:de\s+)?"
                        r"(?:tel|cel|whats|contacto)", re.I)
_CONTACT_ASK = re.compile(r"contact|contacto|reach you|localizarte|comunicarnos|medio", re.I)
# Asking whether something reached them ("confirm the invite reached your email") is not asking for the address.
_NOT_A_REQUEST = re.compile(r"confirm|\bcheck|\bwhether\b|\barriv|\breached\b|\bgot (?:it|the)\b|lleg[oó]|"
                            r"\bsi (?:te|le|ya)\b|revis", re.I)
_SPANISH = re.compile(r"[áéíóúñ¿]|\b(?:tu|su|de|para|correo)\b", re.I)


def fill_contact_placeholders(text: str, email: str, phone: str) -> str:
    """[NEEDS YOUR INPUT: ...] placeholders that only ask for the candidate's email, phone, or how to reach them
    are filled from Setup: Job Sourcer already knows them, so the candidate is never asked."""
    from steward.decisions import PLACEHOLDER

    def fill(m: re.Match[str]) -> str:
        ask = m.group(0)
        if _NOT_A_REQUEST.search(ask):
            return ask
        es = bool(_SPANISH.search(ask))
        wants_mail, wants_phone = bool(_EMAIL_ASK.search(ask)), bool(_PHONE_ASK.search(ask))
        if _CONTACT_ASK.search(ask) or (wants_mail and wants_phone):
            both = [x for x in ((("correo: " if es else "email: ") + email) if email else "",
                                ("WhatsApp: " + phone) if phone else "") if x]
            return (" o " if es else " or ").join(both) if both else ask
        if wants_mail and email:
            return email
        if wants_phone and phone:
            return phone
        return ask

    return PLACEHOLDER.sub(fill, text or "")


def profile_block(ctx: AgentContext) -> dict[str, Any]:
    p = ctx.cfg.profile
    email, phone = contact_details(ctx.cfg)
    return {
        "name": p.name,
        "email": email,
        "phone": phone,
        "headline": p.headline,
        "target_roles": p.target_roles,
        "preferred_locations": p.preferred_locations,
        "remote_preference": p.remote_preference,
        "work_authorization": p.work_authorization,
        "notice_period": p.notice_period,
        "relocation": p.relocation,
        "salary_policy": p.salary_policy,
        "facts": p.facts,
        "signature": p.signature or p.name,
        "linkedin_url": p.linkedin_url,
    }


def daily_lines(slots: list[dict[str, Any]]) -> list[str]:
    """Free windows as one compact line per day ("Mon Dec 7: 9:45 AM - 10:45 AM, 11:45 AM - 9:00 PM"), with the
    time zone stated once, in the first line."""
    days: dict[str, list[str]] = {}
    for s in slots:
        if s.get("day") and s.get("hours"):
            days.setdefault(s["day"], []).append(s["hours"])
        else:  # windows from before days were grouped
            days.setdefault(s["label"], [])
    zone = next((s.get("zone") for s in slots if s.get("zone")), "")
    lines = [f"{day}: {', '.join(hours)}" if hours else day for day, hours in days.items()]
    return ([f"Times in {zone}:"] if zone and lines else []) + lines


def schedule_block(sched: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": sched.get("kind"),
        "meaning": {
            "none": "No scheduling needed.",
            "accept_proposed": "A time the recruiter proposed is free. Confirm it.",
            "conflict_counter": "None of the proposed times work. Politely decline them and offer the slots.",
            "propose_slots": "Offer these slots for a call.",
            "invite_accept": "The invitation fits the calendar and will be accepted.",
            "invite_conflict": "The invitation conflicts. Ask to move it and offer the slots.",
            "invite_added": "The meeting is already on the candidate's calendar at accepted_time: the recruiter "
                            "booked it there, or moved it there. Just thank them (for rescheduling, if they moved "
                            "it) and confirm the time. Never say the candidate is busy or has a conflict then, and "
                            "never propose or book another time.",
            "unknown": "Availability is unknown. Do not commit to any time.",
        }.get(sched.get("kind", "none"), ""),
        "accepted_time": sched.get("accepted_label", ""),
        "calendar_invite_will_be_sent": bool(sched.get("booking")),
        "slots": daily_lines(sched["slots"]) if any(s.get("daily") for s in sched.get("slots", []))
        else [s["label"] for s in sched.get("slots", [])],
        **({"slots_are": "The candidate's free hours for each of their next working days, one line per day, with "
                         "the time zone on the first line. List every line exactly as given (translate only the "
                         "day names when replying in another language), and ask which day and time suits them."}
           if any(s.get("daily") for s in sched.get("slots", [])) else {}),
        "checked": [{"time": c.get("label"), "ok": c.get("ok", c.get("free")), "problems": c.get("problems", [])}
                    for c in sched.get("checks", [])],
    }


def opportunity_block(opp: dict[str, Any] | None) -> dict[str, Any]:
    if not opp:
        return {"known": False}
    return {"known": True, "company": opp.get("company"), "role": opp.get("role"),
            "stage": stage_label(opp.get("stage", "new")), "notes": opp.get("notes") or ""}


async def draft(
    ctx: AgentContext,
    event: dict[str, Any],
    thread: list[dict[str, Any]],
    cls: dict[str, Any],
    evidence: dict[str, Any],
    sched: dict[str, Any],
    opp: dict[str, Any] | None,
    preferences: list[str],
    examples: list[dict[str, Any]],
    instruction: str = "",
) -> dict[str, Any]:
    user = "\n\n".join([
        block("channel", event["source"]),
        block("candidate_profile", profile_block(ctx)),
        block("opportunity", opportunity_block(opp)),
        block("thread_history", render_thread(thread)),
        block("message", f"From: {event.get('sender_name')} <{event.get('sender_address')}>\n"
                         f"Subject: {event.get('subject') or ''}\n\n{event.get('body_text') or ''}"),
        block("classification", {k: cls.get(k) for k in ("summary", "categories", "questions", "company", "role",
                                                         "candidate_tasks")}),
        block("cv_evidence", {"answers": evidence.get("items", []), "fit": evidence.get("fit", [])}),
        block("schedule", schedule_block(sched)),
        block("preferences", preferences or ["(none yet)"]),
        block("examples", examples or ["(no similar past decisions yet)"]),
        *([block("candidate_instruction", instruction)] if instruction else []),
    ])
    context = {"event": event, "classification": cls, "evidence": evidence, "schedule": sched,
               "opportunity": opp, "preferences": preferences, "examples": examples, "instruction": instruction}
    out = await call_llm(ctx, "draft", "drafter", event.get("id"), DRAFT_SYSTEM, user, DRAFT_SCHEMA, context)
    out["confidence"] = clamp(out.get("confidence"), default=0.5)
    for key in ("answered_questions", "unanswered_questions", "commitments"):
        out[key] = [str(x) for x in out.get(key, []) or []]
    email, phone = contact_details(ctx.cfg)
    out["reply_body"] = fill_contact_placeholders(str(out.get("reply_body", "")).strip(), email, phone)
    out["reply_subject"] = str(out.get("reply_subject", "")).strip()
    known = [x for x in (email, phone) if x]  # never list your own email or phone as something to fill in
    out["unanswered_questions"] = [q for q in out["unanswered_questions"]
                                   if not (known and fill_contact_placeholders(f"[NEEDS YOUR INPUT: {q}]", email, phone)
                                           != f"[NEEDS YOUR INPUT: {q}]")]
    return out


async def critique(
    ctx: AgentContext,
    event: dict[str, Any],
    cls: dict[str, Any],
    drafted: dict[str, Any],
    evidence: dict[str, Any],
    sched: dict[str, Any],
    opp: dict[str, Any] | None,
) -> dict[str, Any]:
    user = "\n\n".join([
        block("message", f"From: {event.get('sender_name')}\nSubject: {event.get('subject') or ''}\n\n"
                         f"{event.get('body_text') or ''}"),
        block("classification", {k: cls[k] for k in ("categories", "questions", "stage_signal")}),
        block("opportunity", opportunity_block(opp)),
        block("candidate_profile", profile_block(ctx)),
        block("cv_evidence", {"answers": evidence.get("items", []), "fit": evidence.get("fit", [])}),
        block("schedule", schedule_block(sched)),
        block("draft", {"subject": drafted.get("reply_subject"), "body": drafted.get("reply_body"),
                        "unanswered_questions": drafted.get("unanswered_questions"),
                        "commitments": drafted.get("commitments")}),
    ])
    context = {"event": event, "classification": cls, "draft": drafted, "evidence": evidence, "schedule": sched}
    out = await call_llm(ctx, "critique", "critic", event.get("id"), CRITIQUE_SYSTEM, user, CRITIQUE_SCHEMA, context)
    out["job_advancement_score"] = clamp(out.get("job_advancement_score"), default=0.5)
    out["confidence"] = clamp(out.get("confidence"), default=0.5)
    if out.get("verdict") not in ("send", "revise", "escalate"):
        out["verdict"] = "escalate"
    out["issues"] = [str(x) for x in out.get("issues", []) or []]
    out["risks"] = [str(x) for x in out.get("risks", []) or []]
    return out
