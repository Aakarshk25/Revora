"""Tenant foundation tests, isolated temporary databases; no production routes."""
import asyncio
import sqlite3
from pathlib import Path

import libsql
import pytest

from revora import storage
from revora.hosted_workspaces import (
    Action, Kind, Membership, Principal, Role, TenantBoundBackend,
    WorkspaceAccessError, WorkspaceConfig, WorkspaceConfigurationError,
    WorkspaceRegistry,
)
from revora.state import StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed


def test_role_matrix_and_default_denial(tmp_path):
    a = tmp_path / "alpha.db"
    a.touch()
    configs = [WorkspaceConfig("alpha", str(a), "tenant-alpha")]
    members = [
        Membership("alpha", "own", Role.OWNER),
        Membership("alpha", "admin", Role.ADMIN),
        Membership("alpha", "reviewer", Role.REVIEWER),
        Membership("alpha", "viewer", Role.VIEWER),
        Membership("alpha", "agent-1", Role.AGENT, Kind.AGENT),
    ]
    registry = WorkspaceRegistry(configs, members, allow_test_local=True)
    for identity, role in (
        ("own", Role.OWNER), ("admin", Role.ADMIN), ("reviewer", Role.REVIEWER),
    ):
        assert registry.authorize(Principal(identity), "alpha", Action.REVIEW_DRAFT) == role
    for identity in ("own", "admin", "reviewer", "viewer", "agent-1"):
        principal = Principal(identity, Kind.AGENT if identity=="agent-1" else Kind.HUMAN)
        for prohibited in (Action.SEND, Action.ENABLE_SENDING, "unknown-action"):
            with pytest.raises(WorkspaceAccessError):
                registry.authorize(principal, "alpha", prohibited)
    for action in (Action.MANAGE_BILLING, Action.MANAGE_ACCOUNT, Action.MANAGE_SETTINGS,
                   Action.MANAGE_AGENT, Action.MANAGE_MEMBERS):
        assert registry.authorize(Principal("own"), "alpha", action) == Role.OWNER
        for who in ("admin", "reviewer", "viewer", "agent-1"):
            with pytest.raises(WorkspaceAccessError):
                registry.authorize(Principal(who, Kind.AGENT if who=="agent-1" else Kind.HUMAN), "alpha", action)
    agent = Principal("agent-1", Kind.AGENT)
    for action in (Action.CREATE_RECORD, Action.CREATE_DRAFT, Action.CREATE_CAMPAIGN, Action.READ_RECORDS):
        assert registry.authorize(agent, "alpha", action) == Role.AGENT
    for action in (Action.REVIEW_DRAFT, Action.EDIT_DRAFT, Action.DELETE_DRAFT, Action.EDIT_RECORD,
                   Action.DELETE_RECORD, Action.BULK_IMPORT, Action.EXPORT_RECORDS, Action.READ_AUDIT):
        with pytest.raises(WorkspaceAccessError):
            registry.authorize(agent, "alpha", action)
    for action in (Action.EDIT_RECORD, Action.CREATE_DRAFT, Action.REVIEW_DRAFT, Action.EXPORT_RECORDS):
        with pytest.raises(WorkspaceAccessError):
            registry.authorize(Principal("viewer"), "alpha", action)
    assert registry.authorize(Principal("viewer"), "alpha", Action.READ_DRAFTS) == Role.VIEWER
    # Unknown tenant, invalid tenant selector, and absent membership disclose
    # precisely the same denial. A human credential cannot act as an agent.
    messages = []
    for principal, workspace in (
        (Principal("own"), "beta"), (Principal("own"), "../alpha"),
        (Principal("own"), "alpha:revora"), (Principal("viewer", Kind.AGENT), "alpha"),
        (Principal("agent-1", Kind.HUMAN), "alpha"), (Principal("unknown"), "alpha"),
    ):
        with pytest.raises(WorkspaceAccessError) as err:
            registry.resolve(principal, workspace, Action.READ_RECORDS)
        messages.append(str(err.value))
    assert set(messages) == {"Workspace access denied"}
    assert registry.resolve(Principal("admin"), "alpha", Action.CREATE_RECORD).db_path == str(a)


