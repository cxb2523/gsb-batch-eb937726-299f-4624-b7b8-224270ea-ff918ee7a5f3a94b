from typing import Set, Optional, TextIO
import os
from spider_swarm.duplicate_filter import BaseFilter
from spider_swarm.utils.log import get_logger


class MemoryFilter(BaseFilter):
    def __init__(self, crawler):
        self.fingerprints: Set[str] = set()
        debug: bool = crawler.settings.getbool("FILTER_DEBUG")
        logger = get_logger(f"{self}", crawler.settings.get("LOG_LEVEL"))
        super().__init__(logger, crawler.stats, debug)
        self._file: Optional[TextIO] = None
        self._closed = False
        self.set_file(crawler.settings.get("REQUEST_DIR"))

    def __str__(self):
        return "MemoryFilter"

    def add(self, fp):
        self.fingerprints.add(fp)
        if self._file and not self._file.closed:
            # 写入走文本缓冲，closed() 时统一 flush，避免每条指纹一次系统调用。
            self._file.write(fp + "\n")

    def __contains__(self, item):
        return item in self.fingerprints

    def set_file(self, request_dir):
        """可选地把指纹持久化到 ``request_dir/request_fingerprints.txt``。

        以追加模式打开并回读已有指纹，保证重启后去重集合不丢；
        文件句柄在 ``closed()`` 中统一释放。
        """
        if not request_dir:
            return
        file_path = os.path.join(request_dir, "request_fingerprints.txt")
        self._file = open(file_path, "a+", encoding="utf-8")
        self._file.seek(0)
        self.fingerprints.update(fp.strip() for fp in self._file if fp.strip())

    async def closed(self):
        """关闭持久化文件句柄，避免 Windows 上文件被占用 / 句柄泄漏。

        关闭后保留 ``self._file`` 指向已关闭的文件对象（``_file.closed is True``），
        便于外部检查释放状态；``_closed`` 保证重复调用幂等。
        """
        if self._closed:
            return
        self._closed = True
        if self._file is not None and not self._file.closed:
            try:
                self._file.flush()
                os.fsync(self._file.fileno())
            except (OSError, ValueError):
                pass
            self._file.close()
# 使用集合进行过滤，因为不允许重复
# crawler中没必要持有一份过滤器，在哪里实例化，取决于过滤器要在那里用，本质上说，是在调度器上用的
