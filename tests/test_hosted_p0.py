import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from revora.hosted_drafting import build_draft, clean_offer
from revora.hosted_sending import SendingError, send_approved_draft, sending_status

HTML = Path("revora/web/hosted.html").read_text()


def test_no_window_confirm_and_modal_present():
    assert "window.confirm" not in HTML
    assert 'id="confirm-modal"' in HTML
    assert "confirmAction(" in HTML
    assert 'id="generator-tone"' in HTML
    assert "Verification: '+(r.email_status" not in HTML


def test_draft_tones_and_clean_offer():
    person = SimpleNamespace(first_name="Balasubramanya")
    company = SimpleNamespace(
        name="Dental Solutions Clinic", industry="Dental clinic",
        location="Indiranagar, Bengaluru",
        description="Specialist-led clinic offering laser dentistry and implants since 2007.",
        notes="",
    )
    for tone in ("direct", "friendly", "consultative"):
        draft = build_draft(person, company,
                            "Customer Support AI for appointment enquiries, free demo (friendly tone)", tone)
        assert "(friendly tone)" not in draft["body"]
        assert "researching Dental clinic" not in draft["body"]
        assert "laser dentistry" in draft["body"]
        assert len(draft["body"].split()) < 190
        assert draft["body"].endswith("Email: info@avenqeo-ai.in")
    assert clean_offer("AI booking.") == "aI booking" or clean_offer("AI booking.").endswith("booking")


def test_sending_off_by_default():
    status = sending_status({})
    assert status["sending_enabled"] is False
    assert status["smtp_configured"] is False


def test_send_blocked_without_smtp():
    with pytest.raises(SendingError) as exc:
        asyncio.run(send_approved_draft(object(), "x", env={}))
    assert exc.value.status_code == 409


def test_signature_once_env_override_and_attachment_line():
    from revora.hosted_drafting import append_signature, company_signature
    person = SimpleNamespace(first_name="Balasubramanya")
    company = SimpleNamespace(name="Dental Solutions Clinic", industry="Dental clinic",
        location="Indiranagar, Bengaluru",
        description="Specialist-led clinic offering laser dentistry and implants since 2007.", notes="")
    draft = build_draft(person, company,
        "Customer Support AI free demo for appointment enquiries", "friendly", env={})
    body = draft["body"]
    for line in ("Aakarsh Kumar", "Founder, Avenqeo AI", "Website: https://avenqeo-ai.in",
                 "Instagram: https://instagram.com/avenqeo.ai", "Email: info@avenqeo-ai.in"):
        assert body.count(line) == 1, line
    assert "help teams with customer Support AI free demo" not in body
    assert "free 15-minute demo" in body and "No commitment" in body
    assert "attached a short PDF" not in body
    assert append_signature(body, env={}) == body  # no duplicate
    env = {"REVORA_SENDER_NAME": "Test Sender", "REVORA_COMPANY_WEBSITE": "https://example.com",
           "REVORA_ATTACHMENT_URL": "https://example.com/deck.pdf"}
    assert "Aakarsh Kumar" in company_signature(env)  # official sender locked
    draft2 = build_draft(person, company, "AI support", "direct", env=env)
    assert "I have attached a short PDF about Avenqeo AI for your reference." in draft2["body"]
    assert "Website: https://avenqeo-ai.in" in draft2["body"]  # official links locked, env cannot override


def test_attachment_mime_status_and_fetch_failure():
    from revora.hosted_sending import attachment_config, build_message, fetch_attachment
    env = {"REVORA_ATTACHMENT_URL": "https://example.com/deck.pdf"}
    status = sending_status(env)
    assert status["attachment_configured"] is True
    assert status["attachment_name"] == "Avenqeo-AI.pdf"
    assert sending_status({})["attachment_configured"] is False
    assert attachment_config({"REVORA_ATTACHMENT_URL": "x", "REVORA_ATTACHMENT_NAME": "Deck"})["name"] == "Deck.pdf"

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b"%PDF-1.4 fake"
    data = fetch_attachment(attachment_config(env), opener=lambda req, timeout: Resp())
    msg = build_message({"from": "info@avenqeo-ai.in"}, "lead@example.com", "Hi", "Body", data, "Avenqeo-AI.pdf")
    parts = list(msg.iter_attachments())
    assert len(parts) == 1
    assert parts[0].get_content_type() == "application/pdf"
    assert parts[0].get_filename() == "Avenqeo-AI.pdf"
    assert parts[0].get_payload(decode=True).startswith(b"%PDF")
    with pytest.raises(SendingError):
        fetch_attachment(attachment_config(env), opener=lambda req, timeout: (_ for _ in ()).throw(OSError("down")))


def test_official_structure_and_reply_playbook():
    from revora.hosted_drafting import build_reply_draft
    person = SimpleNamespace(first_name="Priya")
    company = SimpleNamespace(name="Dental Solutions Clinic", industry="Dental clinic",
        location="Indiranagar, Bengaluru",
        description="Specialist-led clinic offering laser dentistry and implants since 2007.", notes="")
    draft = build_draft(person, company, "Customer Support AI for appointment enquiries", "friendly", env={})
    body = draft["body"]
    assert draft["subject"].startswith("A quick idea for Dental Solutions Clinic")
    assert body.startswith("Dear Priya,")
    for part in ("laser dentistry", "miss enquiries", "Customer Support AI answers",
                 "reviews and approves everything", "free 15-minute demo", "reply YES",
                 "won't follow up", "Best regards,", "Instagram: https://instagram.com/avenqeo.ai"):
        assert part in body, part
    assert "clients" not in body.lower() and "%" not in body  # no invented proof

    interested = build_reply_draft("interested", person, company, env={},
                                   demo_times=["Tue 11:00 AM", "Wed 4:00 PM"])
    assert "Tue 11:00 AM" in interested["body"] and "phone number" in interested["body"]
    assert interested["requires_human_approval"] is True
    price = build_reply_draft("price", person, company, env={})
    assert "₹" not in price["body"] and "pilot" in price["body"]
    optout = build_reply_draft("not_interested", person, company, env={})
    assert optout["mark_do_not_contact"] is True
    assert "will not contact you again" in optout["body"]
    question = build_reply_draft("question", person, company, env={}, answer="It works 24x7.")
    assert "It works 24x7." in question["body"] and "reply YES" in question["body"]
    for reply in (interested, price, optout, question):
        assert reply["body"].count("Instagram: https://instagram.com/avenqeo.ai") == 1
