"""Offline fixture and explicitly gated Scrapling browser adapters."""

from __future__ import annotations

import asyncio
import base64
import http.client
import os
import re
import secrets
import ssl
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlparse

from scrapling.parser import Selector

from .config import WorkerConfig
from .contract import StreamJob
from .parser import LensPageSnapshot, snapshot_from_page

CLOSE_TIMEOUT_SECONDS = 5.0
EVOMI_PROXY_DOMAIN_SUFFIXES = (".evomi.com", ".evomi-proxy.com")
DEFAULT_SESSION_WARM_URL = "https://ip.evomi.com/s"
SESSION_WARM_TIMEOUT_SECONDS = 10.0
MAX_ATTEMPT_TIMEOUT_SECONDS = 30.0


class AdapterError(RuntimeError):
    """A browser or fixture adapter failure mapped by the worker."""

    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class PageAdapter(Protocol):
    async def check_ready(self) -> None: ...

    async def search(self, job: StreamJob, image_path: Path) -> LensPageSnapshot: ...

    async def close(self) -> None: ...


class FixturePageAdapter:
    """Deterministic adapter: reads local HTML and never starts a browser."""

    def __init__(self, fixture_dir: Path, default_fixture: str = "success") -> None:
        self.fixture_dir = fixture_dir
        self.default_fixture = default_fixture

    async def check_ready(self) -> None:
        if not self.fixture_dir.is_dir():
            raise AdapterError("fixture_missing", "configured local fixture directory is unavailable", retryable=False)

    async def search(self, job: StreamJob, image_path: Path) -> LensPageSnapshot:
        if not image_path.is_file():
            raise AdapterError("image_missing", "shared image file does not exist", retryable=False)
        fixture_name = _safe_fixture_name(job.fixture or self.default_fixture)
        fixture_path = self.fixture_dir / f"{fixture_name}.html"
        try:
            html = fixture_path.read_bytes()
        except OSError as exc:
            raise AdapterError("fixture_missing", "configured local fixture is unavailable", retryable=False) from exc
        page = Selector(content=html, url=f"fixture://{fixture_name}")
        return snapshot_from_page(page, timings={"adapterMs": 0})

    async def close(self) -> None:
        return None


