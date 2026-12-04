"""Tests for site-crawl finishing paths and reconciled reporting.

Covers the five required scenarios:

1. normal complete crawl -> ``termination_reason == "complete"``;
2. reaching ``max_pages`` -> stop and flag page-cap truncation;
3. overall timeout with pages already finished -> those documents are kept
   and a staged ``crawl_timeout`` error is recorded;
4. per-page build/crawl failures enter ``errors`` with distinct stages and
   the same URL is counted only once (duplicate failures deduplicated);
5. documents completed before a timeout are not lost.

Plus parity checks for the sync/async entry points and the CLI/MCP output
envelopes that expose the new termination fields.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import crawler
import crawler.site as site_module
from crawler import cli, mcp_server


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def make_result(
    url: str,
    *,
    success: bool = True,
    error_message: Optional[str] = None,
) -> SimpleNamespace:
    """Build a CrawlResult-like object for the (mocked) builder."""
    return SimpleNamespace(
        url=url,
        success=success,
        error_message=error_message,
        links={"internal": [], "external": []},
        metadata={},
        status_code=200 if success else 500,
    )


def make_doc(
    url: str,
    *,
    status: str = "success",
    error_message: Optional[str] = None,
) -> SimpleNamespace:
    """Build a CrawledDocument-like object for output serialization."""
    return SimpleNamespace(
        request_url=url,
        final_url=url,
        status=status,
        markdown="# ok" if status == "success" else "",
        error_message=error_message,
        metadata={},
        references=[],
    )


class StreamingFakeCrawler:
    """AsyncWebCrawler stand-in whose ``arun`` streams prepared results.

    ``arun`` is an async method returning an async generator, matching the
    real ``stream=True`` contract (the deep-crawl decorator resolves to an
    async generator of CrawlResults).
    """

    def __init__(
        self,
        results: List[SimpleNamespace],
        *,
        delays: Optional[Dict[int, float]] = None,
    ) -> None:
        self._results = list(results)
        self._delays = dict(delays or {})
        self.yielded_count = 0
        self.closed = False

    async def __aenter__(self) -> "StreamingFakeCrawler":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def arun(self, url: str, config: Any) -> Any:
        async def _stream():
            try:
                for index, result in enumerate(self._results):
                    delay = self._delays.get(index, 0.0)
                    if delay:
                        await asyncio.sleep(delay)
                    self.yielded_count += 1
                    yield result
            finally:
                self.closed = True

        return _stream()


class ListFakeCrawler:
    """AsyncWebCrawler stand-in whose ``arun`` returns a plain result list."""

    def __init__(self, results: List[SimpleNamespace]) -> None:
        self._results = list(results)

    async def __aenter__(self) -> "ListFakeCrawler":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def arun(self, url: str, config: Any) -> List[SimpleNamespace]:
        return list(self._results)


def install_site_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    results: List[SimpleNamespace],
    crawler_cls: type = StreamingFakeCrawler,
    delays: Optional[Dict[int, float]] = None,
    builder: Optional[Any] = None,
) -> StreamingFakeCrawler:
    """Patch the site module's external dependencies for an offline crawl."""
    if crawler_cls is StreamingFakeCrawler:
        crawler_instance = crawler_cls(results, delays=delays)
    else:
        crawler_instance = crawler_cls(results)

    async def fake_ensure_chromium() -> None:
        return None

    def default_builder(result: Any, *, dedup_mode: str = "exact") -> SimpleNamespace:
        return make_doc(str(getattr(result, "url", "")))

    monkeypatch.setattr(site_module, "ensure_chromium", fake_ensure_chromium)
    monkeypatch.setattr(site_module, "wants_page_reload", lambda config: False)
    monkeypatch.setattr(
        site_module,
        "build_document_from_result",
        builder or default_builder,
    )
    monkeypatch.setattr(
        site_module,
        "AsyncWebCrawler",
        lambda config=None: crawler_instance,
    )
    return crawler_instance


