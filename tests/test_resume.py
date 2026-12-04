# -*- coding: utf-8 -*-
"""按页断点续采 + 干净停止的验收测试

使用本地伪造的分页数据源驱动三条采集链路（搜索 / 评论 / 博主主页），
不依赖真实平台接口。覆盖：
1. 中途停止后重启只补未完成页，且 CSV 无重复行
2. 状态文件损坏 / 页码非法时视为新任务并给出日志提示（不崩溃）
3. 全部完成后状态标记为完成，下次同参数运行视为新任务
4. 崩溃发生在“数据落盘”与“更新状态”之间时，续采截断未提交行，不重复写页
5. 停止后不再写入新页，状态不会被误标为完成
"""

import csv
import json
import logging
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from collect_progress import PagedCollector, StopController, make_task_id  # noqa: E402
from xhs_search_comment_tool import XhsSearchSpider  # noqa: E402
from xhs_user_post_tool import XhsUserPosted  # noqa: E402


class FakeMsgList:
    """tk Text 组件的替身"""

    def delete(self, *a):
        pass

    def insert(self, *a):
        pass

    def see(self, *a):
        pass

    def bell(self):
        pass


def make_logger(name, log_file):
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
    fh = logging.FileHandler(log_file, encoding='utf-8')
    logger.addHandler(fh)
    return logger


def make_search_spider(output_dir, stop_controller, logger, keywords, max_num_note):
    sp = XhsSearchSpider.__new__(XhsSearchSpider)
    sp.txt_msglist = FakeMsgList()
    sp.logger = logger
    sp.describe = []
    sp.search_keyword_list = keywords
    sp.note_type = 'all'
    sp.sort_type = 'general'
    sp.note_time = '不限'
    sp.max_num_note = max_num_note
    # 评论链路所需参数
    sp.max_page_cmt = 3
    sp.max_count = 100
    sp.level2 = 0
    sp.cmt_tag = 0
    sp.kw_cmt_list = []
    sp.start_date = ''
    sp.end_date = ''
    sp.stop_controller = stop_controller
    sp.output_dir = output_dir
    return sp


def make_user_post_spider(output_dir, stop_controller, logger, user_links, top_num):
    sp = XhsUserPosted.__new__(XhsUserPosted)
    sp.txt_msglist = FakeMsgList()
    sp.logger = logger
    sp.describe = []
    sp.user_link_list = user_links
    sp.top_num = top_num
    sp.pic_tag = 0
    sp.detail_tag = 0
    sp.stop_controller = stop_controller
    sp.output_dir = output_dir
    return sp


class FakePagedSource:
    """本地伪造的分页数据源：data 为 {unit: {page_no: rows}}，
    未定义的页返回 None（没有更多页）。可设置在采集到某页时触发停止。"""

    def __init__(self, data, stop_controller=None, stop_at_key=None):
        self.data = data
        self.stop_controller = stop_controller
        self.stop_at_key = stop_at_key
        self.calls = []

    def fetch(self, page_key):
        self.calls.append(page_key)
        if self.stop_controller is not None and page_key == self.stop_at_key:
            self.stop_controller.stop()  # 模拟用户在本页采集期间点击停止
        unit, page_no = page_key.rsplit('#', 1)
        return self.data.get(unit, {}).get(int(page_no))


def read_csv_rows(csv_path):
    with open(csv_path, 'r', encoding='utf_8_sig', newline='') as f:
        return list(csv.reader(f))


class ResumeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = self.tmp.name
        self.logger = make_logger('test_' + self.id(), os.path.join(self.out, 'test.log'))

    def tearDown(self):
        # Windows 下需先关闭日志句柄，否则临时目录无法删除
        for h in list(self.logger.handlers):
            h.close()
            self.logger.removeHandler(h)

    def state_files(self):
        return [f for f in os.listdir(self.out) if f.startswith('.progress_')]

    def csv_files(self):
        return [f for f in os.listdir(self.out) if f.endswith('.csv')]

    def load_state(self):
        files = self.state_files()
        self.assertEqual(len(files), 1, '应只有一份状态文件')
        with open(os.path.join(self.out, files[0]), encoding='utf-8') as f:
            return json.load(f)


