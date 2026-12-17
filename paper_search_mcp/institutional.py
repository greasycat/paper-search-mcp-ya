"""Institutional (subscription) access through a real browser session.

The user logs in once by hand (institution SSO / Shibboleth / EZproxy /
OpenAthens, including MFA) in a visible Playwright browser. The session is then
reused for later downloads in a headless browser, so the user does not have to
log in again until the institution's session actually expires.

Session persistence uses two layers:

1. A persistent Chromium profile (``user_data_dir``). It keeps long-lived
   cookies, localStorage, IndexedDB and "remember this device" state.
2. A ``storage_state.json`` snapshot of all cookies. Chromium discards
   *session* cookies (cookies without an expiry, e.g. ``_shibsession_*`` or
   EZproxy cookies) when the browser closes, so a profile alone often forces a
   new login. The snapshot keeps them, and they are injected again at each
   launch. The snapshot is refreshed after each login and download.

Both are stored with owner-only permissions, because they hold live
credentials for the user's institutional account.

Configuration (environment or .env, ``PAPER_SEARCH_MCP_`` prefix optional):

- ``INSTITUTIONAL_LOGIN_URL``: page to open for login (e.g. the library's
  EZproxy / OpenAthens login page or a publisher's "access through your
  institution" page).
- ``INSTITUTIONAL_PROXY_PREFIX``: optional EZproxy-style prefix put in front of
  target URLs, e.g. ``https://login.ezproxy.example.edu/login?url=``.
- ``INSTITUTIONAL_PROFILE_DIR``: where to keep the profile and state
  (default: ``$XDG_DATA_HOME/paper-search-mcp/institutional``).
- ``INSTITUTIONAL_BROWSER_MODE``: how downloads run: ``auto`` (default:
  headed in Xvfb when Xvfb is installed, else headless), ``xvfb``, ``native``
  (headed on the current desktop) or ``headless``. Publisher bot checks flag
  headless Chromium much more often than a headed browser.
  (Legacy ``INSTITUTIONAL_HEADLESS=true/false`` is still honoured.)
- ``INSTITUTIONAL_LOGIN_DISPLAY``: where the manual login window goes:
  ``auto`` (default: the desktop if there is one, else Xvfb + VNC/noVNC),
  ``native`` or ``xvfb``. See :mod:`paper_search_mcp.virtual_display`.
- ``INSTITUTIONAL_LOGIN_SUCCESS_URL``: optional regex; the login ends by itself
  when a page URL matches it.
- ``INSTITUTIONAL_CHALLENGE_WAIT``: seconds to wait for a bot check
  ("Just a moment...") to clear by itself, default 20.
- ``INSTITUTIONAL_BROWSER_CHANNEL``: optional Playwright channel, e.g.
  ``chrome`` or ``msedge``, to use an installed branded browser.
- ``INSTITUTIONAL_BROWSER_EXECUTABLE``: optional path to a Chromium-based
  browser (e.g. ``/usr/bin/chromium``); overrides the channel. Keep it the same
  for login and downloads, because clearance cookies are tied to the browser.

CAPTCHAs: this module does not solve CAPTCHAs automatically. It avoids them
(headed browser, stable fingerprint, persistent clearance cookies), waits for
challenges that clear by themselves, and otherwise reports
``captcha_required`` so the user can solve it once by hand in the login
window. The resulting clearance cookie is saved like the login cookies.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse

from .config import get_env
from .virtual_display import (
    DisplayInfo,
    VirtualDisplayError,
    _x11_env,
    has_native_display,
    xvfb,
    xvfb_available,
)

logger = logging.getLogger(__name__)

INSTALL_HINT = (
    "Playwright is not installed. Install it with: "
    "pip install 'paper-search-mcp[institutional]' && playwright install chromium"
)

DOI_PATTERN = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)?\s*(10\.\d{4,9}/\S+)$", re.IGNORECASE)

# URL fragments that usually mean "we were sent to a login / IdP page".
LOGIN_URL_HINTS = (
    "login", "signin", "sign-in", "sso", "shibboleth", "idp", "wayf",
    "saml", "/cas/", "openathens", "/auth", "duosecurity",
)

# Link patterns that usually point at a publisher's PDF.
PDF_LINK_SELECTORS = (
    "a[href$='.pdf']",
    "a[href*='.pdf?']",
    "a[href*='/pdf/']",
    "a[href*='/pdfdirect/']",
    "a[href*='/epdf/']",
    "a[href*='pdfft']",
    "a[href*='stamp/stamp.jsp']",
    "a[href*='/doi/pdf']",
    "a[href*='download'][href*='pdf']",
)

MAX_PDF_CANDIDATES = 8

# Supplementary-material files (Elsevier "mmc1.pdf", Springer "_MOESM1_ESM.pdf",
# "suppl"/"supplementary" paths, Cell Press "/attachment/" files). Never the article.
SUPPLEMENT_URL_PATTERN = re.compile(
    r"(?:[-_/]mmc\d+\.|_moesm\d+|_esm\.|suppl|/attachment/|[-_]si[-_]?\d*\.pdf|/doi/suppl/)",
    re.IGNORECASE,
)

# EZproxy "proxy by hostname" label, e.g. "www-sciencedirect-com" in
# "www-sciencedirect-com.ezproxy3.library.arizona.edu".
_EZPROXY_LABEL = re.compile(r"^ezproxy\d*$", re.IGNORECASE)

# Last path segments that name a page type, not the article.
_GENERIC_PATH_SEGMENTS = {
    "abstract", "full", "fulltext", "html", "article", "articles", "abs", "pdf", "epdf",
    "summary", "references", "figures", "main", "index", "view", "content",
}

# Bot-check / CAPTCHA markers, by vendor.
CHALLENGE_SELECTORS = {
    "cloudflare": (
        "iframe[src*='challenges.cloudflare.com']", "#challenge-form", "#challenge-running",
        "#cf-challenge-running", ".cf-turnstile", "#turnstile-wrapper",
    ),
    "recaptcha": ("iframe[src*='/recaptcha/']", ".g-recaptcha"),
    "hcaptcha": ("iframe[src*='hcaptcha.com']", ".h-captcha"),
    "perimeterx": ("#px-captcha",),
    "datadome": ("iframe[src*='captcha-delivery.com']",),
    "aws-waf": ("#captcha-container", "awswaf-captcha"),
    # ALTCHA: proof-of-work "are you a robot?" check used by custom provider mirrors.
    "altcha": ("altcha-widget", "script[src*='altcha']", ".altcha", "[challengeurl]"),
}
CHALLENGE_TITLE_HINTS = (
    "just a moment", "attention required", "verify you are human", "are you a robot",
    "checking your browser", "security check", "bot verification", "human verification",
    "captcha", "please verify", "preparing to download",
)
# An article page that carries citation metadata is not a challenge page,
# even if it embeds a reCAPTCHA widget somewhere.
ARTICLE_MARKERS = "meta[name='citation_title'], meta[name='dc.title' i], meta[name='citation_doi']"

BROWSER_MODES = ("auto", "xvfb", "native", "headless")

_lock = asyncio.Lock()

# Background login started from the MCP server (see start_login / finish_login).
_login_task: Optional["asyncio.Task[str]"] = None
_login_display: Optional[DisplayInfo] = None
_login_done: Optional[asyncio.Event] = None
_login_url: str = ""


class InstitutionalError(RuntimeError):
    """Raised for setup problems (missing Playwright, profile in use, ...)."""


# ---------------------------------------------------------------------------
# Paths and session state
# ---------------------------------------------------------------------------

def _truthy(value: str, default: bool) -> bool:
    if not value:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def profile_root() -> Path:
    configured = get_env("INSTITUTIONAL_PROFILE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME", "").strip() or str(Path.home() / ".local" / "share")
    return Path(data_home) / "paper-search-mcp" / "institutional"


def _user_data_dir() -> Path:
    return profile_root() / "browser-profile"


def _state_path() -> Path:
    return profile_root() / "storage_state.json"


def _meta_path() -> Path:
    return profile_root() / "session_meta.json"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_private_json(path: Path, data: Dict[str, Any]) -> None:
    """Write JSON atomically with mode 0600."""
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _live_cookies(cookies: List[Dict[str, Any]], now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Drop cookies that have expired. Session cookies (expires <= 0) are kept."""
    now = time.time() if now is None else now
    live = []
    for cookie in cookies:
        expires = cookie.get("expires", -1)
        if isinstance(expires, (int, float)) and 0 < expires < now:
            continue
        live.append(cookie)
    return live