# ---------------------------------------------------------------------------
# 1. Normal complete crawl
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_site_crawl_full_completion_reports_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crawler = install_site_fakes(
        monkeypatch,
        results=[
            make_result("https://example.com/"),
            make_result("https://example.com/a"),
            make_result("https://example.com/b"),
        ],
    )

    result = await site_module.crawl_site_async(
        "https://example.com/", max_pages=10, timeout=5
    )

    assert [doc.request_url for doc in result.documents] == [
        "https://example.com/",
        "https://example.com/a",
        "https://example.com/b",
    ]
    assert result.errors == []

    stats = result.stats
    # Legacy counters keep their meaning.
    assert stats["total_pages"] == 3
    assert stats["successful_pages"] == 3
    assert stats["failed_pages"] == 0
    assert stats["error_count"] == 0
    assert stats["total_pages"] == len(result.documents)
    assert stats["successful_pages"] + stats["failed_pages"] == stats["total_pages"]

    # New classification fields agree on "complete".
    assert stats["termination_reason"] == site_module.TERMINATION_COMPLETE
    assert stats["termination_reason"] == "complete"
    assert stats["complete"] is True
    assert stats["completed"] is True
    assert stats["truncated"] is False
    assert stats["truncation_reason"] is None
    assert stats["truncated_by_max_pages"] is False
    assert stats["truncated_by_timeout"] is False
    assert stats["reached_max_pages"] is False
    assert stats["timed_out"] is False
    assert stats["completion_status"] == "complete"
    assert stats["finish_reason"] == "complete"

    # The whole prepared stream was consumed and closed.
    assert crawler.yielded_count == 3
    assert crawler.closed is True


@pytest.mark.asyncio
async def test_site_crawl_list_shape_results_also_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_site_fakes(
        monkeypatch,
        results=[
            make_result("https://example.com/"),
            make_result("https://example.com/a"),
        ],
        crawler_cls=ListFakeCrawler,
    )

    result = await site_module.crawl_site_async(
        "https://example.com/", max_pages=10, timeout=5
    )

    assert len(result.documents) == 2
    assert result.stats["termination_reason"] == "complete"
    assert result.stats["total_pages"] == 2


# ---------------------------------------------------------------------------
# 2. max_pages truncation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_site_crawl_stops_at_max_pages_and_flags_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crawler = install_site_fakes(
        monkeypatch,
        results=[make_result(f"https://example.com/p{i}") for i in range(6)],
    )

    result = await site_module.crawl_site_async(
        "https://example.com/", max_pages=2, timeout=5
    )

    # Never more documents than the cap; crawling stops after the cap.
    assert len(result.documents) == 2
    assert [doc.request_url for doc in result.documents] == [
        "https://example.com/p0",
        "https://example.com/p1",
    ]
    assert crawler.yielded_count == 2
    assert crawler.closed is True

    stats = result.stats
    assert stats["total_pages"] == 2
    assert stats["successful_pages"] == 2
    assert stats["failed_pages"] == 0
    assert stats["error_count"] == 0
    assert stats["termination_reason"] == site_module.TERMINATION_MAX_PAGES
    assert stats["termination_reason"] == "max_pages"
    assert stats["complete"] is False
    assert stats["truncated"] is True
    assert stats["truncation_reason"] == "max_pages"
    assert stats["truncated_by_max_pages"] is True
    assert stats["truncated_by_timeout"] is False
    assert stats["reached_max_pages"] is True
    assert stats["timed_out"] is False
    assert result.errors == []


# ---------------------------------------------------------------------------
# 3 & 5. Timeout keeps already-completed documents
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_site_crawl_timeout_keeps_documents_before_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crawler = install_site_fakes(
        monkeypatch,
        results=[
            make_result("https://example.com/"),
            make_result("https://example.com/a"),
            make_result("https://example.com/slow"),
            make_result("https://example.com/never"),
        ],
        # The third page blocks in its stream before yielding; the deadline
        # fires while waiting for it.
        delays={2: 5.0},
    )

    result = await site_module.crawl_site_async(
        "https://example.com/", max_pages=10, timeout=0.2
    )

    # Documents completed before the deadline are preserved, in crawl order.
    assert [doc.request_url for doc in result.documents] == [
        "https://example.com/",
        "https://example.com/a",
    ]
    assert crawler.yielded_count == 2
    assert crawler.closed is True

    stats = result.stats
    assert stats["total_pages"] == 2
    assert stats["successful_pages"] == 2
    assert stats["failed_pages"] == 0
    assert stats["error_count"] == len(result.errors) == 1
    assert stats["termination_reason"] == site_module.TERMINATION_TIMEOUT
    assert stats["termination_reason"] == "timeout"
    assert stats["complete"] is False
    assert stats["truncated"] is True
    assert stats["truncation_reason"] == "timeout"
    assert stats["truncated_by_timeout"] is True
    assert stats["truncated_by_max_pages"] is False
    assert stats["timed_out"] is True
    assert stats["reached_max_pages"] is False

    # The timeout is recorded as exactly one staged error.
    timeout_errors = [e for e in result.errors if e["stage"] == "crawl_timeout"]
    assert len(timeout_errors) == 1
    assert timeout_errors[0]["url"] == "https://example.com/"
    assert "timeout" in timeout_errors[0]["error"].lower()


