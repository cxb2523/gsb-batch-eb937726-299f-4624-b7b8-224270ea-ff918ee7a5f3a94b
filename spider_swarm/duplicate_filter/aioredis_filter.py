import aioredis

from spider_swarm import Request
from spider_swarm.duplicate_filter import BaseFilter
from spider_swarm.utils.log import get_logger
from spider_swarm.utils.request import request_fingerprint


class AioRedisFilter(BaseFilter):
    def __init__(self, redis_key, client, debug, stats, log_level, save_fp):
        logger = get_logger(f"{self}", log_level)
        super().__init__(logger, stats, debug)  # 重载父类方法
        self.redis_key = redis_key
        self.redis = client
        self.save_fp = save_fp


    @classmethod
    def create_instance(cls, crawler):
        redis_url = crawler.settings.get("REDIS_URL")
        decode_responses = crawler.settings.getbool("DECODE_RESPONSES")
        o = cls(redis_key=f"{crawler.settings.get('PROJECT_NAME')}:{crawler.settings.get('REDIS_KEY')}",
                client=aioredis.from_url(redis_url, decode_responses=decode_responses),
                debug=crawler.settings.getbool("FILTER_DEBUG"),
                save_fp=crawler.settings.getbool("SAVE_FP"),
                stats=crawler.stats,
                log_level=crawler.settings.get("LOG_LEVEL")
                )
        return o

    async def requested(self, request: Request) -> bool:
        fp = request_fingerprint(request)
        # 必须先 await sismember 拿到布尔结果；原写法
        # `await fp in self.redis.sismember(...)` 因运算优先级会报错/恒真。
        exists = await self.redis.sismember(self.redis_key, fp)
        if exists:
            return True
        await self.add(fp)
        return False

    async def add(self, fp):
        await self.redis.sadd(self.redis_key, fp)

    def __str__(self):
        return "AioRedisFilter"

    def __contains__(self, item):
        # 异步过滤器不支持同步 `in`；调度器统一走 await requested()。
        return False

    async def _close_client(self):
        """释放 aioredis 客户端与连接池，避免 Redis 连接泄漏。"""
        client = self.redis
        if client is None:
            return
        for method_name in ("aclose", "close"):
            close = getattr(client, method_name, None)
            if callable(close):
                try:
                    result = close()
                    if hasattr(result, "__await__"):
                        await result
                except Exception as exc:
                    self.logger.warning(f"close aioredis client ({method_name}) failed: {exc}")
                break
        self.redis = None

    async def closed(self):
        if not self.save_fp and self.redis is not None:
            try:
                await self.redis.delete(self.redis_key)
            except Exception as exc:
                self.logger.warning(f"delete redis key {self.redis_key} failed: {exc}")
        await self._close_client()













































