"""Tenant isolation and authorization foundation (not mounted by hosted pilot).

Production prerequisites before enabling this module at HTTP/MCP boundaries:
- Verify identity and credential kind using the identity provider on every
  request. Construct Principal from *verified server-side claims*, never a
  role, subject or kind supplied by a request body, query or model tool.
- Persist memberships in a protected control-plane store; load fresh grants
  and verify revocation/token/session state for every request. The registry
  is an immutable authorization snapshot, not a durable identity store.
- Provision a distinct Turso database and scoped credentials for each tenant;
  migrate and verify each hosted schema independently. Bind credentials and
  canonical provider database identity in a server-controlled backend factory.
  Never point two tenant locators at the same physical database, or pass a
  user's supplied URL/token/locator to StateManager. Do not migrate the
  current single-owner pilot without a separately reviewed migration.
- Replace the existing single-owner authentication and hard-coded LOCATOR
  throughout *all* request handlers, MCP tool calls, webhooks and workers with
  the authorized per-tenant StateManager returned here, and enforce the exact
  action in every handler. Tenant-aware observability, verification, records,
  analytics and secrets need their own isolated stores as well.
- Only owner/admin/reviewer humans can review drafts. There is no send
  permission, mailbox connection, signup, billing or ownership transfer
  implementation here. Approval never starts a sender.

This module deliberately has no routes, side effects, service credentials,
production signup, data migration or database provisioning logic.
"""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Iterable

from revora import storage
from revora.state import StateManager
from revora.turso_backend import TursoBackend, remote_connection

WORKSPACE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
DATABASE_IDENTITY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}\Z")
PRINCIPAL_ID = re.compile(r"[^\s\x00-\x1f\x7f]{1,200}\Z")


class WorkspaceAccessError(Exception):
    """Uniform denial for missing tenant, membership or permission."""
    status_code = 403
    detail = "Workspace access denied"

    def __init__(self):
        super().__init__(self.detail)


class WorkspaceConfigurationError(Exception):
    """Public error never includes the internal locator or credentials."""
    status_code = 503
    detail = "Workspace storage is not configured"

    def __init__(self):
        super().__init__(self.detail)


class Kind(str, Enum):
    HUMAN = "human"
    AGENT = "agent"


class Role(str, Enum):
    OWNER = "owner"
    ADMIN = "admin"
    REVIEWER = "reviewer"
    VIEWER = "viewer"
    AGENT = "agent"


class Action(str, Enum):
    READ_SUMMARY = "summary.read"
    READ_RECORDS = "records.read"
    READ_DRAFTS = "drafts.read"
    READ_CAMPAIGNS = "campaigns.read"
    READ_ANALYTICS = "analytics.read"
    READ_STATUS = "status.read"
    READ_AUDIT = "audit.read"
    CREATE_RECORD = "records.create"
    EDIT_RECORD = "records.edit"
    DELETE_RECORD = "records.delete"
    BULK_IMPORT = "records.import"
    EXPORT_RECORDS = "records.export"
    DISCOVER = "discovery.run"
    VERIFY_CONTACT = "contacts.verify"
    CREATE_CAMPAIGN = "campaigns.create"
    CREATE_DRAFT = "drafts.create"
    EDIT_DRAFT = "drafts.edit"
    REVIEW_DRAFT = "drafts.review"
    DELETE_DRAFT = "drafts.delete"
    MANAGE_MEMBERS = "workspace.members.manage"
    MANAGE_AGENT = "workspace.agent.manage"
    MANAGE_SETTINGS = "workspace.settings.manage"
    MANAGE_ACCOUNT = "account.manage"
    MANAGE_BILLING = "billing.manage"
    # Deliberate deny-all capability. Never include in any policy grants.
    SEND = "sending.send"
    ENABLE_SENDING = "sending.enable"


_READ = frozenset({Action.READ_SUMMARY, Action.READ_RECORDS, Action.READ_DRAFTS,
                   Action.READ_CAMPAIGNS})
