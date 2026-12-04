---
type: documentation
entity: feature
feature: "site-crawling-bfs"
version: 1.1
---

# Feature: site-crawling-bfs

> Part of [searxNcrawl](../overview.md)

## Summary

- Crawls a site from a seed URL using depth-first search (DFS), with depth/page limits and optional subdomain inclusion.
- Returns documents, errors and crawl statistics; the file name remains stable for existing links.

## How It Works

### User Flow

1. User submits a seed URL and crawl constraints (depth/pages/subdomains).
2. User runs through Python API (`crawl_site_async`/`crawl_site`), CLI (`crawl --site`), or MCP (`crawl_site`).
3. System crawls pages reachable under the configured policy.
4. User receives markdown or JSON output and summary stats.

### Technical Flow

1. `crawl_site_async` parses host and derives registrable domain.
2. Domain filters are built via `DomainFilter` and `FilterChain` as needed.
3. Base run config is augmented with `DFSDeepCrawlStrategy(max_depth, max_pages, filter_chain)` and `stream=True`, so pages are yielded as they complete instead of being buffered until the whole DFS traversal finishes.
4. Results are consumed page-by-page through the `_iterate_results` compatibility helper under a monotonic overall deadline (120 s default, or the `timeout` argument). Each `__anext__` wait is bounded by the remaining deadline.
5. Each result is transformed to `CrawledDocument`; build failures are recorded with stage `build`, crawl-failed documents with stage `crawl`; URLs are deduplicated by `request_url` (one document and one `(url, stage)` error per URL).
6. The loop ends on one of three finishing paths — stream exhausted (`complete`), `max_pages` unique documents reached (`max_pages`), or deadline elapsed (`timeout`) — and the iterator/crawl stream is closed in a `finally` block.
7. On timeout, documents completed before the deadline are retained and one `crawl_timeout` error is appended. `SiteCrawlResult.stats` is then built from the actual documents/errors, including the termination classification.

### Result Contract

`SiteCrawlResult` has `documents`, `errors` and `stats`. The legacy counters keep their meaning:

- `total_pages`: number of unique built documents (including pages whose `status == "failed"`);
- `successful_pages` / `failed_pages`: document status counts (their sum equals `total_pages`);
- `error_count`: `len(errors)`.

The finishing path is exposed via:

- `termination_reason`: `"complete"` | `"max_pages"` | `"timeout"` (also mirrored in `completion_status` / `finish_reason`);
- boolean views: `complete` / `completed`, `truncated`, `truncated_by_max_pages`, `truncated_by_timeout`, `reached_max_pages`, `timed_out`;
- `truncation_reason`: `None` for a complete crawl, otherwise `"max_pages"` or `"timeout"`.

Each error is `{"url", "error", "stage"}` with `stage` one of `"build"` (document construction raised), `"crawl"` (page crawled with `success=False`), or `"crawl_timeout"` (overall deadline marker). The same `(url, stage)` is recorded once.

The sync `crawl_site` and async `crawl_site_async` return the same structure. The CLI (`crawl --site --json`) emits an envelope `{"documents", "summary", "stats", "errors"}` (also written to `crawl_results.json` for output directories) and logs `termination=...` plus every staged error; the MCP `crawl_site` tool returns the same `stats`/`errors` in JSON mode and appends a `Crawl summary` section in Markdown mode.

## Implementation

| Module | Symbols | Role |
|--------|---------|------|
| [crawler-site-crawl](../modules/crawler-site-crawl.md) | `crawl_site_async`, `SiteCrawlResult`, `_iterate_results`, `_registrable_domain` | Core DFS crawl logic and aggregation. |
| [crawler-config](../modules/crawler-config.md) | `build_markdown_run_config` | Baseline extraction config for pages discovered by DFS. |
| [crawler-document-pipeline](../modules/crawler-document-pipeline.md) | `build_document_from_result` | Converts raw crawl results into normalized docs. |
| [crawler-cli](../modules/crawler-cli.md) | `_run_crawl_async` | CLI dispatch for `--site` mode and reporting. |
| [crawler-mcp-server](../modules/crawler-mcp-server.md) | `crawl_site` | MCP tool wrapper and output formatting. |

## Configuration

- Core defaults: `max_depth=2`, `max_pages=25`, `include_subdomains=False`, `dedup_mode="exact"`, `auth=None`.
- Async Python API: `timeout=None` uses 120 s; the sync `crawl_site` wrapper accepts the same `timeout`. MCP `timeout=120` must be at least 1 s; the CLI exposes `--timeout` (seconds, default 120).
- CLI flags: `--site --max-depth --max-pages --timeout --include-subdomains` (`crawler/cli.py`).
- MCP args mirror these options (`crawler/mcp_server.py`).

## Edge Cases & Limitations

- Results are streamed page-by-page (`stream=True`); when the overall deadline fires while waiting for the next page, already completed documents are returned and the result is marked `timeout` with a `crawl_timeout` error. The in-flight page is cancelled and is not represented as a document.
- Reaching `max_pages` stops consumption immediately (the underlying DFS stream is closed) and marks the result `max_pages`; returned document count never exceeds `max_pages`.
- Deduplication uses `request_url`; semantic duplicates with different query parameters are treated as distinct URLs (`crawler/site.py`). Errors are deduplicated per `(url, stage)`.
- Crawl scope relies on host/domain filtering; custom policies beyond this are not currently exposed.

## Related Features

- [crawling-workflows](crawling-workflows.md)
- [mcp-tools-and-transports](mcp-tools-and-transports.md)
