"""Opt-in actual Chromium acceptance for the hosted owner interface.

Set REVORA_UI_CHROMIUM_PATH to an installed Chromium executable. Test data,
DNS results and catalogue results are isolated fixtures; no production
database, public lead requests or outbound messages are used.
"""
import asyncio
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from revora import storage
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed

PASSWORD = "qa-owner-password-unique-123"
NEW_PASSWORD = "qa-owner-new-password-456"
AGENT = "agent-only-" + "a" * 40

pytestmark = pytest.mark.skipif(
    not os.environ.get("REVORA_UI_CHROMIUM_PATH"),
    reason="Set REVORA_UI_CHROMIUM_PATH to run actual browser acceptance",
)


@pytest.fixture
def ui_server(tmp_path, monkeypatch):
    import uvicorn
    from revora import hosted
    from tests.test_hosted_verification import FakeResolver, mx

    path = tmp_path / "ui.db"
    with sqlite3.connect(path) as db:
        db.executescript(asyncio.run(build_seed()))
    monkeypatch.setitem(storage._BACKENDS, "turso",
                        TursoBackend(lambda: sqlite3.connect(path), sqlite3.Row, sqlite3.IntegrityError))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
    monkeypatch.setenv("REVORA_PUBLIC_ORIGIN", origin)
    monkeypatch.setenv("REVORA_OWNER_PASSWORD", PASSWORD)
    monkeypatch.setenv("REVORA_AGENT_TOKEN", AGENT)
    monkeypatch.setenv("REVORA_SESSION_SECRET", "session-only-" + "s" * 40)

    def lead(n):
        website = f"https://clinic-{n}.example.com"
        source = f"https://listings.example.com/clinic-{n}"
        return {"name": f"Fixture Clinic {n}", "website": website,
                "email": f"office{n}@clinic-{n}.example.com", "location": "Bengaluru",
                "industry": "dental clinics", "category": "dentist",
                "source_url": source, "listing_source": source, "listing_id": f"fixture-{n}",
                "listing_release": "test-release", "listing_license": "CDLA-Permissive-2.0",
                "license_url": "https://cdla.dev/permissive-2-0/",
                "source_dataset": "fixture", "email_source_url": website + "/contact",
                "email_evidence": "published_listing", "email_verified": False,
                "email_status": "unverified"}

    async def fixture_discovery(industry, city, limit):
        return {"status": "partial", "requested": limit, "found": 2,
                "message": "Found 2 fixture leads. No emails sent.",
                "attribution": "Fixture open source catalogue",
                "license_url": "https://cdla.dev/permissive-2-0/",
                "leads": [lead(1), lead(2)], "sending_enabled": False}

    original_verify = hosted.verification.verify_contact

    async def fixture_verify(s, contact_id):
        return await original_verify(s, contact_id,
                                     resolver=FakeResolver({"MX": [mx("mail.example.com.")]}))

    monkeypatch.setattr(hosted.discovery, "discover_leads", fixture_discovery)
    monkeypatch.setattr(hosted.verification, "verify_contact", fixture_verify)
    server = uvicorn.Server(uvicorn.Config(hosted.app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.025)
        assert server.started
        yield origin
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


def test_owner_dashboard_browser_acceptance(ui_server):
    from playwright.sync_api import sync_playwright, expect
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ["REVORA_UI_CHROMIUM_PATH"],
                                    headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(viewport={"width": 1280, "height": 844}, accept_downloads=True)
        pg = context.new_page()
        pg.set_default_timeout(12000)
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("dialog", lambda d: d.accept())

        def nav(name):
            pg.get_by_role("button", name=name, exact=True).click()

        def field(name, value):
            pg.locator("#field_" + name).fill(value)

        def saved(kind):
            pg.get_by_role("button", name="Save " + kind, exact=True).click()
            expect(pg.locator("#message")).to_contain_text("Saved. No messages sent.")

        pg.goto(ui_server)
        pg.locator("#password").fill(PASSWORD)
        pg.get_by_role("button", name="Sign in", exact=True).click()
        expect(pg.locator("#cards .card")).to_have_count(4)
        expect(pg.locator("#database-status")).to_contain_text("Connected")

        # Manual creation and text injection safety.
        field("name", "QA <script>window.__xss=1</script>")
        field("website", "https://manual.example.com")
        field("location", "Bengaluru")
        field("industry", "Dental")
        saved("company")
        expect(pg.locator("#list")).to_contain_text("QA <script>")
        assert pg.evaluate("window.__xss") is None
        nav("Contacts")
        pg.locator("#field_company_id").select_option(index=1)
        field("first_name", "QA")
        field("email", "office@example.com")
        field("phone", "+91 98000 12345")
        field("whatsapp", "+91 98000 12345")
        saved("contact")
        expect(pg.locator("#list")).to_contain_text("+91 98000 12345")
        pg.get_by_role("button", name="Verify email", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("Domain valid · mailbox unconfirmed")

        # Discovery search, safe source links and explicit selective saving.
        nav("Discover leads")
        pg.locator("#discovery-industry").fill("dental clinics")
        pg.locator("#discovery-city").fill("Bengaluru")
        pg.get_by_role("button", name="Search leads", exact=True).click()
        expect(pg.locator("#discovery-results .record")).to_have_count(2)
        assert pg.locator("#discovery-results a").count() == 6
        pg.locator("#lead-select-0").check()
        pg.get_by_role("button", name="Save selected leads (1)", exact=True).click()
        expect(pg.locator("#discovery-save-result")).to_contain_text("Created: 1")
        nav("Companies")
        expect(pg.locator("#list")).to_contain_text("Fixture Clinic 1")
        expect(pg.locator("#list")).not_to_contain_text("Fixture Clinic 2")

        # CSV import, page size, exact filters, export, edit/delete isolated row.
        pg.locator("#csv-tools summary").click()
        rows = ["name,website,location,industry", "QA duplicate,https://manual.example.com,Bengaluru,Dental"]
        rows += [f"CSV Company {i},https://csv{i}.example.org,Pune,Salon" for i in range(12)]
        pg.locator("#csv-text").fill("\n".join(rows))
        pg.get_by_role("button", name="Import records", exact=True).click()
        expect(pg.locator("#csv-results")).to_contain_text("Created 12")
        expect(pg.locator("#csv-results")).to_contain_text("duplicates 1")
        pg.locator("#filter-location").fill("Pune")
        pg.locator("#filter-industry").fill("Salon")
        pg.locator("#page-size").select_option("10")
        pg.get_by_role("button", name="Apply filters", exact=True).click()
        expect(pg.locator("#pagination")).to_contain_text("12 records")
        expect(pg.locator("#list .record")).to_have_count(10)
        pg.get_by_role("button", name="Next", exact=True).click()
        expect(pg.locator("#pagination")).to_contain_text("Page 2 of 2")
        expect(pg.locator("#list .record")).to_have_count(2)
        with pg.expect_download() as dl:
            pg.get_by_role("button", name="Export CSV", exact=True).click()
        exported = Path(dl.value.path()).read_text(encoding="utf-8-sig")
        assert "CSV Company 0" in exported and "manual.example.com" not in exported
        pg.get_by_role("button", name="Edit company", exact=True).first.click()
        pg.locator("#field_name").fill("CSV Edited")
        pg.get_by_role("button", name="Save changes", exact=True).click()
        expect(pg.locator("#message")).to_contain_text("Changes saved")
        pg.locator("#query").fill("CSV Edited")
        pg.get_by_role("button", name="Apply filters", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("CSV Edited")
        pg.get_by_role("button", name="Delete company", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("No records match")

        # Draft generator + review history + draft-only approval.
        nav("Campaigns")
        field("name", "QA campaign")
        saved("campaign")
        nav("Drafts")
        pg.locator("#draft-generator summary").click()
        pg.locator("#generator-campaign").select_option(index=1)
        pg.locator("#generator-contact").select_option(label="QA · office@example.com")
        pg.locator("#generator-offer").fill("AI appointment scheduling for your team")
        pg.get_by_role("button", name="Generate draft", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("AI appointment scheduling")
        pg.get_by_role("button", name="Approve draft", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("approved_draft_only")
        expect(pg.locator("#list")).to_contain_text("No messages sent")
        pg.get_by_role("button", name="Status history", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("pending_review → approved_draft_only")
        pg.get_by_role("button", name="Edit draft", exact=True).click()
        field("subject", "Updated source-based draft")
        pg.get_by_role("button", name="Save changes", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("Updated source-based draft")
        expect(pg.locator("#list")).to_contain_text("pending_review")
        pg.get_by_role("button", name="Reject draft", exact=True).click()
        expect(pg.locator("#list")).to_contain_text("rejected")

        nav("Analytics")
        expect(pg.locator("#analytics-results")).to_contain_text("QA campaign")
        expect(pg.locator("#analytics-results")).to_contain_text("Not available")
        nav("Setup checklist")
        expect(pg.locator("#onboarding-results")).to_contain_text("setup steps completed")
        nav("Agent connection")
        expect(pg.locator("#audit-log")).to_contain_text("reject_draft")
        # Every main screen remains horizontally scroll-free on narrow phones.
        names = ["Companies", "Discover leads", "Contacts", "Campaigns", "Drafts",
                 "Analytics", "Setup checklist", "Agent connection", "Account"]
        for width in (320, 360, 390, 768, 1280):
            pg.set_viewport_size({"width": width, "height": 844})
            for name in names:
                nav(name)
                assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, name)
        nav("Account")
        expect(pg.get_by_role("button", name="Change password", exact=True)).to_be_visible()
        pg.locator("#account-current_password").fill(PASSWORD)
        pg.locator("#account-new_password").fill(NEW_PASSWORD)
        pg.locator("#account-confirm_password").fill(NEW_PASSWORD)
        pg.get_by_role("button", name="Change password", exact=True).click()
        expect(pg.get_by_role("button", name="Sign in", exact=True)).to_be_visible()
        pg.locator("#password").fill(NEW_PASSWORD)
        pg.get_by_role("button", name="Sign in", exact=True).click()
        expect(pg.locator("#cards .card")).to_have_count(4)
        pg.get_by_role("button", name="Sign out", exact=True).click()
        expect(pg.get_by_role("button", name="Sign in", exact=True)).to_be_visible()
        assert pg.request.get(ui_server + "/api/status").status == 401
        assert not errors, errors
        browser.close()