_VIEW = _READ | {Action.READ_ANALYTICS, Action.READ_STATUS}
_REVIEW = _VIEW | {Action.EDIT_DRAFT, Action.REVIEW_DRAFT}
_ADMIN = _REVIEW | {
    Action.READ_AUDIT, Action.CREATE_RECORD, Action.EDIT_RECORD, Action.DELETE_RECORD,
    Action.BULK_IMPORT, Action.EXPORT_RECORDS, Action.DISCOVER, Action.VERIFY_CONTACT,
    Action.CREATE_CAMPAIGN, Action.CREATE_DRAFT, Action.DELETE_DRAFT,
}
_OWNER = _ADMIN | {
    Action.MANAGE_MEMBERS, Action.MANAGE_AGENT, Action.MANAGE_SETTINGS,
    Action.MANAGE_ACCOUNT, Action.MANAGE_BILLING,
}
_AGENT = _READ | {Action.CREATE_RECORD, Action.CREATE_CAMPAIGN, Action.CREATE_DRAFT}
PERMISSIONS = MappingProxyType({
    Role.OWNER: frozenset(_OWNER),
    Role.ADMIN: frozenset(_ADMIN),
    Role.REVIEWER: frozenset(_REVIEW),
    Role.VIEWER: frozenset(_VIEW),
    Role.AGENT: frozenset(_AGENT),
})


def _workspace_id(value):
    return isinstance(value, str) and bool(WORKSPACE_ID.fullmatch(value))


def _principal_id(value):
    return isinstance(value, str) and bool(PRINCIPAL_ID.fullmatch(value))


def _db_identity(value):
    return isinstance(value, str) and bool(DATABASE_IDENTITY.fullmatch(value))


@dataclass(frozen=True)
class Principal:
    """Trusted output of successful external identity/token verification.

    This class is not a credential and does not verify identity. Do not
    expose it as an API input or construct it from unverified request claims.
    """
    subject: str
    kind: Kind | str = Kind.HUMAN

    def __post_init__(self):
        try:
            if not _principal_id(self.subject):
                raise ValueError()
            object.__setattr__(self, "kind", Kind(self.kind))
        except (ValueError, TypeError):
            raise WorkspaceAccessError() from None


@dataclass(frozen=True)
class Membership:
    """A grant supplied from a verified server-side membership store only."""
    workspace_id: str
    principal_id: str
    role: Role | str
    kind: Kind | str = Kind.HUMAN

    def __post_init__(self):
        try:
            if not _workspace_id(self.workspace_id) or not _principal_id(self.principal_id):
                raise ValueError()
            kind = Kind(self.kind)
            role = Role(self.role)
            # An agent credential must never be elevated to a human role,
            # even if it has the same textual subject as a human credential.
            if (kind is Kind.AGENT) != (role is Role.AGENT):
                raise ValueError()
            object.__setattr__(self, "kind", kind)
            object.__setattr__(self, "role", role)
        except (ValueError, TypeError):
            raise WorkspaceConfigurationError() from None


@dataclass(frozen=True)
class WorkspaceConfig:
    """A storage binding from trusted provisioning (never request input).

    database_identity is the immutable canonical provider database identifier
    or its fingerprint, not a mutable display name or caller-provided alias.
    """
    workspace_id: str
    locator: str
    database_identity: str

    def __post_init__(self):
        if (not _workspace_id(self.workspace_id) or not isinstance(self.locator, str)
                or not self.locator or len(self.locator) > 500 or not _db_identity(self.database_identity)):
            raise WorkspaceConfigurationError()


@dataclass(frozen=True)
class TenantBoundBackend:
    """One separately provisioned DB, bound by trusted bootstrap code.

    The identity MUST be derived from the actual provisioned physical database
    by the trusted service (e.g. provider database ID), not from workspace
    name. The backend/factory must use only that DB's credentials. This
    wrapper attests a trusted binding, rather than attempting to inspect or
    expose secrets. It rejects the pilot's environment-global Turso factory.
    """
    backend: storage.StorageBackend
    workspace_database_identity: str
    _factory: object = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self):
        if (not _db_identity(self.workspace_database_identity)
                or not isinstance(self.backend, storage.StorageBackend)
                or isinstance(self.backend, TenantBoundBackend)):
            raise WorkspaceConfigurationError()
        if isinstance(self.backend, TursoBackend) and self.backend.factory is remote_connection:
            # Distinct wrapper instances alone do not ensure isolation when
            # each opens the same global environment database.
            raise WorkspaceConfigurationError()
        if isinstance(self.backend, TursoBackend):
            object.__setattr__(self, "_factory", self.backend.factory)

    def _check_factory(self):
        if isinstance(self.backend, TursoBackend) and self.backend.factory is not self._factory:
            # A mutable factory update is an invalid provisioning change,
            # not permission to route an already authorized workspace elsewhere.
            raise WorkspaceConfigurationError()

    async def connect(self, name: str, *, timeout: float):
        self._check_factory()
        return await self.backend.connect(name, timeout=timeout)

    async def check_schema(self, name: str) -> None:
        self._check_factory()
        await self.backend.check_schema(name)

    def exists(self, name: str) -> bool:
        self._check_factory()
        return self.backend.exists(name)


