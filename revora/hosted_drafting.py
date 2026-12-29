"""Source-based draft templates for the hosted pilot (no external AI call)."""
from __future__ import annotations

import os
import re

TONES = ("direct", "friendly", "consultative")
_TONE_PAREN = re.compile(r"\s*\((?:direct|friendly|consultative)(?:\s+tone)?\)\s*$", re.I)


def clean_offer(offer: str) -> str:
    text = " ".join((offer or "").split())
    text = _TONE_PAREN.sub("", text).strip().rstrip(".")
    # "free demo" belongs in the CTA, not pasted into the offer sentence.
    text = re.sub(r"(?i)\b,?\s*free demo\b", "", text).strip(" ,")
    text = re.sub(r"(?i)\bfree demo\s+", "", text).strip(" ,")
    if text and not (len(text) > 1 and text[1].isupper()):
        text = text[0].lower() + text[1:]
    return text


def company_signature(env=None) -> str:
    env = os.environ if env is None else env
    def val(key, default):
        return (env.get(key) or default).strip()
    return (
        f"{val('REVORA_SENDER_NAME', 'Aakarsh Kumar')}\n"
        f"{val('REVORA_SENDER_TITLE', 'Founder')}, {val('REVORA_COMPANY_NAME', 'Avenqeo AI')}\n"
        f"Website: {val('REVORA_COMPANY_WEBSITE', 'https://avenqeo-ai.in')}\n"
        f"Instagram: {val('REVORA_COMPANY_INSTAGRAM', 'https://instagram.com/avenqeo.ai')}\n"
        f"Email: {val('REVORA_COMPANY_EMAIL', 'info@avenqeo-ai.in')}"
    )


def append_signature(body: str, env=None) -> str:
    sig = company_signature(env)
    text = (body or "").rstrip()
    if sig in text:
        return text
    # Drop a bare trailing company sign-off so it is not duplicated.
    text = re.sub(r"(?i)(best regards,?\s*)?avenqeo ai\s*$", "", text).rstrip()
    if text.lower().endswith("best regards,"):
        return text + "\n" + sig
    return text + "\n\nBest regards,\n" + sig


def _observation(company) -> str:
    notes = " ".join((getattr(company, "description", "") or getattr(company, "notes", "") or "").split())
    # Only reuse a short, factual first sentence from saved research.
    if notes:
        sentence = re.split(r"(?<=[.!?])\s+", notes)[0].strip()
        if 20 <= len(sentence) <= 160 and not re.search(r"(?i)\b(fit score|source|https?://|@)\b", sentence):
            sentence = re.split(r"(?i)\s+particularly\b", sentence)[0].strip()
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


def build_draft(person, company, offer: str, tone: str = "friendly", env=None) -> dict:
    """Official company-mail structure: observation, problem, solution,
    trust line (human oversight only, no invented proof), low-friction CTA,
    attachment line when configured, signature, opt-out."""
    tone = tone if tone in TONES else "friendly"
    env = os.environ if env is None else env
    name = " ".join(company.name.split())[:180]
    first = " ".join((getattr(person, "first_name", "") or "").split())
    greeting = f"Dear {first}," if first else f"Dear {name} team,"
    clean = clean_offer(offer)
    company_name = (env.get("REVORA_COMPANY_NAME") or "Avenqeo AI").strip()
    subject = {
        "direct": f"Helping {name} answer enquiries faster",
        "friendly": f"A quick idea for {name}: faster enquiry replies",
        "consultative": f"Improving enquiry handling at {name}",
    }[tone][:280]
    problem = ("Many businesses miss enquiries when the team is busy or after hours, "
               "and a slow first reply can mean a lost customer.")
    if "customer support" in clean.lower() or "support ai" in clean.lower():
        solution = (f"{company_name}'s Customer Support AI answers common questions instantly, "
                    "24x7, and passes important conversations to your team.")
    elif clean:
        solution = f"At {company_name}, we help businesses with {clean}, with a human always in control."
    else:
        solution = f"{company_name} helps businesses answer enquiries faster, with a human always in control."
    trust = "Your team reviews and approves everything before it goes live, so you stay in control."
    cta = ("Would you be open to a free 15-minute demo this week? "
           "Simply reply YES and I will share a time that suits you. No commitment.")
    attachment_line = ""
    if (env.get("REVORA_ATTACHMENT_URL") or "").strip():
        attachment_line = f"\n\nI have attached a short PDF about {company_name} for your reference."
    body = (
        f"{greeting}\n\n{_observation(company)}\n\n"
        f"{problem}\n\n{solution} {trust}\n\n{cta}{attachment_line}\n\n"
        "If this isn't relevant, reply and we won't follow up."
    )
    return {"subject": subject, "body": append_signature(body, env), "tone": tone}


REPLY_INTENTS = ("interested", "price", "not_interested", "question")


def build_reply_draft(intent: str, person=None, company=None, env=None,
                      demo_times=None, answer: str = "") -> dict:
    """Human-approved reply templates. Never auto-sends; no invented pricing."""
    env = os.environ if env is None else env
    company_name = (env.get("REVORA_COMPANY_NAME") or "Avenqeo AI").strip()
    first = " ".join((getattr(person, "first_name", "") or "").split()) if person else ""
    greeting = f"Dear {first}," if first else "Dear team,"
    intent = intent if intent in REPLY_INTENTS else "question"
    mark_dnc = False
    if intent == "interested":
        times = [t for t in (demo_times or []) if str(t).strip()][:2]
        when = (" Would either of these times suit you: " + " or ".join(times) + "?"
                if times else " Please share two times that suit you this week.")
        subject = f"Re: Your {company_name} demo"
        body = (f"{greeting}\n\nThank you for your interest. I would be glad to show you "
                f"how {company_name} can help in a free 15-minute demo.{when} "
                "Please also share the best phone number to reach you.")
        action = "propose_demo_times"
    elif intent == "price":
        subject = f"Re: {company_name} pricing"
        body = (f"{greeting}\n\nThank you for asking. Pricing depends on your enquiry volume "
                "and setup, so I do not want to quote a number that may not fit. "
                "In a free 15-minute demo I can understand your needs and discuss a pilot "
                "option clearly. Would you be open to that this week? Simply reply YES.")
        action = "offer_demo_pilot_discussion"
    elif intent == "not_interested":
        subject = "Re: Thank you for your reply"
        body = (f"{greeting}\n\nThank you for letting me know, and apologies for the interruption. "
                "We will not contact you again about this. Wishing you and your team well.")
        action = "close_do_not_contact"
        mark_dnc = True
    else:
        subject = f"Re: Your question about {company_name}"
        ans = " ".join((answer or "").split()) or (
            f"{company_name} helps businesses answer routine enquiries faster, "
            "with your team reviewing and approving everything before it goes live.")
        body = (f"{greeting}\n\nThank you for your question. {ans}\n\n"
                "Would a free 15-minute demo help you see it clearly? Simply reply YES.")
        action = "answer_and_cta"
    return {"subject": subject, "body": append_signature(body, env), "intent": intent,
            "action": action, "mark_do_not_contact": mark_dnc, "requires_human_approval": True}
