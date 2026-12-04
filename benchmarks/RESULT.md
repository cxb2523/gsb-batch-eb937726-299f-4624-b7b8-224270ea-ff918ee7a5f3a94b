| 方案 | 耗时 | 吞吐 | p50 | p95 |
|---|---|---|---|---|
| 串行 aiohttp | 2.06s | **2,429** | 0.4 ms | 0.7 ms |
| 并发 aiohttp (Semaphore=100) | 1.99s | **2,514** | 33.0 ms | 36.3 ms |
| SpiderSwarm 全链路 | 2.77s | **1,806** | — | — |

环境：5000 请求 / 本地 loopback / concurrency=100