class TestSearchResume(ResumeTestBase):
    """链路一：搜索采集"""

    def test_stop_then_resume_only_fetches_missing_pages(self):
        source1 = FakePagedSource(
            {'kw1': {p: [['kw1', '标题{}_{}'.format(p, i), 'link'] for i in range(2)]
                     for p in (1, 2, 3)}},
            stop_controller=None)
        stop1 = StopController()
        source1.stop_controller = stop1
        source1.stop_at_key = 'kw1#2'  # 采到第2页时用户点击停止

        sp1 = make_search_spider(self.out, stop1, self.logger, ['kw1'], 60)
        sp1.fetch_search_page = lambda kw, p: source1.fetch('{}#{}'.format(kw, p))
        r1 = sp1.get_xhs_search()

        self.assertEqual(r1['status'], 'stopped', '停止后状态应为stopped而非completed')
        self.assertEqual(source1.calls, ['kw1#1', 'kw1#2'], '停止后不得再请求新页')
        rows1 = read_csv_rows(r1['csv_path'])
        self.assertEqual(len(rows1), 1 + 4, '停止时只应写入前2页数据')
        state = self.load_state()
        self.assertEqual(state['status'], 'stopped')
        self.assertEqual(state['completed_pages'], ['kw1#1', 'kw1#2'])
        self.assertEqual(state['rows_written'], 4)

        # 重启（同参数、新停止控制器）：只补第3页
        stop2 = StopController()
        source2 = FakePagedSource(source1.data)
        sp2 = make_search_spider(self.out, stop2, self.logger, ['kw1'], 60)
        sp2.fetch_search_page = lambda kw, p: source2.fetch('{}#{}'.format(kw, p))
        r2 = sp2.get_xhs_search()

        self.assertEqual(r2['status'], 'completed')
        self.assertTrue(r2['resumed'])
        self.assertEqual(r2['csv_path'], r1['csv_path'], '续采应复用原CSV而不是重开文件')
        self.assertEqual(source2.calls, ['kw1#3'], '重启只应补采未完成页')
        rows2 = read_csv_rows(r2['csv_path'])
        self.assertEqual(len(rows2), 1 + 6)
        bodies = [tuple(r) for r in rows2[1:]]
        self.assertEqual(len(bodies), len(set(bodies)), 'CSV不得有重复行')
        self.assertEqual(self.load_state()['status'], 'completed')
        self.assertTrue(any('补采' in m for m in sp2.describe), '日志应能区分补采页')
        # 状态文件与CSV同目录
        self.assertEqual(os.path.dirname(r2['state_path']), os.path.dirname(r2['csv_path']))

    def test_completed_task_reruns_as_new(self):
        stop = StopController()
        source = FakePagedSource({'kw1': {1: [['a']], 2: [['b']]}})
        sp = make_search_spider(self.out, stop, self.logger, ['kw1'], 40)
        sp.fetch_search_page = lambda kw, p: source.fetch('{}#{}'.format(kw, p))
        r1 = sp.get_xhs_search()
        self.assertEqual(r1['status'], 'completed')

        source2 = FakePagedSource(source.data)
        sp2 = make_search_spider(self.out, StopController(), self.logger, ['kw1'], 40)
        sp2.fetch_search_page = lambda kw, p: source2.fetch('{}#{}'.format(kw, p))
        r2 = sp2.get_xhs_search()
        self.assertFalse(r2['resumed'], '已完成的任务再次运行应视为新任务')
        self.assertEqual(source2.calls, ['kw1#1', 'kw1#2'], '新任务应从头采集')
        self.assertNotEqual(r2['csv_path'], r1['csv_path'], '新任务应生成新CSV')
        self.assertEqual(len(self.csv_files()), 2)

    def test_corrupt_state_treated_as_new_task(self):
        stop = StopController()
        source = FakePagedSource({'kw1': {1: [['a']], 2: [['b']]}},
                                 stop_controller=stop, stop_at_key='kw1#1')
        sp = make_search_spider(self.out, stop, self.logger, ['kw1'], 40)
        sp.fetch_search_page = lambda kw, p: source.fetch('{}#{}'.format(kw, p))
        r1 = sp.get_xhs_search()
        self.assertEqual(r1['status'], 'stopped')

        # 损坏状态文件
        with open(r1['state_path'], 'w', encoding='utf-8') as f:
            f.write('{not valid json!!!')

        source2 = FakePagedSource(source.data)
        sp2 = make_search_spider(self.out, StopController(), self.logger, ['kw1'], 40)
        sp2.fetch_search_page = lambda kw, p: source2.fetch('{}#{}'.format(kw, p))
        r2 = sp2.get_xhs_search()  # 不应崩溃
        self.assertFalse(r2['resumed'])
        self.assertEqual(source2.calls, ['kw1#1', 'kw1#2'], '状态损坏应视为新任务从头采集')
        self.assertTrue(any('损坏' in m and '新任务' in m for m in sp2.describe),
                        '状态损坏应给出日志提示')

    def test_invalid_pages_in_state_treated_as_new_task(self):
        stop = StopController()
        source = FakePagedSource({'kw1': {1: [['a']], 2: [['b']]}},
                                 stop_controller=stop, stop_at_key='kw1#1')
        sp = make_search_spider(self.out, stop, self.logger, ['kw1'], 40)
        sp.fetch_search_page = lambda kw, p: source.fetch('{}#{}'.format(kw, p))
        r1 = sp.get_xhs_search()

        # 页码非法的状态
        with open(r1['state_path'], encoding='utf-8') as f:
            state = json.load(f)
        state['completed_pages'] = ['', 123, None]
        with open(r1['state_path'], 'w', encoding='utf-8') as f:
            json.dump(state, f)

        source2 = FakePagedSource(source.data)
        sp2 = make_search_spider(self.out, StopController(), self.logger, ['kw1'], 40)
        sp2.fetch_search_page = lambda kw, p: source2.fetch('{}#{}'.format(kw, p))
        r2 = sp2.get_xhs_search()
        self.assertFalse(r2['resumed'])
        self.assertEqual(source2.calls, ['kw1#1', 'kw1#2'])
        self.assertTrue(any('非法' in m and '新任务' in m for m in sp2.describe))

    def test_crash_between_write_and_state_no_duplicate(self):
        """模拟崩溃点：页数据已落盘但状态未更新 -> 续采截断未提交行，不重复写页"""
        stop = StopController()
        source = FakePagedSource({'kw1': {1: [['a1'], ['a2']], 2: [['b1'], ['b2']]}},
                                 stop_controller=stop, stop_at_key='kw1#1')
        sp = make_search_spider(self.out, stop, self.logger, ['kw1'], 40)
        sp.fetch_search_page = lambda kw, p: source.fetch('{}#{}'.format(kw, p))
        r1 = sp.get_xhs_search()
        self.assertEqual(r1['status'], 'stopped')

        # 模拟崩溃前已写入CSV但状态未记录的“未提交”行
        with open(r1['csv_path'], 'a', encoding='utf_8_sig', newline='') as f:
            csv.writer(f).writerows([['b1'], ['b2']])

        source2 = FakePagedSource(source.data)
        sp2 = make_search_spider(self.out, StopController(), self.logger, ['kw1'], 40)
        sp2.fetch_search_page = lambda kw, p: source2.fetch('{}#{}'.format(kw, p))
        r2 = sp2.get_xhs_search()
        self.assertTrue(r2['resumed'])
        self.assertEqual(source2.calls, ['kw1#2'], '第2页需重采（崩溃最多重采一页）')
        rows = read_csv_rows(r2['csv_path'])
        bodies = [tuple(r) for r in rows[1:]]
        self.assertEqual(len(bodies), len(set(bodies)), '未提交行应被截断，不得重复')
        self.assertEqual(len(rows), 1 + 4)
        self.assertTrue(any('截断' in m for m in sp2.describe))


