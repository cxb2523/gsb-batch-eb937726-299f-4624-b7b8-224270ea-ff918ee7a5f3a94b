# -*- coding: utf-8 -*-
"""重试回流链路的验收/回归测试。

对应任务验收标准：
1. 本地 HTTP 服务前两次返回 503、第三次返回 200：同一 URL 被请求 3 次，
   成功产出 Item，stats 中 ``retry/count == 2``。
2. 始终返回 503：达到重试上限后放弃，爬虫正常退出，不无限重试、不提前退出。
3. ``RETRY_TIMES`` 与默认配置的 ``MAX_RETRY_TIMES`` 兼容，未显式覆盖时
   最大重试次数为 3（而不是 SettingsManager.getint 的默认值 1）。
4. 使用 MemoryFilter 时重试请求不被指纹过滤器拦截，且调度器关闭后
   过滤器文件句柄被正确释放。

测试只依赖标准库、aiohttp（框架依赖）与 pytest；不依赖 pytest-asyncio，
所有异步场景通过 ``asyncio.run`` 驱动，也可直接 ``python tests/test_retry_acceptance.py`` 运行。
"""
import asyncio
import os
import socket
import sys
from pathlib import Path

# 允许在未 `pip install -e .` 的情况下直接从仓库根目录运行测试。
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from aiohttp import web  # noqa: E402

from spider_swarm.crawler import CrawlerProcess  # noqa: E402
from spider_swarm.items import Field  # noqa: E402
from spider_swarm.items.items import Item  # noqa: E402
from spider_swarm.settings.settings_manager import SettingsManager  # noqa: E402
from spider_swarm.spider import Spider  # noqa: E402
from spider_swarm.middleware.retry import resolve_max_retry_times  # noqa: E402


class _AcceptItem(Item):
    title = Field()


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _ServerState:
    def __init__(self, mode: str = "flaky"):
        self.mode = mode
        self.hits = 0
        self.statuses = []


