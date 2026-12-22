from __future__ import annotations

import pytest

from steward.briefing import facts
from steward.db import Database
from steward.modality import modality_in


@pytest.mark.parametrize("text,expected", [
    ("Remote role :: Senior .NET Backend Developer :: 100% Remote", "remote"),
    ("a healthcare technology client - fully remote from Mexico, contract", "remote"),
    ("Puesto 100% remoto para México", "remote"),
    ("Atlanta GA, along with Middletown, NJ (Hybrid)", "hybrid"),
    ("Esquema híbrido en Querétaro", "hybrid"),
    ("based in Querétaro and offers a hybrid work environment.", "hybrid"),
    ("Day 1 Onsite (3 Days WFO)", "hybrid"),
    ("Remote, with 2 days a week in the office", "hybrid"),
    ("Florida - Jacksonville(100% Onsite) || W2 Only", "onsite"),
    ("This is not remote: on-site in Dallas", "onsite"),
    ("Modalidad presencial en Monterrey", "onsite"),
    ("We'll do a remote interview first", ""),
    ("You will give remote support and manage hybrid cloud systems", ""),
    ("Would you take remote or on-site?", ""),
    ("Do you have time on Tuesday?", ""),
    (None, ""),
])
def test_modality_in(text, expected):
    assert modality_in(text) == expected


def test_modality_fact_prefers_the_classifier_and_falls_back_to_the_thread(tmp_path):
    db = Database(tmp_path / "s.db")

    def event(ext: str, thread: str, body: str) -> dict:
        db.insert("events", {"source": "email", "external_id": ext, "thread_key": thread, "body_text": body,
                             "status": "processed", "created_at": "2026-12-01T00:00:00+00:00"})
        return db.query_one("SELECT * FROM events WHERE external_id = ?", (ext,))

    event("1", "t1", "Fully remote position")
    event("2", "t2", "On-site in Dallas")
    follow_up = event("3", "t1", "(No reply from Dana for 5 days)")
    d = {"id": 1, "event_id": follow_up["id"], "opportunity_id": None}
    assert facts(db, d, {}, follow_up, None)["modality"] == "remote"  # never the other thread's
    assert facts(db, d, {"modality": "hybrid"}, follow_up, None)["modality"] == "hybrid"
    lone = event("4", "t4", "Do you have time on Tuesday?")
    assert facts(db, {**d, "event_id": lone["id"]}, {}, lone, None)["modality"] == ""
