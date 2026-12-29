"""Source-based draft templates for the hosted pilot (no external AI call)."""
from __future__ import annotations

import re

TONES = ("direct", "friendly", "consultative")
_TONE_PAREN = re.compile(r"\s*\((?:direct|friendly|consultative)(?:\s+tone)?\)\s*$", re.I)


def clean_offer(offer: str) -> str:
    text = " ".join((offer or "").split())
    text = _TONE_PAREN.sub("", text).strip().rstrip(".")
    if text:
        text = text[0].lower() + text[1:]
    return text


def _observation(company) -> str:
    notes = " ".join((getattr(company, "description", "") or getattr(company, "notes", "") or "").split())
    # Only reuse a short, factual first sentence from saved research.
    if notes:
        sentence = re.split(r"(?<=[.!?])\s+", notes)[0].strip()
        if 20 <= len(sentence) <= 160 and not re.search(r"(?i)\b(fit score|source|https?://|@)\b", sentence):
            return sentence if sentence.endswith((".", "!", "?")) else sentence + "."
    industry = " ".join((getattr(company, "industry", "") or "").split())
    location = " ".join((getattr(company, "location", "") or "").split())
    name = " ".join((getattr(company, "name", "") or "").split())
    if industry and location:
        return f"I noticed {name} serves {location} as a {industry.lower()} business."
    if location:
        return f"I noticed {name} is based in {location}."
    if industry:
        return f"I noticed {name} works in {industry.lower()}."
    return f"I came across {name} through its public business listing."


def build_draft(person, company, offer: str, tone: str = "friendly") -> dict:
    tone = tone if tone in TONES else "friendly"
    name = " ".join(company.name.split())[:180]
    first = " ".join((getattr(person, "first_name", "") or "").split())
    greeting = f"Hi {first}," if first else f"Hi {name} team,"
    clean = clean_offer(offer)
    ask = {
        "direct": "Open to a short demo this week?",
        "friendly": "Would you be open to a short, friendly demo this week?",
        "consultative": "Would a brief call to see whether it fits your current process be useful?",
    }[tone]
    subject = {
        "direct": f"Quick idea for {name}",
        "friendly": f"A quick question for {name}",
        "consultative": f"Improving enquiry handling at {name}",
    }[tone][:280]
    body = (
        f"{greeting}\n\n{_observation(company)}\n\n"
        f"At Avenqeo AI, we help teams with {clean}. "
        f"It could save your team time on routine enquiries while keeping a human in control. {ask}\n\n"
        "If this isn't relevant, reply and we won't follow up.\n\n"
        "Best regards,\nAvenqeo AI"
    )
    return {"subject": subject, "body": body, "tone": tone}