def has_saved_session() -> bool:
    """True when a manual login was completed and its cookies have not all expired."""
    meta = _read_json(_meta_path()) or {}
    if not meta.get("last_login"):
        return False
    state = _read_json(_state_path())
    return bool(state and _live_cookies(state.get("cookies", [])))


def session_status() -> Dict[str, Any]:
    """Describe the saved session without launching a browser."""
    state = _read_json(_state_path()) or {}
    meta = _read_json(_meta_path()) or {}
    cookies = _live_cookies(state.get("cookies", []))
    now = time.time()

    domains = sorted({str(c.get("domain", "")).lstrip(".") for c in cookies if c.get("domain")})
    session_cookie_count = sum(1 for c in cookies if not c.get("expires") or c.get("expires", -1) <= 0)
    expiries = [c["expires"] for c in cookies if isinstance(c.get("expires"), (int, float)) and c["expires"] > now]

    def _iso(ts: Optional[float]) -> Optional[str]:
        return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)) if ts else None

    return {
        "has_session": bool(cookies) and bool(meta.get("last_login")),
        "profile_dir": str(profile_root()),
        "cookie_count": len(cookies),
        "session_cookie_count": session_cookie_count,
        "domains": domains,
        "last_login": _iso(meta.get("last_login")),
        "last_saved": _iso(meta.get("last_saved")),
        "last_success": _iso(meta.get("last_success")),
        "last_login_required": _iso(meta.get("last_login_required")),
        "latest_cookie_expiry": _iso(max(expiries)) if expiries else None,
        "last_captcha_required": _iso(meta.get("last_captcha_required")),
        "login_url": get_env("INSTITUTIONAL_LOGIN_URL", "") or None,
        "proxy_prefix": get_env("INSTITUTIONAL_PROXY_PREFIX", "") or None,
        "download_mode": resolve_mode("download"),
        "login_display": resolve_mode("login"),
        "login_in_progress": login_in_progress(),
        "login_view": _login_display.to_dict() if login_in_progress() and _login_display else None,
    }


def _update_meta(**fields: Any) -> None:
    meta = _read_json(_meta_path()) or {}
    meta.update(fields)
    _write_private_json(_meta_path(), meta)


def clear_session() -> str:
    """Delete the saved profile and cookies (log out locally)."""
    import shutil

    root = profile_root()
    if not root.exists():
        return f"No saved institutional session at {root}."
    shutil.rmtree(root)
    return f"Deleted institutional session data at {root}."


# ---------------------------------------------------------------------------
# Browser context
# ---------------------------------------------------------------------------

def resolve_mode(purpose: str) -> str:
    """Return the browser mode for ``purpose`` ("download" or "login")."""
    if purpose == "login":
        mode = (get_env("INSTITUTIONAL_LOGIN_DISPLAY", "auto") or "auto").strip().lower()
        if mode in ("native", "xvfb"):
            return mode
        return "native" if has_native_display() else "xvfb"

    mode = (get_env("INSTITUTIONAL_BROWSER_MODE", "") or "").strip().lower()
    if mode not in BROWSER_MODES:
        legacy = get_env("INSTITUTIONAL_HEADLESS", "").strip()
        if legacy:
            if _truthy(legacy, default=True):
                return "headless"
            mode = "headed"
        else:
            mode = "auto"
    if mode in ("auto", "headed"):
        if xvfb_available():
            return "xvfb"
        if mode == "headed" and has_native_display():
            return "native"
        return "headless"
    return mode


