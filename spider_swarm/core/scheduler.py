import asyncio
import inspect
from asyncio import PriorityQueue
from typing import Optional, Callable

from spider_swarm import Request
from spider_swarm.event import request_scheduled
from spider_swarm.utils.pqueue import SpiderPriorityQueue
from spider_swarm.utils.log import get_logger
from spider_swarm.utils.project import load_class
from spider_swarm.utils.request import set_request


class Scheduler:
    def __init__(self, crawler, dupe_filter, stats, log_level, priority):
        self.crawler = crawler
        # 使用优先级队列，不同的请求的优先级不同
        self.request_queue: Optional[PriorityQueue] = None
        self.item_count = 0
        self.response_count = 0
        self.logger = get_logger(self.__class__.__name__, log_level=log_level)
        self._stats = stats
        self.dupe_filter = dupe_filter
        self.priority = priority

    @classmethod
    def create_instance(cls, crawler):
        filter_cls_path = crawler.settings.get("FILTER_CLS")
        if filter_cls_path:
            filter_cls = load_class(filter_cls_path)
        else:
            from spider_swarm.duplicate_filter.no_filter import NoFilter
            filter_cls = NoFilter

        o = cls(
            crawler=crawler,
            dupe_filter=filter_cls.create_instance(crawler),
            stats=crawler.stats,
            log_level=crawler.settings.get("LOG_LEVEL"),
            priority=crawler.settings.getint("DEPTH_PRIORITY"),
        )
        return o

    def open(self):
        self.request_queue = SpiderPriorityQueue()
        # 输出当前使用的过滤器
        self.logger.debug(f"request filter: {self.dupe_filter}")

    async def next_request(self) -> Optional[Request]:
        request = await self.request_queue.get()
        # if request is not None:
            # print(request.priority, request.callback.__name__)
            # print(request.priority, request.callback)
        return request

    # async def enqueue_request(self, request):
    #     if self.dupe_filter.requested(request):
    #         self.dupe_filter.log_stats(request)
    #         return False
    #     await self.request_queue.put(request)
    #     # 将请求的数量 +1
    #     self.crawler.stats.inc_value("request_Scheduled_count")
    #     return True
    async def enqueue_request(self, request):
        # 重试请求在 Retry 中间件中已置 dont_filter=True，这里会直接跳过指纹过滤，
        # 保证同一 URL 的重试回流不会被首次入队时写入的指纹拦截而丢弃。
        if not request.dont_filter:
            # 过滤器的 requested 可能是同步实现（Memory/Redis/NoFilter），
            # 也可能是 async 实现（AioRedisFilter），需要兼容 await。
            duplicated = self.dupe_filter.requested(request)
            if inspect.isawaitable(duplicated):
                duplicated = await duplicated
            if duplicated:
                self.dupe_filter.log_stats(request)
                return False
        set_request(request, self.priority)
        await self.request_queue.put(request)
        asyncio.create_task(self.crawler.subscriber.notify(request_scheduled, request, self.crawler.spider))
        # # 将请求的数量 +1
        # self.crawler.stats.inc_value("request_Scheduled_count")
        return True

    def idle(self):
        """
        判断当前的请求队列中时候还有数据
        """
        return len(self) == 0

    def __len__(self):
        return self.request_queue.qsize()

    # 其实这个日志并不属于调度器，只是临时写在这个地方
    # async def interval_log(self, interval):
    #     while True:
    #         # 最核心在于统计收集器和日志系统，只要可以获取配置就可以实现
    #         last_item_count = self.crawler.stats.get_value("item_successful_count", default=0)
    #         last_response_count = self.crawler.stats.get_value("response_received_count", default=0)
    #         item_rate = last_item_count - self.item_count
    #         response_rate = last_response_count - self.response_count
    #         self.item_count = last_item_count
    #         self.response_count = last_response_count
    #         self.logger.info(f"Crawler {last_response_count} pages (at {response_rate} pages / {interval}s)"
    #                          f"Got {last_item_count} items (at {item_rate} items / {interval}s)")
    #         await asyncio.sleep(interval)

    async def close(self):
        """关闭调度器并释放去重过滤器持有的资源（文件句柄 / Redis 连接等）。

        过滤器统一实现 async ``closed()``；这里再做一次幂等保护，避免重复关闭。
        """
        close_filter = getattr(self.dupe_filter, "closed", None)
        if isinstance(close_filter, Callable):
            result = close_filter()
            if inspect.isawaitable(result):
                await result
