"""
default config
"""
VERSION = 1.0
CONCURRENCY = 20
ABC = "wwww"

LOG_LEVEL = "INFO"
VERIFY_SSL = True
REQUEST_TIMEOUT = 60
USE_SESSION = True
DOWNLOADER = "spider_swarm.core.downloader.aiohttp_downloader.AioDownloader"
# DOWNLOADER = "spider_swarm.core.downloader.httpx_downloader.HttpxDownloader"


INTERVAL = 0
STATS_DUMP = True

# retry
RETRY_HTTP_CODES = [500, 502, 503, 504, 522, 524, 408, 429]
IGNORE_HTTP_CODES = [403, 404]
# 最大重试次数（首次请求之外的重试次数上限）。
# Retry 中间件同时兼容 RETRY_TIMES 与 MAX_RETRY_TIMES：
# 显式配置 RETRY_TIMES 时优先使用；否则读取这里的 MAX_RETRY_TIMES；都缺失时兜底为 3。
MAX_RETRY_TIMES = 3
# 也可以直接覆盖 RETRY_TIMES，效果等同（优先级更高）：
# RETRY_TIMES = 3

# MIDDLEWARES = [
#     "spider_swarm.middleware.request_ignore.RequestIgnore",
#     "spider_swarm.middleware.response_code.ResponseCodeStats",
#     # "spider_swarm.middleware.request_delay.RequestDelay",
#     # "spider_swarm.middleware.request_random_delay.RequestRandomDelay",
#     # "spider_swarm.middleware.request_random_user_agent.RequestRandomUserAgent",
#     # "spider_swarm.middleware.request_random_cookie.RequestRandomCookie",
# ]

# 下载延迟
# DOWNLOAD_DELAY = 0
#
# RANDOMNESS = True
# RANDOMNESS = False
# RANDOM_RANGE = (0.75, 1.25)

FILTER_DEBUG = True
# FILTER_CLS = "spider_swarm.duplicate_filter.memory_filter.MemoryFilter"
# FILTER_CLS = "spider_swarm.duplicate_filter.redis_filter.RedisFilter"
# FILTER_CLS = "spider_swarm.duplicate_filter.aioredis_filter.AioRedisFilter"

# redis_filter
REDIS_URL = "redis://localhost/0"  # redis://[[username]:[password]]@host:port/db
DECODE_RESPONSES = True
REDIS_KEY = "request_fingerprint"
SAVE_FP = True
# SAVE_FP = False  # redis在去重后将键删掉
REQUEST_DIR = '.'
# 先状态码收集，然后重试，然后过滤掉
MIDDLEWARES = [
    "spider_swarm.middleware.download_delay.DownloadDelay",
    # "spider_swarm.middleware.default_header.DefaultHeader",
    "spider_swarm.middleware.response_filter.ResponseFilter",
    "spider_swarm.middleware.retry.Retry",
    "spider_swarm.middleware.response_code.ResponseCodeStats",
    "spider_swarm.middleware.request_ignore.RequestIgnore",
]

EXTENSIONS = [
    "spider_swarm.extension.log_interval.LogInterval",
    "spider_swarm.extension.log_stats.LogStats",
]
PIPELINES = []

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/87.0.4280.88 Safari/537.36",
}
ALLOWED_CODES = []

# 优先级队列设置
RETRY_PRIORITY = 0
DEPTH_PRIORITY = 1  # 只要设置为1就可以优先请求详情页