class TestCommentResume(ResumeTestBase):
    """链路二：评论采集"""

    def test_stop_then_resume_and_unit_exhaustion(self):
        data = {
            'n1': {1: [['n1', '评论1']]},           # n1 只有1页，第2页起返回None
            'n2': {1: [['n2', '评论1']], 2: [['n2', '评论2']], 3: [['n2', '评论3']]},
        }
        stop1 = StopController()
        source1 = FakePagedSource(data, stop_controller=stop1, stop_at_key='n2#1')
        sp1 = make_search_spider(self.out, stop1, self.logger, [], 20)
        sp1.fetch_comment_page = lambda nid, p: source1.fetch('{}#{}'.format(nid, p))
        r1 = sp1.get_xhs_comment(['n1', 'n2'])

        # n1#2 返回 None => n1 单元翻页终止，不应再请求 n1#3
        self.assertEqual(source1.calls, ['n1#1', 'n1#2', 'n2#1'])
        self.assertEqual(r1['status'], 'stopped')
        self.assertEqual(len(read_csv_rows(r1['csv_path'])), 1 + 2)

        source2 = FakePagedSource(data)
        sp2 = make_search_spider(self.out, StopController(), self.logger, [], 20)
        sp2.fetch_comment_page = lambda nid, p: source2.fetch('{}#{}'.format(nid, p))
        r2 = sp2.get_xhs_comment(['n1', 'n2'])

        self.assertEqual(r2['status'], 'completed')
        self.assertEqual(source2.calls, ['n2#2', 'n2#3'], '只应补采n2的剩余页')
        rows = read_csv_rows(r2['csv_path'])
        bodies = [tuple(r) for r in rows[1:]]
        self.assertEqual(len(bodies), len(set(bodies)))
        self.assertEqual(len(rows), 1 + 4)


