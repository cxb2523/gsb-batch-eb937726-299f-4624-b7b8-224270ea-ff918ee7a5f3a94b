from typing import List

from httpx import RemoteProtocolError, ConnectError, ReadTimeout

from spider_swarm.stats_collector import StatsCollector
from spider_swarm.utils.log import get_logger
from asyncio.exceptions import TimeoutError
from aiohttp import ClientConnectionError, ClientTimeout, ClientConnectorError, ClientResponseError
from aiohttp.client_exceptions import ClientPayloadError, ClientConnectorError
from anyio import EndOfStream
from httpcore import ReadError

_retry_exceptions = [
    ClientConnectionError,
    ClientTimeout,
    # ClientConnectorSSLError,
    ClientResponseError,
    RemoteProtocolError,
    ReadError,
    EndOfStream,
    ConnectError,
    TimeoutError,
    ClientPayloadError,
    ReadTimeout,
    ClientConnectorError,
]

# 默认最大重试次数：default_settings 中声明的是 MAX_RETRY_TIMES，
# 这里作为两套配置名都缺失时的兜底值，与默认配置保持一致。
DEFAULT_MAX_RETRY_TIMES = 3


def resolve_max_retry_times(settings) -> int:
    """兼容 RETRY_TIMES 与 MAX_RETRY_TIMES 两个配置名。

    优先级：显式配置的 ``RETRY_TIMES`` > 默认配置中的 ``MAX_RETRY_TIMES`` > 3。
    注意不能直接用 ``settings.getint("RETRY_TIMES")``：key 缺失时 SettingsManager
    的 getint 默认值是 1，会导致未显式覆盖时重试次数恒为 1。
    """
    value = settings.get("RETRY_TIMES")
    if value is None:
        value = settings.get("MAX_RETRY_TIMES", DEFAULT_MAX_RETRY_TIMES)
    return int(value)


class Retry:

    def __init__(self,
                 *,
                 retry_http_codes: List,
                 ignore_http_codes: List,
                 max_retry_times: int,
                 retry_exceptions: List,
                 stats: StatsCollector,
                 retry_priority: int
                 ):
        self.retry_http_codes = retry_http_codes
        self.ignore_http_codes = ignore_http_codes
        self.max_retry_times = max_retry_times
        # self.retry_exceptions = retry_exceptions
        self.retry_exceptions = tuple(retry_exceptions + _retry_exceptions)
        self.stats = stats
        self.retry_priority = retry_priority
        self.logger = get_logger(self.__class__.__name__, "INFO")

    @classmethod
    def create_instance(cls, crawler):
        o = cls(
            retry_http_codes=crawler.settings.getlist("RETRY_HTTP_CODES"),
            ignore_http_codes=crawler.settings.getlist("IGNORE_HTTP_CODES"),
            max_retry_times=resolve_max_retry_times(crawler.settings),
            retry_exceptions=crawler.settings.getlist("RETRY_EXCEPTIONS"),
            stats=crawler.stats,
            retry_priority=crawler.settings.getint("RETRY_PRIORITY", 0)
        )
        return o

    def process_response(self, request, response, spider):
        """在process_response中返回request,请求会重新入队"""
        if request.meta.get("dont_retry", False):
            return response
        if response.status in self.ignore_http_codes:
            return response
        if response.status in self.retry_http_codes:
            reason = f"response code: {response.status}"
            # 因为process_response不允许返回None, 所以如果是None的话，就返回response, 但是有问题的response返回给engine会有问题，所以返回response，所以如果出错，回调函数依然可以执行
            # 但是如果是错误的状态码，是没必要扔到engine中去的，这个问题产生的原因就是重试到最大次数的时候会返回None,对process_exception是没有问题的，因为它本身支持返回None
            # process_response 不支持返回None，所以在后面加了 or response
            # 对于状态码是404的响应，对spider脚本是没有任何作用的，反而会影响回调函数中的逻辑，像这种我们是不能要的
            # 写一个中间件处理，需要紧接着我们当前所写的process_response
            return self._retry(request, reason, spider) or response
        return response

    def process_exception(self, request, exc, spider):
        if (
            isinstance(exc, self.retry_exceptions)
            and not request.meta.get("dont_retry", False)
        ):
            return self._retry(request, type(exc).__name__, spider)

    def _retry(self, request, reason, spider):
        """如果状态码有问题，会重试，第一次进来给默认值0，"""
        # 返回值约定：
        # - 还有重试次数：返回同一个 request（已更新 retry_times / priority / dont_filter），
        #   由 MiddlewareManager 统一回流到调度器，保证整条链路只入队一次；
        # - 重试耗尽：返回 None，process_response 会回退为原始 Response，
        #   由后续中间件（如 ResponseFilter）正常放弃该请求，并计入 retry/give_up_count。
        retry_times = request.meta.get("retry_times", 0)  #因为第一次进来获取不到，给默认值0
        if retry_times < self.max_retry_times:
            retry_times += 1
            self.logger.info(f"{spider} {request} {reason} retrying {retry_times} times...")
            request.meta["retry_times"] = retry_times
            # 重试请求必须绕过指纹去重：该 URL 的指纹在首次入队时已写入过滤器，
            # 若不置位 dont_filter，回流时会被判定为重复请求而丢弃。
            request.dont_filter = True
            # 保留并应用优先级调整（RETRY_PRIORITY，默认 0；可按队列方向配置）。
            request.priority = request.priority + self.retry_priority
            # 标记这是重试回流请求，便于调度器/引擎识别。
            request.meta["is_retry"] = True
            self.stats.inc_value("retry/count")
            return request
        else:
            self.logger.warning(f"{spider} {request} {reason} retrying max {self.max_retry_times} times, give up")
            self.stats.inc_value("retry/give_up_count")
            return None























