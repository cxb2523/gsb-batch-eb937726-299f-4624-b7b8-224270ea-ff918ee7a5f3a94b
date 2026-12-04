import redis
from spider_swarm.duplicate_filter import BaseFilter
from spider_swarm.utils.log import get_logger


class RedisFilter(BaseFilter):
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
                client=redis.from_url(redis_url, decode_responses=decode_responses),
                debug=crawler.settings.getbool("FILTER_DEBUG"),
                save_fp=crawler.settings.getbool("SAVE_FP"),
                stats=crawler.stats,
                log_level=crawler.settings.get("LOG_LEVEL")
                )
        return o

    def add(self, fp):
        self.redis.sadd(self.redis_key, fp)

    def __str__(self):
        return "RedisFilter"

    def __contains__(self, item):
        return self.redis.sismember(self.redis_key, item)

    async def _close_client(self):
        """释放 redis 客户端持有的连接池，避免连接泄漏。兼容新旧 redis-py 与异步客户端。"""
        client = self.redis
        if client is None:
            return
        # redis-py >= 4.4/5 的同步 Redis.close() 为同步方法；
        # 若传入的是异步客户端，close()/aclose() 返回协程，则 await 它。
        for method_name in ("close", "aclose"):
            close = getattr(client, method_name, None)
            if callable(close):
                try:
                    result = close()
                    if hasattr(result, "__await__"):
                        await result
                except Exception as exc:  # 关闭阶段不应阻断爬虫退出
                    self.logger.warning(f"close redis client ({method_name}) failed: {exc}")
                break
        else:
            pool = getattr(client, "connection_pool", None)
            disconnect = getattr(pool, "disconnect", None)
            if callable(disconnect):
                try:
                    disconnect()
                except Exception as exc:
                    self.logger.warning(f"disconnect redis pool failed: {exc}")
        self.redis = None

    async def closed(self):
        if not self.save_fp and self.redis is not None:
            try:
                self.redis.delete(self.redis_key)
                self.logger.info(f"Redis key {self.redis_key} has been deleted")
            except Exception as exc:
                self.logger.warning(f"delete redis key {self.redis_key} failed: {exc}")
        await self._close_client()













































