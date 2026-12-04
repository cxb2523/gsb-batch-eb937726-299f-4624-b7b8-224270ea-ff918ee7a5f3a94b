"""按页断点续采与停止控制（搜索采集 / 评论采集 / 博主主页采集三条链路共用）

核心能力：
1. 每个采集任务维护一份进度状态文件（任务标识、已完成页码、已写入行数、状态），
   与 CSV 保存在同一目录（文件名形如 .progress_<任务类型>_<哈希>.json）。
2. 任务启动时若存在未完成状态，则复用原 CSV、从下一个未完成页继续采集；
   状态已完成 / 损坏 / 页码非法 / CSV 丢失时视为新任务并输出日志提示。
3. 分页循环每成功写入一页：先把数据落盘（flush + fsync），再更新状态文件。
   崩溃后最多重采一页；续采时会把 CSV 中超出已记录行数的“未提交”行截掉，
   保证不重复写入同一页。
4. 停止控制（StopController）在每一页结束后生效：收到停止指令后当前页写完后退出，
   状态保留为 stopped（可续采），不会再写入新页，也不会误标为完成。
"""

import csv
import datetime
import hashlib
import json
import logging
import os
import threading

STATUS_RUNNING = 'running'      # 采集中（含异常中断），可续采
STATUS_STOPPED = 'stopped'      # 用户主动停止，可续采
STATUS_COMPLETED = 'completed'  # 全部页完成，下次同参数运行视为新任务

_VALID_STATUS = (STATUS_RUNNING, STATUS_STOPPED, STATUS_COMPLETED)


class StopController:
    """线程安全的停止信号。GUI 的“停止”按钮 / 关闭窗口时调用 stop()，
    采集线程在每页结束后检查 stopped，干净退出。"""

    def __init__(self):
        self._event = threading.Event()

    def stop(self):
        self._event.set()

    @property
    def stopped(self):
        return self._event.is_set()