@dataclass(frozen=True)
class _StorageBinding:
    config: WorkspaceConfig
    backend: TenantBoundBackend | None
    name: str
    file_identity: tuple[int, int] | None = None


class WorkspaceState(StateManager):
    """StateManager bound to the backend object, not a mutable global alias.

    A server-side re-registration of a storage prefix cannot make an already
    authorized StateManager connect to a *different* tenant later. All data
    methods inherited from StateManager route through _connect.
    """
    def __init__(self, binding: _StorageBinding):
        super().__init__(binding.config.locator)
        self._workspace_binding = binding

    @asynccontextmanager
    async def _connect(self):
        binding = self._workspace_binding
        if binding.backend is None:
            # Local files are explicitly test-only. Verify canonical path and
            # inode if initially provisioned; no path supplied by a request.
            _verify_local(binding)
            async with storage.connect(binding.name, timeout=storage.BUSY_TIMEOUT_SECONDS) as db:
                yield db
            return
        db = await binding.backend.connect(binding.name, timeout=storage.BUSY_TIMEOUT_SECONDS)
        try:
            yield db
        finally:
            await db.close()

    async def init_db(self):
        binding = self._workspace_binding
        if binding.backend is None:
            _verify_local(binding)
            await super().init_db()
            return
        # Do not fall back to another tenant or create DB on a failed check.
        await binding.backend.check_schema(binding.name)


def _verify_local(binding):
    path = Path(binding.name)
    try:
        if str(path.resolve(strict=True)) != binding.name:
            raise WorkspaceConfigurationError()
        info = path.stat()
        if (info.st_dev, info.st_ino) != binding.file_identity:
            raise WorkspaceConfigurationError()
    except (OSError, ValueError):
        raise WorkspaceConfigurationError() from None


def _validate_binding(config, *, allow_test_local=False):
    # No local/remote URLs are interpreted from user inputs. Only a pre-
    # registered, explicitly tenant-bound backend may appear in production.
    try:
        backend, name = storage.split(config.locator)
    except (LookupError, ValueError, TypeError):
        raise WorkspaceConfigurationError() from None
    if backend is not None:
        if (not isinstance(backend, TenantBoundBackend) or not name
                or backend.workspace_database_identity != config.database_identity):
            raise WorkspaceConfigurationError()
        return _StorageBinding(config, backend, name)
    if not allow_test_local:
        raise WorkspaceConfigurationError()
    # Test-only SQLite must be a provisioned regular absolute file. Refuse
    # in-memory DBs, symlinks, missing paths and URI modes.
    try:
        path = Path(name)
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise WorkspaceConfigurationError()
        real = path.resolve(strict=True)
        info = real.stat()
        canonical = WorkspaceConfig(config.workspace_id, str(real), config.database_identity)
        return _StorageBinding(canonical, None, str(real), (info.st_dev, info.st_ino))
    except (OSError, ValueError):
        raise WorkspaceConfigurationError() from None


def _verify_binding(binding):
    if binding.backend is None:
        _verify_local(binding)
    else:
        try:
            backend, name = storage.split(binding.config.locator)
        except (LookupError, ValueError, TypeError):
            raise WorkspaceConfigurationError() from None
        if backend is not binding.backend or name != binding.name:
            raise WorkspaceConfigurationError()
        binding.backend._check_factory()


