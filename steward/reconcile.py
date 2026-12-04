"""Reconciliation: is each open item still needed?

You can always bypass Job Sourcer: answer a recruiter yourself on LinkedIn, on
WhatsApp, or by email, or answer an invitation in your calendar. On every check, the open items
of each source that was just checked are compared with what really happened:

- LinkedIn and WhatsApp: the conversation shows a message from you after theirs.
  If it is the reply Job Sourcer drafted, the item is done; otherwise you answered
  yourself and the item is closed (nothing is sent). A message you wrote yourself in
  any other conversation about the same position closes it too.
- Email: your Sent folder has a reply to that thread (or to that person, same
  subject), to any other email thread of the same position, or any mail to that
  position's recruiter, that Job Sourcer did not send: closed. This covers items that
  came in on LinkedIn or WhatsApp as well.
- Items drafted in this cycle (a message read late) are checked right away, on every
  connected source, whether or not it was due.
- Calendar: you already answered the invitation: closed.
- Replies handed to the linkedin-toolkit are synced with its queue: sent, failed
  (with its reason), or rejected.
- Any source, every check: an item waiting for you is closed once its position has
  moved past it: the position is closed, the meeting it is about is over, they wrote
  again since, or you have written to them since (on any channel).

Every closed item says why (Queue and Logs tabs) and goes to the ledger.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from steward import activity, pipeline
from steward.db import loads
from steward.mcp_hub import ExecutorCapability, MCPHub, MCPToolError
from steward.taxonomy import CLOSED_STAGES, STAGES
from steward.timeutil import fmt_local, now_iso, parse_iso, to_iso, utcnow

OPEN = ("pending", "approved", "edited", "rejected", "queued", "deferred", "failed")
CHANNEL_NAMES = {"email": "email", "linkedin": "LinkedIn", "whatsapp": "WhatsApp"}


def _actions(draft: dict[str, Any]) -> list[dict[str, Any]]:
    return [a for a in (loads(draft["final_actions_json"], None) or loads(draft["actions_json"], []))
            if not a.get("skip")]


def _same_text(a: str, b: str) -> bool:
    norm = lambda s: re.sub(r"\s+", " ", (s or "")).strip().lower()[:120]  # noqa: E731
    return bool(norm(a)) and norm(a) == norm(b)


def _subject(s: str) -> str:
    return re.sub(r"^((re|fwd?|aw|rv)\s*:\s*)+", "", (s or "").strip(), flags=re.IGNORECASE).lower()


def close(st, draft: dict[str, Any], reason: str, status: str = "superseded", level: str = "info",
          kind: str = "reconcile") -> None:
    """Take an item out of the queue for good, saying why (ledger kind: reconcile, or discard when you chose to)."""
    st.db.update("drafts", draft["id"], {"status": status, "status_reason": reason, "closed_at": now_iso()})
    st.db.execute("UPDATE executions SET status = 'discarded', updated_at = ? WHERE draft_id = ? AND status = "
                  "'deferred'", (now_iso(), draft["id"]))
    st.ledger.append(kind, {"status": status, "reason": reason, "previous_status": draft["status"],
                            "summary": draft["summary"], "actions": [a["type"] for a in _actions(draft)]},
                     event_id=draft["event_id"], draft_id=draft["id"])
    activity.record(st.db, "reconcile" if kind == "reconcile" else "action", f"{draft['summary']}: {reason}", level,
                    draft_id=draft["id"], event_id=draft["event_id"])


def _mark_sent(st, draft: dict[str, Any], reason: str, action_type: str = "send_linkedin") -> None:
    st.db.update("drafts", draft["id"], {"status": "executed", "status_reason": reason,
                                          "executed_at": draft["executed_at"] or now_iso()})
    st.db.execute("UPDATE executions SET status = 'success', updated_at = ? WHERE draft_id = ? AND action_type = ? "
                  "AND status != 'success'", (now_iso(), draft["id"], action_type))
    st.ledger.append("reconcile", {"status": "executed", "reason": reason, "previous_status": draft["status"],
                                   "summary": draft["summary"]}, event_id=draft["event_id"], draft_id=draft["id"])
    activity.record(st.db, "reconcile", f"{draft['summary']}: {reason}", draft_id=draft["id"], event_id=draft["event_id"])


def _record_manual(st, draft: dict[str, Any], channel: str, thread_key: str, recipient: str, subject: str, body: str,
                   external_id: str, sent_at: str) -> None:
    if external_id and st.db.query_one("SELECT 1 FROM outbound WHERE external_id = ?", (external_id,)):
        return
    st.db.insert("outbound", {"draft_id": None, "channel": channel, "thread_key": thread_key, "recipient": recipient,
                              "subject": subject, "body": body, "external_id": external_id, "sent_at": sent_at})
    if channel == "email" and external_id and thread_key:
        st.db.execute("INSERT OR IGNORE INTO message_ids (message_id, thread_key) VALUES (?, ?)",
                      (external_id, thread_key))
    pipeline.record_outbound(st.db, draft["opportunity_id"], f"You replied yourself on {channel}")
    pipeline.note(st.db, draft["opportunity_id"], f"You replied yourself ({CHANNEL_NAMES.get(channel, channel)})")


def handed_off(st, days: int = 7) -> list[dict[str, Any]]:
    """Replies handed to the linkedin-toolkit queue, with their queue id."""
    rows = st.db.query("SELECT * FROM executions WHERE status = 'handed_off' AND updated_at >= ?",
                       (to_iso(utcnow() - timedelta(days=days)),))
    return [{**r, "queue_id": (loads(r["result_json"], {}) or {}).get("queue_id", "")} for r in rows]


async def toolkit_items(hub: MCPHub) -> dict[str, dict[str, Any]] | None:
    res = await hub.call("linkedin", "toolkit_queue", {})
    return {i["id"]: i for i in res.get("items", [])} if res.get("supported") else None


async def sync_toolkit(st, hub: MCPHub) -> int:
    """What happened to replies handed to the linkedin-toolkit: sent, failed (and why), or rejected."""
    rows = handed_off(st)
    if not rows:
        return 0
    items = await toolkit_items(hub)
    if items is None:
        return 0
    changed = 0
    for x in rows:
        item = items.get(x["queue_id"])
        draft = st.db.get_draft(x["draft_id"])
        if not item or not draft:
            continue
        if item["status"] == "sent":
            st.db.update("executions", x["id"], {"status": "success", "updated_at": now_iso()})
            _mark_sent(st, draft, "Sent by the LinkedIn toolkit.")
            changed += 1
        elif item["status"] == "failed":
            hint = " (its own business hours)" if item.get("error_code") == "OUTSIDE_BUSINESS_HOURS" else ""
            why = f"The LinkedIn toolkit could not send it{hint}: {item.get('error') or 'no reason given'}"
            st.db.update("executions", x["id"], {"status": "failed", "error": why[:1000], "updated_at": now_iso()})
            st.db.update("drafts", draft["id"], {"status": "failed",
                                                  "status_reason": f"{why} Re-execute or Discard it in the Queue tab."})
            activity.record(st.db, "action", f"{draft['summary']}: {why}", "error", draft_id=draft["id"])
            changed += 1
        elif item["status"] == "rejected":
            st.db.update("executions", x["id"], {"status": "failed", "error": "rejected in the LinkedIn toolkit",
                                                 "updated_at": now_iso()})
            close(st, draft, "Rejected in the LinkedIn toolkit, so it was not sent.", status="discarded")
            changed += 1
    return changed


async def toolkit_decide(hub: MCPHub, queue_id: str, approve: bool) -> str:
    """Send or drop one toolkit item. Returns '' on success, else why it could not (Copilot mode)."""
    try:
        await hub.call("linkedin", "toolkit_queue_decide", {"queue_ids": [queue_id], "approve": approve},
                       capability=ExecutorCapability())
        return ""
    except MCPToolError as exc:
        return str(exc)


async def linkedin(st, hub: MCPHub) -> int:
    """Close LinkedIn items you already answered in LinkedIn itself; mark ours done once they show up there."""
    return await _chat(st, hub, "linkedin", "LinkedIn")


async def whatsapp(st, hub: MCPHub) -> int:
    """Close WhatsApp items you already answered in WhatsApp itself; mark ours done once they show up there."""
    return await _chat(st, hub, "whatsapp", "WhatsApp")


def _position_threads(st, opportunity_id: int | None, source: str) -> list[str]:
    """Every conversation (or email thread) of this position on one channel."""
    if not opportunity_id:
        return []
    return [r["thread_key"] for r in st.db.query(
        "SELECT thread_key FROM opportunity_threads WHERE opportunity_id = ? AND source = ?", (opportunity_id, source))]


def _ours_in(st, conv: str) -> list[str]:
    """What Job Sourcer itself sent in a conversation (so it is never mistaken for a reply you wrote yourself)."""
    return [r["body"] or "" for r in st.db.query("SELECT body FROM outbound WHERE thread_key = ? AND draft_id IS NOT "
                                                 "NULL", (conv,))]


async def _chat(st, hub: MCPHub, channel: str, label: str) -> int:
    """Close the items you already answered yourself in this chat app.

    An item is answered once you wrote after their message in its own conversation, or in any other
    conversation of the same position on this channel (whichever channel the item itself came in on)."""
    action_type = f"send_{channel}"
    waiting = {x["draft_id"] for x in handed_off(st)} if channel == "linkedin" else set()
    drafts = [d for d in st.db.query(f"SELECT * FROM drafts WHERE (channel = ? AND (status IN {OPEN} OR "
                                     "(status = 'executed' AND id IN (SELECT draft_id FROM executions WHERE "
                                     "status = 'handed_off')))) OR (status IN {OPEN} AND opportunity_id IN "
                                     "(SELECT opportunity_id FROM opportunity_threads WHERE source = ?))".format(OPEN=OPEN),
                                     (channel, channel))]
    plan: list[tuple[dict[str, Any], dict[str, Any], str | None, list[str]]] = []  # draft, event, own, others
    for d in drafts:
        event = st.db.get_event(d["event_id"]) or {}
        own = None
        if d["channel"] == channel:
            send = next((a for a in _actions(d) if a["type"] == action_type), None)
            own = (send or {}).get("payload", {}).get("conversation_id") or event.get("thread_key") or None
        others = ([c for c in _position_threads(st, d["opportunity_id"], channel) if c != own]
                  if d["status"] in OPEN else [])  # sent-but-unconfirmed replies only look at their own conversation
        if own or others:
            plan.append((d, event, own, others))
    fetched: dict[str, dict[str, Any] | None] = {}

    async def conversation(conv: str) -> dict[str, Any] | None:
        if conv not in fetched:
            try:
                fetched[conv] = await hub.call(channel, "get_conversation", {"conversation_id": conv, "limit": 20})
            except MCPToolError:
                fetched[conv] = None
        return fetched[conv]

    closed = 0
    for d, event, own, others in plan:
        since = parse_iso(event.get("received_at")) or utcnow()
        res = await conversation(own) if own else None
        mine = [m for m in (res or {}).get("messages", [])
                if m.get("from") == "me" and (parse_iso(m.get("sent_at")) or since) > since]
        if mine:
            send = next((a for a in _actions(d) if a["type"] == action_type), None)
            ours = (send or {}).get("payload", {}).get("text", "")
            last = mine[-1]
            when = fmt_local(last.get("sent_at"), st.cfg.profile.timezone)
            if ours and any(_same_text(m.get("text", ""), ours) for m in mine):
                if d["status"] != "executed" or d["id"] in waiting:
                    _mark_sent(st, d, f"Sent: it is in the {label} conversation ({when}).", action_type)
                    if not st.db.query_one("SELECT 1 FROM outbound WHERE draft_id = ?", (d["id"],)):
                        _record_manual(st, d, channel, own, event.get("sender_name", ""), "", ours,
                                       f"{channel}:{own}:{last.get('id', '')}", last.get("sent_at") or now_iso())
                    closed += 1
                continue
            reason = f"You already replied on {label} ({when}), so this is no longer needed. Nothing was sent."
            if d["id"] in waiting:  # don't let the toolkit send a second answer
                qid = next((x["queue_id"] for x in handed_off(st) if x["draft_id"] == d["id"]), "")
                if qid and await toolkit_decide(hub, qid, approve=False):
                    reason += " Also reject it in the LinkedIn toolkit popup, or it may still be sent."
            close(st, d, reason)
            _record_manual(st, d, channel, own, event.get("sender_name", ""), "", last.get("text", ""),
                           f"{channel}:{own}:{last.get('id', '')}", last.get("sent_at") or now_iso())
            closed += 1
            continue
        # Another conversation of the same position: only what you wrote there yourself counts (what Job Sourcer
        # sent is already known, and overtaken() closes the items it moved past).
        for conv in others:
            other = await conversation(conv)
            if not other:
                continue
            sent = _ours_in(st, conv)
            mine = [m for m in other.get("messages", []) if m.get("from") == "me"
                    and (parse_iso(m.get("sent_at")) or since) > since
                    and not any(_same_text(m.get("text", ""), s) for s in sent)]
            if not mine:
                continue
            last = mine[-1]
            when = fmt_local(last.get("sent_at"), st.cfg.profile.timezone)
            close(st, d, f"You already answered this yourself on {label}, in another conversation about the same "
                         f"position ({when}), so this is no longer needed. Nothing was sent.")
            _record_manual(st, d, channel, conv, other.get("participant_name", ""), "", last.get("text", ""),
                           f"{channel}:{conv}:{last.get('id', '')}", last.get("sent_at") or now_iso())
            closed += 1
            break
    return closed


async def email(st, hub: MCPHub) -> int:
    """Close the items you already answered from your own mailbox: a reply in the item's thread (or to them with the
    same subject), in any other email thread of the same position, or any mail to that position's recruiter. Items
    that came in on LinkedIn or WhatsApp count too: answering them by email is answering them."""
    drafts = st.db.query(f"SELECT d.*, e.received_at AS ev_at FROM drafts d JOIN events e ON e.id = d.event_id "
                         f"WHERE d.status IN {OPEN} AND (d.channel = 'email' OR d.opportunity_id IN (SELECT "
                         f"opportunity_id FROM opportunity_threads WHERE source = 'email') OR d.opportunity_id IN "
                         f"(SELECT id FROM opportunities WHERE ifnull(recruiter_email, '') != ''))")
    if not drafts:
        return 0
    oldest = min(parse_iso(d["ev_at"]) or utcnow() for d in drafts)
    cache = st.db.kv_get("mail:sent_cache") or {}
    covered = parse_iso(cache.get("since"))
    if not cache or covered is None or covered > oldest:
        res = await hub.call("mail", "list_sent", {"since_uid": 0, "since": to_iso(oldest - timedelta(days=1))})
        cache = {"since": to_iso(oldest - timedelta(days=1)), "last_uid": res["last_uid"], "items": res["messages"]}
    else:
        res = await hub.call("mail", "list_sent", {"since_uid": int(cache.get("last_uid") or 0)})
        cache["items"] = (cache.get("items", []) + res["messages"])[-400:]
        cache["last_uid"] = res["last_uid"]
    st.db.kv_set("mail:sent_cache", cache)
    ours = {r["external_id"] for r in st.db.query("SELECT external_id FROM outbound WHERE external_id IS NOT NULL "
                                                    "AND draft_id IS NOT NULL")}
    closed = 0
    for d in drafts:
        event = st.db.get_event(d["event_id"]) or {}
        raw = loads(event.get("raw_json"), {}) or {}
        own = event.get("source") == "email" or d["channel"] == "email"
        threads = ([event.get("thread_key")] if own and event.get("thread_key") else []) +             _position_threads(st, d["opportunity_id"], "email")
        ids = ({raw.get("message_id", "")} if own else set()) | set(threads) | {r["message_id"] for t in threads
                                                                                for r in st.db.query(
            "SELECT message_id FROM message_ids WHERE thread_key = ?", (t,))}
        ids.discard("")
        since = (parse_iso(event.get("received_at")) or utcnow()) - timedelta(minutes=1)
        sender = (event.get("sender_address") or "").lower() if own else ""
        subject = _subject(event.get("subject", "")) if own else ""
        opp = st.db.get_opportunity(d["opportunity_id"]) if d["opportunity_id"] else None
        recruiter = ((opp or {}).get("recruiter_email") or "").lower()
        hit = next((s for s in cache["items"]
                    if s.get("message_id") not in ours and (parse_iso(s.get("date")) or since) >= since
                    and (s.get("in_reply_to") in ids or ids & set(s.get("references") or [])
                         or (sender and sender in s.get("to", []) and subject and _subject(s.get("subject")) == subject)
                         or ("@" in recruiter and recruiter in s.get("to", [])))),
                   None)
        if not hit:
            continue
        when = fmt_local(hit.get("date"), st.cfg.profile.timezone)
        close(st, d, f"You already replied by email ({when}), so this is no longer needed. Nothing was sent." if own
              else f"You already answered this yourself by email ({when}), so this is no longer needed. Nothing was sent.")
        _record_manual(st, d, "email", (threads or [""])[0], ", ".join(hit.get("to", [])),
                       hit.get("subject", ""), "", hit.get("message_id", ""), hit.get("date") or now_iso())
        closed += 1
    return closed


async def calendar(st, hub: MCPHub) -> int:
    """Close invitation answers you already gave in your calendar."""
    drafts = [d for d in st.db.query(f"SELECT * FROM drafts WHERE status IN {OPEN}")
              if any(a["type"] == "rsvp_event" for a in _actions(d))]
    if not drafts:
        return 0
    waiting = {i["id"] for i in (await hub.call("calendar", "pending_invites", {"days": 60})).get("invites", [])}
    closed = 0
    for d in drafts:
        rsvp = next(a for a in _actions(d) if a["type"] == "rsvp_event")
        if rsvp["payload"].get("event_id") not in waiting:
            close(st, d, "You already answered this invitation in your calendar, so this is no longer needed.")
            closed += 1
    return closed


def overtaken(st) -> int:
    """Close the items waiting for you that the position has already moved past, whichever channel it moved on."""
    closed = 0
    now = utcnow()
    for d in st.db.query("SELECT d.*, e.received_at AS ev_at, e.source AS ev_source, e.raw_json AS ev_raw, "
                         "e.classification_json AS ev_cls FROM drafts d JOIN events e ON e.id = d.event_id "
                         "WHERE d.status = 'pending' AND d.opportunity_id IS NOT NULL"):
        opp = st.db.get_opportunity(d["opportunity_id"]) or {}
        raw, cls = loads(d["ev_raw"], {}) or {}, loads(d["ev_cls"], {}) or {}
        tz = st.cfg.profile.timezone
        reason = ""
        if opp.get("stage") in CLOSED_STAGES and not (cls.get("stage_signal") == "rejection"
                                                      or "rejection" in (cls.get("categories") or [])):
            # (The news that closed it, such as a rejection, is still yours to answer or dismiss.)
            reason = f"The position is closed ({STAGES.get(opp['stage'], opp['stage'])}), so this needs nothing from you."
        elif raw.get("kind") == "meeting_change" and (parse_iso(raw.get("start")) or now) < now:
            reason = "That meeting's time has already passed, so this needs nothing from you."
        if not reason:
            newer = st.db.query_one(
                "SELECT received_at, source FROM events WHERE opportunity_id = ? AND id != ? AND received_at > ? "
                "AND source != 'steward' AND status NOT IN ('new', 'ignored', 'error') ORDER BY received_at DESC "
                "LIMIT 1", (d["opportunity_id"], d["event_id"], d["ev_at"]))
            if newer:
                reason = (f"{opp.get('company') or 'They'} wrote again since "
                          f"({CHANNEL_NAMES.get(newer['source'], newer['source'])}, "
                          f"{fmt_local(newer['received_at'], tz)}); the newer message is what counts.")
        if not reason:
            sent = st.db.query_one(
                "SELECT o.sent_at, o.channel FROM outbound o JOIN opportunity_threads t ON t.thread_key = o.thread_key "
                "WHERE t.opportunity_id = ? AND o.sent_at > ? AND ifnull(o.draft_id, 0) != ? ORDER BY o.sent_at DESC "
                "LIMIT 1", (d["opportunity_id"], d["ev_at"], d["id"]))
            if sent:
                reason = (f"You already wrote to {opp.get('company') or 'them'} since "
                          f"({CHANNEL_NAMES.get(sent['channel'], sent['channel'])}, {fmt_local(sent['sent_at'], tz)}), "
                          "so this is no longer needed. Nothing was sent.")
        if reason:
            close(st, d, reason)
            closed += 1
    return closed


async def run(st, hub: MCPHub, checked: dict[str, str], errors: list[str], fresh: bool = False) -> int:
    """Reconcile the sources checked in this cycle. Returns how many items changed.

    fresh: items were just drafted in this cycle (a message read late may already be answered), so every
    connected source is looked at, due or not."""
    def was_checked(source: str) -> bool:
        state = checked.get(source, "not due")
        if fresh:
            return state not in ("off", "failed") and hub.enabled({"email": "mail"}.get(source, source))
        return state not in ("not due", "off", "failed")

    changed = 0
    steps = [("linkedin", linkedin), ("whatsapp", whatsapp), ("email", email), ("calendar", calendar)]
    if not fresh:
        steps.insert(0, ("linkedin", sync_toolkit))
    for source, step in steps:
        if not was_checked(source):
            continue
        try:
            changed += await step(st, hub)
        except (MCPToolError, OSError) as exc:
            errors.append(f"reconcile {source}: {exc}")
    return changed + overtaken(st)
