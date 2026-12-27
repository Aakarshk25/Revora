"""Deterministic hosted verification tests: no real DNS or external messages."""
import asyncio
import sqlite3
from types import SimpleNamespace

import dns.exception
import dns.resolver
import pytest

from revora import hosted_verification as verification
from revora import storage
from revora.models.company import Company
from revora.models.prospect import Prospect
from revora.state import StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed


class FakeResolver:
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = []

    async def resolve(self, name, rdtype, *, search, lifetime):
        self.calls.append((name, rdtype))
        assert name.endswith(".") and search is False
        assert 0 < lifetime <= verification.DNS_QUERY_TIMEOUT
        result = self.outcomes[rdtype]
        if isinstance(result, BaseException):
            raise result
        return result


def mx(exchange, preference=10):
    return SimpleNamespace(exchange=exchange, preference=preference)


def address(value):
    return SimpleNamespace(address=value)


@pytest.mark.asyncio
@pytest.mark.parametrize("email", [
    "", "bad", "a@@example.com", "a..b@example.com", ".x@example.com",
    "a.@example.com", "x@localhost", "x@127.0.0.1", "x@[127.0.0.1]",
    "x@-domain.com", "x@domain-.com", "x@domain..com", "x@domain.com.",
    "x@host.local", "x@domain.invalid", "a\nb@example.com", "x@a_b.com",
    "x"*65+"@example.com", "x@"+"a"*64+".com",
])
async def test_invalid_syntax_never_queries_dns(email):
    resolver = FakeResolver({})
    result = await verification.check_email(email, resolver)
    assert result["verification_status"] == "invalid"
    assert result["mailbox_confirmed"] is False
    assert result["verification_checked_at"]
    assert resolver.calls == []


@pytest.mark.asyncio
async def test_mx_only_confirms_domain_and_idna_is_absolute():
    resolver = FakeResolver({"MX": [mx("mail.example.org.")]})
    result = await verification.check_email("hello+sales@bücher.de", resolver)
    assert result["verification_status"] == "domain_valid_mailbox_unconfirmed"
    assert result["mailbox_confirmed"] is False
    assert "unconfirmed" in result["verification_reason"]
    assert resolver.calls == [("xn--bcher-kva.de.", "MX")]


@pytest.mark.asyncio
@pytest.mark.parametrize("records", [[mx(".", 0)], [mx(".", 0), mx("mail.example.com.")], [mx(".", 10)]])
async def test_null_mx_invalid_no_a_fallback(records):
    resolver = FakeResolver({"MX": records})
    result = await verification.check_email("hello@example.com", resolver)
    assert result["verification_status"] == "invalid"
    assert "null MX" in result["verification_reason"]
    assert resolver.calls == [("example.com.", "MX")]


@pytest.mark.asyncio
async def test_nxdomain_invalid_and_no_fallback():
    resolver = FakeResolver({"MX": dns.resolver.NXDOMAIN()})
    result = await verification.check_email("a@example.com", resolver)
    assert result["verification_status"] == "invalid"
    assert resolver.calls == [("example.com.", "MX")]


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [
    {"A": [address("8.8.8.8")], "AAAA": dns.resolver.NoAnswer()},
    {"A": dns.resolver.NoAnswer(), "AAAA": [address("2606:4700:4700::1111")]},
    {"A": dns.exception.Timeout(), "AAAA": [address("2606:4700:4700::1111")]},
])
async def test_absent_mx_allows_public_address_fallback(fallback):
    resolver = FakeResolver({"MX": dns.resolver.NoAnswer(), **fallback})
    result = await verification.check_email("a@example.com", resolver)
    assert result["verification_status"] == "domain_valid_mailbox_unconfirmed"
    assert result["mailbox_confirmed"] is False
    assert {kind for _, kind in resolver.calls} == {"MX", "A", "AAAA"}


@pytest.mark.asyncio
async def test_no_public_fallback_invalid():
    resolver = FakeResolver({
        "MX": dns.resolver.NoAnswer(), "A": [address("127.0.0.1")], "AAAA": [address("::1")]
    })
    result = await verification.check_email("a@example.com", resolver)
    assert result["verification_status"] == "invalid"