def test_member_grant_and_revocation_no_escalation(tmp_path):
    a = tmp_path / "alpha.db"
    b = tmp_path / "beta.db"
    a.touch()
    b.touch()
    configs = [WorkspaceConfig("alpha",str(a),"db-a"),WorkspaceConfig("beta",str(b),"db-b")]
    grants = [
        Membership("alpha","owner-a",Role.OWNER), Membership("beta","owner-b",Role.OWNER),
        Membership("alpha","admin",Role.ADMIN), Membership("alpha","viewer",Role.VIEWER),
        Membership("alpha","robot",Role.AGENT,Kind.AGENT),
    ]
    registry=WorkspaceRegistry(configs,grants,allow_test_local=True)
    owner=Principal("owner-a")
    for who in ("admin","viewer"):
        with pytest.raises(WorkspaceAccessError):
            registry.change_membership(Principal(who),"alpha",who,Kind.HUMAN,Role.OWNER)
    with pytest.raises(WorkspaceAccessError):
        registry.change_membership(owner,"beta","viewer",Kind.HUMAN,Role.ADMIN)
    with pytest.raises(WorkspaceAccessError):
        registry.change_membership(owner,"alpha","viewer",Kind.HUMAN,Role.OWNER)
    with pytest.raises(WorkspaceAccessError):
        registry.change_membership(owner,"alpha","owner-a",Kind.HUMAN,None)
    with pytest.raises(WorkspaceAccessError):
        registry.change_membership(owner,"alpha","owner-a",Kind.HUMAN,Role.VIEWER)
    with pytest.raises(WorkspaceAccessError):
        registry.change_membership(owner,"alpha","robot",Kind.AGENT,Role.ADMIN)
    with pytest.raises(WorkspaceAccessError):
        registry.change_membership(owner,"alpha","robot",Kind.HUMAN,Role.AGENT)
    upgraded=registry.change_membership(owner,"alpha","viewer",Kind.HUMAN,Role.REVIEWER)
    assert upgraded.authorize(Principal("viewer"),"alpha",Action.REVIEW_DRAFT)==Role.REVIEWER
    with pytest.raises(WorkspaceAccessError):
        registry.authorize(Principal("viewer"),"alpha",Action.REVIEW_DRAFT)
    revoked=upgraded.change_membership(owner,"alpha","viewer",Kind.HUMAN,None)
    with pytest.raises(WorkspaceAccessError):
        revoked.authorize(Principal("viewer"),"alpha",Action.READ_RECORDS)
    assert upgraded.authorize(Principal("owner-b"),"beta",Action.READ_RECORDS)==Role.OWNER
    with pytest.raises(WorkspaceConfigurationError):
        Membership("alpha","robot",Role.OWNER,Kind.AGENT)
    with pytest.raises(WorkspaceConfigurationError):
        Membership("alpha","human",Role.AGENT,Kind.HUMAN)


def test_storage_configuration_fails_closed(tmp_path):
    a=tmp_path/"alpha.db"
    a.touch()
    members=[Membership("alpha","owner-a",Role.OWNER),Membership("beta","owner-b",Role.OWNER)]
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([],[])
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db")],members[:1])
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha","unregistered_workspace:revora","db")],members[:1])
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db")],[])
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db")],members)
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db")],members[:1]*2,allow_test_local=True)
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db")],
                          [members[0],Membership("alpha","second-owner",Role.OWNER)], allow_test_local=True)
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db-a"), WorkspaceConfig("beta",str(a),"db-b")],
                          members,allow_test_local=True)
    b=tmp_path/"alias.db"
    b.symlink_to(a)
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db-a"), WorkspaceConfig("beta",str(b),"db-b")],
                          members,allow_test_local=True)
    c=tmp_path/"hardlink.db"
    c.hardlink_to(a)
    with pytest.raises(WorkspaceConfigurationError):
        WorkspaceRegistry([WorkspaceConfig("alpha",str(a),"db-a"), WorkspaceConfig("beta",str(c),"db-b")],
                          members,allow_test_local=True)
    with pytest.raises(WorkspaceConfigurationError):
        TenantBoundBackend(TursoBackend(),"db-a")  # global pilot DB explicitly forbidden


@pytest.fixture(params=["sqlite","libsql"])
def bound_db(tmp_path, request):
    """Two isolated databases with same real hosted schema via backend adapters."""
    paths = [tmp_path/"one.db", tmp_path/"two.db"]
    for path in paths:
        with sqlite3.connect(path) as db:
            db.executescript(asyncio.run(build_seed()))
    class CountingBackend(TursoBackend):
        def __init__(self, *args,**kwargs):
            super().__init__(*args,**kwargs)
            self.connections=0
        async def connect(self,name,*,timeout):
            self.connections+=1
            return await super().connect(name,timeout=timeout)
    def build(path):
        if request.param=="sqlite":
            return CountingBackend(lambda:sqlite3.connect(path),sqlite3.Row,sqlite3.IntegrityError)
        return CountingBackend(lambda:libsql.connect(str(path)))
    first,second=build(paths[0]),build(paths[1])
    a=TenantBoundBackend(first,"physical-db-alpha")
    b=TenantBoundBackend(second,"physical-db-beta")
    storage.register_backend("tenant_alpha_test", a)
    storage.register_backend("tenant_beta_test", b)
    configs=[
        WorkspaceConfig("alpha","tenant_alpha_test:revora","physical-db-alpha"),
        WorkspaceConfig("beta","tenant_beta_test:revora","physical-db-beta"),
    ]
    grants=[Membership("alpha","alice",Role.OWNER),Membership("beta","bob",Role.OWNER),
            Membership("alpha","alice-agent",Role.AGENT,Kind.AGENT),
            Membership("beta","viewer",Role.VIEWER)]
    registry=WorkspaceRegistry(configs,grants)
    yield registry, configs, grants, first, second, a,b
    storage.unregister_backend("tenant_alpha_test")
    storage.unregister_backend("tenant_beta_test")


