"""Environment-backed configuration for the isolated worker."""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse


def _env_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(value: str | None, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    if value is None or not value.strip():
        result = default
    else:
        try:
            result = int(value)
        except ValueError as exc:
            raise ValueError(f"invalid integer configuration value: {value!r}") from exc
    if result < minimum:
        raise ValueError(f"configuration value must be >= {minimum}: {result}")
    if maximum is not None and result > maximum:
        raise ValueError(f"configuration value must be <= {maximum}: {result}")
    return result


DEFAULT_EVOMI_ENTRY_HOST = "entry-eu.evomi-proxy.com"
EVOMI_US_ENTRY_HOSTS = {
    "core-residential.evomi.com",
    "rp.evomi.com",
    "entry.evomi-proxy.com",
    "entry-us.evomi-proxy.com",
}


def prefer_clean_evomi_entry(hostname: str, env: Mapping[str, str] | None = None) -> str:
    """Route Evomi's default US entry through its EU entry gateway.

    Evomi's geo-DNS sends this US-hosted worker to entry-us pools whose exits
    are challenged by Google Lens far more often than the EU entry gateway.
    ``EVOMI_PROXY_ENTRY_HOST`` overrides the entry host; an empty value keeps
    the configured host unchanged.
    """
    normalized = hostname.strip().lower()
    if normalized not in EVOMI_US_ENTRY_HOSTS:
        return hostname
    values = os.environ if env is None else env
    override = values.get("EVOMI_PROXY_ENTRY_HOST")
    if override is None:
        return DEFAULT_EVOMI_ENTRY_HOST
    return override.strip() or hostname


def normalize_proxy_url(value: str | None, env: Mapping[str, str] | None = None) -> str | None:
    """Normalize and sanitize proxy URLs for Playwright/Chromium compatibility.

    Chromium does not support authenticated SOCKS5 proxies directly, but modern
    residential and mobile proxy services (such as AnyIP) support standard HTTP
    CONNECT tunnels on the exact same port and credentials. This helper parses
    colon-delimited, socks5://, and URI strings into a standard HTTP proxy URL.
    It also removes stale carrier ASNs (like '|asn_701') that yield 502 no peers.
    """
    if not value or not value.strip():
        return None
    raw = value.strip().strip("'\"")
    # Colon-delimited format: [scheme://]host:port:user:pass
    colon_match = re.match(r"^(?:(https?|socks5h?):\/\/)?([^:]+):(\d+):([^:]+):(.+)$", raw)
    if colon_match:
        _, host, port, user, password = colon_match.groups()
        user = user.replace("|asn_701", "")
        host = prefer_clean_evomi_entry(host, env)
        return f"http://{user}:{password}@{host}:{port}"

    if not re.match(r"^[a-zA-Z0-9+-.]+:\/\/", raw):
        raw = "http://" + raw

    parsed = urlparse(raw)
    if parsed.scheme and parsed.hostname:
        scheme = "http" if parsed.scheme.startswith("socks5") else parsed.scheme
        user = (parsed.username or "").replace("|asn_701", "")
        password = parsed.password or ""
        auth = f"{user}:{password}@" if user or password else ""
        port = f":{parsed.port}" if parsed.port else ""
        host = prefer_clean_evomi_entry(parsed.hostname, env)
        return f"{scheme}://{auth}{host}{port}"

    return raw


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    """Runtime settings with safe defaults.

    ``mode=disabled`` never constructs a browser. ``mode=fixture`` is intended
    for deterministic local runs. ``mode=live`` is accepted only when both
    explicit live gates are true.
    """

    redis_url: str = "redis://127.0.0.1:6379/0"
    stream_name: str = "lens:jobs:v1"
    group_name: str = "scrapling-workers"
    consumer_name: str = "scrapling-worker-local"
    image_storage_dir: Path = Path("/data/images")
    result_ttl_seconds: int = 3600
    attempt_ttl_seconds: int = 86400
    max_attempts: int = 3
    block_ms: int = 1000
    # Google searches commonly exceed five seconds. Reclaim must wait longer
    # than one bounded browser operation, or another consumer runs the same
    # still-active job and doubles Lens traffic.
    reclaim_idle_ms: int = 120000
    reclaim_batch: int = 10
    heartbeat_ttl_seconds: int = 60
    browser_timeout_ms: int = 35000
    max_pages: int = 1
    headless: bool = True
    target_url: str = "https://www.google.com/?olud="
    mode: str = "disabled"
    deployment_mode: str | None = None
    fixture_dir: Path = Path("scrapling_worker/fixtures")
    live_enabled: bool = False
    live_authorized: bool = False
    proxy_url: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WorkerConfig":
        values = os.environ if env is None else env
        host = values.get("HOSTNAME") or socket.gethostname() or "local"
        safe_host = "".join(character if character.isalnum() or character in "-_." else "-" for character in host)
        consumer_name = values.get("SCRAPLING_CONSUMER_NAME", f"scrapling-worker-{safe_host}-{os.getpid()}")
        mode = values.get("SCRAPLING_WORKER_MODE", "disabled").strip().lower()
        if mode not in {"disabled", "fixture", "live"}:
            raise ValueError("SCRAPLING_WORKER_MODE must be disabled, fixture, or live")

        deployment_mode_raw = values.get("LENS_DEPLOYMENT_MODE", "").strip().lower()
        deployment_mode = deployment_mode_raw or None
        if deployment_mode is not None and deployment_mode not in {"fixture", "live"}:
            raise ValueError("LENS_DEPLOYMENT_MODE must be fixture or live")
        if deployment_mode is not None and mode != deployment_mode:
            raise ValueError(
                "LENS_DEPLOYMENT_MODE must match SCRAPLING_WORKER_MODE "
                f"(got {deployment_mode!r} and {mode!r})"
            )

        adapter = values.get("LENS_ADAPTER", "").strip().lower()
        if adapter and adapter not in {"mock", "scrapling"}:
            raise ValueError("LENS_ADAPTER must be mock or scrapling")
        if mode in {"fixture", "live"} and adapter and adapter != "scrapling":
            raise ValueError(
                f"SCRAPLING_WORKER_MODE={mode} requires LENS_ADAPTER=scrapling"
            )
        if mode == "disabled" and adapter == "scrapling":
            raise ValueError(
                "SCRAPLING_WORKER_MODE=disabled cannot be used with "
                "LENS_ADAPTER=scrapling; select fixture or live"
            )

        live_enabled = _env_bool(values.get("GOOGLE_LENS_LIVE_ENABLED"))
        raw_live_authorized = values.get("GOOGLE_LENS_LIVE_AUTHORIZED", "").strip()
        live_authorized = raw_live_authorized == "I_UNDERSTAND_AND_AUTHORIZE"
        if mode != "live" and (
            live_enabled
            or raw_live_authorized.lower() not in {"", "false", "0", "no", "off"}
        ):
            raise ValueError(
                "Google Lens live authorization variables require "
                "SCRAPLING_WORKER_MODE=live"
            )
        if mode == "live" and not (live_enabled and live_authorized):
            raise ValueError(
                "live Scrapling mode requires GOOGLE_LENS_LIVE_ENABLED=true and "
                "GOOGLE_LENS_LIVE_AUTHORIZED=I_UNDERSTAND_AND_AUTHORIZE"
            )

        raw_proxy = (
            values.get("SCRAPLING_PROXY_URL")
            or values.get("PROXY_URL")
            or values.get("HTTP_PROXY")
            or values.get("HTTPS_PROXY")
        )
        proxy_url = normalize_proxy_url(raw_proxy, values)

        browser_timeout_ms = _env_int(
            values.get("SCRAPLING_BROWSER_TIMEOUT_MS"), 35000, minimum=1000
        )
        reclaim_idle_ms = _env_int(
            values.get("LENS_RECLAIM_IDLE_MS"), 120000, minimum=0
        )
        minimum_reclaim_idle_ms = browser_timeout_ms + 30000
        if reclaim_idle_ms < minimum_reclaim_idle_ms:
            raise ValueError(
                "LENS_RECLAIM_IDLE_MS must be at least 30 seconds longer than "
                "SCRAPLING_BROWSER_TIMEOUT_MS to prevent duplicate processing"
            )

        return cls(
            redis_url=values.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
            stream_name=values.get("LENS_JOB_STREAM", "lens:jobs:v1"),
            group_name=values.get("LENS_CONSUMER_GROUP", "scrapling-workers"),
            consumer_name=consumer_name,
            image_storage_dir=Path(values.get("IMAGE_STORAGE_DIR", "/data/images")),
            result_ttl_seconds=_env_int(values.get("LENS_RESULT_TTL_SECONDS"), 3600, minimum=1),
            attempt_ttl_seconds=_env_int(values.get("LENS_ATTEMPT_TTL_SECONDS"), 86400, minimum=1),
            max_attempts=_env_int(values.get("LENS_MAX_ATTEMPTS"), 3, minimum=1, maximum=10),
            block_ms=_env_int(values.get("LENS_BLOCK_MS"), 1000, minimum=100),
            reclaim_idle_ms=reclaim_idle_ms,
            reclaim_batch=_env_int(values.get("LENS_RECLAIM_BATCH"), 10, minimum=1, maximum=100),
            heartbeat_ttl_seconds=_env_int(
                values.get("SCRAPLING_HEARTBEAT_TTL_SECONDS")
                or values.get("LENS_HEARTBEAT_TTL_SECONDS"),
                60,
                minimum=10,
            ),
            browser_timeout_ms=browser_timeout_ms,
            max_pages=_env_int(values.get("SCRAPLING_MAX_PAGES"), 1, minimum=1, maximum=50),
            headless=_env_bool(values.get("SCRAPLING_HEADLESS"), default=True),
            target_url=values.get("GOOGLE_LENS_TARGET_URL", "https://www.google.com/?olud="),
            mode=mode,
            deployment_mode=deployment_mode,
            fixture_dir=Path(values.get("SCRAPLING_FIXTURE_DIR", "scrapling_worker/fixtures")),
            live_enabled=live_enabled,
            live_authorized=live_authorized,
            proxy_url=proxy_url,
        )

    @property
    def live_gate_open(self) -> bool:
        """Whether both explicit live gates are open."""

        return self.live_enabled and self.live_authorized
