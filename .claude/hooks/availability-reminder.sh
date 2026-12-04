#!/usr/bin/env bash
# UserPromptSubmit hook: when a prompt asks about availability or the schedule (English or Spanish), remind
# Claude to read Google Calendar live before answering, never from earlier answers, notes, or memory.
prompt="$(cat)"
if printf '%s' "$prompt" | grep -qiE 'availab|free time|free slot|my schedule|my calendar|when (am|can) i|busy|disponib|horario|agenda|calendario|cu[aá]ndo puedo'; then
  cat <<'JSON'
{"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "Availability rule for this project: before stating the user's availability or schedule (in chat or in anything drafted for a recruiter), read Google Calendar live now. List the calendars, then read the events of every calendar the user owns or edits (the main one, synced work calendars, and any others; skip holiday and birthday calendars) for the whole period. Never reuse availability from earlier in this conversation, from notes, or from memory: calendars change. Intersect with workspace/steward.yaml scheduling (working_days, work_start/work_end, buffer_minutes, America/Mexico_City), cover the next availability_business_days (10) business days, and answer as a compact block, one line per day, time zone once."}}
JSON
fi
exit 0