class WorkspaceRegistry:
    """Immutable trusted configuration/membership snapshot.

    Construct on the server from authoritative grants. The public route
    takes workspace ID + resource ID only; require an authenticated Principal,
    and obtain the requested action's StateManager exclusively via resolve().
    """

    def __init__(self, configs: Iterable[WorkspaceConfig], memberships: Iterable[Membership],
                 *, allow_test_local: bool = False):
        try:
            configs = list(configs)
            memberships = list(memberships)
        except TypeError:
            raise WorkspaceConfigurationError() from None
        if not configs:
            raise WorkspaceConfigurationError()
        bindings = {}
        physical_ids, locators, objects, factories, local_files = set(), set(), set(), set(), set()
        for config in configs:
            if not isinstance(config, WorkspaceConfig) or config.workspace_id in bindings:
                raise WorkspaceConfigurationError()
            binding = _validate_binding(config, allow_test_local=allow_test_local)
            if binding.config.database_identity.lower() in physical_ids or binding.config.locator in locators:
                raise WorkspaceConfigurationError()
            physical_ids.add(binding.config.database_identity.lower())
            locators.add(binding.config.locator)
            if binding.backend is not None:
                underlying = binding.backend.backend
                if id(underlying) in objects:
                    raise WorkspaceConfigurationError()
                objects.add(id(underlying))
                # Reject distinct TursoBackend objects sharing the same
                # connection factory (the global pilot/default-factory case
                # is also denied in TenantBoundBackend).
                if isinstance(underlying, TursoBackend):
                    if id(underlying.factory) in factories:
                        raise WorkspaceConfigurationError()
                    factories.add(id(underlying.factory))
            else:
                if binding.file_identity in local_files:
                    raise WorkspaceConfigurationError()
                local_files.add(binding.file_identity)
            bindings[config.workspace_id] = binding
        grants = {}
        owners = set()
        for member in memberships:
            if not isinstance(member, Membership) or member.workspace_id not in bindings:
                raise WorkspaceConfigurationError()
            key = (member.workspace_id, member.principal_id, member.kind)
            if key in grants:
                raise WorkspaceConfigurationError()
            grants[key] = member
            if member.role is Role.OWNER:
                if member.workspace_id in owners:
                    raise WorkspaceConfigurationError()
                owners.add(member.workspace_id)
        if owners != set(bindings):
            # Every configured tenant needs exactly one verified human owner.
            raise WorkspaceConfigurationError()
        self._bindings = MappingProxyType(bindings)
        self._grants = MappingProxyType(grants)
        self._allow_test_local = bool(allow_test_local)

    def authorize(self, principal: Principal, workspace_id: str, action: Action | str) -> Role:
        """No storage is touched before verifying the exact membership/action."""
        if not isinstance(principal, Principal) or not _workspace_id(workspace_id):
            raise WorkspaceAccessError()
        try:
            action = Action(action)
        except (ValueError, TypeError):
            raise WorkspaceAccessError() from None
        member = self._grants.get((workspace_id, principal.subject, principal.kind))
        if member is None or action not in PERMISSIONS[member.role]:
            raise WorkspaceAccessError()
        # Explicit defense if the permission matrix is ever changed:
        if (action is Action.REVIEW_DRAFT and principal.kind is not Kind.HUMAN) or (
                action in {Action.SEND, Action.ENABLE_SENDING}):
            raise WorkspaceAccessError()
        return member.role

    def resolve(self, principal: Principal, workspace_id: str,
                action: Action | str) -> WorkspaceState:
        """Check grants *first*, then return only that authorized tenant DB."""
        self.authorize(principal, workspace_id, action)
        binding = self._bindings[workspace_id]
        # Fail on mutable alias/factory change instead of using a new DB.
        _verify_binding(binding)
        return WorkspaceState(binding)

    def change_membership(self, principal: Principal, workspace_id: str,
                          target_principal_id: str, target_kind: Kind | str,
                          role: Role | str | None) -> "WorkspaceRegistry":
        """Validate owner-only grant/revocation; return a new snapshot.

        The caller must persist this change transactionally in the future
        durable membership store, verify the target's identity, invalidate
        sessions/tokens and refresh the registry. No side effects occur here.
        Ownership transfer requires a dedicated reviewed flow and is not
        allowed through general membership updates. Agents cannot be humans;
        neither admins nor reviewers can self-promote.
        """
        self.authorize(principal, workspace_id, Action.MANAGE_MEMBERS)
        try:
            kind = Kind(target_kind)
            if not _principal_id(target_principal_id):
                raise ValueError()
            next_role = Role(role) if role is not None else None
        except (ValueError, TypeError):
            raise WorkspaceAccessError() from None
        key = (workspace_id, target_principal_id, kind)
        previous = self._grants.get(key)
        if next_role is Role.OWNER or (previous is not None and previous.role is Role.OWNER):
            raise WorkspaceAccessError()
        if next_role is not None and ((kind is Kind.AGENT) != (next_role is Role.AGENT)):
            raise WorkspaceAccessError()
        updated = dict(self._grants)
        if next_role is None:
            updated.pop(key, None)
        else:
            updated[key] = Membership(workspace_id, target_principal_id, next_role, kind)
        # Validate the server storage bindings again; no database I/O or
        # user-provided locator is involved.
        for binding in self._bindings.values():
            _verify_binding(binding)
        return WorkspaceRegistry((binding.config for binding in self._bindings.values()),
                                 updated.values(), allow_test_local=self._allow_test_local)