class TestUserPostResume(ResumeTestBase):
    """链路三：博主主页采集"""

    def test_stop_then_resume(self):
        data = {
            'u1': {1: [['u1笔记1']]},
            'u2': {1: [['u2笔记1']], 2: [['u2笔记2']]},
        }
        stop1 = StopController()
        source1 = FakePagedSource(data, stop_controller=stop1, stop_at_key='u2#1')
        sp1 = make_user_post_spider(self.out, stop1, self.logger, ['u1', 'u2'], 20)
        sp1.fetch_user_post_page = lambda link, p: source1.fetch('{}#{}'.format(link, p))
        r1 = sp1.get_user_posted()

        self.assertEqual(r1['status'], 'stopped')
        self.assertIn('u1#1', source1.calls)
        self.assertEqual(source1.calls[-1], 'u2#1', '停止后不得再请求新页')
        self.assertEqual(len(read_csv_rows(r1['csv_path'])), 1 + 2)

        source2 = FakePagedSource(data)
        sp2 = make_user_post_spider(self.out, StopController(), self.logger, ['u1', 'u2'], 20)
        sp2.fetch_user_post_page = lambda link, p: source2.fetch('{}#{}'.format(link, p))
        r2 = sp2.get_user_posted()

        self.assertEqual(r2['status'], 'completed')
        self.assertEqual(r2['csv_path'], r1['csv_path'])
        self.assertEqual(source2.calls, ['u2#2'], '只应补采u2的剩余页')
        rows = read_csv_rows(r2['csv_path'])
        bodies = [tuple(r) for r in rows[1:]]
        self.assertEqual(len(bodies), len(set(bodies)))
        self.assertEqual(len(rows), 1 + 3)
        self.assertTrue(any('补采' in m for m in sp2.describe))


class TestSharedCollector(ResumeTestBase):
    """共享模块本身的边界行为"""

    def test_state_file_next_to_csv(self):
        c = PagedCollector('search', {'k': 1}, '小红书搜索', ['h1'],
                           output_dir=self.out, logger=self.logger)
        self.assertEqual(os.path.dirname(c.state_path), self.out)
        self.assertEqual(os.path.dirname(c.csv_path), self.out)

    def test_missing_csv_falls_back_to_new_task(self):
        stop = StopController()
        c1 = PagedCollector('search', {'k': 1}, '小红书搜索', ['h1'],
                            output_dir=self.out, logger=self.logger,
                            stop_controller=stop)
        c1.run_pages(['u#1'], lambda k: stop.stop() or [['x']])
        os.remove(c1.csv_path)  # 用户删了CSV
        c2 = PagedCollector('search', {'k': 1}, '小红书搜索', ['h1'],
                            output_dir=self.out, logger=self.logger)
        self.assertFalse(c2.resumed, 'CSV丢失应回退为新任务')

    def test_task_id_stable_for_same_params(self):
        a = make_task_id('search', {'kw': ['a', 'b'], 'n': 5})
        b = make_task_id('search', {'n': 5, 'kw': ['a', 'b']})
        c = make_task_id('search', {'kw': ['a'], 'n': 5})
        self.assertEqual(a, b, '同参数应生成相同任务标识')
        self.assertNotEqual(a, c, '不同参数应生成不同任务标识')


if __name__ == '__main__':
    unittest.main(verbosity=2)
