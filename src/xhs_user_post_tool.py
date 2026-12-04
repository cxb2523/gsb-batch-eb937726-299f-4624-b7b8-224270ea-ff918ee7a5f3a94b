import random
import time
import csv
import datetime
import math
import os
from functools import partial
import subprocess
import tkinter as tk
from tkinter import ttk
from tkinter import messagebox
import threading
import re
import sys
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import urllib.parse

from collect_progress import PagedCollector, StopController


class XhsUserPosted:
    """小红书用户主页笔记采集模块

    负责：
    1. 遍历用户链接列表
    2. 分页获取用户发布的笔记列表
    3. 可选采集笔记详情
    4. CSV输出和可选图片下载
    """

    def __init__(self, user_link_list, top_num, pic_tag, detail_tag, txt_msglist, logger,
                 stop_controller=None, output_dir='.'):
        self.txt_msglist = txt_msglist
        self.logger = logger
        self.describe = []
        self.cookie_val = self.get_cookie()
        self.user_link_list = user_link_list
        self.top_num = int(top_num)
        self.pic_tag = pic_tag
        self.detail_tag = detail_tag
        self.wait_sec = self.get_config_pub()
        self.stop_controller = stop_controller or StopController()
        self.output_dir = output_dir
        now = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
        self.result_file = '小红书博主笔记_{}.csv'.format(now)

    def request_stop(self):
        """请求停止采集：当前页写完后退出，进度保留为可续采状态。"""
        self.stop_controller.stop()

    def tk_show(self, context):
        self.logger.info(context)
        self.txt_msglist.delete('1.0', 'end')
        self.describe.append(context)
        self.txt_msglist.insert('insert', '\n'.join(self.describe))
        self.txt_msglist.see("end")

    def trans_date(self, v_timestamp):
        timeArray = time.localtime(v_timestamp)
        otherStyleTime = time.strftime("%Y-%m-%d %H:%M:%S", timeArray)
        return otherStyleTime

    def trans_note_type(self, v_str):
        if v_str == 'all':
            return '不限'
        elif v_str == 'video':
            return '视频'
        elif v_str == 'normal':
            return '图文'
        else:
            return '未知'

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

    def down_pic(self, v_url, pic_name):
        """[专有代码已移除] 下载图片文件"""
        pass

    def init_csv(self, csv_header):
        with open(self.result_file, 'a+', encoding='utf_8_sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(csv_header)
        self.tk_show('csv初始化完成')

    def get_xhs_detail(self, v_page, v_note_id, v_is_top, v_detail_tag, v_pic_tag):
        """[专有代码已移除] 采集笔记详情"""
        return {}

    def fetch_user_post_page(self, v_user_link, v_page):
        """[专有代码已移除] 请求用户主页笔记接口，返回一页笔记行数据

        返回值约定（供断点续采分页循环使用）：
        - 行列表（可为空列表）：该页数据，每行对应CSV一行
        - None：该用户没有更多笔记页
        """
        return None

    def get_user_posted(self):
        """采集用户主页笔记列表（支持按页断点续采）

        分页循环、进度状态读写、停止判定统一由 collect_progress.PagedCollector 实现，
        与搜索采集、评论采集共用同一套逻辑。
        """
        csv_header = ['页码', '笔记标题', '笔记类型', '笔记链接', '发布时间',
                      '点赞数', '评论数', '收藏数', '转发数']
        task_params = {
            'user_links': list(self.user_link_list),
            'top_num': self.top_num,
            'pic_tag': self.pic_tag,
            'detail_tag': self.detail_tag,
        }
        collector = PagedCollector(
            task_type='user_post',
            task_params=task_params,
            csv_prefix='小红书博主笔记',
            csv_header=csv_header,
            output_dir=self.output_dir,
            logger=self.logger,
            on_message=self.tk_show,
            stop_controller=self.stop_controller,
        )
        self.result_file = collector.csv_path
        # 主页笔记接口每页约20条，按采集上限折算页数（多翻1页用于判断是否到底）
        pages_per_user = max(1, math.ceil(self.top_num / 20) + 1)
        page_keys = ['{}#{}'.format(link, page)
                     for link in self.user_link_list
                     for page in range(1, pages_per_user + 1)]

        def fetch_page(page_key):
            user_link, page_no = page_key.rsplit('#', 1)
            return self.fetch_user_post_page(user_link, int(page_no))

        return collector.run_pages(page_keys, fetch_page)
