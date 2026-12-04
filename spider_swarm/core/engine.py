import asyncio
from inspect import iscoroutine

from typing import Optional, Generator, Callable, Final, Set

from loguru import logger

from spider_swarm.core.scheduler import Scheduler
from spider_swarm.spider import Spider
from spider_swarm.utils.spider import transform
from spider_swarm.exceptions import OutputError
from spider_swarm.http.request import Request
from spider_swarm.task_manager import TaskManager
from spider_swarm.core.processor import Processor
from spider_swarm.items.items import Item
from spider_swarm.utils.log import get_logger
from spider_swarm.utils.project import load_class
from spider_swarm.core.downloader import DownloaderBase
from spider_swarm.event import spider_opened, spider_error


class Engine:
    def __init__(self, crawler):
        self.crawler = crawler
        self.settings = crawler.settings

        # 初始化日志对象,就使用默认的日志级别INFO
        self.logger = get_logger(self.__class__.__name__)
        # 写类型注解 self.downloader: Downloader = Downloader()
        self.downloader: Optional[DownloaderBase] = None
        # 我们使用yield的方式得到生成器，兼容于urls和url
        self.start_requests: Optional[Generator] = None
        # 初始化调度器
        self.scheduler: Optional[Scheduler] = None
        # 初始化数据处理器
        self.processor: Optional[Processor] = None
        # 初始化spider
        self.spider: Optional[Spider] = None
        # 控制爬虫进行的开关
        self.running = False
        # 初始化task管理器
        logger.info(f'当前的并发数是：{self.settings.getint("CONCURRENCY")}')
        self.task_manager: TaskManager = TaskManager(self.settings.getint("CONCURRENCY"))
        # 程序是不是正常的
        self.normal = True

    def _get_downloader_cls(self):
        downloader_cls = load_class(self.settings.get("DOWNLOADER"))
        # 暴漏下载器给用户可自行定义，这样的话，用户未必遵守规定
        # 为了代码的规范，我们使得下载器必须要继承自DownloaderBase
        if not issubclass(downloader_cls, DownloaderBase):
            raise TypeError(f"The downloader class ({self.settings.get('DOWNLOADER')})"
                            f"does not fully implemented required interface")
        return downloader_cls

    def engine_start(self):
        self.running = True
        self.logger.debug(f"spider_swarm(version:{self.settings.get('VERSION')}) started. "
                          f"spider_swarm started.(project name:{self.settings.get('PROJECT_NAME')})")

    async def start_spider(self, spider):
        # 打开开关
        self.running = True
        self.logger.debug(f"spider_swarm started.(project name:{self.settings.get('PROJECT_NAME')})")

        # 得到spider
        self.spider = spider

        # 初始化调度器和下载器、数据处理器
        # self.scheduler = Scheduler(self.crawler)
        self.scheduler = Scheduler.create_instance(self.crawler)
        self.processor = Processor(self.crawler)
        if hasattr(self.scheduler, "open"):
            self.scheduler.open()
        downloader_cls = self._get_downloader_cls()
        self.downloader = downloader_cls.create_instance(self.crawler)
        if hasattr(self.downloader, "open"):
            self.downloader.open()
        self.processor = Processor(self.crawler)
        if hasattr(self.processor, "open"):
            self.processor.open()
        # 使用iter将任何变成类型变成generator、防止人为复写(不用yield,使用return)的时候构造的数据不是generator
        self.start_requests = iter(spider.start_request())
        await self._open_spider()

    async def _open_spider(self):
        # 创建爬虫开启的notify, 会从订阅系统中遍历，创建task
        asyncio.create_task(self.crawler.subscriber.notify(spider_opened))
        crawling = asyncio.create_task(self.crawl())
        # 这个地方可以做其他事情
        # asyncio.create_task(self.scheduler.interval_log(self.settings.getint("INTERVAL")))
        await crawling

    async def crawl(self):
        """主逻辑"""
        try:
            while self.running:
                # 初始请求优先入队：原实现先取队列再取 start_requests，每次都被空队列的
                # 超时挡住，300 个种子 URL 就要多花 30s。
                if self.start_requests is not None:
                    try:
                        start_request = next(self.start_requests)
                    except StopIteration:
                        self.start_requests = None
                    except Exception as exc:
                        self.start_requests = None
                        self.logger.error(f"Error during start_requests:{exc}")
                    else:
                        await self.enqueue_request(start_request)
                        continue

                if (request := await self._get_next_request()) is not None:
                    await self._crawl(request)
                elif await self._exit():
                    self.running = False
        finally:
            # 无论正常结束还是主循环异常退出，都必须关闭调度器（释放去重过滤器
            # 文件句柄/Redis 连接）与下载器（关闭 aiohttp session）。
            await self.close_spider()

    async def enqueue_request(self, request):
        await self._scheduler_request(request)

    async def _scheduler_request(self, request):
        # 为什么不在上面直接写await self.scheduler.enqueue_request(request)
        # 因为我们需要进行去重操作，而不是直接进行入队操作
        #  去重
        if await self.scheduler.enqueue_request(request):
            if self.crawler.subscriber is not None:
                pass
                # asyncio.create_task(self.crawler.subscriber.notify(request_schedules, request, self.crawler.spider))

    async def _get_next_request(self):
        return await self.scheduler.next_request()

    async def _crawl(self, request):
        # 因为在task这个地方完成了两件事，下载和处理输出，所以当任务完成的时候，下载也一定完成了
        async def crawl_task():
            try:
                outputs = await self._fetch(request)
                # todo 处理output
                if outputs:
                    await self._handle_spider_output(outputs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 单个请求的失败不能让后台任务带着未检索异常静默死亡，
                # 否则该请求对应的重试/回流可能中断，且会刷 "Task exception was never retrieved"。
                # spider_error 事件已在 _handle_spider_output 的输出异常边界派发，
                # 这里只做记录与统计，避免重复通知。
                self.logger.exception(f"crawl task failed for {request}: {exc!r}")
                self.stats.inc_value(f"crawl_error/{type(exc).__name__}")

        await self.task_manager.semaphore.acquire()
        self.task_manager.create_task(crawl_task())

    async def _fetch(self, request):
        async def _success(_response):
            callback: Callable = request.callback or self.spider.parse
            # 得到的数据类型可能是异步生成器，同步生成器，无类型数据，需要兼容
            # 当callback(_response)是None,直接跳出，默认直接返回None(就是无数据类型)
            if _outputs := callback(_response):
                # 是协程类型，等待执行即可
                if iscoroutine(_outputs):
                    await _outputs
                else:
                    # 是生成器类型，就都转化成异步生成器
                    return transform(_outputs, _response)

        _response = await self.downloader.fetch(request)
        if _response is None:
            return None
        # 能够得到结果调用到callback，说明上面的downloader下载成功了，但是实际网络请求中并不一定能成功
        # 这个地方暂时只处理成功的代码
        outputs = await _success(_response)
        return outputs

    async def _handle_spider_output(self, outputs):
        """
        在这个地方对输出的结果进行判断，数据走管道，请求重新回到spider
        """
        async for spider_output in outputs:
            if isinstance(spider_output, (Request, Item)):
                await self.processor.enqueue(spider_output)
            elif isinstance(spider_output, Exception):
                # 在这里调用处理函数是没问题的，但是如果说开发者没有写spider_error
                # 因为没有抛出异常，在内部把异常消化掉了
                asyncio.create_task(self.crawler.subscriber.notify(spider_error, spider_output, self.spider))
                raise spider_output
            else:
                raise OutputError(f"{type(self.spider)} must return Request or Item")

    async def _exit(self):
        """
        其实在这个地方有一点错误就是我们先判断调度器和下载器，为空直接返回结束，但是任务可能还在运行
        三者应该是共同决定是否结束的条件
        """
        # 调度器是否空闲
        # 任务列表中是否为空(下载器是否空闲,包含关系)
        # 数据处理队列为空
        # 保留下载器判断的原因是：必须要明确下载器状态，不能只从代码包含性的角度考量
        if self.scheduler.idle() and self.downloader.idle() and self.task_manager.all_done() and self.processor.idle():
            return True
        return False

    async def close_spider(self):
        # 为了处理异常关闭下，请求中途断开，然后报错的问题，我们可以等所有的请求请求完毕，在关闭下载器
        # return_exceptions=True：个别任务抛错不影响后续资源释放。
        if self.task_manager.current_task:
            await asyncio.gather(*self.task_manager.current_task, return_exceptions=True)
        # 各组件的关闭相互独立：调度器释放去重过滤器资源（文件句柄/Redis 连接）、
        # 下载器关闭 aiohttp session 等，任一步失败都不能跳过其余清理。
        for name, close_coro in (
            ("scheduler", self.scheduler.close() if self.scheduler is not None else None),
            ("downloader", self.downloader.close() if self.downloader is not None else None),
        ):
            if close_coro is None:
                continue
            try:
                await close_coro
            except Exception as exc:
                self.logger.exception(f"error while closing {name}: {exc!r}")
        if self.normal:
            await self.crawler.close()
