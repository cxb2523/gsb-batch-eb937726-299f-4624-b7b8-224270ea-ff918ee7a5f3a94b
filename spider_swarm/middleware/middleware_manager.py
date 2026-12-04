from asyncio import create_task
from typing import List, Dict, Callable, Optional
from types import MethodType

# from scrapy.signals import response_received

from spider_swarm import Request, Response
from spider_swarm.utils.log import get_logger
from spider_swarm.utils.project import load_class
from spider_swarm.exceptions import MiddlewareInitError, InvalidOutput, RequestMethodError, IgnoreRequest, NotConfigured
from pprint import pformat
from collections import defaultdict
from spider_swarm.middleware import BaseMiddleware
from spider_swarm.utils.project import common_call
from spider_swarm.event import ignore_request, response_received


class MiddlewareManager:
    def __init__(self, crawler):
        self.crawler = crawler
        self.logger = get_logger(self.__class__.__name__, crawler.settings.get("LOG_LEVEL"))
        self.middlewares: List = []
        self.methods: Dict[str:List[MethodType]] = defaultdict(list)
        middlewares = self.crawler.settings.getlist("MIDDLEWARES")
        self._add_middleware(middlewares)  # 用来实例化中间件
        self._add_method()  # 把实例化好的中间件方法加进来，排好队，挨个调用
        self.download_method: Callable = crawler.engine.downloader.download
        self._stats = crawler.stats

    async def _process_request(self, request: Request):
        """走完只有三种情况，第一种把返回值返回出去，第二种只对request做预处理，
        第三种报错，也就是说循环走完后request是预处理完的，直接扔过去下载就可以了
        如果返回的是Request或者Response的话，根本走不到下载那一步，因为返回Request的话，会重新入队，返回Response就不需要重新下载了"""
        for method in self.methods["process_request"]:
            # result = method(request, self.crawler.spider)
            result = await common_call(method, request, self.crawler.spider)  # 兼容异步
            if result is None:
                continue
            if isinstance(request, (Request, Response)):
                return result
            raise InvalidOutput(
                f"{method.__qualname__} must return None, Request or Response, got {type(result).__name__}.")
        return await self.download_method(request)

    async def _process_response(self, request: Request, response: Response):
        """只能返回request和response, 因为下载成功不能返回None"""
        for method in reversed(self.methods["process_response"]):
            try:
                response = await common_call(method, request, response, self.crawler.spider)
            except IgnoreRequest as exc:
                create_task(self.crawler.subscriber.notify(ignore_request, exc, request, self.crawler.spider))
                return None
            else:
                if isinstance(response, Request):
                    return response
                if isinstance(response, Response):
                    continue
                raise InvalidOutput(
                    f"{method.__qualname__} must return Request or Response, got {type(response).__name__}.")
        return response

    async def _process_exception(self, request: Request, exc: Exception):
        for method in reversed(self.methods["process_exception"]):
            response = await common_call(method, request, exc, self.crawler.spider)
            if response is None:  # 如果返回None, 异常继续向上抛
                continue
            if isinstance(response, (Request, Response)):
                return response
            raise InvalidOutput(
                f"{method.__qualname__} must return None, Request or Response, got {type(response).__name__}.")
        else:
            raise exc

    async def download(self, request: Request) -> Optional[Response]:
        """called in the downloader"""
        try:
            result = await self._process_request(request)
        except KeyError:
            #在下载器的时候有预留东西，self.request_method如果传的不是get或post会抛出keyerror
            raise RequestMethodError(f"{request.method.lower()} is not allowed")
        except IgnoreRequest as exc:
            create_task(self.crawler.subscriber.notify(ignore_request, exc, request, self.crawler.spider))
            # self.logger.info(f"{request} ignored.")
            # self._stats.inc_value("request_ignore_count")
            # reason = exc.msg
            # if reason:
            #     self._stats.inc_value(f"request_ignore_reason/{reason}")
            result = await self._process_exception(request, exc)
        except Exception as exc:
            self._stats.inc_value(f"download_error/{exc.__class__.__name__}")
            result = await self._process_exception(request, exc)
        else:
            # 只有真正下载得到 Response 时才派发 response_received；
            # process_request 短路返回 Request 时它不是一个响应。
            if isinstance(result, Response):
                # 临时性代码
                create_task(self.crawler.subscriber.notify(response_received, result, self.crawler.spider))
                # self.crawler.stats.inc_value("response_received_count")

        # process_request / process_exception 阶段若短路返回了 Response，
        # 仍需走完 process_response 链（重试等逻辑都在该链上）。
        if isinstance(result, Response):
            result = await self._process_response(request, result)

        # 中间件链任意阶段返回 Request（典型：Retry 回流的重试请求）时，
        # 统一在这里把“中间件返回的那个 Request”回流给调度器，并且只入队一次：
        #  - 不能入队最初传入的 request：中间件可能返回一个改写后的新 Request；
        #  - _process_* 链在第一个 Request 返回时即停止，不会有多个阶段各自入队；
        #  - 返回 None 给 Downloader/Engine，调用方不会再触发回调或二次入队。
        if isinstance(result, Request):
            await self.crawler.engine.enqueue_request(result)
            return None
        return result

    def _add_method(self):
        for middleware in self.middlewares:
            if hasattr(middleware, "process_request"):
                if self._validate_method("process_request", middleware):
                    self.methods["process_request"].append(middleware.process_request)
            if hasattr(middleware, "process_response"):
                if self._validate_method("process_response", middleware):
                    self.methods["process_response"].append(middleware.process_response)
            if hasattr(middleware, "process_exception"):
                if self._validate_method("process_exception", middleware):
                    self.methods["process_exception"].append(middleware.process_exception)

    def _add_middleware(self, middlewares):
        enable_middlewares = [m for m in middlewares if self._validate_middleware(m)]
        if enable_middlewares:
            self.logger.debug(f"enable middlewares:\n {pformat(enable_middlewares)}")

    def _validate_middleware(self, middleware):
        middleware_cls = load_class(middleware)
        if not hasattr(middleware_cls, "create_instance"):
            raise MiddlewareInitError(
                f"Middleware Init failed,must inherit from `BaseMiddleware` or must have `create_instance` method.")
        try:
            instance = middleware_cls.create_instance(self.crawler)
            self.middlewares.append(instance)
            return True
        except NotConfigured:
            return False

    @classmethod
    def create_instance(cls, *args, **kwargs):
        return cls(*args, **kwargs)

    @staticmethod
    def _validate_method(method_name, middleware) -> bool:
        method = getattr(type(middleware), method_name)
        base_method = getattr(BaseMiddleware, method_name)
        return False if method == base_method else True
        # if method == base_method:
        #     return False
        # else:
        #     return True
