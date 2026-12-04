from spider_swarm.utils.log import get_logger
from spider_swarm.exceptions import IgnoreRequest
from spider_swarm.event import ignore_request

class RequestIgnore:
    def __init__(self, stats, log_level):
        self.logger = get_logger(self.__class__.__name__, log_level)
        self.stats = stats

    @classmethod
    def create_instance(cls, crawler):
        o = cls(
            stats=crawler.stats,
            log_level=crawler.settings.get("LOG_LEVEL")
        )
        crawler.subscriber.subscribe(o.request_ignore, event=ignore_request)
        return o

    async def request_ignore(self, exc, request, _spider):
        self.logger.info(f"{request} ignored.")
        self.stats.inc_value("request_ignore_count")
        reason = getattr(exc, "msg", None) or str(exc)
        if reason:
            self.stats.inc_value(f"request_ignore_reason/{reason}")

    def process_exception(self, request, exc, spider):
        # IgnoreRequest 已在 MiddlewareManager.download 的 except 分支中
        # 通过 ignore_request 事件完成统计与日志；这里返回 None 让异常链
        # 继续传递（Retry 等中间件只处理可重试异常，不会拦截 IgnoreRequest），
        # 最终由 MiddlewareManager 重新抛出并结束该请求。
        return None



