def _lock_path() -> Path:
    return profile_root() / "profile.lock"


def _read_lock_holder(handle: Any) -> Dict[str, Any]:
    try:
        handle.seek(0)
        return json.loads(handle.read() or "{}")
    except (OSError, ValueError):
        return {}


@asynccontextmanager
async def _profile_lock(purpose: str, wait_seconds: float = 60.0) -> AsyncIterator[None]:
    """Hold an exclusive, cross-process lock on the browser profile.

    Chromium allows one process per profile. If a second process launches it,
    Chromium hands the launch to the running browser as a new blank tab and
    the second launch fails, so an open login window would sprout tabs every
    time another process (the CLI, another MCP server instance) tried a
    download. Taking this lock *before* launching keeps a second process away
    from Chromium entirely. ``flock`` is released by the OS if the holder dies,
    so the lock never goes stale.

    A login window can be open for minutes, so if the holder is a login this
    fails at once; another download is waited for up to ``wait_seconds``.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX: rely on Chromium's own lock
        yield
        return

    _ensure_private_dir(profile_root())
    handle = open(_lock_path(), "a+", encoding="utf-8")
    try:
        os.chmod(_lock_path(), 0o600)
    except OSError:
        pass
    try:
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                holder = _read_lock_holder(handle)
                if holder.get("purpose") == "login" or time.monotonic() >= deadline:
                    what = "a login window" if holder.get("purpose") == "login" else "another download"
                    raise InstitutionalError(
                        f"The browser profile is in use by {what} (process {holder.get('pid', '?')}). "
                        + ("Finish that login first, then retry." if holder.get("purpose") == "login"
                           else "Retry when it has finished.")
                    )
                await asyncio.sleep(0.5)

        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"pid": os.getpid(), "purpose": purpose, "since": time.time()}))
        handle.flush()
        try:
            yield
        finally:
            handle.seek(0)
            handle.truncate()
            handle.flush()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@asynccontextmanager
async def _browser_context(
    mode: str = "headless",
    with_vnc: bool = False,
    on_display: Optional[Callable[[DisplayInfo], None]] = None,
    persistent: bool = True,
    purpose: str = "download",
) -> AsyncIterator[Any]:
    """Open the persistent profile, restore saved cookies, save them on exit.

    ``mode`` is "headless", "native" (headed on the current desktop) or
    "xvfb" (headed in a virtual display; ``with_vnc`` makes it viewable).
    With ``persistent=False`` a throwaway context is used instead: no saved
    cookies, no profile lock (for open-access sites such as PMC).
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise InstitutionalError(INSTALL_HINT) from exc

    user_data_dir = _user_data_dir()
    if persistent:
        _ensure_private_dir(profile_root())
        _ensure_private_dir(user_data_dir)

    meta = _read_json(_meta_path()) or {}
    headless = mode == "headless"
    launch_kwargs: Dict[str, Any] = {
        "headless": headless,
        "accept_downloads": True,
        "args": ["--disable-blink-features=AutomationControlled"],
        # Drops the "controlled by automated software" switch that bot checks look for.
        "ignore_default_args": ["--enable-automation"],
    }
    channel = get_env("INSTITUTIONAL_BROWSER_CHANNEL", "").strip()
    executable = get_env("INSTITUTIONAL_BROWSER_EXECUTABLE", "").strip()
    if executable:
        launch_kwargs["executable_path"] = executable
    elif channel:
        launch_kwargs["channel"] = channel
    if headless:
        # Keep the same User-Agent the headed browser used, so clearance cookies
        # (which are bound to the User-Agent) stay valid.
        if meta.get("user_agent"):
            launch_kwargs["user_agent"] = meta["user_agent"]
    else:
        launch_kwargs["no_viewport"] = True

    async with AsyncExitStack() as stack:
        if persistent:
            await stack.enter_async_context(_lock)
            await stack.enter_async_context(_profile_lock(purpose))
        info = DisplayInfo(mode=mode)
        if mode == "xvfb":
            try:
                info = await stack.enter_async_context(xvfb(with_vnc=with_vnc))
            except VirtualDisplayError as exc:
                raise InstitutionalError(str(exc)) from exc
            env = _x11_env()
            env["DISPLAY"] = info.display or ""
            launch_kwargs["env"] = env
            launch_kwargs["args"] = launch_kwargs["args"] + [
                "--window-position=0,0",
                f"--window-size={info.width},{info.height}",
                "--ozone-platform=x11",
            ]

        playwright = await stack.enter_async_context(async_playwright())
        try:
            if persistent:
                context = await playwright.chromium.launch_persistent_context(str(user_data_dir), **launch_kwargs)
            else:
                context_keys = ("accept_downloads", "user_agent", "no_viewport")
                context_kwargs = {k: launch_kwargs.pop(k) for k in context_keys if k in launch_kwargs}
                browser = await playwright.chromium.launch(**launch_kwargs)
                stack.push_async_callback(browser.close)
                context = await browser.new_context(**context_kwargs)
        except Exception as exc:
            message = str(exc)
            if "Executable doesn't exist" in message:
                raise InstitutionalError(
                    "Playwright browser is not installed. Run: playwright install chromium"
                ) from exc
            if "ProcessSingleton" in message or "SingletonLock" in message or "profile" in message.lower():
                raise InstitutionalError(
                    f"The browser profile at {user_data_dir} is in use by another process "
                    "(is a login window still open?). Close it and retry."
                ) from exc
            raise InstitutionalError(f"Failed to launch browser: {message}") from exc

        if not persistent:
            try:
                if on_display is not None:
                    on_display(info)
                yield context
            finally:
                try:
                    await context.close()
                except Exception:
                    pass
            return

        try:
            state = _read_json(_state_path())
            if state:
                cookies = _live_cookies(state.get("cookies", []))
                if cookies:
                    try:
                        await context.add_cookies(cookies)
                    except Exception as exc:
                        logger.warning("Could not restore some saved cookies: %s", exc)
            if not headless:
                await _remember_user_agent(context)
            if on_display is not None:
                on_display(info)
            yield context
        finally:
            await _save_state(context)
            try:
                await context.close()
            except Exception:
                pass


