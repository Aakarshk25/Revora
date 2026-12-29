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
        assert len(draft["body"].split()) < 110
        assert draft["body"].endswith("Avenqeo AI")
    assert clean_offer("AI booking.") == "aI booking" or clean_offer("AI booking.").endswith("booking")


def test_sending_off_by_default():
    status = sending_status({})
    assert status["sending_enabled"] is False
    assert status["smtp_configured"] is False


def test_send_blocked_without_smtp():
    with pytest.raises(SendingError) as exc:
        asyncio.run(send_approved_draft(object(), "x", env={}))
    assert exc.value.status_code == 409
