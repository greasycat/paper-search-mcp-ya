"""Custom provider downloader integration.

Simple wrapper for downloading PDFs via a custom provider.
"""
import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from ..config import get_env

logger = logging.getLogger(__name__)


class CustomProviderFetcher:
    """Simple custom provider PDF downloader."""

    def __init__(self, base_url: str = "", output_dir: str = "./downloads"):
        """Initialize with custom provider URL and output directory."""
        base_url = (base_url or "").strip().rstrip("/")
        if not base_url:
            mirrors = ordered_mirrors()
            base_url = mirrors[0] if mirrors else ""
        self.base_url = base_url
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.session = requests.Session()
        self.session.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'Accept-Encoding': 'gzip, deflate',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        }

    def download_pdf(self, identifier: str) -> Optional[str]:
        """Download a PDF from the custom provider using a DOI, PMID, or URL.

        Args:
            identifier: DOI, PMID, or URL to the paper

        Returns:
            Path to saved PDF or None on failure
        """
        if not identifier.strip():
            return None

        try:
            # Get direct URL to PDF
            pdf_url = self._get_direct_url(identifier)
            if not pdf_url:
                logging.error(f"Could not find PDF URL for identifier: {identifier}")
                return None

            # Download the PDF
            response = self.session.get(pdf_url, verify=False, timeout=30)
            
            if response.status_code != 200:
                logging.error(f"Failed to download PDF, status {response.status_code}")
                return None

            if response.headers.get('Content-Type') != 'application/pdf':
                logging.error("Response is not a PDF")
                return None

            # Generate filename and save
            filename = self._generate_filename(response, identifier)
            file_path = self.output_dir / filename
            
            with open(file_path, 'wb') as f:
                f.write(response.content)
                
            return str(file_path)

        except Exception as e:
            logging.error(f"Error downloading PDF for {identifier}: {e}")
            return None

    def _get_direct_url(self, identifier: str) -> Optional[str]:
        """Get the direct PDF URL from the custom provider."""
        try:
            # If it's already a direct PDF URL, return it
            if identifier.endswith('.pdf'):
                return identifier

            # Search on the custom provider
            search_url = f"{self.base_url}/{identifier}"
            response = self.session.get(search_url, verify=False, timeout=20)
            
            if response.status_code != 200:
                return None

            effective_url = str(getattr(response, 'url', '') or search_url)

            soup = BeautifulSoup(response.content, 'html.parser')
            
            # Check for article not found
            if "article not found" in response.text.lower():
                logging.warning("Article not found on custom provider")
                return None

            # Look for embed tag with PDF (most common in modern provider pages)
            embed = soup.find('embed', {'type': 'application/pdf'})
            logging.debug(f"Found embed tag: {embed}")
            if embed:
                src = embed.get('src') if hasattr(embed, 'get') else None
                logging.debug(f"Embed src: {src}")
                if src and isinstance(src, str):
                    pdf_url = urljoin(effective_url, src)
                    logging.debug(f"Returning PDF URL: {pdf_url}")
                    return pdf_url

            # Look for iframe with PDF (fallback)
            iframe = soup.find('iframe')
            if iframe:
                src = iframe.get('src') if hasattr(iframe, 'get') else None
                if src and isinstance(src, str):
                    return urljoin(effective_url, src)

            # Look for download button with onclick
            for button in soup.find_all('button'):
                onclick = button.get('onclick', '') if hasattr(button, 'get') else ''
                if isinstance(onclick, str) and 'pdf' in onclick.lower():
                    # Extract URL from onclick JavaScript
                    url_match = re.search(r"location\.href='([^']+)'", onclick)
                    if url_match:
                        url = url_match.group(1)
                        return urljoin(effective_url, url)

            # Look for direct download links
            for link in soup.find_all('a'):
                href = link.get('href', '') if hasattr(link, 'get') else ''
                if isinstance(href, str) and href and ('pdf' in href.lower() or href.endswith('.pdf')):
                    return urljoin(effective_url, href)

            return None

        except Exception as e:
            logging.error(f"Error getting direct URL for {identifier}: {e}")
            return None

    def _generate_filename(self, response: requests.Response, identifier: str) -> str:
        """Generate a unique filename for the PDF."""
        # Try to get filename from URL
        url_parts = response.url.split('/')
        if url_parts:
            name = url_parts[-1]
            # Remove view parameters
            name = re.sub(r'#view=(.+)', '', name)
            if name.endswith('.pdf'):
                # Generate hash for uniqueness
                pdf_hash = hashlib.md5(response.content).hexdigest()[:8]
                base_name = name[:-4]  # Remove .pdf
                return f"{pdf_hash}_{base_name}.pdf"

        # Fallback: use identifier
        clean_identifier = re.sub(r'[^\w\-_.]', '_', identifier)
        pdf_hash = hashlib.md5(response.content).hexdigest()[:8]
        return f"{pdf_hash}_{clean_identifier}.pdf"


def browser_available() -> bool:
    """True when the Playwright extra is installed."""
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


