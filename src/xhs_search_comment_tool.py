import random
import time
import json
import csv
import math
import os
import datetime
import re
import sys
import tkinter as tk
from tkinter import ttk
from tkinter import messagebox
import urllib.parse
import threading

from collect_progress import PagedCollector, StopController


class XhsSearchSpider:
    """小红书搜索与评论采集模块

    负责：
    1. 关键词搜索笔记列表
    2. 采集笔记详情
    3. 采集笔记评论（一级+二级评论）
    4. CSV输出与数据过滤
    """

    def __init__(self, search_keyword_list, note_type, sort, detail_tag, pic_tag, max_num_note, note_time,
                 note_id_list, note_link_list, kw_cmt_list,
                 start_date, end_date, ip_list, max_page_cmt, max_count, level2_val, cmt_tag_val, txt_msglist, logger,
                 stop_controller=None, output_dir='.'):
        self.txt_msglist = txt_msglist
        self.logger = logger
        self.describe = []
        self.cookie = self.get_cookie()
        self.wait_sec = self.get_config_pub()
        self.search_keyword_list = search_keyword_list
        self.note_type = note_type
        self.sort_type = sort
        self.detail_tag = detail_tag
        self.pic_tag = pic_tag
        self.max_num_note = max_num_note
        self.note_time = note_time
        self.kw_cmt_list = kw_cmt_list
        self.start_date = start_date
        self.end_date = end_date
        self.ip_list = ip_list
        self.max_page_cmt = max_page_cmt
        self.max_count = max_count
        self.note_id_list = note_id_list
        self.note_link_list = note_link_list
        self.level2 = level2_val
        self.cmt_tag = cmt_tag_val
        self.stop_controller = stop_controller or StopController()
        self.output_dir = output_dir
        now = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
        self.result_file1 = '小红书搜索_{}.csv'.format(now)
        self.result_file2 = '小红书评论_{}.csv'.format(now)
        self.result_file3 = '小红书笔记_{}.csv'.format(now)

    def request_stop(self):
        """请求停止采集：当前页写完后退出，进度保留为可续采状态。"""
        self.stop_controller.stop()

    def tk_show(self, context):
        self.logger.info(context)
        self.txt_msglist.delete('1.0', 'end')
        self.describe.append(context)
        self.txt_msglist.insert('insert', '\n'.join(self.describe))
        self.txt_msglist.see("end")

    def _safe_showinfo(self, title, message):
        try:
            if threading.current_thread() is threading.main_thread():
                self.txt_msglist.bell()
                messagebox.showinfo(title, message)
            else:
                self.txt_msglist.after(0, lambda: (self.txt_msglist.bell(), messagebox.showinfo(title, message)))
        except Exception as e:
            self.logger.error(f'[safe_showinfo] {e}')

    def _safe_showerror(self, title, message):
        try:
            if threading.current_thread() is threading.main_thread():
                self.txt_msglist.bell()
                messagebox.showerror(title, message)
            else:
                self.txt_msglist.after(0, lambda: (self.txt_msglist.bell(), messagebox.showerror(title, message)))
        except Exception as e:
            self.logger.error(f'[safe_showerror] {e}')

    def init_csv(self, v_result_file, csv_header):
        with open(v_result_file, 'a+', encoding='utf_8_sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(csv_header)

    def trans_date(self, v_timestamp):
        timeArray = time.localtime(v_timestamp)
        otherStyleTime = time.strftime("%Y-%m-%d %H:%M:%S", timeArray)
        return otherStyleTime

    def trans_note_type(self, v_str):
        if v_str == '不限':
            return 'all'
        elif v_str == '视频':
            return 'video'
        elif v_str == '图文':
            return 'normal'
        else:
            return 'all'

    def down_pic(self, v_url, pic_name):
        """[专有代码已移除] 下载图片文件"""
        pass

    def get_cookie(self, num_tag=0):
        """[专有代码已移除] 从 cookie.txt 读取cookie"""
        return ""

    def get_config_pub(self):
        try:
            with open('config_pub.json', 'r') as file:
                text = json.load(file)
            wait_sec = text['wait_sec']
            if wait_sec < 1:
                self.tk_show('\n等待时长需至少1秒，请重新配置！')
                exit(1)
            self.tk_show(f'\n读取config_pub成功, 等待间隔是:{wait_sec}s')
        except Exception as e:
            wait_sec = ''
            self.tk_show('\n读取config_pub失败！请检查config_pub.json')
            self.tk_show(str(e))
            exit(1)
        return wait_sec

    def filter_data(self):
        """[专有代码已移除] 筛选评论数据"""
        pass

    def fetch_comment_page(self, v_note_id, v_page):
        """[专有代码已移除] 请求评论接口，返回一页评论行数据

        返回值约定（供断点续采分页循环使用）：
        - 行列表（可为空列表）：该页数据，每行对应CSV一行
        - None：该笔记没有更多评论页
        """
        return None

    def get_xhs_comment(self, v_note_id_list, v_note_link_list=None):
        """采集小红书笔记评论（支持按页断点续采）

        分页循环、进度状态读写、停止判定统一由 collect_progress.PagedCollector 实现，
        与搜索采集、博主主页采集共用同一套逻辑。
        """
        note_id_list = v_note_id_list or []
        csv_header = ['页码', '笔记id', '评论内容', '评论者昵称', '评论者id',
                      '评论时间', 'IP属地', '点赞数', '评论级别']
        task_params = {
            'note_ids': list(note_id_list),
            'max_page_cmt': self.max_page_cmt,
            'max_count': self.max_count,
            'level2': self.level2,
            'cmt_tag': self.cmt_tag,
            'kw_cmt_list': list(self.kw_cmt_list) if self.kw_cmt_list else [],
            'start_date': self.start_date,
            'end_date': self.end_date,
        }
        collector = PagedCollector(
            task_type='comment',
            task_params=task_params,
            csv_prefix='小红书评论',
            csv_header=csv_header,
            output_dir=self.output_dir,
            logger=self.logger,
            on_message=self.tk_show,
            stop_controller=self.stop_controller,
        )
        self.result_file2 = collector.csv_path
        max_page = max(1, int(self.max_page_cmt))
        page_keys = ['{}#{}'.format(note_id, page)
                     for note_id in note_id_list
                     for page in range(1, max_page + 1)]

        def fetch_page(page_key):
            note_id, page_no = page_key.rsplit('#', 1)
            return self.fetch_comment_page(note_id, int(page_no))

        return collector.run_pages(page_keys, fetch_page)

    def get_xhs_detail(self, v_keyword, v_note_idx, v_note_id, v_note_url, v_detail_tag, v_pic_tag):
        """[专有代码已移除] 采集小红书笔记详情

        原实现核心流程：
        1. 构造详情API请求参数和签名
        2. POST请求笔记详情接口
        3. 解析JSON提取笔记信息（标题、正文、作者、互动数据、图片列表等）
        4. 可选下载图片文件
        """
        return {}

    def fetch_search_page(self, v_keyword, v_page):
        """[专有代码已移除] 请求搜索接口，返回一页笔记行数据

        返回值约定（供断点续采分页循环使用）：
        - 行列表（可为空列表）：该页数据，每行对应CSV一行
        - None：该关键词没有更多搜索结果页
        """
        return None

    def get_xhs_search(self):
        """关键词搜索笔记列表（支持按页断点续采）

        分页循环、进度状态读写、停止判定统一由 collect_progress.PagedCollector 实现，
        与评论采集、博主主页采集共用同一套逻辑。
        """
        csv_header = ['页码', '关键词', '笔记标题', '笔记链接', '笔记类型',
                      '作者昵称', '作者id', '点赞数', '评论数', '收藏数', '分享数']
        task_params = {
            'keywords': list(self.search_keyword_list),
            'note_type': self.note_type,
            'sort': self.sort_type,
            'note_time': self.note_time,
            'max_num_note': self.max_num_note,
        }
        collector = PagedCollector(
            task_type='search',
            task_params=task_params,
            csv_prefix='小红书搜索',
            csv_header=csv_header,
            output_dir=self.output_dir,
            logger=self.logger,
            on_message=self.tk_show,
            stop_controller=self.stop_controller,
        )
        self.result_file1 = collector.csv_path
        # 搜索接口每页约20条，按最大笔记数折算页数
        pages_per_kw = max(1, math.ceil(int(self.max_num_note) / 20))
        page_keys = ['{}#{}'.format(kw, page)
                     for kw in self.search_keyword_list
                     for page in range(1, pages_per_kw + 1)]

        def fetch_page(page_key):
            keyword, page_no = page_key.rsplit('#', 1)
            return self.fetch_search_page(keyword, int(page_no))

        return collector.run_pages(page_keys, fetch_page)

    def get_xsh_urls(self):
        """[专有代码已移除] 根据笔记链接采集评论/详情

        原实现：根据用户选择，依次调用详情采集和评论采集
        """
        self.tk_show('\n[专有代码已移除] 笔记链接采集功能需要专有实现')
        self._safe_showinfo('提示', '笔记链接采集功能需要专有实现，未包含在本开源版本中')