@pytest.mark.asyncio
async def test_site_crawl_timeout_before_first_page_returns_error_and_zero_stats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_site_fakes(
        monkeypatch,
        results=[make_result("https://example.com/"), make_result("https://example.com/a")],
        delays={0: 5.0},
    )

    result = await site_module.crawl_site_async(
        "https://example.com/", max_pages=10, timeout=0.2
    )

    assert result.documents == []
    stats = result.stats
    assert stats["total_pages"] == 0
    assert stats["successful_pages"] == 0
    assert stats["failed_pages"] == 0
    assert stats["error_count"] == 1
    assert stats["termination_reason"] == "timeout"
    assert stats["truncated_by_timeout"] is True
    assert len(result.errors) == 1
    assert result.errors[0]["stage"] == "crawl_timeout"
    assert result.errors[0]["url"] == "https://example.com/"


# ---------------------------------------------------------------------------
# 4. Per-page failures -> staged errors + URL dedup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_site_crawl_build_and_crawl_failures_recorded_and_deduplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def builder(result: Any, *, dedup_mode: str = "exact") -> SimpleNamespace:
        url = str(getattr(result, "url", ""))
        if "build-broken" in url:
            raise ValueError("simulated build failure")
        if "failing" in url:
            return make_doc(url, status="failed", error_message="HTTP 500")
        return make_doc(url)

    install_site_fakes(
        monkeypatch,
        results=[
            make_result("https://example.com/ok"),
            make_result("https://example.com/failing"),
            # Duplicate of the failing page: must not add a second document
            # or a second crawl error.
            make_result("https://example.com/failing"),
            # Duplicate build failure: the build-stage error is recorded once.
            make_result("https://example.com/build-broken"),
            make_result("https://example.com/build-broken"),
        ],
        builder=builder,
    )

    result = await site_module.crawl_site_async(
        "https://example.com/", max_pages=10, timeout=5
    )

    # Same URL counted once in documents (the duplicate failed page is
    # deduplicated by request_url).
    assert [doc.request_url for doc in result.documents] == [
        "https://example.com/ok",
        "https://example.com/failing",
    ]

    stages = [error["stage"] for error in result.errors]
    assert set(stages) == {"build", "crawl"}
    assert stages.count("crawl") == 1
    assert stages.count("build") == 1

    crawl_error = next(e for e in result.errors if e["stage"] == "crawl")
    assert crawl_error["url"] == "https://example.com/failing"
    assert "HTTP 500" in crawl_error["error"]

    build_error = next(e for e in result.errors if e["stage"] == "build")
    assert build_error["url"] == "https://example.com/build-broken"
    assert "simulated build failure" in build_error["error"]

    stats = result.stats
    assert stats["total_pages"] == 2
    assert stats["successful_pages"] == 1
    assert stats["failed_pages"] == 1
    assert stats["error_count"] == len(result.errors) == 2
    assert stats["termination_reason"] == "complete"
    assert stats["complete"] is True


@pytest.mark.asyncio
async def test_site_crawl_failed_page_counted_in_failed_pages_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def builder(result: Any, *, dedup_mode: str = "exact") -> SimpleNamespace:
        url = str(getattr(result, "url", ""))
        if "bad" in url:
            return make_doc(url, status="failed", error_message="boom")
        return make_doc(url)

    install_site_fakes(
        monkeypatch,
        results=[
            make_result("https://example.com/good"),
            make_result("https://example.com/bad"),
            make_result("https://example.com/bad"),
        ],
        builder=builder,
    )

    result = await site_module.crawl_site_async(
        "https://example.com/", max_pages=10, timeout=5
    )

    assert len(result.documents) == 2
    assert result.stats["failed_pages"] == 1
    assert result.stats["successful_pages"] == 1
    assert result.stats["total_pages"] == 2
    assert len([e for e in result.errors if e["stage"] == "crawl"]) == 1


# ---------------------------------------------------------------------------
# Sync / async structure parity
# ---------------------------------------------------------------------------