def _password() -> Optional[str]:
    """Return the custom provider password, or None if unavailable.

    Read from ``PAPER_SEARCH_MCP_CUSTOM_PROVIDER_PASSWORD`` (also loaded from
    ``~/.config/paper-search-mcp/.env``) or from a password file given by
    ``PAPER_SEARCH_MCP_CUSTOM_PROVIDER_PASSWORD_FILE`` (default:
    ``~/.config/paper-search-mcp/custom_provider.password``). Kept outside the
    repository so the mirror list stays unreadable without it.
    """
    password = get_env("CUSTOM_PROVIDER_PASSWORD", "").strip()
    password_file = get_env("CUSTOM_PROVIDER_PASSWORD_FILE", "").strip()
    if not password and not password_file:
        default_file = Path.home() / ".config" / "paper-search-mcp" / "custom_provider.password"
        if default_file.is_file():
            password_file = str(default_file)
    if not password and password_file:
        try:
            password = Path(password_file).read_text(encoding="utf-8").strip()
        except OSError:
            password = ""
    return password or None


def _derive_fernet(password: str, salt: bytes) -> Optional[Any]:
    """Derive a Fernet cipher from ``password`` and ``salt`` via PBKDF2."""
    import base64 as b64

    try:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    except ImportError:
        logger.warning("cryptography is not installed; cannot decrypt the custom provider list")
        return None
    try:
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000)
        key = b64.urlsafe_b64encode(kdf.derive(password.encode("utf-8")))
        return Fernet(key)
    except Exception as exc:
        logger.warning("Could not derive custom provider key: %s", exc)
        return None


def load_custom_provider_list() -> List[str]:
    """Decrypt and return the mirror list from ``custom_provider_list.txt``.

    The file starts with a ``salt=<base64>`` line followed by one
    Fernet-encrypted URL per line; the Fernet key is derived from the configured
    password and that salt. A configured ``PAPER_SEARCH_MCP_CUSTOM_PROVIDER_LIST``
    path is used first; otherwise the file is looked up next to this module, in
    the package root, in the repo root, and in the current working directory.
    Without the password the list cannot be read and an empty list is returned.
    """
    import base64 as b64

    candidate_paths: List[Path] = []
    configured = get_env("CUSTOM_PROVIDER_LIST", "").strip()
    if configured:
        candidate_paths.append(Path(configured))

    here = Path(__file__).resolve().parent  # .../paper_search_mcp/academic_platforms
    candidate_paths.extend([
        here / "custom_provider_list.txt",
        here.parent / "custom_provider_list.txt",          # paper_search_mcp/
        here.parent.parent / "custom_provider_list.txt",   # repo root
        Path.cwd() / "custom_provider_list.txt",
    ])

    for path in candidate_paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue

        salt: Optional[bytes] = None
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("salt="):
                try:
                    salt = b64.b64decode(stripped[5:])
                except Exception:
                    salt = None
                break
        if salt is None:
            continue

        password = _password()
        if not password:
            logger.warning("No custom provider password configured; the mirror list cannot be decrypted")
            return []

        cipher = _derive_fernet(password, salt)
        if cipher is None:
            return []

        mirrors: List[str] = []
        for line in lines:
            token = line.strip()
            if not token or token.startswith("#") or token.startswith("salt="):
                continue
            try:
                decoded = cipher.decrypt(token.encode("utf-8")).decode("utf-8").strip()
            except Exception:
                continue
            if decoded.startswith(("http://", "https://")):
                mirrors.append(decoded)
        if mirrors:
            return mirrors
    return []


def ordered_mirrors(base_url: str = "") -> List[str]:
    """Return the mirrors to try, top to bottom, with ``base_url`` first if set."""
    mirrors: List[str] = []
    if base_url and base_url.strip():
        mirrors.append(base_url.strip())
    mirrors.extend(load_custom_provider_list())

    ordered: List[str] = []
    seen = set()
    for mirror in mirrors:
        mirror = mirror.strip().rstrip("/")
        if mirror and mirror not in seen:
            seen.add(mirror)
            ordered.append(mirror)
    return ordered


def download_pdf_plain(
    identifier: str,
    save_path: str = "./downloads",
    base_url: str = "",
) -> Optional[str]:
    """Try the plain requests fetcher across the mirror list (top to bottom)."""
    for mirror in ordered_mirrors(base_url):
        fetcher = CustomProviderFetcher(base_url=mirror, output_dir=save_path)
        result = fetcher.download_pdf(identifier)
        if result:
            return result
    return None


def _safe_identifier_filename(identifier: str) -> str:
    """Derive a filesystem-safe name from a DOI or other identifier."""
    from .. import institutional

    match = institutional.DOI_PATTERN.match((identifier or "").strip())
    hint = match.group(1) if match else (identifier or "paper").strip()
    return institutional._safe_filename(hint)


async def _open(page: Any, url: str, timeout_ms: int, idle_ms: int = 15_000, label: Optional[str] = None) -> None:
    """Navigate to ``url`` and wait for the page to settle.

    ``label`` replaces ``url`` in log output (used to avoid logging secret
    mirror URLs).
    """
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception as exc:
        # A direct PDF navigation in headed mode ends as a download.
        logger.debug("Navigation to %s ended with: %s", label or url, exc)
    try:
        await page.wait_for_load_state("networkidle", timeout=idle_ms)
    except Exception:
        pass


