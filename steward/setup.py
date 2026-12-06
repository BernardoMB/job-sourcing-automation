"""Setup from the dashboard: what is configured, what is missing, and how to fix it.

Everything here edits files in your own workspace: steward.yaml (settings) and
.env (secrets). Secret values are written once and never sent back to the page.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml

from steward.config import Config, dump_config, load_config
from steward.cvparse import CV

SECRETS = {
    "ANTHROPIC_API_KEY": "Claude API key",
    "XAI_API_KEY": "Grok API key (only if you use Grok)",
    "STEWARD_MAIL_PASSWORD": "Email app password",
    "TELEGRAM_BOT_TOKEN": "Telegram bot token (optional notifications)",
    "LINKEDIN_TOOLKIT_TOKEN": "LinkedIn toolkit pairing token",
    "WORK_CALENDAR_ICS_URL": "Published work calendar link (ICS)",
}

# Settings the dashboard may change. Anything else stays a deliberate edit of steward.yaml.
EDITABLE_PREFIXES = ("profile.", "mail.", "calendar.", "scheduling.", "linkedin.backend", "linkedin.upstream",
                     "linkedin.hourly_cap", "linkedin.poll_minutes", "whatsapp.poll_minutes",
                     "linkedin.daily_cap", "linkedin.business_hours", "whatsapp.backend", "whatsapp.upstream",
                     "whatsapp.hourly_cap", "whatsapp.daily_cap", "whatsapp.business_hours", "notion.", "work_calendar.", "notifications.",
                     "autonomy.execute_on_approve", "autonomy.follow_up_after_days", "llm.provider", "llm.model",
                     "llm.claude_code_model")
STARTUP_NAME = "Job Sourcer.cmd"


# -- config and secrets ----------------------------------------------------------
def update_config(cfg: Config, changes: dict[str, Any]) -> Config:
    path = Path(cfg.config_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for dotted, value in changes.items():
        if not dotted.startswith(EDITABLE_PREFIXES):
            raise ValueError(f"{dotted} cannot be changed from the dashboard")
        node = raw
        keys = dotted.split(".")
        for k in keys[:-1]:
            node = node.setdefault(k, {})
        node[keys[-1]] = value
    new = Config.model_validate(raw)  # raises on invalid values; nothing is written
    new.config_path = cfg.config_path
    header = "# Job Sourcer configuration. See README.md and SETUP.md for every option.\n"
    path.write_text(header + dump_config(new), encoding="utf-8")
    return load_config(path)


def env_file(cfg: Config) -> Path:
    return cfg.base_dir / ".env"


def set_secret(cfg: Config, name: str, value: str) -> None:
    if name not in SECRETS and name != cfg.mail.password_env:
        raise ValueError(f"{name} is not a secret Job Sourcer manages")
    value = value.strip()
    if "\n" in value or "\r" in value:
        raise ValueError("Secrets must be a single line")
    path = env_file(cfg)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if re.match(rf"^\s*{re.escape(name)}\s*=", line):
            out.append(f"{name}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{name}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    if value:
        os.environ[name] = value
    else:
        os.environ.pop(name, None)


def secret_status(cfg: Config) -> dict[str, bool]:
    names = set(SECRETS) | {cfg.mail.password_env}
    return {n: bool(os.environ.get(n)) for n in sorted(names)}


# -- start at login (Windows) --------------------------------------------------------
def startup_file() -> Path | None:
    appdata = os.environ.get("APPDATA")
    if sys.platform != "win32" or not appdata:
        return None
    folder = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    old = folder / "The Steward.cmd"  # the entry's name before the app was renamed
    if old.exists() and not (folder / STARTUP_NAME).exists():
        old.rename(folder / STARTUP_NAME)
    return folder / STARTUP_NAME


def set_autostart(cfg: Config, enable: bool) -> bool:
    target = startup_file()
    if target is None:
        raise RuntimeError("Start-at-login is only automated on Windows; use your OS's startup items instead")
    if not enable:
        target.unlink(missing_ok=True)
        return False
    target.write_text(
        "@echo off\r\n"
        f'"{sys.executable}" -m steward -c "{cfg.config_path}" app --no-window\r\n', encoding="utf-8")
    return True


# -- checks ---------------------------------------------------------------------
def _step(id_: str, title: str, status: str, detail: str, fix: str = "") -> dict[str, Any]:
    return {"id": id_, "title": title, "status": status, "detail": detail, "fix": fix}


def checks(cfg: Config) -> list[dict[str, Any]]:
    p = cfg.profile
    out = []
    missing = [label for label, val in (("time zone", p.timezone != "UTC"), ("notice period", p.notice_period),
                                        ("work authorization", p.work_authorization), ("target roles", p.target_roles),
                                        ("signature", p.signature)) if not val]
    out.append(_step("profile", "Your profile", "todo" if missing else "ok",
                     "Missing: " + ", ".join(missing) if missing else f"{p.name} · {p.timezone}",
                     "Fill in the Profile form below. Drafts may only state these facts about you."))

    cv = CV.load(cfg.resolve(cfg.cv.path), cfg.cv.aliases, exclude_sections=cfg.cv.exclude_sections)
    cv_ok = bool(cv.roles)
    out.append(_step("cv", "Your CV", "ok" if cv_ok else "todo",
                     f"{len(cv.roles)} roles, {len(cv.list_skills())} skills, {cv.total_years()} years of experience"
                     if cv_ok else "No roles with date ranges found",
                     f"Edit {cfg.resolve(cfg.cv.path)}. Give each role a date range like 'Mar 2022 – Present'."))

    if cfg.llm.provider == "claude-code":
        from steward.llm.claude_code_provider import auth_status

        st = auth_status(cfg.llm.claude_code_path)
        login_fix = ("Open a terminal, run `claude`, type /login and choose your Claude account (subscription), "
                     "then press Test connection.")
        if not st["installed"]:
            out.append(_step("llm", "Claude (your subscription)", "todo", "Claude Code is not installed",
                             "Install it: winget install Anthropic.ClaudeCode. " + login_fix))
        elif not st.get("loggedIn"):
            out.append(_step("llm", "Claude (your subscription)", "todo", "Claude Code is not signed in", login_fix))
        elif st.get("authMethod") != "claude.ai":
            out.append(_step("llm", "Claude (your subscription)", "warn",
                             f"Claude Code is signed in with {st.get('authMethod')}, not your Claude subscription",
                             "Run `claude`, type /logout, then /login with your Claude account."))
        else:
            out.append(_step("llm", "Claude (your subscription)", "ok",
                             f"Signed in as {st.get('email')} ({st.get('subscriptionType')} plan) · model "
                             f"{cfg.llm.claude_code_model} · no API key needed"))
    elif cfg.llm.provider == "anthropic":
        has = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
        out.append(_step("llm", "Claude", "ok" if has else "todo",
                         f"Model {cfg.llm.model}" + ("" if has else " · no API key yet"),
                         "Create a key at console.anthropic.com > API Keys and paste it below."))
    elif cfg.llm.provider == "grok":
        has = bool(os.environ.get(cfg.llm.grok_api_key_env))
        out.append(_step("llm", "Grok", "ok" if has else "todo", cfg.llm.grok_model, "Paste your xAI API key below."))
    else:
        out.append(_step("llm", "Language model", "warn", "Offline demo heuristics (not for real recruiters)",
                         "Switch the provider to Claude in the Profile & settings form."))

    m = cfg.mail
    if m.backend == "imap":
        has_pw = bool(os.environ.get(m.password_env))
        ok = bool(m.username) and has_pw
        out.append(_step("mail", "Email", "ok" if ok else "todo",
                         f"{m.username or '(no address)'} via {m.imap_host} · folder {m.folder}"
                         + ("" if has_pw else " · no app password yet"),
                         "Gmail: Google Account > Security > 2-Step Verification > App passwords. Paste it below."))
    else:
        out.append(_step("mail", "Email", "off" if m.backend == "disabled" else "warn", f"backend: {m.backend}",
                         "Set the email backend to imap for your real inbox."))

    c = cfg.calendar
    if c.backend == "google":
        libs = importlib.util.find_spec("googleapiclient") is not None
        creds = cfg.resolve(c.credentials_file).exists()
        token = cfg.resolve(c.token_file).exists()
        status = "ok" if libs and creds and token else "todo"
        detail = "connected" if status == "ok" else ", ".join(x for x, ok in (
            ("Google libraries not installed", libs), (f"no OAuth client file at {c.credentials_file}", creds),
            ("not connected yet", token)) if not ok)
        out.append(_step("calendar", "Google Calendar", status, detail,
                         "Create a Desktop OAuth client in Google Cloud, save the JSON as "
                         f"{cfg.resolve(c.credentials_file)}, then press Connect Google Calendar."))
    else:
        out.append(_step("calendar", "Calendar", "off" if c.backend == "disabled" else "warn", f"backend: {c.backend}",
                         "Set the calendar backend to google for your real calendar."))

    li = cfg.linkedin
    if li.backend == "upstream" and li.upstream is not None and li.upstream.url:
        from steward.linkedin_bridge import status as bridge_status

        token_ok = not li.upstream.token_env or bool(os.environ.get(li.upstream.token_env))
        bridge = bridge_status(cfg)
        from steward.linkedin_bridge import extension_patched

        unpatched = extension_patched() is False  # linkedin-toolkit 2.1.1 cannot send messages unpatched
        problems = [p for p, bad in (("pairing token not saved", not token_ok),
                                     ("bridge not running yet (Job Sourcer starts it on its next check)",
                                      bridge.get("local") and not bridge.get("running")),
                                     ("the extension cannot send messages until you apply "
                                      "patches/linkedin-toolkit-2.1.1 (see its README)", unpatched)) if bad]
        out.append(_step("linkedin", "LinkedIn", "todo" if not token_ok else ("warn" if problems else "ok"),
                         f"linkedin-toolkit bridge at {li.upstream.url}" + (" · " + "; ".join(problems) if problems else
                                                                            " · running"),
                         "Paste the pairing token below (from: npx -y -p linkedin-toolkit-mcp lit config get token "
                         "--reveal), keep Edge (or the browser with the extension) open, then press Test connection."))
    elif li.backend == "upstream":
        ok = li.upstream is not None
        out.append(_step("linkedin", "LinkedIn", "warn" if ok else "todo",
                         f"via {li.upstream.command} {' '.join(li.upstream.args)} (started per check; the extension "
                         "may not stay connected)" if ok else "upstream not configured",
                         "Press 'Use linkedin-toolkit' to switch to the always-on bridge."))
    else:
        out.append(_step("linkedin", "LinkedIn", "off" if li.backend == "disabled" else "warn", f"backend: {li.backend}",
                         "Optional. See SETUP.md step 6 to connect LinkedIn through your own browser session."))

    wa = cfg.whatsapp
    if wa.backend == "upstream":
        from steward import whatsapp_link

        folder = whatsapp_link.folder_of(cfg)
        if folder is None:
            out.append(_step("whatsapp", "WhatsApp", "warn" if wa.upstream else "todo",
                             f"via {wa.upstream.command} {' '.join(wa.upstream.args)}" if wa.upstream
                             else "upstream not configured",
                             "Run `steward whatsapp-link` in a terminal to install and link whatsapp-mcp-ts."))
        else:
            problems = [p for p, bad in (("whatsapp-mcp-ts is not installed", not whatsapp_link.installed(folder)),
                                         ("not linked to your WhatsApp yet", not whatsapp_link.linked(folder)),
                                         ("its QR code would open on quickchart.io", whatsapp_link.patched(folder) is False))
                        if bad]
            out.append(_step("whatsapp", "WhatsApp", "todo" if problems else "ok",
                             f"whatsapp-mcp-ts in {folder}" + (" · " + "; ".join(problems) if problems else " · linked"),
                             "Run `steward whatsapp-link` in a terminal and scan the QR code with WhatsApp "
                             "(Settings > Linked devices > Link a device)."))
    else:
        out.append(_step("whatsapp", "WhatsApp", "off" if wa.backend == "disabled" else "warn", f"backend: {wa.backend}",
                         "Optional. Run `steward whatsapp-link` in a terminal to read and answer recruiters on "
                         "WhatsApp."))

    out.append(notion_check(cfg))

    w = cfg.work_calendar
    if w.enabled:
        if w.source == "ics":
            ready, how = bool(os.environ.get(w.ics_url_env)), "published calendar link"
        else:
            ready, how = bool(w.graph_client_id) and cfg.resolve(w.token_file).exists(), "Microsoft sign-in"
        out.append(_step("workcal", "Work calendar", "ok" if ready else "todo",
                         f"{how} · copies every {w.poll_minutes} min · detail: {w.detail}",
                         "Paste the link, or sign in with Microsoft, below."))
    else:
        out.append(_step("workcal", "Work calendar", "off", "Optional. Mirror your company calendar onto this one.",
                         "Turn it on below."))

    nt = cfg.notifications
    alerts = (["sound on new events"] if nt.sound else []) + nt.channels
    out.append(_step("notifications", "Notifications", "ok" if alerts else "off",
                     ", ".join(alerts) or "Optional. The dashboard and desktop alerts always work.",
                     "Add an ntfy topic URL or a Telegram bot to get briefings on your phone."))
    sf = startup_file()
    out.append(_step("autostart", "Start when you log in", "ok" if sf and sf.exists() else "off",
                     "enabled" if sf and sf.exists() else "Job Sourcer runs only while you start it",
                     "Turn on start-at-login so Job Sourcer keeps watching without you opening anything."))
    return out


def notion_check(cfg: Config) -> dict[str, Any]:
    from steward.db import Database
    from steward.notion_sync import last_status, profile_path
    from steward.timeutil import ago

    title = "Notion events → calendar"
    n = cfg.notion
    if not n.enabled:
        return _step("notion", title, "off",
                     "Optional. Reads Notion through the Playwright MCP server, in a browser signed in to your "
                     "account (no API token).",
                     "Switch on 'Sync Notion events to my calendar' below, Save, then press Sync now.")
    if shutil.which(n.playwright_mcp.command) is None:
        return _step("notion", title, "todo",
                     f"Node.js is not installed ('{n.playwright_mcp.command}' not found); it runs the Playwright MCP server",
                     "Install Node.js (LTS) from nodejs.org, then restart Job Sourcer.")
    last: dict[str, Any] = {}
    if cfg.db_path.exists():
        db = Database(cfg.db_path)
        try:
            last = last_status(cfg, db)
        finally:
            db.close()
    if not last:
        signed = profile_path(cfg).exists()
        return _step("notion", title, "todo", "Not synced yet" + ("" if signed else " · not signed in yet"),
                     "Press Sync now. If Job Sourcer is not signed in to Notion, a browser window opens: sign in there.")
    detail = f"Last sync {ago(last.get('at'))}: {last.get('detail', '')}"
    if last.get("status") == "ok":
        return _step("notion", title, "ok", detail)
    if last.get("status") == "needs_login":
        return _step("notion", title, "todo", detail, "Press Sync now and sign in to Notion in the window that opens.")
    return _step("notion", title, "warn", detail, "Open the sync log below for details, then press Sync now to retry.")


def _whatsapp_number(cfg: Config) -> str:
    """The linked WhatsApp account's number: replies use it when Setup has no phone."""
    if cfg.whatsapp.backend != "upstream":
        return ""
    from steward import whatsapp_link

    return whatsapp_link.own_number(whatsapp_link.folder_of(cfg))


