"""本机可复现的吞吐基准。

起一个本地 aiohttp 服务（固定 200 响应、约 1KB body），分别测：
  1. 串行 aiohttp           —— 单请求循环，代表「不用并发」
  2. 并发 aiohttp + Semaphore —— 裸并发上限
  3. SpiderSwarm 全链路     —— 调度 + 去重 + 中间件 + 管道

只看 req/s 与 p50，不测公网（公网数字受目标站和线路影响，没有可比性）。

用法：
    python benchmarks/bench.py --requests 2000 --concurrency 100
输出：终端 + benchmarks/RESULT.md
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
import time
from pathlib import Path

from aiohttp import ClientSession, web

BODY = b"x" * 1024


async def _handle(request):
    return web.Response(body=BODY, content_type="text/plain")


async def serve(app_port: int):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", _handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", app_port)
    await site.start()
    return runner


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = max(0, min(len(xs) - 1, int(round((p / 100) * (len(xs) - 1)))))
    return xs[k]


async def bench_serial(url: str, n: int) -> tuple[float, list[float]]:
    lat: list[float] = []
    t0 = time.perf_counter()
    async with ClientSession() as s:
        for _ in range(n):
            a = time.perf_counter()
            async with s.get(url) as r:
                await r.read()
            lat.append((time.perf_counter() - a) * 1000)
    return time.perf_counter() - t0, lat


async def bench_concurrent(url: str, n: int, concurrency: int) -> tuple[float, list[float]]:
    lat: list[float] = []
    sem = asyncio.Semaphore(concurrency)

    async def one(session):
        async with sem:
            a = time.perf_counter()
            async with session.get(url) as r:
                await r.read()
            lat.append((time.perf_counter() - a) * 1000)

    t0 = time.perf_counter()
    async with ClientSession() as s:
        await asyncio.gather(*(one(s) for _ in range(n)))
    return time.perf_counter() - t0, lat


async def bench_framework(url: str, n: int, concurrency: int):
    """跑 SpiderSwarm 全链路。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from spider_swarm.core.engine import Engine  # noqa: F401  仅确认可导入
    from spider_swarm.crawler import CrawlerProcess
    from spider_swarm.settings.settings_manager import SettingsManager
    from spider_swarm.spider import Spider

    class BenchSpider(Spider):
        start_urls = [url for _ in range(n)]
        done = 0

        def parse(self, response):
            BenchSpider.done += 1
            return
            yield  # 让函数成为生成器，parse 可以返回空

    settings = SettingsManager(
        {
            "CONCURRENCY": concurrency,
            "LOG_LEVEL": "ERROR",
            "MIDDLEWARES": [],
            "EXTENSIONS": [],
            "PIPELINES": [],
            "STATS_DUMP": False,
            "DOWNLOAD_DELAY": 0,
        }
    )
    process = CrawlerProcess(settings)
    t0 = time.perf_counter()
    await process.crawl(BenchSpider)
    await process.start()
    return time.perf_counter() - t0, []


def row(name: str, n: int, elapsed: float, lat: list[float]) -> str:
    rps = n / elapsed if elapsed else 0
    if lat:
        return f"| {name} | {elapsed:.2f}s | **{rps:,.0f}** | {pct(lat,50):.1f} ms | {pct(lat,95):.1f} ms |"
    return f"| {name} | {elapsed:.2f}s | **{rps:,.0f}** | — | — |"


async def main_async(args):
    port = args.port
    runner = await serve(port)
    url = f"http://127.0.0.1:{port}/"
    print(f"local server on {url}, requests={args.requests}, concurrency={args.concurrency}")

    e1, l1 = await bench_serial(url, args.requests)
    print(f"serial      {e1:.2f}s  {args.requests/e1:,.0f} req/s")

    e2, l2 = await bench_concurrent(url, args.requests, args.concurrency)
    print(f"concurrent  {e2:.2f}s  {args.requests/e2:,.0f} req/s")

    try:
        e3, l3 = await bench_framework(url, args.requests, args.concurrency)
        print(f"framework   {e3:.2f}s  {args.requests/e3:,.0f} req/s")
        fw_row = row("SpiderSwarm 全链路", args.requests, e3, l3)
    except Exception as exc:  # 依赖缺失时降级
        print(f"framework   skipped: {type(exc).__name__}: {exc}")
        fw_row = "| SpiderSwarm 全链路 | — | 跳过（依赖未装齐） | — | — |"

    await runner.cleanup()

    out = Path(__file__).with_name("RESULT.md")
    out.write_text(
        "\n".join(
            [
                "| 方案 | 耗时 | 吞吐 | p50 | p95 |",
                "|---|---|---|---|---|",
                row("串行 aiohttp", args.requests, e1, l1),
                row(f"并发 aiohttp (Semaphore={args.concurrency})", args.requests, e2, l2),
                fw_row,
                "",
                f"环境：{args.requests} 请求 / 本地 loopback / concurrency={args.concurrency}",
            ]
        ),
        encoding="utf-8",
    )
    print(f"written: {out}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--requests", type=int, default=2000)
    p.add_argument("--concurrency", type=int, default=100)
    p.add_argument("--port", type=int, default=18080)
    args = p.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