async def _capture(
    context: Any,
    base_url: str,
    identifier: str,
    timeout_ms: int,
    challenge_wait: float,
    label: Optional[str] = None,
):
    """Open the provider's search page in a real browser and obtain the PDF."""
    from .. import institutional

    search_url = f"{base_url.rstrip('/')}/{identifier.strip()}"
    page = await context.new_page()
    catcher = institutional.PdfCatcher(page)

    async def _caught() -> Optional[bytes]:
        found = await catcher.get()
        return found[0] if found else None

    try:
        await _open(page, search_url, timeout_ms, label=label)

        # Auto-clearing bot checks first (Cloudflare "Just a moment", ...).
        challenge = await institutional._settle_challenge(page, challenge_wait, label=label)

        # ALTCHA proof-of-work: click "No" and let the page solve itself.
        if await page.locator("altcha-widget").count() > 0:
            await institutional.solve_altcha(page, challenge_wait, label=label)
            challenge = await institutional._settle_challenge(page, challenge_wait, label=label)

        try:
            body = (await page.inner_text("body")).lower()
        except Exception:
            body = ""
        if "article not found" in body:
            return institutional.CaptureResult(None, page.url, "not_found")

        pdf = await _caught()
        if not pdf:
            landing_url = page.url
            for candidate in await institutional._pdf_candidates(page):
                pdf = await institutional._fetch_pdf_bytes(context, candidate, landing_url, page=page)
                if pdf:
                    return institutional.CaptureResult(pdf, candidate, "ok")

        if pdf:
            return institutional.CaptureResult(pdf, page.url, "ok")
        if challenge:
            return institutional.CaptureResult(None, page.url, "captcha_required", challenge)
        return institutional.CaptureResult(None, page.url, "not_found")
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def download_pdf_browser(
    identifier: str,
    save_path: str = "./downloads",
    base_url: str = "",
    timeout_seconds: int = 90,
) -> Dict[str, Any]:
    """Download a PDF from the custom provider through a real browser.

    Mirrors are tried top to bottom from ``custom_provider_list.txt`` (with an
    explicit ``base_url`` first when given). The provider serves a JavaScript
    ALTCHA "are you a robot?" check before the article page; this opens the
    search URL in the same headed browser used for institutional access (Xvfb
    when available), solves the proof-of-work, and saves the PDF.

    Returns a dict with ``status`` (``ok`` / ``not_found`` /
    ``captcha_required`` / ``error``), ``path`` on success, ``url`` and ``message``.
    """
    from .. import institutional

    if not browser_available():
        return {"status": "error", "message": institutional.INSTALL_HINT}

    identifier = (identifier or "").strip()
    if not identifier:
        return {"status": "error", "message": "No identifier provided."}

    mirrors = ordered_mirrors(base_url)
    if not mirrors:
        return {
            "status": "error",
            "message": (
                "No custom provider mirrors configured. Provide a decrypted "
                "custom_provider_list.txt and set PAPER_SEARCH_MCP_CUSTOM_PROVIDER_PASSWORD "
                "(or a password file)."
            ),
        }
    mode = institutional.resolve_mode("download")
    timeout_ms = max(10, int(timeout_seconds)) * 1000
    try:
        challenge_wait = float(get_env("INSTITUTIONAL_CHALLENGE_WAIT", "20") or 20)
    except ValueError:
        challenge_wait = 20.0

    attempts: List[str] = []
    last_result = None
    try:
        async with institutional._browser_context(mode=mode, persistent=False) as context:
            for index, mirror in enumerate(mirrors, start=1):
                result = await _capture(context, mirror, identifier, timeout_ms, challenge_wait, label=f"mirror[{index}]")
                last_result = result
                if result.pdf:
                    os.makedirs(save_path, exist_ok=True)
                    output_path = os.path.join(save_path, f"custom_provider_{_safe_identifier_filename(identifier)}.pdf")
                    with open(output_path, "wb") as handle:
                        handle.write(result.pdf)
                    return {
                        "status": "ok",
                        "path": output_path,
                        "message": "Downloaded the PDF from the custom provider.",
                    }
                attempts.append(result.status)
    except institutional.InstitutionalError as exc:
        return {"status": "error", "message": str(exc)}

    tried = len(attempts)
    if last_result is not None and last_result.status == "captcha_required":
        return {
            "status": "captcha_required",
            "challenge": last_result.challenge,
            "message": (
                "A custom provider mirror showed a bot check that did not clear "
                f"by itself ({tried} mirror(s) tried)."
            ),
        }

    hint = (
        " The provider may block headless browsers; install Xvfb or set "
        "PAPER_SEARCH_MCP_INSTITUTIONAL_BROWSER_MODE=xvfb."
        if mode == "headless"
        else ""
    )
    return {
        "status": "not_found",
        "message": f"No PDF found on any of the {tried} custom provider mirror(s) tried.{hint}",
    }
