"""Configuration: one YAML file per workspace, secrets in a sibling .env file.

Paths inside the config are resolved relative to the directory that holds the
config file, so a workspace folder can be moved around as a unit.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

CONFIG_ENV = "STEWARD_CONFIG"
DEFAULT_CONFIG_NAME = "steward.yaml"


class ServerSpec(BaseModel):
    """An external MCP server: started over stdio (`command`) or reached over HTTP (`url`)."""

    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    # Streamable-HTTP endpoint, e.g. http://127.0.0.1:47830/mcp; takes precedence over `command`.
    url: str = ""
    # Name of the .env variable holding the bearer token for `url`.
    token_env: str = ""
    # Maps Job Sourcer's logical tool names to the external server's tool names.
    tools: dict[str, str] = Field(default_factory=dict)


class Profile(BaseModel):
    name: str = "Your Name"
    email: str = ""
    # Shared in replies whenever a recruiter needs it. Empty: the number of the linked WhatsApp account is used.
    phone: str = ""
    timezone: str = "UTC"
    headline: str = ""
    linkedin_url: str = ""
    target_roles: list[str] = Field(default_factory=list)
    preferred_locations: list[str] = Field(default_factory=list)
    remote_preference: str = "Remote or hybrid"
    work_authorization: str = ""
    notice_period: str = ""
    relocation: str = "Open to discussing relocation for the right role"
    salary_policy: str = (
        "Never state a number first. Defer compensation until after the technical stage; "
        "if pressed, ask for the budgeted range for the role."
    )
    # Private context for the briefing only. Drafts are instructed never to disclose it.
    salary_expectation_private: str = ""
    # Additional facts the drafter may state verbatim (e.g. "Available to start in 4 weeks").
    facts: list[str] = Field(default_factory=list)
    signature: str = ""


class LLMConfig(BaseModel):
    # claude-code: your Claude Pro/Max subscription, through the official Claude Code program (no API key).
    # anthropic: the Claude API with an API key. grok: xAI. offline: demo heuristics.
    provider: Literal["claude-code", "anthropic", "grok", "offline"] = "claude-code"
    model: str = "claude-opus-5-5"
    # Per-purpose overrides: classify, draft, critique, distill.
    models: dict[str, str] = Field(default_factory=dict)
    effort: dict[str, str] = Field(
        default_factory=lambda: {"classify": "low", "draft": "medium", "critique": "low", "distill": "low",
                                 "instruct": "low"}
    )
    refusal_fallback: bool = True
    grok_model: str = "grok-4"
    grok_api_key_env: str = "XAI_API_KEY"
    max_tokens: int = 16000
    # Claude Code settings (provider: claude-code). Model aliases: opus, sonnet, haiku, or a full model name.
    claude_code_model: str = "opus"
    claude_code_path: str = ""
    claude_code_timeout: int = 300


class MailConfig(BaseModel):
    backend: Literal["imap", "sandbox", "disabled"] = "sandbox"
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_starttls: bool = False
    username: str = ""
    password_env: str = "STEWARD_MAIL_PASSWORD"
    from_name: str = ""
    folder: str = "INBOX"
    save_sent_folder: str = ""
    # Where your own sent mail is (to notice replies you wrote yourself). Empty = find it automatically.
    sent_folder: str = ""
    # "Thank you for applying" emails that ask nothing of you: marked as read and moved to this label.
    file_application_acks: bool = True
    applications_label: str = "Jobs"
    # Once an item is handled (reply sent, rejected, discarded, or answered by you), its emails are marked as
    # read and moved to applications_label, out of the inbox.
    cleanup_handled: bool = True
    # An email that only turns you down ("we will not be moving forward") closes its opportunity (pipeline and
    # Notion) and is moved to Trash (Gmail empties it after 30 days). No reply is drafted for it.
    delete_rejections: bool = True
    initial_lookback_days: int = 7
    max_per_poll: int = 40
    prefilter: Literal["keywords", "all"] = "keywords"
    poll_minutes: int = 1
    server: ServerSpec | None = None


class CalendarConfig(BaseModel):
    backend: Literal["google", "sandbox", "disabled"] = "sandbox"
    calendar_id: str = "primary"
    # Whose busy time counts when finding your free time: "all" = every calendar you own or can edit (work
    # mirrors such as a synced Outlook calendar included; holiday and birthday calendars left out), or a list of
    # calendar ids. Read live from Google each time availability is computed or re-checked.
    busy_calendars: list[str] = Field(default_factory=lambda: ["all"])
    credentials_file: str = "secrets/google_credentials.json"
    token_file: str = "secrets/google_token.json"
    poll_minutes: int = 2
    invite_lookahead_days: int = 21
    # Every job invitation is confirmed without asking: an emailed one gets an "I will attend" reply, a calendar
    # one is accepted (even over a conflict, which is flagged). Suspicious ones go on the calendar but wait for you.
    confirm_invites: bool = True
    # Every timed event of every calendar above gets its own "Busy" event on your calendar with this name (time only:
    # no title, description, place, or guests; all-day events left out), so it can be shared to show when you are free. Checked every
    # availability_sync_minutes, from today through availability_days ahead.
    availability_sync: bool = True
    availability_calendar: str = "Availability"
    availability_sync_minutes: int = Field(30, ge=1)
    availability_days: int = Field(60, ge=1, le=365)
    server: ServerSpec | None = None


class SchedulingConfig(BaseModel):
    working_days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])  # Monday = 0
    work_start: str = "09:00"
    work_end: str = "17:30"
    buffer_minutes: int = 15
    default_duration_minutes: int = 30
    min_notice_hours: int = 18
    lookahead_days: int = 10
    # A reply offering times (email, LinkedIn or WhatsApp) lists your free hours for each of this many working days.
    availability_business_days: int = 10
    email_availability_days: int = 14  # no longer used: availability_business_days replaced it
    max_slots: int = 3
    avoid: list[str] = Field(default_factory=list)  # e.g. ["Fri 15:00-18:00"]
    book_on_accept: bool = True
    add_video_link: bool = True
    meeting_title: str = "{company} - {role} ({recruiter})"


class LinkedInConfig(BaseModel):
    backend: Literal["upstream", "sandbox", "disabled"] = "sandbox"
    poll_minutes: int = 10
    hourly_cap: int = 8
    daily_cap: int = 30
    business_hours: str = "09:00-19:00"
    min_delay_seconds: int = 60
    max_delay_seconds: int = 240
    # Each check also re-reads this many hours before the newest message already seen: a thread can show up in the
    # inbox after a newer message elsewhere (InMails often do). Messages are recorded once, so nothing is doubled.
    recheck_hours: int = 48
    # The upstream LinkedIn MCP server that drives your own logged-in browser
    # session (for example the linkedin-toolkit Edge/Chrome extension + MCP server).
    upstream: ServerSpec | None = None
    server: ServerSpec | None = None
    # When upstream.url points at this machine, Job Sourcer keeps the toolkit's long-running bridge
    # (`lit serve --http`) alive so the browser extension stays connected to it.
    manage_bridge: bool = True
    bridge_command: list[str] = Field(
        default_factory=lambda: ["npx", "-y", "-p", "linkedin-toolkit-mcp", "lit", "serve", "--http"])


class WhatsAppConfig(BaseModel):
    """WhatsApp chats about job opportunities; every other chat is ignored completely."""

    backend: Literal["upstream", "sandbox", "disabled"] = "disabled"
    poll_minutes: int = 5
    hourly_cap: int = 8
    daily_cap: int = 30
    business_hours: str = "09:00-19:00"
    min_delay_seconds: int = 30
    max_delay_seconds: int = 120
    # On the very first check, only chats active this many days back.
    initial_lookback_days: int = 7
    # How many chats (most recently active first) each check looks at.
    max_chats: int = 40
    # Group chats are never read unless this is on (recruiters write one to one).
    include_groups: bool = False
    # The upstream WhatsApp MCP server, linked to your account as a WhatsApp "linked device" (for example
    # whatsapp-mcp-ts). One started per check needs a moment to receive what arrived while it was offline.
    upstream: ServerSpec | None = None
    settle_seconds: int = 20
    server: ServerSpec | None = None


class NotionConfig(BaseModel):
    """Notion events -> your calendar, read through the Playwright MCP server in a browser signed in to your own
    Notion account (no API token)."""

    enabled: bool = False
    poll_minutes: int = 15
    # Dated Notion items from today through this many days ahead are put on the calendar.
    lookahead_days: int = 60
    # False: every database with a date property (the one named like Date/Time/When, else the first).
    # True: only databases you view as a calendar or timeline in Notion (the property that view uses).
    only_calendar_views: bool = False
    # The Playwright MCP server Job Sourcer starts to drive the browser (needs Node.js; npx fetches it once).
    playwright_mcp: ServerSpec = Field(default_factory=lambda: ServerSpec(
        command="npx", args=["-y", "@playwright/mcp@0.0.84"]))
    # The installed browser it drives: msedge or chrome (installed), or chromium (Playwright's own).
    browser: Literal["msedge", "chrome", "chromium"] = "msedge"
    # The browser profile that keeps your Notion sign-in (cookies). Never leaves this computer.
    profile_dir: str = "secrets/notion-browser"
    # How long the sign-in window waits for you before the run is logged as NEEDS LOGIN.
    login_timeout_minutes: int = 15


class WorkCalendarConfig(BaseModel):
    """Your company (Microsoft 365) calendar, mirrored onto your personal calendar."""
    enabled: bool = False
    source: Literal["ics", "graph"] = "ics"     # a published calendar link, or Microsoft sign-in
    ics_url_env: str = "WORK_CALENDAR_ICS_URL"  # the link is a secret: it lives in .env
    graph_client_id: str = ""                   # Application (client) ID of the app registration
    graph_tenant: str = "organizations"         # or your company's tenant ID / domain
    token_file: str = "secrets/microsoft_token.json"
    poll_minutes: int = 10
    lookahead_days: int = 30
    # What a copy shows: busy = "Busy (work)" only; title = the meeting's title; full = title, location, Teams link,
    # and organizer. The meeting body and the attendee list are never copied.
    detail: Literal["busy", "title", "full"] = "title"
    title_prefix: str = "[Work] "
    include_free: bool = False                  # meetings marked Free in Outlook
    server: ServerSpec | None = None


class CVConfig(BaseModel):
    path: str = "cv"
    aliases: dict[str, list[str]] = Field(default_factory=dict)
    # Section or role names (substrings) whose lines are never quoted to recruiters.
    exclude_sections: list[str] = Field(default_factory=list)
    server: ServerSpec | None = None


class AutonomyConfig(BaseModel):
    hard_escalate_categories: list[str] = Field(
        default_factory=lambda: [
            "salary_question",
            "offer",
            "negotiation",
            "references_background",
            "relocation_question",
            "work_authorization",
        ]
    )
    band_high: float = 0.9
    band_low: float = 0.6
    target_precision: float = 0.9
    calibration_min_samples: int = 20
    job_advancement_flag: float = 0.5
    job_advancement_auto_send_min: float = 0.7
    default_rule_min_confidence: float = 0.85
    propose_rule_after: int = 3
    propose_promotion_after: int = 10
    shadow_matches_required: int = 3
    decay_days: int = 60
    preference_min_edits: int = 2
    follow_up_after_days: int = 5
    max_processing_attempts: int = 3
    # Run each approval right away instead of waiting for "Go" (also switchable in the dashboard).
    execute_on_approve: bool = False


class NotificationsConfig(BaseModel):
    channels: list[Literal["ntfy", "telegram"]] = Field(default_factory=list)
    ntfy_url: str = ""
    telegram_bot_token_env: str = "TELEGRAM_BOT_TOKEN"
    telegram_chat_id: str = ""
    quiet_hours: str = "22:00-07:30"
    min_pending: int = 3
    cooldown_minutes: int = 90
    meeting_reminder_minutes: int = 15
    # Chime on this computer whenever a check brings new events (a recruiter message, call, invite, or meeting
    # change). Empty sound_file = the bundled assets/Tethys Nexus 5.mp3.
    sound: bool = True
    sound_file: str = ""


class DashboardConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    tick_seconds: int = 30


class Config(BaseModel):
    profile: Profile = Field(default_factory=Profile)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    mail: MailConfig = Field(default_factory=MailConfig)
    calendar: CalendarConfig = Field(default_factory=CalendarConfig)
    scheduling: SchedulingConfig = Field(default_factory=SchedulingConfig)
    linkedin: LinkedInConfig = Field(default_factory=LinkedInConfig)
    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    notion: NotionConfig = Field(default_factory=NotionConfig)
    work_calendar: WorkCalendarConfig = Field(default_factory=WorkCalendarConfig)
    cv: CVConfig = Field(default_factory=CVConfig)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    data_dir: str = "data"

    # Not part of the YAML: where the config was loaded from.
    config_path: str = Field(default="", exclude=True)

    @property
    def base_dir(self) -> Path:
        return Path(self.config_path).parent if self.config_path else Path.cwd()

    def resolve(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else (self.base_dir / p)

    @property
    def data_path(self) -> Path:
        return self.resolve(self.data_dir)

    @property
    def db_path(self) -> Path:
        return self.data_path / "steward.db"

    @property
    def sandbox_path(self) -> Path:
        return self.data_path / "sandbox"


def find_config_path(explicit: str | os.PathLike | None = None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    if os.environ.get(CONFIG_ENV):
        return Path(os.environ[CONFIG_ENV]).resolve()
    for candidate in (Path.cwd() / DEFAULT_CONFIG_NAME, Path.cwd() / "workspace" / DEFAULT_CONFIG_NAME):
        if candidate.exists():
            return candidate.resolve()
    return (Path.cwd() / "workspace" / DEFAULT_CONFIG_NAME).resolve()


def load_env(config_path: Path) -> None:
    env_file = config_path.parent / ".env"
    if env_file.exists():
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)


def load_config(path: str | os.PathLike | None = None) -> Config:
    config_path = find_config_path(path)
    if not config_path.exists():
        raise FileNotFoundError(
            f"No Job Sourcer config at {config_path}. Run `steward init` (or `steward init --sandbox`) first."
        )
    load_env(config_path)
    raw: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    cfg = Config.model_validate(raw)
    cfg.config_path = str(config_path)
    return cfg


def dump_config(cfg: Config) -> str:
    data = cfg.model_dump(mode="json", exclude={"config_path"})
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