async def _remember_user_agent(context: Any) -> None:
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        user_agent = await page.evaluate("navigator.userAgent")
    except Exception:
        return
    if user_agent and "Headless" not in user_agent:
        _update_meta(user_agent=user_agent)


async def _save_state(context: Any) -> bool:
    """Snapshot the context's cookies to ``storage_state.json``.

    Only cookies are saved, on purpose. ``context.storage_state()`` would also
    collect localStorage, and for every site that has stored data but no open
    tab (e.g. the identity provider a login redirected through) Playwright
    opens a hidden helper tab. In a visible login window, saving every two
    seconds then made a tab flash open and closed every two seconds.
    localStorage does not need the snapshot: the persistent profile keeps it
    on disk. The snapshot exists for session cookies, which Chromium drops on exit.
    """
    try:
        cookies = await context.cookies()
    except Exception as exc:
        # Context already closed (e.g. the user closed the window).
        logger.debug("cookies unavailable: %s", exc)
        return False
    if not cookies:
        # Do not overwrite a good snapshot with an empty one.
        return False
    state = {"cookies": cookies, "origins": []}
    _write_private_json(_state_path(), state)
    _update_meta(last_saved=time.time())
    return True


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

async def _page_state(page: Any) -> str:
    """Classify a page: "challenge", "login", "resolved" (article or PDF) or "other"."""
    try:
        if await detect_challenge(page):
            return "challenge"
        has_password = await page.locator("input[type='password']").count() > 0
        if _looks_like_login(page.url, has_password):
            return "login"
        if urlparse(page.url).path.lower().endswith(".pdf"):
            return "resolved"
        if await page.locator(ARTICLE_MARKERS).count() > 0:
            return "resolved"
    except Exception:
        pass
    return "other"


def _human_needed_path() -> Path:
    return profile_root() / "human_needed.json"