def make_task_id(task_type, task_params):
    """根据任务类型 + 采集参数生成稳定的任务标识（同参数 => 同标识）。"""
    canonical = json.dumps(task_params, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.md5(canonical.encode('utf-8')).hexdigest()[:10]
    return '{}:{}'.format(task_type, digest)


def page_key_unit(page_key):
    """页码键格式为 '<单元>#<页码>'（如 '关键词#3'、'笔记id#1'），取单元部分。"""
    return page_key.rsplit('#', 1)[0] if '#' in page_key else page_key


class PagedCollector:
    """分页采集器：负责 CSV 写入、进度状态读写、断点续采与停止判定。

    用法：
        collector = PagedCollector(task_type, task_params, csv_prefix, csv_header, ...)
        result = collector.run_pages(page_keys, fetch_page)

    page_keys: 有序的页码键列表，如 ['kw#1', 'kw#2', ...]
    fetch_page(page_key) -> rows：
        - 返回行列表（可为空列表，表示该页无数据但已翻完）
        - 返回 None 表示该采集单元已没有更多页，跳过本单元剩余页码
    """

    def __init__(self, task_type, task_params, csv_prefix, csv_header,
                 output_dir='.', logger=None, on_message=None, stop_controller=None):
        self.task_type = task_type
        self.task_params = task_params
        self.csv_prefix = csv_prefix
        self.csv_header = list(csv_header)
        self.output_dir = output_dir
        self.logger = logger or logging.getLogger(__name__)
        self.on_message = on_message
        self.stop_controller = stop_controller or StopController()

        self.task_id = make_task_id(task_type, task_params)
        digest = self.task_id.split(':', 1)[1]
        self.state_path = os.path.join(output_dir, '.progress_{}_{}.json'.format(task_type, digest))

        # 运行期状态
        self.csv_path = None
        self.completed_pages = []
        self.exhausted_units = []  # 已翻到最后一页的采集单元（不再重复请求）
        self.rows_written = 0
        self.status = STATUS_RUNNING
        self.resumed = False       # 本次运行是否为续采
        self.fetched_pages = []    # 本次运行实际采集的页

        self._prepare()

    # ------------------------------------------------------------------ 消息

    def _notify(self, text):
        self.logger.info(text)
        if self.on_message:
            try:
                self.on_message(text)
            except Exception as e:
                self.logger.error('[PagedCollector] on_message 回调失败: %s', e)

    # ------------------------------------------------------------------ 状态读写

    def _save_state(self):
        state = {
            'task_id': self.task_id,
            'task_type': self.task_type,
            'csv_file': os.path.basename(self.csv_path),
            'csv_header': self.csv_header,
            'completed_pages': list(self.completed_pages),
            'exhausted_units': list(self.exhausted_units),
            'rows_written': self.rows_written,
            'status': self.status,
            'updated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        tmp_path = self.state_path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, self.state_path)

    def _validate_state(self, state):
        """校验状态文件内容，返回错误描述；合法返回 None。"""
        if not isinstance(state, dict):
            return '状态不是有效的JSON对象'
        if state.get('task_id') != self.task_id:
            return '任务标识不匹配'
        if state.get('status') not in _VALID_STATUS:
            return '状态值非法: {!r}'.format(state.get('status'))
        if not isinstance(state.get('csv_file'), str) or not state['csv_file']:
            return 'CSV文件名非法'
        completed = state.get('completed_pages')
        if not isinstance(completed, list) or any(
                not isinstance(p, str) or not p for p in completed):
            return '页码记录非法: {!r}'.format(completed)
        exhausted = state.get('exhausted_units', [])
        if not isinstance(exhausted, list) or any(
                not isinstance(u, str) or not u for u in exhausted):
            return '翻页终止记录非法: {!r}'.format(exhausted)
        rows_written = state.get('rows_written')
        if not isinstance(rows_written, int) or rows_written < 0:
            return '已写入行数非法: {!r}'.format(rows_written)
        return None

    def _load_state(self):
        """读取并校验状态文件。不可用（不存在/损坏/非法/已完成）时返回 None。"""
        if not os.path.exists(self.state_path):
            return None
        try:
            with open(self.state_path, 'r', encoding='utf-8') as f:
                state = json.load(f)
        except Exception as e:
            self._notify('进度状态文件损坏（{}），视为新任务重新采集'.format(e))
            return None
        err = self._validate_state(state)
        if err:
            self._notify('进度状态文件内容非法（{}），视为新任务重新采集'.format(err))
            return None
        if state['status'] == STATUS_COMPLETED:
            self._notify('检测到同参数任务上次已完成，本次视为新任务重新采集')
            return None
        return state

    # ------------------------------------------------------------------ 初始化（新任务 / 续采）

    def _prepare(self):
        os.makedirs(self.output_dir, exist_ok=True)
        state = self._load_state()
        if state is not None and self._resume(state):
            return
        self._start_new()

    def _start_new(self):
        now = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
        csv_path = os.path.join(self.output_dir, '{}_{}.csv'.format(self.csv_prefix, now))
        seq = 1
        while os.path.exists(csv_path):  # 同一秒内重复新建时避免覆盖旧文件
            csv_path = os.path.join(
                self.output_dir, '{}_{}_{}.csv'.format(self.csv_prefix, now, seq))
            seq += 1
        self.csv_path = csv_path
        self.completed_pages = []
        self.exhausted_units = []
        self.rows_written = 0
        self.status = STATUS_RUNNING
        self.resumed = False
        with open(self.csv_path, 'w', encoding='utf_8_sig', newline='') as f:
            csv.writer(f).writerow(self.csv_header)
        self._save_state()
        self._notify('新采集任务[{}]，结果文件: {}'.format(self.task_id, self.csv_path))

    def _resume(self, state):
        """尝试从状态文件续采。CSV 缺失或内容对不上时回退为新任务。"""
        csv_path = os.path.join(self.output_dir, state['csv_file'])
        if not os.path.exists(csv_path):
            self._notify('上次任务的结果CSV不存在（{}），视为新任务重新采集'.format(state['csv_file']))
            return False
        with open(csv_path, 'r', encoding='utf_8_sig', newline='') as f:
            lines = f.read().splitlines()
        if not lines:
            self._notify('上次任务的结果CSV为空，视为新任务重新采集')
            return False
        header = next(csv.reader([lines[0]]))
        if header != self.csv_header:
            self._notify('上次任务的CSV表头与当前不一致，视为新任务重新采集')
            return False
        data_rows = lines[1:]
        if len(data_rows) < state['rows_written']:
            self._notify('CSV实际行数少于状态记录，状态不可信，视为新任务重新采集')
            return False
        if len(data_rows) > state['rows_written']:
            # 上次在“数据落盘”与“更新状态”之间崩溃：截掉未提交的行，保证不重复写同一页
            dropped = len(data_rows) - state['rows_written']
            with open(csv_path, 'w', encoding='utf_8_sig', newline='') as f:
                f.write('\n'.join(lines[:1 + state['rows_written']]) + '\n')
            self._notify('检测到上次中断前有{}行未提交的数据，已截断以避免重复写入'.format(dropped))
        self.csv_path = csv_path
        self.completed_pages = list(state['completed_pages'])
        self.exhausted_units = list(state.get('exhausted_units', []))
        self.rows_written = state['rows_written']
        self.status = STATUS_RUNNING
        self.resumed = True
        self._save_state()
        self._notify('续采任务[{}]：已完成{}页、已写入{}行，从下一个未完成页继续，结果追加到: {}'.format(
            self.task_id, len(self.completed_pages), self.rows_written, self.csv_path))
        return True

    # ------------------------------------------------------------------ 采集循环

    def should_stop(self):
        return self.stop_controller.stopped

    def is_page_done(self, page_key):
        return page_key in self.completed_pages

    def write_page(self, page_key, rows):
        """写入一页数据：先落盘（flush+fsync），再更新状态文件。"""
        if rows:
            with open(self.csv_path, 'a', encoding='utf_8_sig', newline='') as f:
                writer = csv.writer(f)
                writer.writerows(rows)
                f.flush()
                os.fsync(f.fileno())
            self.rows_written += len(rows)
        self.completed_pages.append(page_key)
        self.fetched_pages.append(page_key)
        self._save_state()

    def finish(self, status):
        self.status = status
        self._save_state()

    def run_pages(self, page_keys, fetch_page):
        """共用分页循环：断点跳过、逐页落盘、停止判定、单元翻页终止。"""
        exhausted_units = set(self.exhausted_units)
        try:
            for key in page_keys:
                if self.should_stop():
                    self.finish(STATUS_STOPPED)
                    self._notify('收到停止指令，采集线程在当前页结束后退出；进度已保存（已完成{}页、{}行），'
                                 '下次同参数运行可继续采集'.format(
                                     len(self.completed_pages), self.rows_written))
                    return self._result()
                if self.is_page_done(key):
                    continue
                unit = page_key_unit(key)
                if unit in exhausted_units:
                    continue
                rows = fetch_page(key)
                if rows is None:  # 该单元没有更多页，记录下来避免续采时重复请求
                    exhausted_units.add(unit)
                    self.exhausted_units = sorted(exhausted_units)
                    self._save_state()
                    continue
                self.write_page(key, rows)
                tag = '补采' if self.resumed else '采集'
                self._notify('{}页[{}]完成，写入{}行（累计{}行）'.format(
                    tag, key, len(rows), self.rows_written))
        except Exception as e:
            # 状态保持 running（可续采），不标记完成
            self.finish(STATUS_RUNNING)
            self._notify('采集异常中断：{}。进度已保存（已完成{}页、{}行），下次同参数运行可续采'.format(
                e, len(self.completed_pages), self.rows_written))
            return self._result(error=str(e))
        self.finish(STATUS_COMPLETED)
        self._notify('全部页采集完成（共{}页、{}行），状态已标记为完成，下次同参数运行将视为新任务'.format(
            len(self.completed_pages), self.rows_written))
        return self._result()

    def _result(self, error=None):
        return {
            'task_id': self.task_id,
            'status': self.status,
            'csv_path': self.csv_path,
            'state_path': self.state_path,
            'completed_pages': list(self.completed_pages),
            'fetched_pages': list(self.fetched_pages),
            'rows_written': self.rows_written,
            'resumed': self.resumed,
            'error': error,
        }