class PreemptiveProxyForwarder:
    """In-process TCP proxy that attaches preemptive Proxy-Authorization headers.

    Chromium's Playwright driver omits Proxy-Authorization on initial CONNECT handshakes,
    which causes residential proxy gateways (like AnyIP) to reject or stall the connection.
    This local forwarder transparently attaches the upstream credentials on every tunnel request.
    """

    def __init__(self, upstream_url: str) -> None:
        parsed = urlparse(upstream_url)
        self.upstream_host = parsed.hostname or "127.0.0.1"
        self.upstream_port = parsed.port or 80
        username = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        if username:
            auth_bytes = f"{username}:{password}".encode("utf-8")
            self.auth_header: bytes | None = b"Basic " + base64.b64encode(auth_bytes)
        else:
            self.auth_header = None
        self._server: asyncio.Server | None = None
        self._clients: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        self.port: int | None = None

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept_client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{self.port}"

    def _accept_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._server is None or not self._server.is_serving():
            writer.close()
            return
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._clients.pop)

    async def close(self) -> None:
        server = self._server
        if server is not None:
            server.close()
            # Python 3.12 waits for accepted connections in Server.wait_closed().
            # Chrome can keep these tunnels open while the adapter is closing.
            clients = tuple(self._clients.items())
            for task, writer in clients:
                writer.close()
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(*(task for task, _ in clients), return_exceptions=True)
            await server.wait_closed()
            if self._server is server:
                self._server = None

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while not reader.at_eof():
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        finally:
            with suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _handle_client(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            line = await client_reader.readline()
            if not line:
                client_writer.close()
                return

            up_reader, up_writer = await asyncio.open_connection(self.upstream_host, self.upstream_port)
            headers: list[bytes] = []
            while True:
                h = await client_reader.readline()
                if not h or h == b"\r\n":
                    break
                if not h.lower().startswith(b"proxy-authorization:"):
                    headers.append(h)

            up_writer.write(line)
            if self.auth_header:
                up_writer.write(b"Proxy-Authorization: " + self.auth_header + b"\r\n")
            for h in headers:
                up_writer.write(h)
            up_writer.write(b"\r\n")
            await up_writer.drain()

            t1 = asyncio.create_task(self._pipe(client_reader, up_writer))
            t2 = asyncio.create_task(self._pipe(up_reader, client_writer))
            await asyncio.gather(t1, t2, return_exceptions=True)
        except Exception:
            pass
        finally:
            with suppress(Exception):
                client_writer.close()
                await client_writer.wait_closed()
            if up_writer is not None:
                with suppress(Exception):
                    up_writer.close()
                    await up_writer.wait_closed()


def is_evomi_proxy_url(proxy_url: str | None) -> bool:
    if not proxy_url:
        return False
    hostname = (urlparse(proxy_url).hostname or "").lower()
    return hostname == "evomi.com" or hostname.endswith(EVOMI_PROXY_DOMAIN_SUFFIXES)


def _warm_proxy_session_sync(proxy_url: str, warm_url: str, timeout_seconds: float) -> None:
    """Bind a fresh sticky proxy session with one sequential request.

    Evomi allocates an exit IP lazily. Several concurrent connections arriving
    with a brand-new session token can each receive a different IP, which makes
    Google see inconsistent client addresses and return HTTP 429 / a human
    verification page. One completed request before Chrome starts fixes the
    session's exit IP for the browser's parallel connections.
    """
    proxy = urlparse(proxy_url)
    target = urlparse(warm_url)
    if proxy.scheme != "http" or not proxy.hostname:
        raise ValueError("the sticky proxy URL must use HTTP with a hostname")
    if target.scheme != "https" or not target.hostname:
        raise ValueError("the session warm-up URL must use HTTPS")

    username = unquote(proxy.username or "")
    password = unquote(proxy.password or "")
    auth_header: dict[str, str] = {}
    if username:
        credentials = f"{username}:{password}".encode("utf-8")
        auth_header["Proxy-Authorization"] = "Basic " + base64.b64encode(credentials).decode("ascii")

    request_headers = {"User-Agent": "Mozilla/5.0", "Accept": "*/*", "Connection": "close"}
    connection = http.client.HTTPSConnection(
        proxy.hostname,
        proxy.port or 80,
        timeout=timeout_seconds,
        context=ssl.create_default_context(),
    )
    try:
        connection.set_tunnel(
            target.hostname,
            target.port or 443,
            headers={**auth_header, **request_headers},
        )
        path = target.path or "/"
        if target.query:
            path = f"{path}?{target.query}"
        connection.request("GET", path, headers=request_headers)
        response = connection.getresponse()
        response.read(1024)
        if response.status >= 400:
            raise RuntimeError(f"proxy session warm-up returned HTTP {response.status}")
    finally:
        connection.close()


async def warm_sticky_proxy_session(proxy_url: str | None) -> None:
    if not is_evomi_proxy_url(proxy_url):
        return
    assert proxy_url is not None
    warm_url = os.environ.get("EVOMI_SESSION_WARM_URL", DEFAULT_SESSION_WARM_URL).strip() or DEFAULT_SESSION_WARM_URL
    try:
        await asyncio.to_thread(_warm_proxy_session_sync, proxy_url, warm_url, SESSION_WARM_TIMEOUT_SECONDS)
    except Exception as exc:
        raise AdapterError(
            "lens_loading",
            f"the residential proxy session could not be pinned before browser startup: {exc}",
            retryable=True,
        ) from exc


class ScraplingLensAdapter:
    """Visible DOM adapter backed by Scrapling 0.4.15's async session.

    This class is never constructed by default. The worker factory requires
    both explicit live authorization variables before selecting it.
    """

    def __init__(self, config: WorkerConfig) -> None:
        if not config.live_gate_open:
            raise AdapterError(
                "live_disabled",
                "live Scrapling mode requires both explicit Google Lens authorization gates",
                retryable=False,
            )
        self.config = config
        self._session: Any | None = None
        self._session_close: asyncio.Task[Any] | None = None
        self._forwarder: PreemptiveProxyForwarder | None = None

    async def check_ready(self) -> None:
        """Verify installed Google Chrome before publishing the worker heartbeat."""

        from .browser_smoke import check_browser

        try:
            await check_browser(timeout_ms=min(self.config.browser_timeout_ms, 10_000))
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(
                "browser_unavailable",
                "Google Chrome is unavailable to the Scrapling browser worker",
                retryable=True,
            ) from exc

    async def search(self, job: StreamJob, image_path: Path) -> LensPageSnapshot:
        deadline = time.monotonic() + self.config.browser_timeout_ms / 1000
        try:
            # Proxy recovery shares one deadline. Client cancellation can also
            # stop this entire search, including browser/session rotation.
            async with asyncio.timeout(self.config.browser_timeout_ms / 1000):
                return await self._search_with_proxy_recovery(job, image_path, deadline)
        except TimeoutError as exc:
            with suppress(Exception):
                await self.close()
            raise AdapterError("lens_loading", "the Lens search exhausted its total browser deadline", retryable=True) from exc

    async def _search_with_proxy_recovery(self, job: StreamJob, image_path: Path, deadline: float) -> LensPageSnapshot:
        if not image_path.is_file():
            raise AdapterError("image_missing", "shared image file does not exist", retryable=False)

        started = time.monotonic()
        action_error: AdapterError | None = None
        last_state: dict[str, Any] = {}
        captured_all_html: str | None = None
        captured_ai_html: str | None = None

        async def page_action(page: Any) -> None:
            nonlocal action_error, last_state, captured_all_html, captured_ai_html
            try:
                page_url = getattr(page, "url", "")
                if "/sorry/" in page_url or "captcha" in page_url:
                    raise AdapterError("lens_challenge", "Google requested human verification", retryable=False)

                # Accept Google cookie consent if present
                with suppress(Exception):
                    consent_btn = page.locator('button:has-text("Accept all"), button:has-text("I agree"), form[action*="consent"] button').first
                    if await consent_btn.count() > 0:
                        await consent_btn.click(timeout=1500)
                        await asyncio.sleep(0.5)

                lens_input = page.locator('input[type="file"][name="encoded_image"]')
                try:
                    await lens_input.wait_for(state="attached", timeout=6000)
                except Exception:
                    pass

                if await lens_input.count() == 0:
                    camera = page.locator('[aria-label="Search by image"]')
                    if await camera.count() > 0:
                        try:
                            await camera.click(timeout=2000)
                        except Exception:
                            pass

                if await lens_input.count() == 0:
                    upload_btn = page.get_by_role("button", name="upload a file")
                    try:
                        if await upload_btn.count() > 0:
                            await upload_btn.click(timeout=1500)
                    except Exception:
                        pass
                    try:
                        await lens_input.wait_for(state="attached", timeout=2000)
                    except Exception:
                        pass

                if await lens_input.count() == 0:
                    page_url = getattr(page, "url", "")
                    if "/sorry/" in page_url or "captcha" in page_url:
                        raise AdapterError("lens_challenge", "Google requested human verification", retryable=False)
                    raise AdapterError("lens_loading", "Lens upload input not found on page", retryable=True)

                await lens_input.set_input_files(_browser_file_payload(image_path), timeout=5000)

                polling_deadline = deadline - 0.25
                search_page_seen_at = None
                first_result_seen_at = None
                prompt_text = (job.options.q or "").strip()
                prompt_injected = False

                while time.monotonic() < polling_deadline:
                    try:
                        state = await page.evaluate(
                            """() => {
                              const body = document.body?.innerText ?? '';
                              const searchParams = new URLSearchParams(location.search);
                              const searchResults = location.pathname === '/search';
                              const resultSelector = 'a[href^="/goto?url="], a.LBcIee[href], [data-subtree*="aimfl"], div.mZJni, div.n6owBd, [data-lens-result], [data-visual-match], [data-result-card], [data-lens-section="visual-matches"] a[href], [data-exact-match]';
                              return {
                                path: location.pathname,
                                udm: searchParams.get('udm'),
                                challenge: location.pathname.startsWith('/sorry/') || /captcha|recaptcha|verify you are human|unusual traffic|not a robot|robot check/i.test(body),
                                empty: /no (?:visual )?matches|no results found|couldn['’]t find|try another image|nothing found/i.test(body),
                                resultCount: document.querySelectorAll(resultSelector).length,
                                gotoCount: document.querySelectorAll('a[href^="/goto?url="]').length,
                                mainLinkCount: document.querySelectorAll('a[href^="/goto?url="], a.LBcIee[href]').length,
                                fileInputCount: document.querySelectorAll('input[type="file"][name="encoded_image"]').length,
                                bodyLength: body.length,
                                onSearchPage: searchResults,
                                results: searchResults && document.querySelectorAll(resultSelector).length > 0
                              };
                            }"""
                        )
                        last_state = state
                    except Exception:
                        # Google may replace the document during upload and result navigation.
                        await asyncio.sleep(0.05)
                        continue
                    if state["challenge"]:
                        raise AdapterError("lens_challenge", "Google requested human verification", retryable=False)
                    if state["empty"]:
                        raise AdapterError("lens_empty", "Google returned no visual matches", retryable=False)

                    if state.get("onSearchPage") and prompt_text and not prompt_injected:
                        try:
                            prompt_input = page.locator(
                                'textarea[placeholder*="Add to your search" i], textarea[name="q"], input[name="q"]'
                            ).first
                            prompt_injected = True
                            if await prompt_input.count() > 0:
                                with suppress(Exception):
                                    await prompt_input.fill(prompt_text, timeout=1500)
                        except Exception:
                            pass

                    if state["results"]:
                        count = state.get("resultCount", 0)
                        if not count or count >= 8 or (first_result_seen_at is not None and time.monotonic() - first_result_seen_at >= 0.8):
                            if hasattr(page, "content"):
                                with suppress(Exception):
                                    captured_all_html = await page.content()

                            try:
                                ai_tab = page.locator(
                                    'a[href*="udm=50"], '
                                    '[role="tab"]:has-text("AI Mode"), '
                                    'a:has-text("AI Mode"), '
                                    'button:has-text("AI Mode"), '
                                    'div[role="tab"]:has-text("AI Mode"), '
                                    'div[role="button"]:has-text("AI Mode")'
                                ).first
                                if await ai_tab.count() > 0:
                                    await ai_tab.click(timeout=1500)
                                    ai_deadline = min(deadline - 0.2, time.monotonic() + 4.5)
                                    while time.monotonic() < ai_deadline:
                                        ai_state = await page.evaluate(
                                            """() => {
                                              const body = document.body?.innerText ?? '';
                                              const hasReply = /AI Mode reply|AI Overview/i.test(body);
                                              const hasContainer = Boolean(document.querySelector('section.overview, [data-attrid="wa:/description"], div.ai-overview, div[jsname="x3Ekwe"], div[aria-label*="AI Mode" i]'));
                                              const isBusy = Boolean(document.querySelector('[aria-busy="true"], [role="progressbar"], [data-loading="true"]'));
                                              return { ready: (hasReply || hasContainer) && !isBusy };
                                            }"""
                                        )
                                        if ai_state.get("ready"):
                                            break
                                        await asyncio.sleep(0.15)
                                    if hasattr(page, "content"):
                                        with suppress(Exception):
                                            captured_ai_html = await page.content()
                            except Exception:
                                pass
                            return
                        if first_result_seen_at is None:
                            first_result_seen_at = time.monotonic()
                    if state.get("onSearchPage"):
                        if search_page_seen_at is None:
                            search_page_seen_at = time.monotonic()
                        elif time.monotonic() - search_page_seen_at > 8.0:
                            raise AdapterError("lens_empty", "Google returned no visual matches", retryable=False)
                    await asyncio.sleep(0.05)
                diagnostic = ", ".join(
                    f"{key}={last_state.get(key)}"
                    for key in ("path", "udm", "resultCount", "gotoCount", "mainLinkCount", "fileInputCount", "bodyLength")
                    if key in last_state
                )
                suffix = f" ({diagnostic})" if diagnostic else ""
                raise AdapterError(
                    "lens_loading",
                    f"the Lens page did not expose a terminal state in time{suffix}",
                    retryable=True,
                )
            except AdapterError as exc:
                # Scrapling logs and suppresses page_action exceptions, so carry
                # the terminal state out of the hook ourselves.
                action_error = exc
            except Exception as exc:
                action_error = AdapterError("lens_browser", f"the Lens browser operation failed: {exc}", retryable=True)

        max_attempts = 4 if self.config.proxy_url else 1
        for attempt in range(max_attempts):
            action_error = None
            last_state = {}
            try:
                if deadline - time.monotonic() <= 0.05:
                    raise AdapterError(
                        "lens_loading",
                        "the Lens search exhausted its total browser deadline",
                        retryable=True,
                    )
                session = await self._ensure_session()
                attempt_timeout = min(deadline - time.monotonic(), MAX_ATTEMPT_TIMEOUT_SECONDS)
                if attempt_timeout <= 0.05:
                    raise TimeoutError
                async with asyncio.timeout(attempt_timeout):
                    page = await session.fetch(self.config.target_url, page_action=page_action)
                if action_error is not None:
                    raise action_error
                base_page = (
                    Selector(
                        content=captured_all_html.encode("utf-8") if isinstance(captured_all_html, str) else captured_all_html,
                        url=getattr(page, "url", ""),
                    )
                    if captured_all_html
                    else page
                )
                base_snapshot = snapshot_from_page(
                    base_page,
                    timings={"adapterMs": int((time.monotonic() - started) * 1000)},
                )
                if not captured_ai_html:
                    return base_snapshot

                ai_snapshot = snapshot_from_page(
                    Selector(
                        content=captured_ai_html.encode("utf-8") if isinstance(captured_ai_html, str) else captured_ai_html,
                        url=getattr(page, "url", ""),
                    )
                )
                return LensPageSnapshot(
                    url=base_snapshot.url,
                    title=base_snapshot.title,
                    bodyText=base_snapshot.bodyText,
                    links=base_snapshot.links,
                    exactMatches=base_snapshot.exactMatches,
                    relatedContent=base_snapshot.relatedContent,
                    aiOverview=ai_snapshot.aiOverview or base_snapshot.aiOverview,
                    aiMode=ai_snapshot.aiMode or base_snapshot.aiMode,
                    loading=False,
                    observedAt=base_snapshot.observedAt,
                    timings=base_snapshot.timings,
                )
            except AdapterError as exc:
                if exc.code == "lens_challenge":
                    self._flagged_challenge = True
                if not (exc.retryable or exc.code == "lens_challenge"):
                    raise
                failure = exc
            except TimeoutError:
                failure = AdapterError("lens_loading", "the Lens page did not expose a terminal state in time", retryable=True)
            except Exception as exc:
                failure = AdapterError("lens_browser", f"the Scrapling browser operation failed: {exc}", retryable=True)
            with suppress(Exception):
                await self.close()
            if attempt + 1 == max_attempts:
                raise failure
            # A new owned session rotates the configured proxy's session ID.
            # Google verification is never solved or reported as success.
        raise AdapterError("lens_browser", "the Lens search did not complete", retryable=True)

    async def close(self) -> None:
        if self._forwarder is not None:
            await self._forwarder.close()
            self._forwarder = None
        if self._session is not None:
            session = self._session
            if self._session_close is None:
                self._session_close = asyncio.create_task(session.__aexit__(None, None, None))
            task = self._session_close
            try:
                # Preserve ownership across caller cancellation. A shared
                # deadline can expire while proxy rotation is disposing a
                # session; it must not lose that browser or start a second
                # untracked disposal. A hung close remains owned for retry.
                await asyncio.wait_for(asyncio.shield(task), timeout=CLOSE_TIMEOUT_SECONDS)
            finally:
                if task.done():
                    if self._session is session:
                        self._session = None
                    if self._session_close is task:
                        self._session_close = None

    async def _ensure_session(self) -> Any:
        if self._session_close is not None:
            await self.close()
        if getattr(self, "_flagged_challenge", False):
            await self.close()
            self._flagged_challenge = False

        if self._session is None:
            from .dom_ready import DomReadySession, prepare_dom_navigation

            session_kwargs: dict[str, Any] = {
                "max_pages": self.config.max_pages,
                "headless": self.config.headless,
                "real_chrome": True,
                "timeout": min(
                    self.config.browser_timeout_ms,
                    int(MAX_ATTEMPT_TIMEOUT_SECONDS * 1000),
                ),
                "load_dom": True,
                "network_idle": False,
                "google_search": True,
                "disable_resources": False,
                "block_webrtc": True,
                "retries": 1,
                "retry_delay": 0,
                "page_setup": prepare_dom_navigation,
            }
            if self.config.proxy_url:
                rotated = rotate_proxy_session(self.config.proxy_url)
                is_evomi = is_evomi_proxy_url(rotated)
                if rotated and is_evomi:
                    await warm_sticky_proxy_session(rotated)
                if rotated and ("anyip.io" in rotated or is_evomi):
                    self._forwarder = PreemptiveProxyForwarder(rotated)
                    session_kwargs["proxy"] = await self._forwarder.start()
                else:
                    session_kwargs["proxy"] = rotated

            session = DomReadySession(**session_kwargs)
            await session.__aenter__()
            self._session = session
        return self._session


def rotate_proxy_session(proxy_url: str | None) -> str | None:
    """Rotate session token for sticky residential/mobile proxies (e.g. AnyIP).

    Google Lens flags IPs that make repetitive automated search requests.
    Rotating the session parameter connects to a fresh, clean residential IP
    while preserving sticky session during each individual search.
    """
    if not proxy_url:
        return None
    token = secrets.token_hex(5)
    if "session_" in proxy_url:
        return re.sub(r"session_[a-zA-Z0-9_-]+", f"session_{token}", proxy_url)
    if "session-" in proxy_url:
        return re.sub(r"session-[a-zA-Z0-9]+", f"session-{secrets.token_hex(4)}", proxy_url)
    if "anyip.io" in proxy_url:
        return re.sub(r":([^:@]+)@(portal\.anyip\.io|[^:]+:\d+)", rf",session_{token}:\1@\2", proxy_url)
    return proxy_url


def _safe_fixture_name(value: str) -> str:
    if not value or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for character in value):
        raise AdapterError("fixture_invalid", "fixture name contains unsupported characters", retryable=False)
    return value


def _browser_file_payload(image_path: Path) -> dict[str, Any]:
    """Give Chrome explicit file metadata for extensionless shared-store images."""

    try:
        image_bytes = image_path.read_bytes()
    except OSError as exc:
        raise AdapterError("image_missing", "shared image file could not be read", retryable=False) from exc

    if image_bytes.startswith(b"\xff\xd8\xff"):
        mime_type, suffix = "image/jpeg", ".jpg"
    elif image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime_type, suffix = "image/png", ".png"
    elif len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        mime_type, suffix = "image/webp", ".webp"
    else:
        raise AdapterError("image_invalid", "shared image format is not a supported browser upload", retryable=False)

    current_suffix = image_path.suffix.lower()
    matching_suffixes = {suffix}
    if mime_type == "image/jpeg":
        matching_suffixes.add(".jpeg")
    filename = image_path.name if current_suffix in matching_suffixes else f"{image_path.name}{suffix}"
    return {"name": filename, "mimeType": mime_type, "buffer": image_bytes}