def test_sync_and_async_entry_points_return_identical_structure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_site_fakes(
        monkeypatch,
        results=[
            make_result("https://example.com/"),
            make_result("https://example.com/a"),
        ],
    )

    async_result = asyncio.run(
        site_module.crawl_site_async(
            "https://example.com/", max_pages=10, timeout=5
        )
    )
    # The sync wrapper living in crawler/site.py forwards timeout and runs the
    # same async implementation.
    sync_site_result = site_module.crawl_site(
        "https://example.com/", max_pages=10, timeout=5
    )
    # The public top-level entry point (crawler.crawl_site) must return the
    # same structure as crawler.crawl_site_async.
    sync_public_result = crawler.crawl_site(
        "https://example.com/", max_pages=10, timeout=5
    )

    for sync_result in (sync_site_result, sync_public_result):
        assert set(vars(async_result)) == set(vars(sync_result))
        assert set(async_result.stats) == set(sync_result.stats)
        assert sync_result.stats["termination_reason"] == "complete"
        assert sync_result.stats["total_pages"] == 2
        assert [d.request_url for d in sync_result.documents] == [
            "https://example.com/",
            "https://example.com/a",
        ]


# ---------------------------------------------------------------------------
# MCP output exposes the new fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_crawl_site_json_surfaces_termination_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_result = site_module.SiteCrawlResult(
        documents=[make_doc("https://example.com/a")],
        errors=[
            {"url": "https://example.com/b", "error": "HTTP 500", "stage": "crawl"},
            {
                "url": "https://example.com/",
                "error": "Overall site crawl timeout after 1s; 1 page(s) completed",
                "stage": "crawl_timeout",
            },
        ],
        stats=site_module._build_site_stats(
            [make_doc("https://example.com/a")],
            [
                {"url": "https://example.com/b", "error": "HTTP 500", "stage": "crawl"},
                {"url": "https://example.com/", "error": "timeout", "stage": "crawl_timeout"},
            ],
            site_module.TERMINATION_TIMEOUT,
        ),
    )

    async def fake_crawl_site_async(*args: Any, **kwargs: Any) -> site_module.SiteCrawlResult:
        return site_result

    monkeypatch.setattr(crawler, "crawl_site_async", fake_crawl_site_async)

    out = await mcp_server.crawl_site(
        url="https://example.com/", output_format="json", timeout=1
    )
    payload = json.loads(out)

    assert payload["stats"]["termination_reason"] == "timeout"
    assert payload["stats"]["truncated_by_timeout"] is True
    assert payload["stats"]["truncated_by_max_pages"] is False
    assert payload["stats"]["complete"] is False
    assert payload["stats"]["total_pages"] == 1
    assert payload["stats"]["error_count"] == 2
    assert [e["stage"] for e in payload["errors"]] == ["crawl", "crawl_timeout"]
    assert payload["documents"][0]["request_url"] == "https://example.com/a"


@pytest.mark.asyncio
async def test_mcp_crawl_site_json_max_pages_flags_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_result = site_module.SiteCrawlResult(
        documents=[make_doc("https://example.com/a"), make_doc("https://example.com/b")],
        errors=[],
        stats=site_module._build_site_stats(
            [make_doc("https://example.com/a"), make_doc("https://example.com/b")],
            [],
            site_module.TERMINATION_MAX_PAGES,
        ),
    )

    async def fake_crawl_site_async(*args: Any, **kwargs: Any) -> site_module.SiteCrawlResult:
        return site_result

    monkeypatch.setattr(crawler, "crawl_site_async", fake_crawl_site_async)

    out = await mcp_server.crawl_site(
        url="https://example.com/", output_format="json", max_pages=2
    )
    payload = json.loads(out)

    assert payload["stats"]["termination_reason"] == "max_pages"
    assert payload["stats"]["truncated_by_max_pages"] is True
    assert payload["stats"]["truncated_by_timeout"] is False
    assert payload["stats"]["complete"] is False
    assert payload["errors"] == []


@pytest.mark.asyncio
async def test_mcp_crawl_site_markdown_includes_summary_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_result = site_module.SiteCrawlResult(
        documents=[make_doc("https://example.com/a")],
        errors=[],
        stats=site_module._build_site_stats(
            [make_doc("https://example.com/a")],
            [],
            site_module.TERMINATION_MAX_PAGES,
        ),
    )

    async def fake_crawl_site_async(*args: Any, **kwargs: Any) -> site_module.SiteCrawlResult:
        return site_result

    monkeypatch.setattr(crawler, "crawl_site_async", fake_crawl_site_async)

    out = await mcp_server.crawl_site(
        url="https://example.com/", output_format="markdown", max_pages=1
    )

    assert "https://example.com/a" in out
    assert "Crawl summary" in out
    assert "Termination: `max_pages`" in out
    assert "truncated at max_pages" in out


# ---------------------------------------------------------------------------
# CLI output exposes the new fields
# ---------------------------------------------------------------------------


