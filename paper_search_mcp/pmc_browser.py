"""Download open-access PDFs from NIH PubMed Central (PMC) through a real browser.

PMC now refuses PDF requests from plain HTTP clients (HTTP 403) and serves
browsers a JavaScript proof-of-work page ("Preparing to download ...") that
must run before the PDF is sent. This module opens the PDF in Playwright's
browser, waits for that page to finish, and keeps the PDF only if it comes
from the requested article.

PMC content is open access, so no login is involved: a throwaway browser
context is used, separate from the institutional profile. The browser mode
(Xvfb / headless / native) is the same as for institutional downloads.

Accepted identifiers: PMCID (``PMC7102627``), PMID (``32142651``), DOI, or a
PMC / PubMed / doi.org URL. PMIDs and DOIs are mapped to a PMCID with the NCBI
ID converter; papers without a PMC copy return ``not_found``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import re
from typing import Any, Dict, Optional
from urllib.parse import urljoin, urlparse

import httpx

from . import institutional
from .config import get_env

logger = logging.getLogger(__name__)

PMC_HOST = "pmc.ncbi.nlm.nih.gov"
PMC_ARTICLE_URL = "https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
IDCONV_URL = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"

PMCID_PATTERN = re.compile(r"\bPMC(\d+)\b", re.IGNORECASE)
PUBMED_URL_PATTERN = re.compile(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", re.IGNORECASE)


def playwright_available() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


def _idconv(identifier: str) -> Optional[str]:
    """Map one PMID or DOI to a PMCID with the NCBI ID converter."""
    try:
        response = httpx.get(
            IDCONV_URL,
            params={"ids": identifier, "format": "json", "tool": "paper-search-mcp"},
            timeout=20,
            follow_redirects=True,
        )
        response.raise_for_status()
        records = response.json().get("records", [])
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("NCBI ID converter failed for %s: %s", identifier, exc)
        return None
    for record in records:
        pmcid = str(record.get("pmcid") or "").strip()
        if pmcid.upper().startswith("PMC"):
            return pmcid.upper()
    return None


def resolve_pmcid(identifier: str) -> Optional[str]:
    """Return the PMCID for a PMCID, PMID, DOI or PMC/PubMed/DOI URL, or None."""
    value = (identifier or "").strip()
    if not value:
        return None

    match = PMCID_PATTERN.search(value)
    if match:
        return f"PMC{match.group(1)}"

    match = PUBMED_URL_PATTERN.search(value)
    if match:
        return _idconv(match.group(1))

    if value.isdigit():
        return _idconv(value)

    doi_match = institutional.DOI_PATTERN.match(value)
    if doi_match:
        return _idconv(doi_match.group(1))

    return None


def _is_article_url(url: str, pmcid: str) -> bool:
    """True if ``url`` belongs to this PMC article (not a linked paper)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    article = pmcid.lower()
    if host == PMC_HOST:
        return path.startswith(f"/articles/{article}/")
    if host == "www.ncbi.nlm.nih.gov":
        return path.startswith(f"/pmc/articles/{article}/")
    return False


async def _capture(context: Any, pmcid: str, timeout_ms: int, challenge_wait: float) -> institutional.CaptureResult:
    page = await context.new_page()
    catcher = institutional.PdfCatcher(page, accept=lambda url: _is_article_url(url, pmcid))
    article_url = PMC_ARTICLE_URL.format(pmcid=pmcid)

    async def _open(url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            # A direct PDF navigation in headless mode ends as a download.
            logger.debug("Navigation to %s ended with: %s", url, exc)
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass

    async def _try_url(url: str) -> Optional[institutional.CaptureResult]:
        await _open(url)
        challenge = await institutional._settle_challenge(page, challenge_wait)
        found = await catcher.get()
        if found:
            return institutional.CaptureResult(found[0], found[1], "ok")
        # The proof-of-work page sets a cookie; a direct request now succeeds.
        if not challenge and _is_article_url(page.url, pmcid):
            pdf = await institutional._fetch_pdf_bytes(context, page.url, article_url, page=page)
            if pdf:
                return institutional.CaptureResult(pdf, page.url, "ok")
        if challenge:
            return institutional.CaptureResult(None, page.url, "captcha_required", challenge)
        return None

    try:
        # 1. The /pdf/ shortcut redirects to the article's main PDF.
        result = await _try_url(article_url + "pdf/")
        if result and result.status == "ok":
            return result
        last = result

        # 2. Otherwise read the PDF link from the article page itself.
        await _open(article_url)
        await institutional._settle_challenge(page, challenge_wait)
        candidates = []
        for selector in ("meta[name='citation_pdf_url']", "a[href*='/pdf/']", "a[href$='.pdf']"):
            for element in await page.query_selector_all(selector):
                href = await element.get_attribute("content" if selector.startswith("meta") else "href")
                if not href:
                    continue
                url = urljoin(page.url, href.strip())
                if _is_article_url(url, pmcid) and url not in candidates:
                    candidates.append(url)
        for url in candidates[:3]:
            result = await _try_url(url)
            if result and result.status == "ok":
                return result
            last = result or last

        if last is not None and last.status == "captcha_required":
            return last
        return institutional.CaptureResult(None, article_url, "not_found")
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def download_pmc(identifier: str, save_path: str = "./downloads", timeout_seconds: int = 90) -> Dict[str, Any]:
    """Download a PMC PDF through the browser.

    Returns a dict with ``status`` (``ok`` / ``not_found`` /
    ``captcha_required`` / ``error``), ``path`` on success, ``pmcid`` and ``message``.
    """
    if not playwright_available():
        return {"status": "error", "message": institutional.INSTALL_HINT}

    pmcid = await asyncio.to_thread(resolve_pmcid, identifier)
    if not pmcid:
        return {
            "status": "not_found",
            "message": f"No PubMed Central copy found for {identifier!r} (needs a PMCID, or a PMID/DOI with a PMC record).",
        }

    mode = institutional.resolve_mode("download")
    timeout_ms = max(10, int(timeout_seconds)) * 1000
    try:
        challenge_wait = float(get_env("INSTITUTIONAL_CHALLENGE_WAIT", "20") or 20)
    except ValueError:
        challenge_wait = 20.0

    try:
        async with institutional._browser_context(mode=mode, persistent=False) as context:
            result = await _capture(context, pmcid, timeout_ms, challenge_wait)
    except institutional.InstitutionalError as exc:
        return {"status": "error", "pmcid": pmcid, "message": str(exc)}

    if result.pdf:
        os.makedirs(save_path, exist_ok=True)
        output_path = os.path.join(save_path, f"{pmcid}.pdf")
        with open(output_path, "wb") as handle:
            handle.write(result.pdf)
        return {"status": "ok", "pmcid": pmcid, "path": output_path, "message": f"Downloaded from {result.url}"}

    if result.status == "captcha_required":
        return {
            "status": "captcha_required",
            "pmcid": pmcid,
            "message": f"PMC kept showing a bot check ({result.challenge}) at {result.url}.",
        }
    return {
        "status": "not_found",
        "pmcid": pmcid,
        "message": f"No PDF found for {pmcid} on PMC (it may only have HTML full text).",
    }


def download_pmc_sync(identifier: str, save_path: str = "./downloads", timeout_seconds: int = 90) -> Dict[str, Any]:
    """Blocking wrapper for synchronous callers (the searcher classes)."""
    coroutine = download_pmc(identifier, save_path, timeout_seconds)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    # Called from inside an event loop: run in a separate thread with its own loop.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result()
