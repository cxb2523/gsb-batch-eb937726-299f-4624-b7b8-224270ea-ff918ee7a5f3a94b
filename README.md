# SpiderSwarm

基于 asyncio 的异步分布式爬虫框架。组件高度解耦，下载器、去重器、中间件、管道、扩展全部通过配置字符串动态加载，可按需替换。

## 架构

```mermaid
flowchart LR
    S[Spider<br/>start_request / parse] -->|Request| SCH[Scheduler<br/>优先级队列 + 指纹去重]
    SCH -->|出队| D[Downloader<br/>aiohttp / httpx]
    D --> MW[MiddlewareManager<br/>request → response → exception]
    MW -->|Response| E[Engine<br/>主循环 + Semaphore]
    E -->|callback| S
    E -->|Item| P[Processor<br/>分流]
    P --> PL[PipelineManager<br/>process_item 链]
    EV[(Subscriber<br/>事件总线)] -.-> S
    ST[(StatsCollector)] -.-> SCH
    EXT[ExtensionManager] -.-> EV
```

| 组件 | 职责 |
|---|---|
| `CrawlerProcess` / `Crawler` | 启动入口，支持多爬虫并发、SIGINT 优雅停机 |
| `Engine` | 主循环，Semaphore 控制并发，四条件判定退出 |
| `Scheduler` | 优先级队列 + 指纹去重，支持深度优先权重 |
| `Downloader` | aiohttp / httpx 双实现，可自定义 |
| `MiddlewareManager` | process_request / process_response / process_exception 三段链 |
| `PipelineManager` | Item 处理管道链 |
| `duplicate_filter` | NoFilter / Memory / Redis / AioRedis 四种去重策略 |
| `Subscriber` | 事件总线（spider_opened、response_received 等） |
| `StatsCollector` | 统一统计收集 |

## 性能

本地 loopback 压测（无网络抖动干扰，只看框架自身开销）：

| 方案 | 5000 请求耗时 | 吞吐 |
|---|---|---|
| 串行 aiohttp | 2.06s | 2,429 req/s |
| 并发 aiohttp + Semaphore(100) | 1.99s | 2,514 req/s |
| **SpiderSwarm 全链路** | 2.77s | **1,806 req/s** |

全链路约等于裸并发的 **72%**，差额来自调度、去重、中间件链与事件分发。

复现：`python benchmarks/bench.py --requests 5000 --concurrency 100`
（Windows 11 / Ryzen 16 线程 / Python 3.13 / aiohttp 3.11）

> 注：这是 loopback 数字，只用于横向对比框架自身开销。真实站点的吞吐取决于对方限流与线路。

## 安装

```bash
pip install -r requirements.txt
pip install -e .
```

## 快速开始

```python
import asyncio

from spider_swarm import Request
from spider_swarm.crawler import CrawlerProcess
from spider_swarm.settings.settings_manager import SettingsManager
from spider_swarm.spider import Spider


class DemoSpider(Spider):
    start_urls = ["https://example.com"]

    def parse(self, response):
        yield {"title": response.xpath("//title/text()").get()}


async def main():
    process = CrawlerProcess(SettingsManager())
    await process.crawl(DemoSpider)
    await process.start()


asyncio.run(main())
```

## 配置

所有组件均在 `spider_swarm/settings/default_settings.py` 中声明，项目内覆盖即可：

```python
CONCURRENCY = 32
DOWNLOADER = "spider_swarm.core.downloader.httpx_downloader.HttpxDownloader"
FILTER_CLS = "spider_swarm.duplicate_filter.redis_filter.RedisFilter"
REDIS_URL = "redis://localhost/0"
MIDDLEWARES = [
    "spider_swarm.middleware.download_delay.DownloadDelay",
    "spider_swarm.middleware.retry.Retry",
    "spider_swarm.middleware.response_code.ResponseCodeStats",
]
```

## 已知问题

- `pipeline_manager.process_item` 是同步调用，异步管道的返回值不会被 `await`（待改 `common_call`）
- `httpx` 下载器每个请求新建 `AsyncClient`，无连接复用，高并发下比 aiohttp 慢一截
- 重试配置已兼容：`Retry` 优先读取显式的 `RETRY_TIMES`，缺省时回退到默认配置的 `MAX_RETRY_TIMES`（兜底 3）；重试请求以 `dont_filter=True` 回流调度器并保留 `retry_times` 与优先级，调度器关闭时会释放去重过滤器的文件句柄 / Redis 连接（验收见 `tests/test_retry_acceptance.py`）

## 致谢

本项目在开源项目 bald_spider 的基础上二次开发：重写了调度、去重与中间件管线，并扩展了事件总线与统计模块。
