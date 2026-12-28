"""Opt-in browser acceptance for the new Automation dashboard tab."""
import os

import pytest

from tests.test_hosted_automation import fake_discovery
from tests.test_hosted_ui import ui_server, PASSWORD


pytestmark = pytest.mark.skipif(not os.environ.get("REVORA_UI_CHROMIUM_PATH"),
                               reason="Set REVORA_UI_CHROMIUM_PATH for Chromium acceptance")


def test_owner_automation_browser(ui_server, monkeypatch):
    from playwright.sync_api import sync_playwright, expect

    origin, _ = ui_server
    fake_discovery(monkeypatch)
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ["REVORA_UI_CHROMIUM_PATH"], headless=True,
                                    args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(30000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin)
        page.locator("#password").fill(PASSWORD)
        page.get_by_role("button", name="Sign in", exact=True).click()
        expect(page.locator("#cards .card")).to_have_count(4)
        page.get_by_role("button", name="Campaigns", exact=True).click()
        page.locator("#field_name").fill("Fixture automated campaign")
        page.get_by_role("button", name="Save campaign", exact=True).click()
        expect(page.locator("#message")).to_contain_text("Saved. No messages sent.")
        page.get_by_role("button", name="Automation", exact=True).click()
        expect(page.locator("#automation")).to_be_visible()
        expect(page.locator("#automation-campaign option")).to_have_count(2)
        page.locator("#automation-campaign").select_option(index=1)
        page.locator("#automation-industry").fill("salon")
        page.locator("#automation-city").fill("Bengaluru")
        page.locator("#automation-limit").fill("2")
        page.locator("#automation-offer").fill("AI booking and appointment reminders for local businesses")
        page.get_by_role("button", name="Queue event", exact=True).click()
        expect(page.locator("#automation-list .record")).to_have_count(1)
        expect(page.locator("#automation-list")).to_contain_text("queued")
        page.get_by_role("button", name="Run remaining steps", exact=True).click()
        expect(page.locator("#automation-list")).to_contain_text("succeeded")
        expect(page.locator("#automation-list")).to_contain_text("drafts created 2")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.get_by_role("button", name="Review drafts", exact=True).click()
        expect(page.locator("#list .record")).to_have_count(2)
        expect(page.locator("#list")).to_contain_text("pending_review")
        assert not errors, errors
        browser.close()