def test_cli_write_output_json_envelope_includes_termination_and_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    docs = [make_doc("https://example.com/a"), make_doc("https://example.com/b")]
    stats = site_module._build_site_stats(
        docs,
        [{"url": "https://example.com/b", "error": "HTTP 500", "stage": "crawl"}],
        site_module.TERMINATION_MAX_PAGES,
    )
    errors = [{"url": "https://example.com/b", "error": "HTTP 500", "stage": "crawl"}]

    cli._write_output(
        docs, None, True, stats=stats, errors=errors
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"] == {"total": 2, "successful": 2, "failed": 0}
    assert payload["stats"]["termination_reason"] == "max_pages"
    assert payload["stats"]["truncated_by_max_pages"] is True
    assert payload["errors"][0]["stage"] == "crawl"
    assert len(payload["documents"]) == 2


def test_cli_write_output_json_envelope_writes_crawl_results_file(
    tmp_path: Path,
) -> None:
    docs = [make_doc("https://example.com/a")]
    stats = site_module._build_site_stats(
        docs,
        [{"url": "https://example.com/", "error": "timeout", "stage": "crawl_timeout"}],
        site_module.TERMINATION_TIMEOUT,
    )
    errors = [{"url": "https://example.com/", "error": "timeout", "stage": "crawl_timeout"}]

    out_dir = tmp_path / "out"
    cli._write_output(docs, str(out_dir), True, stats=stats, errors=errors)

    payload = json.loads((out_dir / "crawl_results.json").read_text(encoding="utf-8"))
    assert payload["stats"]["termination_reason"] == "timeout"
    assert payload["stats"]["truncated_by_timeout"] is True
    assert payload["errors"][0]["stage"] == "crawl_timeout"
    assert payload["documents"][0]["request_url"] == "https://example.com/a"


@pytest.mark.asyncio
async def test_cli_run_crawl_site_forwards_timeout_and_passes_stats_to_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: Dict[str, Any] = {}
    output_calls: List[Dict[str, Any]] = []

    site_result = site_module.SiteCrawlResult(
        documents=[make_doc("https://example.com/a")],
        errors=[],
        stats=site_module._build_site_stats(
            [make_doc("https://example.com/a")],
            [],
            site_module.TERMINATION_COMPLETE,
        ),
    )

    async def fake_crawl_site_async(url: str, **kwargs: Any) -> site_module.SiteCrawlResult:
        captured["url"] = url
        captured.update(kwargs)
        return site_result

    def fake_write_output(docs: Any, output: Any, json_output: bool, **kwargs: Any) -> None:
        output_calls.append({"docs": docs, "output": output, "json": json_output, **kwargs})

    monkeypatch.setattr(crawler, "crawl_site_async", fake_crawl_site_async)
    monkeypatch.setattr(cli, "_write_output", fake_write_output)

    args = cli._parse_crawl_args(
        ["https://example.com", "--site", "--max-pages", "3", "--timeout", "7.5", "--json"]
    )
    code = await cli._run_crawl_async(args)

    assert code == 0
    assert captured["url"] == "https://example.com"
    assert captured["max_pages"] == 3
    assert captured["timeout"] == 7.5
    assert captured["dedup_mode"] == "exact"
    assert len(output_calls) == 1
    assert output_calls[0]["stats"]["termination_reason"] == "complete"
    assert output_calls[0]["errors"] == []


def test_cli_main_site_json_stdout_contains_truncation_fields(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    site_result = site_module.SiteCrawlResult(
        documents=[make_doc("https://example.com/a")],
        errors=[
            {"url": "https://example.com/", "error": "Timeout after 1s", "stage": "crawl_timeout"}
        ],
        stats=site_module._build_site_stats(
            [make_doc("https://example.com/a")],
            [{"url": "https://example.com/", "error": "Timeout after 1s", "stage": "crawl_timeout"}],
            site_module.TERMINATION_TIMEOUT,
        ),
    )

    async def fake_crawl_site_async(url: str, **kwargs: Any) -> site_module.SiteCrawlResult:
        return site_result

    monkeypatch.setattr(crawler, "crawl_site_async", fake_crawl_site_async)
    caplog.set_level(logging.INFO)

    code = cli.main(
        [
            "https://example.com",
            "--site",
            "--max-pages",
            "2",
            "--timeout",
            "1",
            "--json",
        ]
    )

    assert code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["stats"]["termination_reason"] == "timeout"
    assert payload["stats"]["truncated_by_timeout"] is True
    assert payload["errors"][0]["stage"] == "crawl_timeout"
    # The log channel also reports the classification and staged error.
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "termination=timeout" in log_text
    assert "[crawl_timeout]" in log_text