async def _start_server(state: _ServerState, port: int):
    async def handler(request):
        state.hits += 1
        n = state.hits
        if state.mode == "flaky":
            if n < 3:
                state.statuses.append(503)
                return web.Response(status=503, text="service unavailable")
            state.statuses.append(200)
            return web.Response(
                status=200,
                text="<html><body><h1>ok</h1></body></html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        state.statuses.append(503)
        return web.Response(status=503, text="always busy")

    app = web.Application()
    app.router.add_get("/retry", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


def _make_spider(url: str, sink: dict, plain_request: bool = False):
    from spider_swarm import Request

    class AcceptSpider(Spider):
        start_urls = [url]

        def start_request(self):
            if plain_request:
                # 不带 dont_filter 的普通请求，用于真正经过指纹过滤器。
                yield Request(url=url)
            else:
                yield Request(url=url, dont_filter=True)

        def parse(self, response):
            sink["parse_statuses"].append(response.status)
            item = _AcceptItem(title=f"ok-{response.status}")
            sink["items"].append(item)
            yield item

    return AcceptSpider


def _settings(**overrides) -> SettingsManager:
    settings = SettingsManager()
    settings.update_values({"STATS_DUMP": False, "CONCURRENCY": 4})
    settings.update_values(overrides)
    return settings


async def _run(spider_cls, settings, timeout: float = 30.0):
    process = CrawlerProcess(settings)
    await process.crawl(spider_cls)
    hung = False
    try:
        await asyncio.wait_for(process.start(), timeout=timeout)
    except asyncio.TimeoutError:
        hung = True
    crawler = next(iter(process.crawlers), None)
    await asyncio.sleep(0.2)  # 等待事件总线的旁路统计任务落账
    return crawler, hung


def test_retry_twice_503_then_200_produces_item():
    async def scenario():
        port = _free_port()
        state = _ServerState("flaky")
        runner = await _start_server(state, port)
        url = f"http://127.0.0.1:{port}/retry"
        sink = {"items": [], "parse_statuses": []}
        try:
            crawler, hung = await _run(_make_spider(url, sink), _settings())
            stats = crawler.stats.get_stats()
            assert hung is False, "爬虫超时未退出（疑似重试链路挂起）"
            assert state.hits == 3, f"同一 URL 应被请求 3 次，实际 {state.hits} 次"
            assert state.statuses == [503, 503, 200], state.statuses
            assert len(sink["items"]) == 1, "第三次 200 后应产出 1 个 Item"
            assert sink["parse_statuses"] == [200]
            assert stats.get("retry/count") == 2, stats
            assert stats.get("item_successful_count") == 1
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_always_503_gives_up_after_cap_and_exits():
    async def scenario():
        port = _free_port()
        state = _ServerState("always")
        runner = await _start_server(state, port)
        url = f"http://127.0.0.1:{port}/retry"
        sink = {"items": [], "parse_statuses": []}
        try:
            crawler, hung = await _run(_make_spider(url, sink), _settings())
            stats = crawler.stats.get_stats()
            assert hung is False, "始终 503 时爬虫必须正常退出，不能挂起"
            # 默认 MAX_RETRY_TIMES=3：1 次初始 + 3 次重试 = 4 次请求
            assert state.hits == 4, f"达到上限后应放弃，实际请求 {state.hits} 次"
            assert state.statuses == [503] * 4
            assert stats.get("retry/count") == 3, stats
            assert stats.get("retry/give_up_count") == 1
            assert sink["items"] == [], "全部 503 时不应产出 Item"
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_retry_settings_names_are_compatible():
    # 默认配置只有 MAX_RETRY_TIMES=3，中间件旧代码读 RETRY_TIMES（getint 默认 1）
    assert resolve_max_retry_times(SettingsManager()) == 3
    assert resolve_max_retry_times(SettingsManager({"MAX_RETRY_TIMES": 5})) == 5
    assert resolve_max_retry_times(SettingsManager({"RETRY_TIMES": 2})) == 2
    # RETRY_TIMES 显式覆盖优先
    assert resolve_max_retry_times(
        SettingsManager({"RETRY_TIMES": 1, "MAX_RETRY_TIMES": 9})
    ) == 1
    # 显式 0 表示不重试，不能被默认值 1 取代
    assert resolve_max_retry_times(SettingsManager({"RETRY_TIMES": 0})) == 0


def test_memory_filter_retry_bypass_and_file_closed(tmp_path):
    async def scenario():
        from spider_swarm.duplicate_filter.memory_filter import MemoryFilter

        port = _free_port()
        state = _ServerState("flaky")
        runner = await _start_server(state, port)
        request_dir = str(tmp_path)
        fp_file = os.path.join(request_dir, "request_fingerprints.txt")
        url = f"http://127.0.0.1:{port}/retry"
        sink = {"items": [], "parse_statuses": []}
        settings = _settings(
            FILTER_CLS="spider_swarm.duplicate_filter.memory_filter.MemoryFilter",
            REQUEST_DIR=request_dir,
            FILTER_DEBUG=False,
        )
        try:
            # 普通 Request（无 dont_filter），首次入队会写入指纹；
            # 两次重试靠 Retry 置位 dont_filter 绕过过滤器。
            crawler, hung = await _run(_make_spider(url, sink, plain_request=True), settings)
            stats = crawler.stats.get_stats()
            assert hung is False
            assert state.hits == 3, state.statuses
            assert stats.get("retry/count") == 2
            assert len(sink["items"]) == 1

            dupe = crawler.engine.scheduler.dupe_filter
            assert isinstance(dupe, MemoryFilter)
            # 调度器关闭路径必须释放文件句柄
            assert dupe._closed is True
            assert dupe._file is not None and dupe._file.closed is True
            assert os.path.exists(fp_file)
            with open(fp_file, "r", encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            # 只有首次请求落了指纹；重试没有被过滤器拦截、也没有重复写入
            assert len(lines) == 1, lines
            assert dupe.fingerprints == set(lines)
            assert stats.get("MemoryFilter/filtered", 0) == 0
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


if __name__ == "__main__":
    import inspect
    import tempfile

    failures = 0
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            try:
                kwargs = {}
                if "tmp_path" in inspect.signature(fn).parameters:
                    kwargs["tmp_path"] = Path(tempfile.mkdtemp(prefix="spider_swarm_retry_"))
                fn(**kwargs)
                print(f"[PASS] {name}")
            except Exception:
                failures += 1
                import traceback
                traceback.print_exc()
                print(f"[FAIL] {name}")
    print("=" * 60)
    print("ALL PASS" if failures == 0 else f"{failures} FAILURE(S)")
    sys.exit(1 if failures else 0)