def _notify_human(url: str, info: DisplayInfo) -> None:
    """Tell the person that a login / CAPTCHA needs them, outside the agent's output."""
    where = info.novnc_url or (f"VNC {info.vnc}" if info.vnc else "the browser window on your desktop")
    text = f"paper-search needs you to log in or solve a CAPTCHA for {url}. Open: {where}"
    logger.warning(text)
    try:
        _write_private_json(
            _human_needed_path(),
            {"since": time.time(), "url": url, "view": info.to_dict(), "message": text},
        )
    except OSError:
        pass
    if not _truthy(get_env("INSTITUTIONAL_NOTIFY", ""), default=True):
        return
    import shutil
    import subprocess

    notifier = shutil.which("notify-send")
    if notifier and (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("DISPLAY")):
        try:
            subprocess.Popen(
                [notifier, "-u", "critical", "-a", "paper-search", "paper-search: action needed", text],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass


def _clear_human_needed() -> None:
    try:
        _human_needed_path().unlink()
    except OSError:
        pass


async def login(
    login_url: str = "",
    timeout_seconds: int = 600,
    done_signal: Optional[Awaitable[Any]] = None,
    on_display: Optional[Callable[[DisplayInfo], None]] = None,
    success_url_pattern: str = "",
    notify: bool = False,
) -> str:
    """Open a visible browser so the user can log in (or solve a CAPTCHA) by hand.

    On a desktop the window opens there; without one it runs in Xvfb and can be
    reached through VNC/noVNC (``on_display`` receives the connection details).

    The login ends when any of these happens: the user closes the browser
    window (or its last tab), ``done_signal`` resolves (e.g. Enter in the CLI),
    :func:`finish_login` is called, a page URL matches ``success_url_pattern``
    (or ``INSTITUTIONAL_LOGIN_SUCCESS_URL``), the page is *resolved* (see
    below), or the timeout ends. Cookies are saved every few seconds while the
    window is open, so no exit loses them.

    Auto-finish: once a CAPTCHA / bot check or a login form has been seen, the
    window closes by itself when a page shows the article (citation metadata)
    or a PDF again, with no challenge or login form. This lets an unattended
    caller (e.g. an AI agent or subagent) wait for the person without needing
    anyone to press Enter. It never triggers if no challenge or login form was
    ever shown, so opening an already-readable article does not end a login.

    ``notify``: tell the person out-of-band that they are needed (desktop
    notification via ``notify-send`` when available, a warning in the log, and
    ``human_needed.json`` in the profile directory). Use it when the caller's
    own output is not visible to the person, as with a subagent.
    """
    url = (login_url or get_env("INSTITUTIONAL_LOGIN_URL", "")).strip()
    if not url:
        return (
            "No login URL. Pass login_url or set PAPER_SEARCH_MCP_INSTITUTIONAL_LOGIN_URL "
            "(e.g. your library's EZproxy/OpenAthens login page)."
        )

    pattern_text = (success_url_pattern or get_env("INSTITUTIONAL_LOGIN_SUCCESS_URL", "")).strip()
    try:
        success_pattern = re.compile(pattern_text) if pattern_text else None
    except re.error as exc:
        return f"Invalid login success URL pattern {pattern_text!r}: {exc}"

    mode = resolve_mode("login")
    deadline = time.monotonic() + max(30, int(timeout_seconds))
    signal_task = asyncio.ensure_future(done_signal) if done_signal is not None else None
    reason = "timeout"

    def _display_ready(info: DisplayInfo) -> None:
        if notify:
            _notify_human(url, info)
        if on_display is not None:
            on_display(info)

    action_seen = False  # a challenge or login form has been shown
    resolved_polls = 0
    try:
        async with _browser_context(mode=mode, with_vnc=True, on_display=_display_ready, purpose="login") as context:
            page = context.pages[0] if context.pages else await context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:
                logger.warning("Could not open login page %s: %s", url, exc)

            while time.monotonic() < deadline:
                if signal_task is not None and signal_task.done():
                    reason = "confirmed"
                    break
                if _login_done is not None and _login_done.is_set():
                    reason = "confirmed"
                    break
                open_pages = [p for p in context.pages if not p.is_closed()]
                if not open_pages:
                    reason = "window closed"
                    break
                if success_pattern and any(success_pattern.search(p.url or "") for p in open_pages):
                    await asyncio.sleep(2)  # let the final redirects set their cookies
                    await _save_state(context)
                    reason = "success URL reached"
                    break

                page_states = [await _page_state(p) for p in open_pages]
                if any(state in ("challenge", "login") for state in page_states):
                    action_seen = True
                    resolved_polls = 0
                elif action_seen and "resolved" in page_states:
                    resolved_polls += 1
                    if resolved_polls >= 2:  # stable for two polls, not a passing redirect
                        await _save_state(context)
                        reason = "challenge/login completed"
                        break
                else:
                    resolved_polls = 0

                await _save_state(context)
                await asyncio.sleep(2)
    finally:
        if signal_task is not None and not signal_task.done():
            signal_task.cancel()
        if notify:
            _clear_human_needed()

    state = _read_json(_state_path()) or {}
    if not _live_cookies(state.get("cookies", [])):
        return "Login window ended but no cookies were saved. Please retry and finish the login."

    _update_meta(last_login=time.time())
    status = session_status()
    return (
        f"Institutional session saved ({reason}). {status['cookie_count']} cookies "
        f"({status['session_cookie_count']} session cookies) for {len(status['domains'])} domains "
        f"in {status['profile_dir']}."
    )


def login_in_progress() -> bool:
    return _login_task is not None and not _login_task.done()


async def start_login(
    login_url: str = "",
    timeout_seconds: int = 600,
    success_url_pattern: str = "",
    notify: bool = True,
) -> Dict[str, Any]:
    """Start a manual login in the background and return how to reach it.

    For MCP: the tool call returns right away with the VNC/noVNC address (or a
    note that a desktop window opened). The user logs in, then the client calls
    :func:`finish_login` (or the user closes the window).
    """
    global _login_task, _login_display, _login_done, _login_url

    if login_in_progress():
        return {
            "status": "in_progress",
            "login_url": _login_url,
            "view": _login_display.to_dict() if _login_display else None,
            "message": "A login is already in progress. "
            + (_login_display.describe() if _login_display else ""),
        }

    loop = asyncio.get_running_loop()
    ready: "asyncio.Future[DisplayInfo]" = loop.create_future()

    def _on_display(info: DisplayInfo) -> None:
        if not ready.done():
            ready.set_result(info)

    _login_display = None
    _login_done = asyncio.Event()
    _login_url = (login_url or get_env("INSTITUTIONAL_LOGIN_URL", "")).strip()
    _login_task = asyncio.create_task(
        login(
            login_url, timeout_seconds, on_display=_on_display,
            success_url_pattern=success_url_pattern, notify=notify,
        )
    )

    await asyncio.wait({_login_task, ready}, timeout=60, return_when=asyncio.FIRST_COMPLETED)

    if ready.done():
        _login_display = ready.result()
        return {
            "status": "started",
            "login_url": _login_url,
            "view": _login_display.to_dict(),
            "message": (
                f"{_login_display.describe()} Log in (and solve any CAPTCHA) there. The window "
                "closes by itself once the article or PDF shows; to wait for that, call "
                "institutional_login_wait. If the user says they are done, call institutional_login_finish."
            ),
        }
    if _login_task.done():
        try:
            return {"status": "finished", "message": _login_task.result()}
        except Exception as exc:
            return {"status": "error", "message": str(exc)}
    return {"status": "starting", "message": "The browser is still starting; check institutional_session_status."}


async def wait_login(timeout_seconds: int = 120) -> Dict[str, Any]:
    """Wait up to ``timeout_seconds`` for a background login to end.

    Returns ``{"status": "finished", ...}`` when it ended (solved, closed or
    timed out), or ``{"status": "waiting", ...}`` so the caller can call again.
    Bounded so that it fits inside MCP tool-call time limits.
    """
    if _login_task is None:
        return {"status": "none", "message": "No login was started."}
    try:
        message = await asyncio.wait_for(asyncio.shield(_login_task), timeout=max(1, int(timeout_seconds)))
    except asyncio.TimeoutError:
        return {
            "status": "waiting",
            "message": "Still waiting for the user to log in / solve the CAPTCHA. "
            + (_login_display.describe() if _login_display else "")
            + " Call institutional_login_wait again to keep waiting.",
            "view": _login_display.to_dict() if _login_display else None,
        }
    except Exception as exc:
        return {"status": "error", "message": f"Login failed: {exc}"}
    return {"status": "finished", "message": message, "has_session": has_saved_session()}


async def finish_login(wait_seconds: int = 30) -> str:
    """Tell a background login that the user is done, and wait for it to save."""
    if _login_task is None:
        return "No login was started."
    if _login_done is not None:
        _login_done.set()
    try:
        return await asyncio.wait_for(asyncio.shield(_login_task), timeout=wait_seconds)
    except asyncio.TimeoutError:
        return "The login is still closing; check institutional_session_status in a moment."
    except Exception as exc:
        return f"Login failed: {exc}"


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

def normalize_target(identifier: str) -> str:
    """Turn a DOI or URL into the URL to open, applying the proxy prefix."""
    identifier = identifier.strip()
    match = DOI_PATTERN.match(identifier)
    if match:
        target = f"https://doi.org/{match.group(1)}"
    elif identifier.startswith(("http://", "https://")):
        target = identifier
    else:
        raise ValueError(f"Not a DOI or URL: {identifier!r}")

    prefix = get_env("INSTITUTIONAL_PROXY_PREFIX", "").strip()
    if prefix and not target.startswith(prefix):
        target = prefix + (quote(target, safe=":/") if prefix.endswith("=") else target)
    return target


def _safe_filename(hint: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", hint).strip("._")
    return (safe or "paper")[:120]


def _looks_like_login(url: str, has_password_field: bool) -> bool:
    if has_password_field:
        return True
    parsed = urlparse(url)
    haystack = f"{parsed.netloc}{parsed.path}".lower()
    return any(hint in haystack for hint in LOGIN_URL_HINTS)


def _unproxied_host(host: str) -> str:
    """Undo EZproxy hostname proxying.

    "www-sciencedirect-com.ezproxy3.library.arizona.edu" -> "www.sciencedirect.com"
    (EZproxy writes "." as "-" and a literal "-" as "--"). Other hosts are returned as is.
    """
    labels = host.lower().split(".")
    if len(labels) >= 3 and _EZPROXY_LABEL.match(labels[1]) and "-" in labels[0]:
        return labels[0].replace("--", "\0").replace("-", ".").replace("\0", "-")
    return host.lower()


def _site(url: str) -> str:
    """Rough registrable domain ("www.cell.com" -> "cell.com"), seen through EZproxy."""
    host = _unproxied_host(urlparse(url).hostname or "")
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "ac", "com", "org", "net", "edu", "gov"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _is_supplement(url: str) -> bool:
    return bool(SUPPLEMENT_URL_PATTERN.search(unquote(urlparse(url).path)))


def article_keys(landing_url: str, identifier: str = "") -> List[str]:
    """Strings a link to this article's own PDF should contain: its DOI and
    the article id at the end of the landing page's path (PII, arnumber, ...)."""
    keys: List[str] = []
    for text in (identifier, unquote(landing_url)):
        match = re.search(r"10\.\d{4,9}/[^\s?#&\"'<>]+", text or "")
        if match:
            keys.append(match.group(0).rstrip("/.").lower())
    segments = [s for s in unquote(urlparse(landing_url).path).split("/") if s]
    for segment in reversed(segments):
        if segment.lower() in _GENERIC_PATH_SEGMENTS:
            continue
        if len(segment) >= 5 and re.search(r"\d", segment):
            keys.append(segment.lower())
        break
    # Dedupe, longest first.
    return sorted(set(keys), key=len, reverse=True)


def _is_own_article(url: str, keys: List[str]) -> bool:
    haystack = unquote(url).lower()
    return any(key in haystack for key in keys)


async def _pdf_candidates(page: Any, keys: Optional[List[str]] = None) -> List[str]:
    """PDF links on ``page``, best first.

    Supplementary files are never returned. With ``keys`` (see
    :func:`article_keys`), plain links must also name this article, so PDFs of
    cited or related papers listed on the page are skipped.
    """
    candidates: List[str] = []

    def _add(href: Optional[str]) -> None:
        if not href:
            return
        absolute = urljoin(page.url, href.strip())
        if absolute.startswith("http") and absolute not in candidates and not _is_supplement(absolute):
            candidates.append(absolute)

    try:
        for selector in ("meta[name='citation_pdf_url']", "meta[property='citation_pdf_url']"):
            for element in await page.query_selector_all(selector):
                _add(await element.get_attribute("content"))
        for selector in ("iframe[src]", "embed[src]", "object[data]"):
            attribute = "data" if selector.startswith("object") else "src"
            for element in await page.query_selector_all(selector):
                value = await element.get_attribute(attribute)
                if value and "pdf" in value.lower():
                    _add(value)
        # Plain links can point at other papers (e.g. PDFs in the reference
        # list), so only follow links on the article's own site, and with
        # keys only links that name this article.
        page_site = _site(page.url)
        for selector in PDF_LINK_SELECTORS:
            for element in await page.query_selector_all(selector):
                href = await element.get_attribute("href")
                if not href:
                    continue
                absolute = urljoin(page.url, href.strip())
                if _site(absolute) != page_site:
                    continue
                if keys and not _is_own_article(absolute, keys):
                    continue
                _add(href)
    except Exception as exc:
        logger.debug("Failed to collect PDF candidates: %s", exc)

    return candidates[:MAX_PDF_CANDIDATES]


# Fetch a URL with the page's own network stack (cookies, TLS fingerprint,
# fetch metadata) and return the body as base64. Same-origin URLs only (CORS).
_IN_PAGE_FETCH_JS = """
async (url) => {
  try {
    const response = await fetch(url, { credentials: 'include' });
    if (!response.ok) return null;
    const bytes = new Uint8Array(await response.arrayBuffer());
    let binary = '';
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(binary);
  } catch (error) {
    return null;
  }
}
"""


async def _fetch_in_page(page: Any, url: str) -> Optional[bytes]:
    """Fetch ``url`` from inside ``page``; return bytes only if they are a PDF.

    Needed in headed browsers, where Chromium's PDF viewer hides the PDF
    response from Playwright, and on sites that reject Playwright's
    out-of-page request client even with valid cookies (e.g. PMC).
    """
    import base64

    try:
        encoded = await page.evaluate(_IN_PAGE_FETCH_JS, url)
    except Exception as exc:
        logger.debug("In-page fetch of %s failed: %s", url, exc)
        return None
    if not encoded:
        return None
    data = base64.b64decode(encoded)
    return data if data.startswith(b"%PDF") else None


async def _fetch_pdf_bytes(context: Any, url: str, referer: str, page: Any = None) -> Optional[bytes]:
    """Fetch a URL with the browser's cookies; return bytes only if it is a PDF.

    Tries Playwright's request client first, then (if ``page`` is given and
    on the same origin) a fetch from inside the page.
    """
    try:
        response = await context.request.get(url, headers={"Referer": referer}, timeout=60_000)
        body = await response.body()
        if response.ok and body.startswith(b"%PDF"):
            return body
    except Exception as exc:
        logger.debug("Fetching %s failed: %s", url, exc)
    if page is not None:
        page_origin = urlparse(page.url or "")
        target = urlparse(url)
        if (page_origin.scheme, page_origin.netloc) == (target.scheme, target.netloc):
            return await _fetch_in_page(page, url)
    return None


async def detect_challenge(page: Any) -> Optional[str]:
    """Return the kind of bot check / CAPTCHA shown on ``page``, or None."""
    try:
        if await page.locator(ARTICLE_MARKERS).count() > 0:
            return None
        for kind, selectors in CHALLENGE_SELECTORS.items():
            if await page.locator(", ".join(selectors)).count() > 0:
                return kind
        title = (await page.title() or "").lower()
    except Exception:
        return None
    if any(hint in title for hint in CHALLENGE_TITLE_HINTS):
        return "challenge page"
    return None


async def _settle_challenge(page: Any, wait_seconds: float, label: Optional[str] = None) -> Optional[str]:
    """Wait for a bot check that clears by itself (e.g. Cloudflare's "Just a moment...").

    ``label`` replaces ``page.url`` in log output (used to avoid logging secret
    mirror URLs). Returns the challenge kind if it is still there after
    ``wait_seconds``.
    """
    kind = await detect_challenge(page)
    if not kind:
        return None
    logger.info("Bot check (%s) on %s; waiting up to %ss for it to clear", kind, label or page.url, wait_seconds)
    deadline = time.monotonic() + wait_seconds
    while kind and time.monotonic() < deadline:
        await asyncio.sleep(1)
        kind = await detect_challenge(page)
    if not kind:
        try:
            await page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass
    return kind


async def solve_altcha(page: Any, wait_seconds: float, label: Optional[str] = None) -> bool:
    """Solve an ALTCHA proof-of-work challenge and wait for the page to reload.

    Custom provider mirrors show an "are you a robot?" page with an ``altcha-widget``
    and an answer button. Clicking the button starts the proof-of-work, which
    the in-page JavaScript solves by itself; on success the site reloads into
    the real article page. ``label`` replaces ``page.url`` in log output.
    Returns True when the challenge is gone.
    """
    if not await page.locator("altcha-widget").count():
        return False

    logger.info("ALTCHA challenge on %s; clicking the answer button", label or page.url)
    try:
        clicked = False
        for selector in (".question .answer", "altcha-widget + button", "button"):
            locator = page.locator(selector)
            if await locator.count() > 0:
                try:
                    await locator.first.click(timeout=2_000)
                    clicked = True
                    break
                except Exception:
                    continue
        if not clicked:
            await page.locator("altcha-widget").evaluate("(el) => el.verify && el.verify()")
    except Exception as exc:
        logger.debug("Could not start ALTCHA proof-of-work: %s", exc)

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(1)
        try:
            if not await page.locator("altcha-widget").count():
                break
        except Exception:
            break
    try:
        await page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    return not bool(await detect_challenge(page))


class PdfCatcher:
    """Collect a PDF a page receives, as a response body or as a download.

    ``accept`` filters by URL, so a page cannot hand back an unrelated PDF.
    """

    def __init__(self, page: Any, accept: Optional[Callable[[str], bool]] = None) -> None:
        self.accept = accept or (lambda url: True)
        self.pdf: Optional[bytes] = None
        self.url: str = ""
        self.downloads: List[Any] = []
        page.on("response", self._on_response)
        page.on("download", lambda download: self.downloads.append(download))

    async def _on_response(self, response: Any) -> None:
        if self.pdf is not None or not self.accept(response.url):
            return
        content_type = (response.headers.get("content-type") or "").lower()
        if "pdf" not in content_type and not urlparse(response.url).path.lower().endswith(".pdf"):
            return
        try:
            body = await response.body()
        except Exception:
            return
        if body.startswith(b"%PDF"):
            self.pdf, self.url = body, response.url

    async def get(self) -> Optional[Tuple[bytes, str]]:
        if self.pdf is not None:
            return self.pdf, self.url
        for download in self.downloads:
            if not self.accept(download.url):
                continue
            try:
                path = await download.path()
                data = Path(path).read_bytes() if path else b""
            except Exception:
                continue
            if data.startswith(b"%PDF"):
                return data, download.url
        return None


@dataclass
class CaptureResult:
    pdf: Optional[bytes]
    url: str
    status: str  # "ok", "login_required", "captcha_required" or "not_found"
    challenge: Optional[str] = None


async def _capture_pdf(context: Any, start_url: str, timeout_ms: int, challenge_wait: float = 20.0) -> CaptureResult:
    """Open ``start_url`` and try to obtain a PDF."""
    page = await context.new_page()
    catcher = PdfCatcher(page)

    async def _caught() -> Optional[bytes]:
        found = await catcher.get()
        return found[0] if found else None

    async def _open(url: str, idle_ms: int) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            # Navigating straight to a PDF in headless mode raises "Download is starting".
            logger.debug("Navigation to %s ended with: %s", url, exc)
        try:
            await page.wait_for_load_state("networkidle", timeout=idle_ms)
        except Exception:
            pass

    try:
        await _open(start_url, 15_000)
        challenge = await _settle_challenge(page, challenge_wait)

        pdf = await _caught()
        if not pdf and not challenge and urlparse(page.url).path.lower().endswith(".pdf"):
            # Landed on a PDF shown in the viewer (headed mode).
            pdf = await _fetch_in_page(page, page.url)
        if pdf:
            return CaptureResult(pdf, page.url, "ok")
        if challenge:
            return CaptureResult(None, page.url, "captcha_required", challenge)

        try:
            has_password = await page.locator("input[type='password']").count() > 0
        except Exception:
            has_password = False
        if _looks_like_login(page.url, has_password):
            return CaptureResult(None, page.url, "login_required")

        landing_url = page.url
        keys = article_keys(landing_url, unquote(start_url))
        last_challenge: Optional[str] = None
        for candidate in await _pdf_candidates(page, keys):
            pdf = await _fetch_pdf_bytes(context, candidate, landing_url)
            if pdf:
                return CaptureResult(pdf, candidate, "ok")

            # Direct fetch failed (HTML viewer page, or a bot check on the PDF
            # host): open it in the browser instead.
            await _open(candidate, 10_000)
            last_challenge = await _settle_challenge(page, challenge_wait) or last_challenge
            pdf = await _caught() or await _fetch_in_page(page, page.url)
            if pdf:
                return CaptureResult(pdf, candidate, "ok")
            for inner in await _pdf_candidates(page, keys):
                pdf = await _fetch_pdf_bytes(context, inner, candidate)
                if pdf:
                    return CaptureResult(pdf, inner, "ok")

        if last_challenge:
            return CaptureResult(None, page.url, "captcha_required", last_challenge)
        return CaptureResult(None, landing_url, "not_found")
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def download(
    identifier: str,
    save_path: str = "./downloads",
    interactive: bool = False,
    timeout_seconds: int = 90,
    on_display: Optional[Callable[[DisplayInfo], None]] = None,
    done_signal_factory: Optional[Callable[[], Awaitable[Any]]] = None,
    login_timeout: int = 600,
    notify: bool = False,
) -> Dict[str, Any]:
    """Download a paywalled PDF through the saved institutional session.

    Args:
        identifier: DOI (``10.xxxx/...``, ``doi:...``, ``https://doi.org/...``) or article URL.
        save_path: Directory for the PDF.
        interactive: If the session has expired or a CAPTCHA appears, open a
            login window (desktop or Xvfb + VNC) so the user can fix it by
            hand, then retry once. This call blocks until the user is done.
        timeout_seconds: Navigation timeout.
        on_display: Receives the VNC/noVNC details of an interactive window.
        done_signal_factory: Returns an awaitable that resolves when the user
            is done in the interactive window (e.g. Enter in the CLI). Without
            one, the window still closes by itself once the CAPTCHA / login is
            done and the article shows (see :func:`login`).
        login_timeout: Longest wait for the person in the interactive window.
        notify: Notify the person out-of-band when they are needed.

    Returns:
        Dict with ``status`` (``ok`` / ``login_required`` / ``captcha_required``
        / ``not_found`` / ``error``), ``path`` on success, ``url`` and a ``message``.
    """
    try:
        target = normalize_target(identifier)
    except ValueError as exc:
        return {"status": "error", "message": str(exc)}

    if login_in_progress():
        return {
            "status": "error",
            "message": "A login window is open. Finish it (institutional_login_finish) before downloading.",
        }

    mode = resolve_mode("download")
    timeout_ms = max(10, int(timeout_seconds)) * 1000
    try:
        challenge_wait = float(get_env("INSTITUTIONAL_CHALLENGE_WAIT", "20") or 20)
    except ValueError:
        challenge_wait = 20.0

    async def _attempt() -> CaptureResult:
        async with _browser_context(mode=mode) as context:
            return await _capture_pdf(context, target, timeout_ms, challenge_wait)

    human_step: Optional[str] = None
    try:
        result = await _attempt()
        if result.status in ("login_required", "captcha_required") and interactive:
            # Open the page that needs a person (login form or CAPTCHA) and let them fix it.
            fix_url = target if result.status == "login_required" else result.url
            message = await login(
                login_url=fix_url,
                timeout_seconds=login_timeout,
                on_display=on_display,
                done_signal=done_signal_factory() if done_signal_factory else None,
                notify=notify,
            )
            logger.info(message)
            human_step = message
            result = await _attempt()
    except InstitutionalError as exc:
        return {"status": "error", "message": str(exc)}

    if result.pdf:
        os.makedirs(save_path, exist_ok=True)
        match = DOI_PATTERN.match(identifier.strip())
        hint = match.group(1) if match else re.sub(r"\.pdf$", "", urlparse(result.url).path, flags=re.IGNORECASE)
        output_path = os.path.join(save_path, f"institutional_{_safe_filename(hint)}.pdf")
        with open(output_path, "wb") as handle:
            handle.write(result.pdf)
        _update_meta(last_success=time.time())
        done = {"status": "ok", "path": output_path, "url": result.url, "message": f"Downloaded from {result.url}"}
        if human_step:
            done["interactive"] = human_step
        return done

    if result.status == "login_required":
        _update_meta(last_login_required=time.time())
        return {
            "status": "login_required",
            "url": target,
            "message": (
                f"Institutional login required (redirected to {result.url}). "
                f"Log in with institutional_login (login_url={target}) or `paper-search login`, then retry."
            ),
        }

    if result.status == "captcha_required":
        _update_meta(last_captcha_required=time.time())
        return {
            "status": "captcha_required",
            "url": result.url,
            "challenge": result.challenge,
            "message": (
                f"The publisher showed a bot check ({result.challenge}) at {result.url} that did not clear "
                f"by itself. Solve it once by hand: institutional_login with login_url={result.url} "
                "(or `paper-search fetch <doi> --interactive`), then retry. The clearance cookie is saved."
            ),
        }

    hint = (
        " The publisher may block headless browsers; install Xvfb or set "
        "PAPER_SEARCH_MCP_INSTITUTIONAL_BROWSER_MODE=xvfb."
        if mode == "headless"
        else ""
    )
    return {
        "status": "not_found",
        "url": result.url,
        "message": f"No PDF found at {result.url}. The institution may not subscribe to this title.{hint}",
    }