def test_cross_tenant_storage_isolation_even_for_identical_ids(bound_db):
    registry, configs, grants,first,second,a,b=bound_db
    async def run():
        # Reject before choosing or opening any tenant DB.
        with pytest.raises(WorkspaceAccessError):
            registry.resolve(Principal("alice"),"beta",Action.READ_RECORDS)
        with pytest.raises(WorkspaceAccessError):
            registry.resolve(Principal("alice-agent",Kind.AGENT),"beta",Action.CREATE_RECORD)
        assert first.connections==second.connections==0
        alpha=registry.resolve(Principal("alice"),"alpha",Action.CREATE_RECORD)
        beta=registry.resolve(Principal("bob"),"beta",Action.CREATE_RECORD)
        await alpha.init_db()
        await beta.init_db()
        # Same identifier present in both physical databases.
        async with alpha._connect() as db:
            await db.execute("INSERT INTO companies(id,name,domain) VALUES (?,?,?)",
                             ("same-id","Alpha confidential","alpha.example"))
            await db.commit()
        async with beta._connect() as db:
            await db.execute("INSERT INTO companies(id,name,domain) VALUES (?,?,?)",
                             ("same-id","Beta confidential","beta.example"))
            await db.commit()
        async def get(s):
            async with s._connect() as db:
                async with db.execute("SELECT name FROM companies WHERE id='same-id'") as cur:
                    return (await cur.fetchone())[0]
        assert await get(registry.resolve(Principal("alice"),"alpha",Action.READ_RECORDS))=="Alpha confidential"
        assert await get(registry.resolve(Principal("viewer"),"beta",Action.READ_RECORDS))=="Beta confidential"
        with pytest.raises(WorkspaceAccessError):
            registry.resolve(Principal("viewer"),"beta",Action.DELETE_RECORD)
        assert await get(registry.resolve(Principal("alice-agent",Kind.AGENT),"alpha",Action.READ_RECORDS))=="Alpha confidential"
        # Even after resolving, a later backend alias change cannot redirect
        # the already authorized StateManager into the other DB.
        storage.register_backend("tenant_alpha_test",b)
        with pytest.raises(WorkspaceConfigurationError):
            registry.resolve(Principal("alice"),"alpha",Action.READ_RECORDS)
        with pytest.raises(WorkspaceConfigurationError):
            registry.change_membership(Principal("alice"),"alpha","new-viewer",Kind.HUMAN,Role.VIEWER)
        assert await get(alpha)=="Alpha confidential"
        # Restore the alias but mutate the existing backend factory; both
        # new and previously authorized states must refuse the changed factory.
        storage.register_backend("tenant_alpha_test",a)
        factory=first.factory
        first.factory=second.factory
        try:
            with pytest.raises(WorkspaceConfigurationError):
                registry.resolve(Principal("alice"),"alpha",Action.READ_RECORDS)
            with pytest.raises(WorkspaceConfigurationError):
                await get(alpha)
        finally:
            first.factory=factory
        storage.register_backend("tenant_alpha_test",b)
        # Unauthorized workspace is still uniform 403, even if configuration
        # is now invalid, preventing enumeration.
        with pytest.raises(WorkspaceAccessError):
            registry.resolve(Principal("bob"),"alpha",Action.READ_RECORDS)
    asyncio.run(run())


def test_duplicate_backend_aliases_and_unbound_backend_rejected(bound_db):
    registry,configs,grants,first,second,a,b=bound_db
    # Same wrapper/physical DB registered using two aliases.
    storage.register_backend("tenant_alias_test",a)
    try:
        with pytest.raises(WorkspaceConfigurationError):
            WorkspaceRegistry([configs[0],WorkspaceConfig("beta","tenant_alias_test:revora","physical-db-alpha")],grants)
        with pytest.raises(WorkspaceConfigurationError):
            WorkspaceRegistry([configs[0],WorkspaceConfig("beta","tenant_alias_test:revora","fake-different-id")],grants)
        # Distinct wrappers around the identical underlying object are still prohibited.
        storage.register_backend("tenant_alias_test",TenantBoundBackend(first,"different-id"))
        with pytest.raises(WorkspaceConfigurationError):
            WorkspaceRegistry([configs[0],WorkspaceConfig("beta","tenant_alias_test:revora","different-id")],grants)
        # A raw/unbound backend cannot be used even if the alias is valid.
        storage.register_backend("tenant_alias_test",second)
        with pytest.raises(WorkspaceConfigurationError):
            WorkspaceRegistry([configs[0],WorkspaceConfig("beta","tenant_alias_test:revora","physical-db-beta")],grants)
    finally:
        storage.unregister_backend("tenant_alias_test")
