"""Site crawler for multi-page DFS crawling."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import tldextract
from crawl4ai import AsyncWebCrawler, BrowserConfig
from crawl4ai.deep_crawling.bfs_strategy import FilterChain
from crawl4ai.deep_crawling.dfs_strategy import DFSDeepCrawlStrategy
from crawl4ai.deep_crawling.filters import DomainFilter

from .browser_setup import ensure_chromium
from .builder import build_document_from_result
from .page_hooks import install_reload_hook
from .auth import AuthInput, resolve_auth
from .config import build_markdown_run_config, wants_page_reload
from .document import CrawledDocument

LOGGER = logging.getLogger(__name__)

DEFAULT_SITE_TIMEOUT = 120

# ---------------------------------------------------------------------------
# Termination classification for the three site-crawl finishing paths.
#
# Every crawl returns exactly one of these in
# ``stats["termination_reason"]`` so callers can tell a complete crawl from a
# truncated one and reconcile stats with the documents/errors lists.
# ---------------------------------------------------------------------------
TERMINATION_COMPLETE = "complete"
TERMINATION_MAX_PAGES = "max_pages"
TERMINATION_TIMEOUT = "timeout"

# Aliases kept for callers/tests that spell the constants COMPLETION_*.
COMPLETION_COMPLETE = TERMINATION_COMPLETE
COMPLETION_MAX_PAGES = TERMINATION_MAX_PAGES
COMPLETION_TIMEOUT = TERMINATION_TIMEOUT

# Distinguishable error stages.
STAGE_BUILD = "build"
STAGE_CRAWL = "crawl"
STAGE_CRAWL_TIMEOUT = "crawl_timeout"


@dataclass
class SiteCrawlOptions:
    """Options for site crawling."""

    max_depth: int = 2
    max_pages: int = 25
    include_subdomains: bool = False
    stream: bool = True


@dataclass
class SiteCrawlResult:
    """Result of a site crawl operation."""

    documents: List[CrawledDocument] = field(default_factory=list)
    errors: List[Dict[str, str]] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)


def _normalize_host(host: Optional[str]) -> str:
    """Normalize hostname by removing port and lowercasing."""
    if not host:
        return ""
    return host.split(":")[0].lower()


@lru_cache(maxsize=256)
def _registrable_domain(host: str) -> Optional[str]:
    """Extract the registrable domain from a hostname."""
    if not host:
        return None
    extracted = tldextract.extract(host)
    if not extracted.domain or not extracted.suffix:
        return host
    domain = ".".join(part for part in (extracted.domain, extracted.suffix) if part)
    return domain or host


def _record_error(
    errors: List[Dict[str, str]],
    seen_keys: Set[Tuple[str, str]],
    *,
    url: str,
    error: str,
    stage: str,
) -> None:
    """Append a staged error once per ``(url, stage)`` pair.

    A page that surfaces the same failure through duplicate crawl results is
    recorded exactly once, so ``error_count`` stays reconciled with the
    deduplicated URL accounting.
    """
    key = (str(url), stage)
    if key in seen_keys:
        return
    seen_keys.add(key)
    errors.append({"url": str(url), "error": str(error), "stage": stage})


def _build_site_stats(
    documents: List[CrawledDocument],
    errors: List[Dict[str, str]],
    termination_reason: str,
) -> Dict[str, Any]:
    """Build the stats dict for a finished site crawl.

    The four legacy keys keep their established meaning
    (``total_pages`` counts unique built documents, including pages whose
    crawl status is ``failed``; ``error_count`` is ``len(errors)``). The
    remaining keys classify the finishing path and are all derived from the
    same ``termination_reason`` so they can never disagree.
    """
    total_pages = len(documents)
    successful_pages = sum(1 for doc in documents if doc.status == "success")
    failed_pages = sum(1 for doc in documents if doc.status == "failed")
    is_complete = termination_reason == TERMINATION_COMPLETE
    is_max_pages = termination_reason == TERMINATION_MAX_PAGES
    is_timeout = termination_reason == TERMINATION_TIMEOUT

    return {
        # Legacy counters — meanings unchanged.
        "total_pages": total_pages,
        "successful_pages": successful_pages,
        "failed_pages": failed_pages,
        "error_count": len(errors),
        # Primary classification field:
        #   "complete"   -> all discovered pages processed, no cap/deadline hit
        #   "max_pages"  -> stopped because max_pages unique documents were reached
        #   "timeout"    -> overall deadline elapsed (earlier documents kept)
        "termination_reason": termination_reason,
        # Explicit boolean / categorical views of the same classification.
        "complete": is_complete,
        "completed": is_complete,
        "truncated": not is_complete,
        "truncation_reason": None if is_complete else termination_reason,
        "truncated_by_max_pages": is_max_pages,
        "truncated_by_timeout": is_timeout,
        "reached_max_pages": is_max_pages,
        "timed_out": is_timeout,
        # Alternative field names for callers that prefer a status-style key.
        "completion_status": termination_reason,
        "finish_reason": termination_reason,
    }


async def crawl_site_async(
    url: str,
    *,
    max_depth: int = 2,
    max_pages: int = 25,
    include_subdomains: bool = False,
    dedup_mode: str = "exact",
    auth: Optional[AuthInput] = None,
    timeout: float | None = None,
) -> SiteCrawlResult:
    """
    Crawl a website starting from a seed URL using DFS strategy.

    The crawl is consumed page-by-page in streaming mode. Three finishing
    paths are possible and all are reported consistently in
    ``result.stats["termination_reason"]``:

    * ``complete`` — the DFS traversal finished on its own;
    * ``max_pages`` — ``max_pages`` unique documents were collected and the
      crawl stopped immediately;
    * ``timeout`` — the overall ``timeout`` deadline elapsed while waiting
      for the next page. Documents completed before the deadline are kept and
      a single ``crawl_timeout`` error is appended to ``result.errors``.

    Every per-page build/crawl failure is appended to ``errors`` with a
    distinguishable ``stage`` (``"build"`` or ``"crawl"``); the timeout marker
    uses stage ``"crawl_timeout"``. URLs are counted once.

    Args:
        url: The seed URL to start crawling from.
        max_depth: Maximum depth to crawl (0 = seed page only).
        max_pages: Maximum number of unique pages/documents to crawl.
        include_subdomains: Whether to include subdomains in the crawl.
        dedup_mode: Markdown dedup mode forwarded to the document builder.
        auth: Optional resolved/raw authentication input.
        timeout: Overall crawl timeout in seconds. Uses default when None.

    Returns:
        SiteCrawlResult containing documents, errors, and stats.
    """
    seed_url = str(url)
    start = time.monotonic()
    parsed = urlparse(seed_url)
    seed_host = _normalize_host(parsed.netloc or parsed.hostname)
    registrable = _registrable_domain(seed_host) if seed_host else None

    # Build domain filters
    filters = []
    if seed_host:
        allowed_hosts = {seed_host}
        if include_subdomains and registrable and registrable != seed_host:
            allowed_hosts.add(registrable)
        filters.append(DomainFilter(allowed_domains=sorted(allowed_hosts)))

    filter_chain = FilterChain(filters)

    # Configure the crawl
    config = build_markdown_run_config()
    config.deep_crawl_strategy = DFSDeepCrawlStrategy(
        max_depth=max_depth,
        max_pages=max_pages,
        filter_chain=filter_chain,
    )
    # Stream results as pages complete. With stream=False crawl4ai buffers the
    # whole DFS traversal and only returns the result list at the end, which
    # means an overall timeout could not preserve any finished pages.
    config.stream = True
    config.exclude_external_links = not include_subdomains

    documents: List[CrawledDocument] = []
    seen_urls: Set[str] = set()
    error_keys: Set[Tuple[str, str]] = set()
    errors: List[Dict[str, str]] = []
    termination_reason = TERMINATION_COMPLETE

    resolved_auth = resolve_auth(auth)
    effective_timeout = timeout if timeout is not None else DEFAULT_SITE_TIMEOUT
    browser_cfg = BrowserConfig(
        use_persistent_context=False,
        storage_state=resolved_auth.storage_state if resolved_auth else None,
    )

    await ensure_chromium()
    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        if wants_page_reload(config):
            install_reload_hook(crawler)

        # The deadline covers the result-consuming phase (the actual crawl).
        deadline = time.monotonic() + max(0.0, float(effective_timeout))
        result_iter = _iterate_results(crawler.arun(url=seed_url, config=config))
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    termination_reason = TERMINATION_TIMEOUT
                    break

                try:
                    result = await asyncio.wait_for(
                        result_iter.__anext__(), timeout=remaining
                    )
                except StopAsyncIteration:
                    # The underlying traversal produced every result.
                    termination_reason = TERMINATION_COMPLETE
                    break
                except TimeoutError:
                    # Deadline elapsed while waiting for the next page; the
                    # pages already processed in ``documents`` are retained.
                    termination_reason = TERMINATION_TIMEOUT
                    break

                try:
                    document = build_document_from_result(
                        result, dedup_mode=dedup_mode
                    )
                except Exception as exc:
                    result_url = str(getattr(result, "url", "") or seed_url)
                    LOGGER.warning(
                        "Failed to build document for %s: %s", result_url, exc
                    )
                    _record_error(
                        errors,
                        error_keys,
                        url=result_url,
                        error=str(exc),
                        stage=STAGE_BUILD,
                    )
                    continue

                # Deduplicate by request_url: one URL contributes once to stats.
                if document.request_url in seen_urls:
                    continue
                seen_urls.add(document.request_url)

                documents.append(document)

                if document.status == "failed":
                    _record_error(
                        errors,
                        error_keys,
                        url=document.request_url,
                        error=document.error_message or "Unknown",
                        stage=STAGE_CRAWL,
                    )
                else:
                    LOGGER.debug(
                        "Crawled %s (%d/%d)",
                        document.request_url,
                        len(documents),
                        max_pages,
                    )

                if len(documents) >= max_pages:
                    LOGGER.info("Reached page limit of %d", max_pages)
                    termination_reason = TERMINATION_MAX_PAGES
                    break
        finally:
            # Stop the underlying crawl/stream and release its resources.
            # Closing must never mask the partial result we are returning.
            await _aclose_result_iterator(result_iter)

    if termination_reason == TERMINATION_TIMEOUT:
        elapsed = time.monotonic() - start
        LOGGER.warning(
            "Timeout crawling %s after %.1fs (%d page(s) completed)",
            seed_url,
            elapsed,
            len(documents),
        )
        _record_error(
            errors,
            error_keys,
            url=seed_url,
            error=(
                f"Overall site crawl timeout after {effective_timeout}s; "
                f"{len(documents)} page(s) completed before the deadline"
            ),
            stage=STAGE_CRAWL_TIMEOUT,
        )

    stats = _build_site_stats(documents, errors, termination_reason)

    elapsed = time.monotonic() - start
    LOGGER.info(
        "Crawled %s in %.1fs (termination=%s, %d document(s), %d error(s))",
        seed_url,
        elapsed,
        termination_reason,
        len(documents),
        len(errors),
    )
    return SiteCrawlResult(documents=documents, errors=errors, stats=stats)


def crawl_site(
    url: str,
    *,
    max_depth: int = 2,
    max_pages: int = 25,
    include_subdomains: bool = False,
    dedup_mode: str = "exact",
    auth: Optional[AuthInput] = None,
    timeout: float | None = None,
) -> SiteCrawlResult:
    """Synchronous wrapper for :func:`crawl_site_async`.

    Returns the exact same :class:`SiteCrawlResult` structure as the async
    entry point (documents, staged errors and the reconciled stats dict).
    """
    return asyncio.run(
        crawl_site_async(
            url,
            max_depth=max_depth,
            max_pages=max_pages,
            include_subdomains=include_subdomains,
            dedup_mode=dedup_mode,
            auth=auth,
            timeout=timeout,
        )
    )


async def _aclose_result_iterator(iterator: Any) -> None:
    """Best-effort close of an async result iterator."""
    aclose = getattr(iterator, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 - cleanup must not replace the result
        LOGGER.debug("Error while closing site crawl result iterator", exc_info=True)


async def _iterate_results(result: Any):
    """Iterate over crawl results, handling every result shape crawl4ai/fakes use.

    ``result`` is the raw return value of ``crawler.arun`` and may be:

    * a coroutine/awaitable resolving to a list, container or async generator
      (the real ``async def arun`` with ``stream=True`` resolves to an async
      generator wrapped by the deep-crawl decorator);
    * a list of ``CrawlResult`` / ``CrawlResultContainer`` items
      (``stream=False``);
    * a ``CrawlResultContainer``;
    * an async generator;
    * a single ``CrawlResult`` or any other single object (yielded as-is so
      the builder/error path can handle it).
    """
    from crawl4ai.models import CrawlResult, CrawlResultContainer

    # ``arun`` is an async method: calling it returns a coroutine. Await it
    # here so the per-item deadline in the caller still bounds page waits.
    if inspect.isawaitable(result):
        result = await result

    # Handle list of results (returned when stream=False)
    if isinstance(result, list):
        for item in result:
            # Each item might be a CrawlResultContainer or CrawlResult
            if isinstance(item, CrawlResultContainer):
                async for sub_item in _iterate_results(item):
                    yield sub_item
            else:
                yield item
        return

    if isinstance(result, CrawlResultContainer):
        for item in result:
            async for sub_item in _iterate_results(item):
                yield sub_item
        return

    if inspect.isasyncgen(result) or hasattr(result, "__aiter__"):
        # Drive the source iterator explicitly so that breaking on
        # max_pages / timeout closes the underlying crawl stream and cancels
        # any in-flight page work instead of leaving it to garbage collection.
        source_iter = result.__aiter__()
        try:
            while True:
                try:
                    item = await source_iter.__anext__()
                except StopAsyncIteration:
                    break
                yield item
        finally:
            source_aclose = getattr(source_iter, "aclose", None)
            if source_aclose is not None:
                try:
                    await source_aclose()
                except Exception:  # noqa: BLE001 - cleanup must not mask results
                    LOGGER.debug(
                        "Error closing source crawl result iterator",
                        exc_info=True,
                    )
        return

    # Fallback: single CrawlResult (or a test double)
    yield result
