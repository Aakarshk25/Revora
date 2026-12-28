"""Configuration is read only in the worker/gateway, never in a Workflow."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import hmac
import os
from urllib.parse import urlsplit

from temporalio.client import Client


class ConfigError(RuntimeError):
    pass


def _flag(name: str, *, default: bool = False) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value not in {"1", "0", "true", "false", "yes", "no"}:
        raise ConfigError("Invalid " + name)
    return value in {"1", "true", "yes"}


def _secret(name: str, minimum: int = 32) -> str:
    value = os.environ.get(name, "")
    if (len(value) < minimum or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in value)):
        raise ConfigError(name + " is required as a private ASCII secret")
    return value


@dataclass(frozen=True)
class RevoraConfig:
    base_url: str
    agent_token: str = field(repr=False)

    @classmethod
    def from_environment(cls) -> "RevoraConfig":
        url = os.environ.get("REVORA_BASE_URL", "").strip()
        token = _secret("REVORA_AGENT_TOKEN")
        return cls(validate_origin(url), token)


def validate_origin(url: str) -> str:
    """Only a trusted configured HTTPS origin (loopback fixture opt-in HTTP)."""
    try:
        part = urlsplit(url)
        if (not url or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)
                or not part.hostname or part.username is not None or part.password is not None
                or part.path not in {"", "/"} or part.query or part.fragment or part.port == 0):
            raise ValueError()
        if part.scheme == "http":
            if (not _flag("REVORA_ALLOW_LOCAL_HTTP") or
                    part.hostname not in {"127.0.0.1", "localhost", "::1"}):
                raise ValueError()
        elif part.scheme != "https":
            raise ValueError()
        return f"{part.scheme}://{part.netloc}"
    except (ValueError, TypeError):
        raise ConfigError("REVORA_BASE_URL must be an HTTPS origin (loopback-only test HTTP is opt-in)") from None


@dataclass(frozen=True)
class TemporalConfig:
    address: str
    namespace: str
    task_queue: str
    tls: bool
    api_key: str | None = field(default=None, repr=False)

    @classmethod
    def from_environment(cls) -> "TemporalConfig":
        address = os.environ.get("TEMPORAL_ADDRESS", "127.0.0.1:7233").strip()
        namespace = os.environ.get("TEMPORAL_NAMESPACE", "default").strip()
        queue = os.environ.get("TEMPORAL_TASK_QUEUE", "revora-prospecting-v1").strip()
        try:
            addr = urlsplit("//" + address)
            if (not addr.hostname or not addr.port or addr.username is not None
                    or addr.password is not None or addr.path or addr.query or addr.fragment
                    or any(ord(c) <= 32 for c in address)):
                raise ValueError()
        except ValueError:
            raise ConfigError("TEMPORAL_ADDRESS must be a host:port address") from None
        if not namespace or not queue or len(namespace) > 100 or len(queue) > 100:
            raise ConfigError("Temporal namespace and task queue are required")
        local = addr.hostname in {"localhost", "127.0.0.1", "::1"}
        tls = _flag("TEMPORAL_TLS", default=not local)
        api_key = os.environ.get("TEMPORAL_API_KEY") or None
        if not tls and (not local or api_key):
            raise ConfigError("Remote or API-key Temporal connections require TLS")
        return cls(address, namespace, queue, tls, api_key)

    async def connect(self) -> Client:
        return await Client.connect(self.address, namespace=self.namespace, tls=self.tls,
                                    api_key=self.api_key, connect_timeout=timedelta(seconds=15))


def trigger_secret() -> str:
    value = _secret("REVORA_TEMPORAL_TRIGGER_TOKEN")
    for name in ("REVORA_AGENT_TOKEN", "REVORA_OWNER_PASSWORD", "CRON_SECRET",
                 "REVORA_SESSION_SECRET", "TEMPORAL_API_KEY"):
        other = os.environ.get(name, "")
        if other and hmac.compare_digest(value.encode(), other.encode()):
            raise ConfigError("Trigger token must be independent from other credentials")
    return value
