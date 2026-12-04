"""Replies never ask the candidate for their own email or phone: Setup (or the linked WhatsApp) already has them."""

from __future__ import annotations

import json

from steward.agents.drafter import fill_contact_placeholders
from steward.whatsapp_link import own_number

EMAIL, PHONE = "me@example.com", "+525512345678"


def test_contact_placeholders_are_filled_from_setup():
    fill = lambda s: fill_contact_placeholders(s, EMAIL, PHONE)  # noqa: E731
    assert fill("Send it to [NEEDS YOUR INPUT: your email address].") == f"Send it to {EMAIL}."
    assert fill("Call me at [NEEDS YOUR INPUT: phone number]") == f"Call me at {PHONE}"
    assert fill("[NEEDS YOUR INPUT: your preferred contact method, e.g. email, WhatsApp, or LinkedIn]") == \
        f"email: {EMAIL} or WhatsApp: {PHONE}"
    assert fill("[NEEDS YOUR INPUT: tu correo electrónico]") == EMAIL
    assert fill("[NEEDS YOUR INPUT: correo para recibir el invite]") == EMAIL
    assert fill("[NEEDS YOUR INPUT: email to send the calendar invite to]") == EMAIL
    assert fill("[NEEDS YOUR INPUT: confirma si te llegó la invitación a tu correo]") == \
        "[NEEDS YOUR INPUT: confirma si te llegó la invitación a tu correo]"
    assert fill("[NEEDS YOUR INPUT: medio de contacto preferido]") == f"correo: {EMAIL} o WhatsApp: {PHONE}"
    # Anything else still waits for the candidate.
    for other in ("[NEEDS YOUR INPUT: número de serie de tu PC]", "[NEEDS YOUR INPUT: years of Kafka experience]",
                  "[NEEDS YOUR INPUT: confirm whether the invite reached your email]"):
        assert fill(other) == other
    assert fill_contact_placeholders("[NEEDS YOUR INPUT: phone number]", EMAIL, "") == "[NEEDS YOUR INPUT: phone number]"


def test_phone_falls_back_to_the_linked_whatsapp_number(tmp_path):
    assert own_number(tmp_path) == ""
    (tmp_path / "auth_info").mkdir()
    (tmp_path / "auth_info" / "creds.json").write_text(json.dumps({"me": {"id": "5215512345678:7@s.whatsapp.net"}}),
                                                       encoding="utf-8")
    assert own_number(tmp_path) == PHONE