@pytest.mark.asyncio
async def test_dns_mx_timeout_is_temporary_not_fallback():
    resolver = FakeResolver({"MX": dns.exception.Timeout()})
    result = await verification.check_email("a@example.com", resolver)
    assert result["verification_status"] == "dns_temporary_failure"
    assert result["mailbox_confirmed"] is False
    assert resolver.calls == [("example.com.", "MX")]


@pytest.mark.asyncio
async def test_dns_address_timeout_not_invalid():
    resolver = FakeResolver({
        "MX": dns.resolver.NoAnswer(), "A": dns.exception.Timeout(), "AAAA": dns.resolver.NoAnswer(),
    })
    result = await verification.check_email("a@example.com", resolver)
    assert result["verification_status"] == "dns_temporary_failure"


@pytest.mark.asyncio
async def test_total_timeout_bounds_unresponsive_resolver(monkeypatch):
    monkeypatch.setattr(verification, "DNS_TOTAL_TIMEOUT", 0.03)

    class SlowResolver:
        async def resolve(self, *args, **kwargs):
            await asyncio.sleep(30)

    result = await asyncio.wait_for(
        verification.check_email("a@example.com", SlowResolver()), timeout=0.5
    )
    assert result["verification_status"] == "dns_temporary_failure"


async def _make_contact(state, email="hello@example.com"):
    cid = await state.add_company(Company(name="Example Clinic", website="https://example.com", domain="example.com"))
    pid = await state.add_prospect(Prospect(company_id=cid, email=email, email_status="guess"))
    return pid


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "turso_adapter"])
async def test_persist_side_table_and_keep_legacy_flags(tmp_path, monkeypatch, backend):
    path = tmp_path / "test.db"
    if backend == "sqlite":
        state = StateManager(str(path))
    else:
        seed = await build_seed()
        with sqlite3.connect(path) as conn:
            conn.executescript(seed)
        monkeypatch.setitem(storage._BACKENDS, "verification_test", TursoBackend(
            lambda: sqlite3.connect(path), sqlite3.Row, sqlite3.IntegrityError
        ))
        state = StateManager("verification_test:revora")
    await state.init_db()
    pid = await _make_contact(state)
    contacts = [{"id": pid, "email": "hello@example.com", "email_status": "guess"}]
    initial = await verification.contact_verification_states(state, contacts)
    assert initial[0]["verification_status"] == "unverified"
    assert initial[0]["verification_checked_at"] is None
    result = await verification.verify_contact(state, pid, FakeResolver({"MX": [mx("mail.example.com.")]}))
    assert result["prospect_id"] == pid
    assert result["verification_status"] == "domain_valid_mailbox_unconfirmed"
    new_state = StateManager(state.db_path)
    saved = (await verification.contact_verification_states(new_state, contacts))[0]
    assert saved["verification_status"] == result["verification_status"]
    assert saved["verification_checked_at"] == result["verification_checked_at"]
    assert saved["mailbox_confirmed"] is False
    prospect = await new_state.get_prospect(pid)
    assert prospect.email_status == "guess" and prospect.email_verified is False
    async with state._connect() as db:
        await db.execute("UPDATE prospects SET email=? WHERE id=?", ("other@example.org", pid))
        await db.commit()
    stale = await verification.contact_verification_states(state, [{"id": pid, "email": "other@example.org"}])
    assert stale[0]["verification_status"] == "unverified"
    assert stale[0]["mailbox_confirmed"] is False


@pytest.mark.asyncio
async def test_missing_contact_never_calls_dns(tmp_path):
    state = StateManager(str(tmp_path/"state.db"))
    await state.init_db()
    resolver = FakeResolver({})
    with pytest.raises(LookupError, match="not found"):
        await verification.verify_contact(state, "missing", resolver)
    assert resolver.calls == []


@pytest.mark.asyncio
async def test_email_edit_during_check_does_not_persist_old_result(tmp_path):
    state = StateManager(str(tmp_path/"state.db"))
    await state.init_db()
    pid = await _make_contact(state)

    class EditDuringDNS:
        async def resolve(self, *args, **kwargs):
            async with state._connect() as db:
                await db.execute("UPDATE prospects SET email=? WHERE id=?", ("new@example.org", pid))
                await db.commit()
            return [mx("mail.example.com.")]

    with pytest.raises(LookupError, match="changed"):
        await verification.verify_contact(state, pid, EditDuringDNS())
    records = await verification.contact_verification_states(state, [{"id": pid, "email": "new@example.org"}])
    assert records[0]["verification_status"] == "unverified"
