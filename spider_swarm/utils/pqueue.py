from asyncio import PriorityQueue, QueueEmpty
import asyncio


class SpiderPriorityQueue(PriorityQueue):
    """非阻塞取队列。

    原实现用 `asyncio.wait_for(get(), timeout=0.1)` 防阻塞，代价是「队列空一次就要等 100ms」，
    主循环每轮都先取一次队列，导致吞吐被钉在 ~10 req/s。
    改成 get_nowait()：有数据立刻返回，没数据让出一次事件循环（可选 sleep）避免忙等。
    """

    def __init__(self, maxsize=0, idle_sleep: float = 0.002):
        super().__init__(maxsize=maxsize)
        self.idle_sleep = idle_sleep

    async def get(self):
        try:
            return self.get_nowait()
        except QueueEmpty:
            # 让出控制权，给 worker 协程执行机会；不用 wait_for 是为了不引入固定延迟
            await asyncio.sleep(self.idle_sleep)
            return None