def editable_values(cfg: Config) -> dict[str, Any]:
    p, m = cfg.profile, cfg.mail
    return {
        "profile.name": p.name, "profile.email": p.email, "profile.timezone": p.timezone,
        "profile.phone": p.phone, "profile.phone_from_whatsapp": _whatsapp_number(cfg),
        "profile.headline": p.headline, "profile.linkedin_url": p.linkedin_url,
        "profile.target_roles": p.target_roles, "profile.preferred_locations": p.preferred_locations,
        "profile.remote_preference": p.remote_preference, "profile.work_authorization": p.work_authorization,
        "profile.notice_period": p.notice_period, "profile.relocation": p.relocation,
        "profile.salary_policy": p.salary_policy, "profile.salary_expectation_private": p.salary_expectation_private,
        "profile.signature": p.signature, "profile.facts": p.facts,
        "llm.provider": cfg.llm.provider, "llm.model": cfg.llm.model,
        "llm.claude_code_model": cfg.llm.claude_code_model,
        "mail.backend": m.backend, "mail.username": m.username, "mail.imap_host": m.imap_host,
        "mail.smtp_host": m.smtp_host, "mail.folder": m.folder,
        "calendar.backend": cfg.calendar.backend,
        "mail.poll_minutes": m.poll_minutes, "calendar.poll_minutes": cfg.calendar.poll_minutes,
        "linkedin.poll_minutes": cfg.linkedin.poll_minutes, "whatsapp.poll_minutes": cfg.whatsapp.poll_minutes,
        "calendar.availability_sync": cfg.calendar.availability_sync,
        "calendar.availability_calendar": cfg.calendar.availability_calendar,
        "calendar.availability_sync_minutes": cfg.calendar.availability_sync_minutes,
        "calendar.availability_days": cfg.calendar.availability_days,
        "scheduling.work_start": cfg.scheduling.work_start, "scheduling.work_end": cfg.scheduling.work_end,
        "scheduling.buffer_minutes": cfg.scheduling.buffer_minutes,
        "linkedin.backend": cfg.linkedin.backend,
        "whatsapp.backend": cfg.whatsapp.backend, "whatsapp.business_hours": cfg.whatsapp.business_hours,
        "notion.enabled": cfg.notion.enabled, "notion.poll_minutes": cfg.notion.poll_minutes,
        "notion.lookahead_days": cfg.notion.lookahead_days, "notion.browser": cfg.notion.browser,
        "notion.only_calendar_views": cfg.notion.only_calendar_views,
        "work_calendar.enabled": cfg.work_calendar.enabled, "work_calendar.source": cfg.work_calendar.source,
        "work_calendar.graph_client_id": cfg.work_calendar.graph_client_id,
        "work_calendar.graph_tenant": cfg.work_calendar.graph_tenant, "work_calendar.detail": cfg.work_calendar.detail,
        "work_calendar.title_prefix": cfg.work_calendar.title_prefix,
        "notifications.channels": cfg.notifications.channels, "notifications.ntfy_url": cfg.notifications.ntfy_url,
        "notifications.telegram_chat_id": cfg.notifications.telegram_chat_id,
        "notifications.quiet_hours": cfg.notifications.quiet_hours,
        "notifications.sound": cfg.notifications.sound,
        "autonomy.execute_on_approve": cfg.autonomy.execute_on_approve,
    }


def google_connect(cfg: Config) -> str:
    """Run Google's consent screen in your browser and save the token (blocks until you finish)."""
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise RuntimeError("Install the Google libraries first: pip install -e .[google]") from exc
    creds_file = cfg.resolve(cfg.calendar.credentials_file)
    if not creds_file.exists():
        raise RuntimeError(f"Save your Google OAuth client JSON as {creds_file} first")
    flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), ["https://www.googleapis.com/auth/calendar"])
    creds = flow.run_local_server(port=0, timeout_seconds=300)
    token = cfg.resolve(cfg.calendar.token_file)
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(creds.to_json(), encoding="utf-8")
    return str(token)
