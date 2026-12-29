"""抽卡总结的认字、翻页、合并和统计。画面、游戏和记录都是编的，不启动游戏，不发真实输入。"""
from collections import deque
from datetime import datetime, timedelta
import importlib.util
import json
import random
import sys
import tempfile
import threading
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from src.gacha import PROBLEMS, GachaError
from src.gacha.names import FIVE, STARS, closest
from src.gacha.records import Store, merge
from src.gacha.sheets import Reading, Row, Unclear
from src.gacha.stats import POOLS, summarize

try:
    import cv2
    import numpy as np
    from src.daily_flow import stop_outcome
    from src.daily_flow.failure import Kind, known_cause
    from src.daily_flow.modules.reward_ui import HOME, MENU
    from src.daily_flow.window_retry import hard_stop
    from src.config import blur_area
    from src.gacha import importer, record_ui as ui
except ModuleNotFoundError as error:
    if error.name not in ('numpy', 'cv2'):
        raise
    importer = None
HAS_OK = importer is not None and importlib.util.find_spec('ok') is not None

UID = '100200300'
START = datetime.now().replace(microsecond=0)-timedelta(days=60)


def moment(minute):
    return str(START+timedelta(minutes=minute))


def singles(count, first=0, name='蓝舌', star=4):
    """一次一抽，从新到旧。"""
    return [Row(name, moment(first+n), star, False) for n in reversed(range(count))]


def ten(minute, *names):
    """一次十连，十条同一秒。"""
    names = (*names, *['蓝舌']*10)[:10]
    return [Row(name, moment(minute), STARS[name] or 3, False) for name in names]


def pulls(pool, rows):
    """本机存的样子：从旧到新。"""
    return [{'pool': pool, 'name': row.name, 'time': row.time, 'star': row.star, 'up': row.up} for row in reversed(rows)]


class NameTests(unittest.TestCase):
    def test_every_known_name_stays_what_it_is(self):
        self.assertEqual([name for name in STARS if closest(name) != name], [])

    def test_one_wrong_letter_is_put_right(self):
        for seen, name in (('红薔薇', '红蔷薇'), ('馨西亚二世 ', '馨西亚二世'), ('石中流火之迷', '石中流火之谜'), ('午问梦之谜', '午间梦之谜')):
            self.assertEqual(closest(seen), name)

    def test_a_name_that_is_not_listed_is_never_replaced(self):
        for name in ('雾凝', '海棠', '林边', '白蔷花', '新的武器之谜', '心跳', '', '灰姑娘二世'):
            self.assertEqual(closest(name), name)


class ReadingTests(unittest.TestCase):
    """一页一页拼起来：对不上的一页都不收。"""

    @staticmethod
    def read(rows, saved=(), pool='2001'):
        """每页 5 条地喂进去，返回 (记录, 看了几页)。"""
        reading, sheets = Reading(pool, saved), [rows[at:at+5] for at in range(0, len(rows), 5)] or [[]]
        for number, sheet in enumerate(sheets, 1):
            if reading.add(sheet, number == len(sheets), number):
                return reading, number

    def test_a_whole_pool(self):
        rows = singles(3, 50)+ten(40, '红蔷薇')+singles(4, 20)+ten(10)
        reading, looked = self.read(rows)
        self.assertEqual((reading.rows, looked), (rows, 6))
        self.assertEqual(reading.pulls(), pulls('2001', rows))
        self.assertEqual(self.read([])[0].pulls(), [])
        self.assertEqual(self.read([], pulls('2001', rows))[0].pulls(), [])   # 半年前抽的游戏里没有了，存着的不受影响

    def test_the_second_time_stops_at_the_first_known_page(self):
        old = singles(3, 50)+ten(40, '红蔷薇')+singles(40)
        for new in ([], singles(2, 90), ten(90), ten(90)+singles(1, 80)):
            reading, looked = self.read(new+old, pulls('2001', old))
            self.assertEqual(reading.pulls(), pulls('2001', new))
            self.assertEqual(looked, len(new)//5+(2 if len(new) % 5 else 1))

    def test_what_does_not_fit_is_refused(self):
        rows, more = ten(40, '红蔷薇')+singles(10), singles(4, 90)
        saved = pulls('2001', rows)
        for name, wrong, known in (
                ('又回到第一页', more+rows[:6]+more, ()), ('和存过的名字不同', ten(40, '海基')+singles(10), saved),
                ('少了存过的一条', more+singles(9), pulls('2001', singles(10)))):
            with self.subTest(name), self.assertRaises(Unclear):
                self.read(wrong, known)

    @staticmethod
    def split(first, seconds):
        """一次十连，前 first 条比其余的晚几秒。"""
        late = str(datetime.fromisoformat(moment(40))+timedelta(seconds=seconds))
        rows = ten(40, '红蔷薇')
        return [Row(row.name, late, row.star, row.up) for row in rows[:first]]+rows[first:]

    def test_a_ten_pull_written_down_in_two_seconds_is_still_one(self):
        for before in range(5):     # 从一页的第几行开始都一样
            for first in range(1, 10):
                rows = singles(before, 90)+self.split(first, 1)+singles(7)
                reading, _ = self.read(rows)
                self.assertEqual((reading.rows, reading.gap), (rows, None))
                self.assertEqual(reading.pulls(), pulls('2001', rows))
                again, looked = self.read(rows, pulls('2001', rows))
                self.assertEqual((again.pulls(), again.gap, looked), ([], None, 1))

    def test_only_two_consecutive_seconds_can_make_ten(self):
        split = self.split(4, 1)
        with self.assertRaises(Unclear):
            self.read(split[::-1])
        three = self.split(3, 2)[:3]+split[:4]+split[7:]
        for rows in (self.split(4, 2), three, split[:-1], split[:4]+split[4:]+split[-1:]):
            with self.subTest(times=[row.time for row in rows]):
                self.assertIsNotNone(self.read(rows)[0].gap)
        self.assertIsNotNone(self.read(split[:4], pulls('2001', split[4:]))[0].gap)

    def test_a_group_that_is_neither_one_nor_ten_is_kept_and_marked(self):
        """页码一页不缺，条数却说不通：不猜是哪种情况，照样读完，写明在哪一页、可能少几条。"""
        one, pull, rest = singles(1, 90), ten(40, '红蔷薇'), singles(7)
        for name, rows, page, why, most in (
                ('只有九条', one+pull[1:]+rest, 3, '有一次十连只看到 9 条', 1), ('多了一条', one+pull[:1]+pull+rest, 3, '有 11 条在同一秒', 0),
                ('隔得太久', one+self.split(4, 3)+rest, 2, '有一次十连只看到 4 条', 6),
                ('两秒里还是不够', one+self.split(4, 1)[:-1]+rest, 3, '有一次十连只看到 9 条', 1)):
            with self.subTest(name):
                reading, _ = self.read(rows)
                self.assertEqual((reading.rows, reading.gap), (rows, dict(page=page, why=why, least=0, most=most, cut=False)))
        self.assertIsNotNone(self.read(one+pull[:4])[0].gap)
        self.assertIsNone(self.read(one+pull[:4], pulls('2001', pull))[0].gap)   # 存过的十连，游戏里可能只剩几条

    def test_stopping_early_says_how_many_are_left(self):
        rows = singles(110)
        for saved, total, left in (((), 29, (31, 35)), ((), 23, (1, 5)), (pulls('2001', singles(20, -200)), 29, (11, 15)),
                                   ((), 22, (0, 0))):    # 最后一种：页数对不上，不编一个数
            reading = Reading('2001', saved)
            reading.add(rows, False, 22)
            reading.stop(23, total, '没有翻过去')
            self.assertEqual((reading.gap['least'], reading.gap['most'], reading.gap['cut']), (*left, True))

    def test_a_refused_page_leaves_the_earlier_ones_alone(self):
        rows = singles(10)
        reading = Reading('2001')
        self.assertFalse(reading.add(rows[:5], False))
        with self.assertRaises(Unclear):
            reading.add(rows[:5][::-1], True)
        self.assertTrue(reading.add(rows[5:], True))
        self.assertEqual(reading.rows, rows)

    def test_a_new_name_read_a_little_differently_is_still_the_same_pull(self):
        saved = pulls('2001', [Row('新来的人', moment(1), 5, True)])
        self.assertEqual(self.read([Row('新来旳人', moment(1), 5, True)], saved)[0].pulls(), [])


@unittest.skipIf(importer is None, '需要 NumPy 与 OpenCV')
class PageTests(unittest.TestCase):
    """编一张记录页：底色、字的颜色和箭头是真的样子，字由替身 OCR 按位置给。"""
    BLACK, PURPLE, GOLD = (30, 25, 28), (150, 60, 100), (40, 120, 165)  # 蓝、绿、红

    def setUp(self):
        self.lines = [('红蔷薇', self.GOLD, True), ('蓝舌', self.PURPLE, False), ('铅弹之谜', self.BLACK, False)]
        self.times = [moment(9-n) for n in range(3)]
        self.again, self.number, self.pool, self.head, self.second = self.times, '2/2', '限时剧目', '破幕时间', None
        self.larger = []    # 页码单独放大后读到的几段
        self.arrows = {ui.BACK: True, ui.NEXT: False}
        self.task = NS(ocr=self.ocr)

    def picture(self):
        frame = np.full((1080, 1920, 3), 217, np.uint8)
        for line, (name, color, up) in enumerate(self.lines):
            y, middle = round(ui.TOP+ui.STEP*line), 760
            for n in range(len(name)):
                frame[y-9:y+9, middle-40+n*20:middle-40+n*20+17] = color
            if up:
                right = middle-40+len(name)*20
                frame[y-7:y+7, right+6:right+21] = self.GOLD
            frame[y-9:y+9, 1240:1440:6] = self.BLACK
        for (x, y), lit in self.arrows.items():
            frame[y-14:y+15, x-14:x+15] = 30 if lit else 150
        return frame

    def ocr(self, *, frame, **_):
        """表头和页码单独读；一整页拼成的图按格子给字；单独一格是没见过的名字再读一遍。"""
        high, wide = frame.shape[:2]
        if (wide, high) == (180, 37):
            return [self.word(self.head, 90, 18)] if self.head else []
        if (wide, high) == (400, 90):
            return [self.word(text, 90*n+100, 45) for n, text in enumerate(self.larger)][::-1]
        if wide < 900:
            return [self.word(self.second, wide/2, high/2)] if self.second else []
        line, scale = 2*ui.HALF+8, wide/940
        cells = [(text, x, n) for n, row in enumerate(zip([name for name, *_ in self.lines], self.times, self.again))
                 for text, x in zip(row, (150, 440, 760))]
        cells += [(self.number, 80, len(self.lines)), (self.pool if self.lines else '', 380, len(self.lines))]
        return [self.word(text, x*scale, (n+.5)*line*scale) for text, x, n in cells if text]

    @staticmethod
    def word(text, x, y):
        return NS(name=text, x=x-10, y=y-5, width=20, height=10)

    def page(self):
        return ui.page(self.picture(), self.task)

    def test_the_stage_title_is_read_without_the_ornament_beside_it(self):
        """花饰的尖角到 95 为止，「破幕」从 111 开始；框里带进尖角的话，1280×720 会读成「·破幕」。"""
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[62:70, 60:95] = frame[55:78, 111:157] = 230

        def read(frame, task, area):
            left, top, right, bottom = area
            if area == ui.PULL_AREA:
                return [('破幕1次', 0), ('破幕10次', 0)]
            return [('·'*bool(frame[top:bottom, left:111].any())+'破幕'*bool(frame[top:bottom, 111:right].any()), 0)]

        with patch.object(ui, 'read', read), patch.object(ui, 'unique_hit', return_value=(392, 988)):
            self.assertEqual(ui.stage(frame, NS(executor=NS(feature_set=None))), (392, 988))

    def test_a_page_with_all_three_colours(self):
        rows = (Row('红蔷薇', self.times[0], 5, True), Row('蓝舌', self.times[1], 4, False), Row('铅弹之谜', self.times[2], 3, False))
        self.assertEqual(self.page(), ui.Page(2, 2, '限时剧目', rows))

    def test_a_name_that_is_not_listed_must_read_the_same_twice(self):
        self.lines[0] = ('新来的人', self.GOLD, False)
        for second, name in (('新来的人', '新来的人'), ('新来旳入', None), (None, None)):
            self.second = second
            page = self.page()
            self.assertEqual(page and (page.rows[0].name, page.rows[0].star), name and (name, 5))

    def test_anything_doubtful_is_no_page(self):
        far = str(START-timedelta(days=300))
        self.assertEqual(ui.doubt(self.picture(), self.task), '')
        for name, change in {
                '两份时间不同': {'again': [self.times[0], self.times[1], moment(8)]},
                '时间缺一位': {'times': [time[:-1] for time in self.times], 'again': [time[:-1] for time in self.times]},
                '早过半年': {'times': [self.times[0], self.times[1], far], 'again': [self.times[0], self.times[1], far]},
                '颜色和名单不符': {'lines': [('红蔷薇', self.BLACK, False), *self.lines[1:]]},
                '页码和箭头不符': {'number': '1/2'}, '没读到页码': {'number': ''}, '不满一页却不是最后一页': {'number': '2/3', 'arrows': {ui.BACK: True, ui.NEXT: True}},
                '卡池名没读对': {'pool': '限时'}, '说不清颜色': {'lines': [('红蔷薇', (60, 170, 60), False), *self.lines[1:]]}}.items():
            with self.subTest(name), patch.multiple(self, **change):
                self.assertIsNone(self.page())
                self.assertNotEqual(ui.doubt(self.picture(), self.task), '')

    def test_it_can_say_what_was_unclear(self):
        """停下时写明第几页的哪一处，玩家说一句就知道该查什么。"""
        for doubt, change in {
                '第 3 行的时间': {'again': [self.times[0], self.times[1], moment(8)]}, '第 1 行的名字': {'lines': [('新来的人', self.GOLD, False), *self.lines[1:]]},
                '页码': {'number': ''}, '翻页箭头': {'number': '1/2'}, '卡池名': {'pool': '限时'},
                '行数': {'number': '2/3', 'arrows': {ui.BACK: True, ui.NEXT: True}}}.items():
            with self.subTest(doubt), patch.multiple(self, **change):
                self.assertEqual(ui.doubt(self.picture(), self.task), doubt)

    def test_the_page_number_is_read_with_a_wide_slash_too(self):
        """页数多了以后，斜线常被认成全角的「／」，2560×1440 和 4K 的窗口里最多。"""
        for number in ('2／2', '２／２'):
            self.number = number
            page = self.page()
            self.assertEqual(page and (page.number, page.total), (2, 2), number)

    def test_an_unclear_page_number_gets_a_closer_look(self):
        for number in ('', '22', '2／'):
            for larger, known in ((['2／2'], True), (['2', '/2'], True), (['22'], False), ([], False)):
                self.number, self.larger = number, larger
                with self.subTest(number, larger=larger):
                    self.assertEqual(self.page() is not None, known)

    def test_rows_that_are_still_fading_in_are_no_page(self):
        frame = self.picture()
        faded = cv2.addWeighted(frame, .3, np.full_like(frame, 217), .7, 0)
        self.assertEqual((ui.page(faded, self.task), ui.doubt(faded, self.task)), (None, ''))   # 不是没认清，是还没显示出来
        y = round(ui.TOP+ui.STEP)
        frame[y-15:y+15, ui.TIME[0]:ui.TIME[1]] = 217   # 名字有了，时间还没出来
        self.assertIsNone(ui.page(frame, self.task))

    def test_dropdown_positions_follow_the_words_that_were_read(self):
        """每一项的位置就是认到的字。挪动「首演剧目」不能把别的项带走；列表里没有它时也不拿它来推算。"""
        def placed(words):
            with patch.object(ui, 'read', lambda *args, **kwargs: list(words.items())):
                return ui.options(None, None)

        top = {'限时剧目': (588, 442), '限时独白': (588, 494), '固定剧目': (588, 598)}
        read = {**top, '首演剧目': (588, 520), '固定独白': (588, 650)}
        self.assertEqual(placed(read), read)  # 五个字都认到了，包括只露出一截的那一行
        self.assertEqual(placed(top), top)
        pair = {'首演剧目': (588, 546), '固定剧目': (588, 598)}
        self.assertEqual(placed(pair), pair)
        four = {'限时剧目': (588, 442), '限时独白': (588, 494), '固定剧目': (588, 546), '固定独白': (588, 598)}
        self.assertEqual(placed(four), four)
        self.assertEqual(placed({}), {})
        with patch.object(ui, 'read', return_value=[*top.items(), ('固定剧目', (588, 550))]):
            self.assertEqual(ui.options(None, None), {})
        # 放大后认到的末行，位置也跟着字走。
        with patch.object(ui, 'read', side_effect=[list(top.items()), [('固定独白', (590, 641))]]):
            self.assertEqual(ui.options(None, None), {**top, '固定独白': (590, 641)})

    def test_an_empty_pool_needs_the_head_and_the_number(self):
        self.lines, self.times, self.again = [], [], []
        self.arrows = {ui.BACK: False, ui.NEXT: False}
        for number, head, page in (('1/1', '破幕时间', ui.Page(1, 1, '', ())), ('1/1', '', None), ('', '破幕时间', None)):
            self.number, self.head = number, head
            self.assertEqual(self.page(), page)

    def test_the_open_records_need_the_head_too(self):
        """公告标题里也可能有「破幕记录」。"""
        for title, head, opened in (('破幕记录', '破幕时间', True), ('关于破幕记录', '', False), ('公告', '破幕时间', False)):
            words = {ui.BOX_AREA: title, ui.HEAD_AREA: head}
            with self.subTest(title), patch('src.daily_flow.ocr.read', lambda frame, task, area, **_: [(words[area], (0, 0))]):
                self.assertEqual(ui.opened(None, None), opened)

    @unittest.skipUnless(HAS_OK, '需要 ok-script')
    def test_an_announcement_about_the_records_is_not_a_start_page(self):
        from src.tasks.GachaTask import GachaTask
        words = {ui.BOX_AREA: '关于破幕记录'}
        read = lambda frame, task, area, **_: [(words.get(area, ''), (0, 0))]
        with patch('src.daily_flow.ocr.read', read), patch.object(ui, 'read', read):
            self.assertIsNone(GachaTask.entered_page(NS(), None))
            words[ui.HEAD_AREA] = '破幕时间'
            self.assertEqual(GachaTask.entered_page(NS(), None), importer.BOX)

    def test_the_uid_is_read_without_leaving_it_in_a_box(self):
        """task.ocr 读到的字留在识别框里，会画进诊断截图和悬浮层。UID 不经过它，别处要读的也都不含左下角。"""
        words = [[[70, 9]], ('100 200 300', .97)], [[[20, 9]], ('UID：', .95)]
        engine = Mock(ocr=Mock(return_value=[words]))
        task = NS(ocr=Mock(side_effect=AssertionError), executor=NS(ocr_lib=lambda name: engine))
        self.assertEqual(ui.uid(self.picture(), task), UID)
        for answer in ([None], [[words[1]]], [[[[[20, 9]], ('UID：100200300', .5)]]]):
            engine.ocr.return_value = answer
            self.assertIsNone(ui.uid(self.picture(), task))
        left, top, right, _ = ui.UID_AREA
        areas = {name: area for name, area in vars(ui).items() if name.endswith('_AREA') and name != 'UID_AREA'}
        self.assertEqual([name for name, (x0, _, _, y1) in areas.items() if x0 < right and y1 > top], [])

    @unittest.skipUnless(HAS_OK, '需要 ok-script')
    def test_a_saved_screenshot_has_no_uid(self):
        """出错和诊断时存的整张画面，左下角先盖掉再存。"""
        from ok.core import screenshot
        from src.config import build_config
        self.assertIs(build_config('a.exe')['blur_area'], blur_area)
        frame = np.full((1080, 1920, 3), 40, np.uint8)
        left, top, right, bottom = ui.UID_AREA
        frame[top:bottom, left+15:right] = 255  # 实测「UID」从 x=42 开始
        with patch.object(screenshot, 'og', NS(config={'blur_area': blur_area}, global_config=None)):
            saved = np.asarray(screenshot.Screenshot.to_pil_image(NS(), frame))
        self.assertLess(saved[top:bottom, left:right].max(), 200)

    def test_fixed_points_stay_away_from_the_buttons_that_spend(self):
        for x, y in (ui.FIELD, ui.NEXT, ui.MENU_FIRST):
            for left, right, top, bottom in ((ui.PULL_AREA[0]-60, 1920, 940, 1080), (1100, 1920, 0, 110)):  # 破幕一次、十次；右上角的货币
                self.assertFalse(left <= x <= right and top <= y <= bottom)


class Frame(np.ndarray if importer else object):
    """一张假画面，带着游戏当时的样子。"""


class Game:
    """假的游戏，照实测的样子动：换卡池要等一会儿；翻得太快时页码照走、内容不动，再翻就从第一页的内容开始。时间也是假的。"""
    ENTRY, ICON = (1355, 480), (392, 988)

    def __init__(self, rows, place=None):
        self.rows, self.place, self.now = rows, place or HOME, 100.
        self.unread, self.slow = {}, {}     # {(卡池, 第几页): 哪一处认不清}；{(卡池, 第几页): 空着几秒才显示}
        self.pool, self.number, self.content, self.open, self.lost = '2001', 1, 1, False, False
        self.ready = self.toast = 0.
        self.asked, self.limit, self.refused, self.never = deque(), 17, 0, ()
        self.absent, self.shut, self.blank = (), False, False  # 下拉框里没有的卡池；列表打不开；打开了却一个字都没有
        self.clicks, self.escapes, self.uid = [], 0, UID

    @property
    def total(self):
        return max(1, -(-len(self.rows[self.pool])//5))

    def ask(self):
        while self.asked and self.now-self.asked[0] > 10:
            self.asked.popleft()
        if len(self.asked) >= self.limit:
            self.toast, self.refused = self.now+3, self.refused+1
            return False
        self.asked.append(self.now)
        return True

    def turn_to(self, pool):
        self.pool, self.number, self.content, self.open, self.lost = pool, 1, 1, False, False
        self.ready = self.now+1.5
        if not self.ask():
            self.ready = 1e9    # 换卡池被拒绝：一直空着

    def click_client(self, name, point, guard):
        guard()
        self.now += .1
        self.clicks.append((self.place, name))
        if self.place == MENU and point == self.ENTRY:
            self.place = importer.STAGE
        elif self.place == importer.SECOND and point == ui.MENU_FIRST:
            self.place = MENU
        elif self.place == importer.STAGE and point == self.ICON:
            self.place = importer.BOX
            self.turn_to('2001')
        elif self.place == importer.BOX and point == ui.FIELD:
            if not self.shut:
                self.open = not self.open  # 再点一次是关上
        elif self.place == importer.BOX and self.open:
            pool = {point_: pool for pool, point_ in self.options().items()}[point]
            if pool != self.pool:
                self.turn_to(pool)
        elif self.place == importer.BOX and point == ui.NEXT and self.number < self.total and self.now >= self.ready:
            self.number += 1
            if self.ask():
                self.content, self.lost = 1 if self.lost else self.content+1, False
                self.ready = self.now+self.slow.get((self.pool, self.number), 0)
            else:
                self.ready, self.lost = self.now+.3, True   # 淡出再回来，还是那几行
        else:
            raise AssertionError((self.place, name, point))

    def send_reward_esc(self, guard):
        guard()
        self.now, self.escapes, self.open = self.now+.1, self.escapes+1, False
        self.place = {importer.BOX: importer.STAGE, importer.STAGE: MENU, MENU: HOME, importer.SECOND: HOME, HOME: MENU}[self.place]

    def options(self):
        names = [pool for pool in ('2001', '3001', '4001', '1001', '1002') if pool not in self.absent]
        return {pool: (588, 442+52*n) for n, pool in enumerate(names)}

    def page(self):
        if self.now < self.ready or self.pool in self.never:
            return None
        at = self.content*5-5
        shown = tuple(self.rows[self.pool][at:at+5])
        return ui.Page(self.number, self.total, ui.POOLS[self.pool] if shown else '', shown)

    def next_frame(self):
        self.now += .05
        page, frame = self.page(), np.zeros((4, 4, 3), np.uint8).view(Frame)
        frame.doubt = page and self.unread.get((self.pool, page.number), '') or ''
        frame.place, frame.uid, frame.busy = self.place, self.uid, self.now < self.toast
        frame.sheet = None if frame.doubt else page
        frame.chosen = ui.POOLS[self.pool]
        frame.options = {} if self.blank or not self.open else {ui.POOLS[pool]: point for pool, point in self.options().items()}
        frame.look = np.random.default_rng(abs(hash(page and page.rows)) if page else 1).integers(0, 255, (8, 8, 3), np.uint8)
        return frame

    def sleep(self, seconds):
        self.now += seconds


@unittest.skipIf(importer is None, '需要 NumPy 与 OpenCV')
class FlowTests(unittest.TestCase):
    ROWS = {'2001': singles(3, 50)+ten(40, '红蔷薇')+singles(10), '3001': singles(30), '1001': singles(12),
            '1002': singles(1), '4001': ten(5, '雷可司')+singles(3)}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name)/'gacha')
        self.addCleanup(importer.INTERRUPTIONS.clear)
        importer.INTERRUPTIONS.clear()

    def run_with(self, game, seen=None, **changed):
        """真实流程对着假游戏走一遍，返回 (结果, 停下的原因)。changed 换掉几样认画面的办法。"""
        window = NS(hwnd=7)
        native = NS(click_client=game.click_client, send_reward_esc=game.send_reward_esc, check=lambda: None,
                    _check_binding=lambda: None, size=(1920, 1080), hwnd_window=window, target=7)
        info = {}
        task = NS(info_set=info.__setitem__, sleep=game.sleep, next_frame=game.next_frame,
                  in_world=lambda frame, mode: frame.place == HOME,
                  in_menu=lambda frame, mode: frame.place == MENU,
                  main_page=lambda frame, mode: frame.place if frame.place in (HOME, MENU) else None,
                  executor=NS(feature_set=None, method=NS(hwnd_window=window)))
        order = importer.Order(self.store, lambda *said: (seen if seen is not None else []).append(said))
        original_read = ui.read

        def read(frame, task, area, **kwargs):
            if area == ui.OPTION_AREA:
                return list(frame.options.items())
            return original_read(frame, task, area, **kwargs)

        screens = dict(
            page=lambda frame, task: frame.sheet if frame.place == importer.BOX else None, table=lambda frame: frame.look,
            doubt=lambda frame, task: frame.doubt,
            busy=lambda frame, task: frame.busy, box=lambda frame, task: frame.place == importer.BOX,
            stage=lambda frame, task: game.ICON if frame.place == importer.STAGE else None,
            entry=lambda frame, task: game.ENTRY if frame.place == MENU else None, uid=lambda frame, task: frame.uid,
            chosen=lambda frame, task: frame.chosen, read=read) | changed
        gate = lambda: NS(accept=lambda frame, *_, **__: frame)
        with patch.multiple(importer.ui, **screens), patch.multiple(
                importer, FrameGate=gate, check_key_runtime=lambda task: None, monotonic=lambda: game.now,
                menu_entry=lambda frame, task: frame.place == importer.SECOND):
            try:
                told, error = importer.GachaRun(task, native, NS(assert_valid=lambda: None), order).run(), None
            except (RuntimeError, GachaError) as stopped:
                told, error = None, stopped
        self.told, self.info = told, info
        self.assertNotIn(UID, repr(info)+str(error))
        if told:
            self.assertEqual(known_cause(told).kind, Kind.FINISHED)
        else:
            self.assertIsNotNone(known_cause(str(error)), str(error))
        return order.result, error

    def stored(self):
        return self.store.load(UID)[0]

    def left(self):
        """没读全的卡池留着什么：{卡池: (记录, 差在哪)}"""
        return {pool: (part['pulls'], part['gap']) for pool, part in self.store.partial(UID).items()}

    def everything(self, rows, *pools):
        return merge([], [pull for pool in pools or rows for pull in pulls(pool, rows[pool])])

    def test_reads_all_pools_from_wherever_it_starts(self):
        for place in (HOME, MENU, importer.SECOND, importer.STAGE, importer.BOX):
            with self.subTest(place):
                self.store.delete(UID)
                game, seen = Game(self.ROWS, place), []
                game.number = game.content = 2      # 停在记录页时，可能正看着第二页
                result, error = self.run_with(game, seen)
                self.assertEqual((error, game.place, game.refused), (None, HOME, 0))
                self.assertEqual(self.stored(), self.everything(self.ROWS))
                self.assertEqual((result.uid, result.read, result.added), (UID, *[{p: len(r) for p, r in self.ROWS.items()}]*2))
                self.assertEqual([said for said in seen if said[1] == 1], [(pool, 1, min(5, len(self.ROWS[pool.id]))) for pool in POOLS])
                self.assertEqual({name for at, name in game.clicks if at == importer.STAGE}, {'gacha_records'})
                self.assertLess(game.now-100, 70)

    def test_a_pool_missing_from_the_list_is_skipped_and_old_rows_stay(self):
        """下拉框里没有「首演剧目」时跳过它，其余四个照常读完；以前读过的记录还在。"""
        self.run_with(Game(self.ROWS))
        kept = [pull for pull in self.stored() if pull['pool'] == '4001']
        self.assertTrue(kept)
        gap = dict(page=2, why='没有翻过去', least=1, most=5, cut=True)
        self.store.keep(UID, '4001', kept[:3], gap)
        partial = self.store.partial(UID)['4001']
        rows = {**self.ROWS, '2001': singles(2, 90)+self.ROWS['2001']}
        game = Game(rows)
        game.absent = ('4001',)
        result, error = self.run_with(game)
        self.assertIsNone(error)
        self.assertIn('没有这个卡池，已跳过', result.skipped)
        self.assertIn('首演剧目', result.skipped)
        self.assertIn('没有这个卡池，已跳过', self.told)
        self.assertEqual([pull for pull in self.stored() if pull['pool'] == '4001'], kept)
        self.assertEqual(self.store.partial(UID)['4001']['pulls'], partial['pulls'])
        self.assertEqual(self.store.partial(UID)['4001']['gap'], partial['gap'])
        self.assertNotIn('4001', result.read)
        self.assertNotIn('4001', result.added)
        self.assertEqual(result.added.get('2001'), 2)
        self.assertEqual(set(result.read), {'2001', '3001', '1001', '1002'})
        game = Game(self.ROWS)
        game.absent = ('3001',)  # 少的不一定是新手池
        self.store.delete(UID)
        result, error = self.run_with(game)
        self.assertIsNone(error)
        self.assertIn('限时独白', result.skipped)
        self.assertIn('没有这个卡池，已跳过', result.skipped)
        self.assertEqual(set(result.read), {'2001', '1001', '1002', '4001'})

    def test_missing_last_row_is_never_clicked(self):
        game = Game(self.ROWS)
        game.absent = ('1002',)
        # 假游戏只接受实际存在的坐标，点到推算出来的空行会直接报错。
        result, error = self.run_with(game)
        self.assertIsNone(error)
        self.assertIn('固定独白', result.skipped)
        self.assertEqual(set(result.read), {'2001', '3001', '1001', '4001'})

    def test_a_closed_or_unread_list_still_stops_with_the_old_words(self):
        """列表没打开，或者打开了却一个卡池名都没读到：照旧停下，还是原来的那句。"""
        for name, shut, blank in (('没打开', True, False), ('一个都没读到', False, True)):
            with self.subTest(name):
                self.store.delete(UID)
                game = Game(self.ROWS)
                game.shut, game.blank = shut, blank
                result, error = self.run_with(game)
                self.assertEqual(str(error), '没有打开卡池列表')
                self.assertNotIn('没有这个卡池，已跳过', str(error))
                self.assertEqual(result.skipped, '')

    def test_the_second_import_only_looks_at_the_new_part(self):
        self.run_with(Game(self.ROWS))
        rows = {**self.ROWS, '2001': singles(3, 90)+self.ROWS['2001']}
        game = Game(rows)
        result, error = self.run_with(game)
        self.assertEqual((error, result.added), (None, {'2001': 3, '3001': 0, '1001': 0, '1002': 0, '4001': 0}))
        self.assertEqual([name for _, name in game.clicks].count('gacha_next'), 1)  # 第二页整页都存过
        self.assertEqual(self.stored(), self.everything(rows))

    def test_a_pool_of_twenty_nine_pages_is_read_to_the_end(self):
        """有玩家在 2560×1440 的窗口里每次都停在 23/29，整个卡池一条也没存：这一页的斜线被认成了全角的。"""
        rows = {**self.ROWS, '2001': singles(3, 500)+ten(400, '雷可司', '秘教之谜', '馥郁之谜')+singles(132)}
        look, drawn = ui.page, PageTests()
        drawn.setUp()

        def page(frame, task):
            sheet = frame.sheet
            if frame.place != importer.BOX or not sheet or not sheet.rows:
                return sheet if frame.place == importer.BOX else None
            colours = {3: drawn.BLACK, 4: drawn.PURPLE, 5: drawn.GOLD}
            drawn.lines = [(row.name, colours[row.star], row.up) for row in sheet.rows]
            drawn.times = drawn.again = [row.time for row in sheet.rows]
            drawn.number, drawn.pool = f'{sheet.number}{"／" if sheet.number > 22 else "/"}{sheet.total}', sheet.pool
            drawn.arrows = {ui.BACK: sheet.number > 1, ui.NEXT: sheet.number < sheet.total}
            return look(drawn.picture(), drawn.task)

        result, error = self.run_with(Game(rows), page=page)
        self.assertEqual((error and str(error), result.read.get('2001')), (None, 145))
        self.assertEqual((self.stored(), self.left()), (self.everything(rows), {}))

    def test_a_refused_request_starts_the_pool_again(self):
        game = Game(self.ROWS)
        game.limit = 8
        result, error = self.run_with(game)
        self.assertEqual((error, self.stored()), (None, self.everything(self.ROWS)))
        self.assertGreater(game.refused, 0)

    def test_a_ten_pull_that_fades_back_in_is_not_its_own_second_half(self):
        rows = {**self.ROWS, '2001': ten(40, '红蔷薇', '蓝舌', '蓝舌', '蓝舌', '蓝舌', '海基')}
        game = Game(rows)
        ask, asks = game.ask, []
        game.ask = lambda: asks.append(1) or len(asks) != 2 and ask()   # 第一次翻页被拒绝，之后正常
        _, error = self.run_with(game)
        self.assertEqual((error, self.stored()), (None, self.everything(rows)))

    def test_a_pool_that_does_not_read_is_named_after_the_others_are_done(self):
        game = Game(self.ROWS)
        game.never = ('3001', '1002')   # 一直没有显示出来，不当作没有记录
        result, error = self.run_with(game)
        self.assertEqual(str(error), '有卡池没有读出来：「限定武器」（限时独白）第 1 页没有显示出来；「常驻武器」（固定独白）第 1 页没有显示出来')
        self.assertEqual((list(result.read), game.place), (['2001', '1001', '4001'], HOME))
        self.assertEqual(self.stored(), self.everything(self.ROWS, '2001', '1001', '4001'))
        self.assertLess(game.now-100, 120)
        broken = {**self.ROWS, '2001': singles(4, 90)+ten(80)[1:]+singles(3, 60)+self.ROWS['2001']}
        result, error = self.run_with(Game(broken))
        self.assertEqual(str(error), '有卡池没有读全：「限定角色」（限时剧目）第 3 页有一次十连只看到 9 条，读到的 16 条先留着，可能少 1 条')
        self.assertEqual(self.stored(), self.everything(self.ROWS))    # 这一遍补上了刚才缺的两个，说不通的没有混进来
        self.assertEqual([len(kept) for kept, _ in self.left().values()], [16])

    LONG = {**ROWS, '2001': ten(900, '雷可司')+singles(3, 500)+ten(400, '红蔷薇')+singles(102)}   # 25 页

    def test_new_pulls_then_the_same_page_is_unreadable_again(self):
        rows = self.LONG['2001']
        for extra in (0, 10, 20):
            if extra:
                rows = ten(900+extra, '海基')+rows
            game = Game({**self.LONG, '2001': rows})
            game.unread['2001', 23] = '页码'
            _, error = self.run_with(game)
            kept, gap = self.left()['2001']
            self.assertEqual(kept, pulls('2001', rows[:110+extra]))
            self.assertEqual((gap['least'], gap['most']), (11, 15))
            self.assertIn(f'读到的 {110+extra} 条先留着，还差 11 到 15 条', str(error))
        result, error = self.run_with(Game({**self.LONG, '2001': rows}))
        self.assertEqual((error, result.added['2001'], self.left()), (None, 145, {}))

    def test_a_page_that_cannot_be_read_keeps_what_came_before(self):
        """读到的不丢，另外放着，写明停在第几页、为什么、还差几条；认得出以后从头读一遍就补全，一条不重。"""
        game = Game(self.LONG)
        game.unread['2001', 23] = '页码'
        result, error = self.run_with(game)
        self.assertEqual(str(error), '有卡池没有读全：「限定角色」（限时剧目）第 23 页的页码没有认清，读到的 110 条先留着，还差 11 到 15 条')
        self.assertIn('从第一页重读', known_cause(str(error)).action)
        read = pulls('2001', self.LONG['2001'][:110])
        self.assertEqual(self.left(), {'2001': (read, dict(page=23, why='的页码没有认清', least=11, most=15, cut=True))})
        self.assertEqual(self.stored(), self.everything(self.LONG, *list(self.LONG)[1:]))
        self.assertEqual((game.place, '2001' in result.read, sum(result.added.values())), (HOME, False, 56))
        self.assertLess(game.now-100, 260)      # 第二遍还停在同一页就不再试
        later = {**self.LONG, '2001': singles(3, 990)+self.LONG['2001']}    # 又抽了三次，那一页也认得出了
        result, error = self.run_with(Game(later))
        self.assertEqual((error, result.added['2001'], self.left()), (None, 128, {}))
        self.assertEqual(self.stored(), self.everything(later))

    def test_a_pool_already_stored_is_not_touched_by_a_half_read_one(self):
        self.run_with(Game(self.ROWS))
        rows = {**self.ROWS, '2001': singles(30, 90)+self.ROWS['2001']}
        game = Game(rows)
        game.unread['2001', 4] = '第 2 行'
        _, error = self.run_with(game)
        self.assertEqual(str(error), '有卡池没有读全：「限定角色」（限时剧目）第 4 页的第 2 行没有认清，读到的 15 条先留着，还差 13 到 17 条')
        self.assertEqual((self.stored(), self.left()['2001'][0]), (self.everything(self.ROWS), pulls('2001', rows['2001'][:15])))
        game = Game(rows)
        game.unread['2001', 2] = '页码'      # 这次停得更早：还留着上次读到的
        _, error = self.run_with(game)
        self.assertEqual(str(error), '有卡池没有读全：「限定角色」（限时剧目）第 2 页的页码没有认清，上次读到的 15 条还留着，还差 13 到 17 条')
        self.assertEqual(self.left()['2001'][1]['page'], 4)
        _, error = self.run_with(Game(rows))
        self.assertEqual((error, self.stored(), self.left()), (None, self.everything(rows), {}))

    def test_a_page_that_comes_late_is_waited_for(self):
        game = Game(self.ROWS)
        game.slow['3001', 4] = 10   # 空了十秒才显示，不用从头再来
        _, error = self.run_with(game)
        self.assertEqual((error, self.stored()), (None, self.everything(self.ROWS)))
        self.assertEqual([name for _, name in game.clicks].count('gacha_next'), sum(-(-len(rows)//5)-1 for rows in self.ROWS.values()))

    def test_a_complete_retry_only_clears_the_groups_it_contains(self):
        game = Game(self.ROWS)
        game.unread['2001', 4] = '页码'
        self.run_with(game)
        left = self.left()
        result, error = self.run_with(Game({**self.ROWS, '2001': []}))
        self.assertIn('少了上次暂存的记录', str(error))
        self.assertNotIn('2001', result.read)
        self.assertEqual(self.left(), left)
        rows = self.ROWS['2001'][:13]
        result, error = self.run_with(Game({**self.ROWS, '2001': rows}))
        self.assertIn('少了上次暂存的记录', str(error))
        self.assertTrue(str(error).endswith('2 条还留着'))
        self.assertEqual([row for row in self.stored() if row['pool'] == '2001'], pulls('2001', rows))
        self.assertEqual(self.left()['2001'][0], left['2001'][0][:2])
        result, error = self.run_with(Game(self.ROWS))
        self.assertEqual((error, result.added['2001'], self.left()), (None, 10, {}))
        self.assertEqual(self.stored(), self.everything(self.ROWS))

    def test_a_complete_reading_without_overlap_keeps_the_old_pages(self):
        game = Game(self.ROWS)
        game.unread['2001', 4] = '页码'
        self.run_with(game)
        left = self.left()
        newer = singles(16, 80)
        result, error = self.run_with(Game({**self.ROWS, '2001': newer}))
        self.assertIn('少了上次暂存的记录', str(error))
        self.assertEqual((self.left(), result.added['2001']), (left, 16))
        result, error = self.run_with(Game({**self.ROWS, '2001': newer+self.ROWS['2001']}))
        self.assertEqual((error, result.added['2001'], self.left()), (None, 23, {}))

    def test_a_short_ten_on_the_last_page_is_only_saved_as_partial(self):
        rows = ReadingTests.split(4, 1)
        result, error = self.run_with(Game({**self.ROWS, '2001': rows[:-1]}))
        self.assertNotIn('2001', result.read)
        self.assertIn('第 2 页有一次十连只看到 9 条', str(error))
        self.assertEqual(self.left()['2001'][0], pulls('2001', rows[:-1]))
        self.assertFalse(any(pull['pool'] == '2001' for pull in self.stored()))
        game = Game({**self.ROWS, '2001': rows})
        result, error = self.run_with(game)
        self.assertEqual((error, result.added['2001'], self.left()), (None, 10, {}))
        result, error = self.run_with(Game(game.rows))
        self.assertEqual((error, result.added['2001'], self.stored()), (None, 0, self.everything(game.rows)))

    def test_the_game_keeps_refusing(self):
        game = Game(self.ROWS)
        turn_to = game.turn_to
        game.turn_to = lambda pool: (setattr(game, 'limit', 1 if pool == '3001' else 17), turn_to(pool))
        result, error = self.run_with(game)
        self.assertRegex(str(error), '^游戏一直提示「网络繁忙」：停在「限定武器」第 [12] 页$')
        self.assertEqual((list(result.read), self.stored()), (['2001'], self.everything(self.ROWS, '2001')))
        self.assertEqual(game.place, HOME)

    def test_what_was_read_before_a_refusal_is_kept(self):
        game = Game(self.ROWS)
        turn_to = game.turn_to
        game.turn_to = lambda pool: (setattr(game, 'limit', 3 if pool == '3001' else 17), turn_to(pool))
        _, error = self.run_with(game)
        self.assertEqual(str(error), '有卡池没有读全：「限定武器」（限时独白）第 3 页没有翻过去，读到的 10 条先留着，还差 16 到 20 条')
        self.assertIn('过几分钟再点', known_cause(str(error)).action)
        self.assertEqual(self.left()['3001'][0], pulls('3001', self.ROWS['3001'][:10]))
        self.assertEqual(self.stored(), self.everything(self.ROWS, '2001', '1001', '1002', '4001'))

    def test_busy_after_reading_two_pages_reports_the_gap_and_stops(self):
        game = Game(self.ROWS)
        game.slow['2001', 3] = 100
        result, error = self.run_with(game, busy=lambda frame, task: game.pool == '2001' and game.number == 3)
        self.assertIn('游戏一直提示「网络繁忙」', str(error))
        self.assertIn('「限定角色」（限时剧目）第 3 页，读到的 10 条先留着，还差 11 到 15 条', str(error))
        self.assertIn('过几分钟', known_cause(str(error)).action)
        self.assertEqual((result.read, self.stored(), game.place), ({}, [], HOME))
        self.assertEqual(self.left()['2001'][0], pulls('2001', self.ROWS['2001'][:10]))

    def test_a_busy_retry_still_stops_after_an_earlier_try_got_further(self):
        game = Game(self.ROWS)
        game.unread['2001', 3] = '页码'
        turn_to = game.turn_to
        game.turn_to = lambda pool: (turn_to(pool), setattr(game, 'limit', 0) if pool == '3001' else None)
        result, error = self.run_with(game)
        self.assertIn('停在「限定角色」第 1 页', str(error))
        self.assertIn('第 3 页的页码没有认清，读到的 10 条先留着', str(error))
        self.assertEqual((result.read, self.stored(), game.place), ({}, [], HOME))

    def test_a_pool_without_records(self):
        rows = {**self.ROWS, '1002': []}
        result, error = self.run_with(Game(rows))
        self.assertEqual((error, result.read['1002'], self.stored()), (None, 0, self.everything(rows)))
        _, error = self.run_with(Game({pool: [] for pool in self.ROWS}))
        self.assertEqual(error.kind, 'empty')

    def test_an_unreadable_first_page_is_not_an_empty_pool(self):
        game = Game(self.ROWS)
        game.unread['1001', 1] = '第 2 行的名字'
        _, error = self.run_with(game)
        self.assertIn('「常驻角色」（固定剧目）第 1 页的第 2 行的名字没有认清', str(error))
        stats = summarize(self.stored(), self.store.partial(UID)).pools[2]
        self.assertEqual((stats.status, stats.total), ('没读全，还差几条不确定', 0))
        result, error = self.run_with(Game({**self.ROWS, '1001': []}))
        self.assertEqual((error, result.read['1001'], self.left()), (None, 0, {}))

    def test_a_changed_uid_cannot_leave_a_partial_pool(self):
        game = Game(self.ROWS)
        game.unread['2001', 2] = '页码'
        _, error = self.run_with(game, uid=lambda frame, task: UID if game.number == 1 else '5')
        self.assertEqual((str(error), self.store.accounts()), ('破幕记录里的 UID 前后不一致', []))

    def test_something_unexpected_after_the_icon_gets_no_second_click(self):
        game = Game(self.ROWS, importer.STAGE)
        turn_to = game.turn_to
        game.turn_to = lambda pool: (turn_to(pool), setattr(game, 'place', '别的画面'))
        with patch.object(game, 'send_reward_esc', side_effect=lambda guard: setattr(game, 'place', HOME)) as esc:
            _, error = self.run_with(game)
        self.assertEqual((str(error), len(game.clicks), esc.call_count), ('没有打开破幕记录', 1, 0))
        self.assertEqual(self.info[importer.PROGRESS], '没能退回大世界，请自己按 Esc 返回')

    def failed_import(self, game):
        with patch.object(importer.GachaRun, 'open_box', side_effect=RuntimeError('没有打开破幕记录')):
            _, error = self.run_with(game)
        self.assertEqual(str(error), '没有打开破幕记录')

    def test_retreat_stops_after_one_escape_into_unknown(self):
        game = Game(self.ROWS, importer.BOX)
        with patch.object(game, 'send_reward_esc', side_effect=lambda guard: setattr(game, 'place', None)) as esc:
            self.failed_import(game)
        self.assertEqual(esc.call_count, 1)

    def test_retreat_checks_each_layer(self):
        for place, count in ((importer.BOX, 3), (importer.SECOND, 1), (HOME, 0)):
            game = Game(self.ROWS, place)
            self.failed_import(game)
            self.assertEqual((game.place, game.escapes), (HOME, count))
            self.assertEqual(self.info[importer.PROGRESS], '打开破幕记录')

    def test_retreat_retries_an_unchanged_page_only_once(self):
        game = Game(self.ROWS, MENU)
        with patch.object(game, 'send_reward_esc') as esc:
            self.failed_import(game)
        self.assertEqual(esc.call_count, 2)

    def test_retreat_never_presses_while_the_page_keeps_changing_or_after_an_interruption(self):
        for change in ('来回变', '按下 F10，停止本次前台操作', '检测到手动操作键盘或鼠标'):
            importer.INTERRUPTIONS.clear()
            game = Game(self.ROWS, MENU)
            frames = game.next_frame

            def changed():
                frame = frames()
                if change == '来回变':
                    game.place = importer.STAGE if game.place == MENU else MENU
                else:
                    hard_stop(change)
                return frame

            game.next_frame = changed
            with self.subTest(change), patch.object(game, 'send_reward_esc') as esc:
                self.failed_import(game)
                esc.assert_not_called()

    def test_retreat_waits_for_the_page_to_finish_changing(self):
        """按完 Esc 后有零点几秒是换页动画，哪一页都认不出，不能当成退不回去。"""
        game, coming = Game(self.ROWS, importer.BOX), []
        press, frames = game.send_reward_esc, game.next_frame

        def animated(guard):
            press(guard)
            coming[:] = [game.place, game.now+.6]
            game.place = None

        def next_frame():
            if coming and game.now >= coming[1]:
                game.place = coming[0]
                coming.clear()
            return frames()

        game.next_frame = next_frame
        with patch.object(game, 'send_reward_esc', side_effect=animated) as esc:
            self.failed_import(game)
        self.assertEqual((game.place, esc.call_count), (HOME, 3))

    def test_the_page_closed_in_the_middle_stops_it_soon(self):
        game, shut = Game(self.ROWS), []
        frames = game.next_frame

        def closed():
            if len(game.clicks) == 6 and not shut:
                shut.append(game.now)
                game.place, game.ready = importer.STAGE, 1e9
            return frames()
        game.next_frame = closed
        _, error = self.run_with(game)
        self.assertEqual((str(error), game.place), ('破幕记录中途关掉了', HOME))
        self.assertLess(game.now-shut[0], 8)
        self.assertEqual({name for at, name in game.clicks if at == importer.STAGE}, {'gacha_records'})

    def test_stopped_with_nothing_new_leaves_the_file_alone(self):
        self.run_with(Game(self.ROWS))
        path = self.store.folder/f'{UID}.json'
        before = path.read_bytes()
        game = Game(self.ROWS)
        turn_to = game.turn_to
        game.turn_to = lambda pool: (turn_to(pool), pool == '1001' and setattr(game, 'uid', '5'))   # 前两个卡池读完后停下
        result, error = self.run_with(game)
        self.assertEqual((list(result.read), str(error)), (['2001', '3001'], '破幕记录里的 UID 前后不一致'))
        self.assertEqual(path.read_bytes(), before)
        # 两次保存可能落在同一毫秒，先把上次的时间改成很早，再看有没有更新。
        path.write_text(json.dumps({**json.loads(before), 'savedAt': 1000}), encoding='utf-8')
        self.run_with(Game(self.ROWS))
        self.assertGreater(self.store.load(UID)[1], 1)

    def test_no_key_after_someone_takes_over(self):
        game = Game(self.ROWS)
        frames = game.next_frame

        def taken():
            if len(game.clicks) > 3:
                raise hard_stop('检测到手动操作键盘或鼠标')
            return frames()
        game.next_frame = taken
        _, error = self.run_with(game)
        self.assertEqual((str(error), game.escapes, game.place), ('检测到手动操作键盘或鼠标', 1, importer.BOX))

    def test_another_uid_in_the_middle_is_not_mixed_in(self):
        game = Game(self.ROWS)
        turn_to = game.turn_to
        game.turn_to = lambda pool: (turn_to(pool), pool == '3001' and setattr(game, 'uid', '5'))
        result, error = self.run_with(game)
        self.assertEqual((str(error), self.store.accounts()), ('破幕记录里的 UID 前后不一致', [UID]))
        self.assertEqual(self.stored(), self.everything(self.ROWS, '2001'))

    def test_a_damaged_file_stops_it_and_stays(self):
        self.store.add(UID, pulls('2001', singles(1)))
        path = self.store.folder/f'{UID}.json'
        for text in ('{"uid":', '[]', '{"uid":"5","savedAt":1,"pulls":[]}', '{"uid":"100200300","savedAt":1,"pulls":[{}]}'):
            path.write_text(text, 'utf-8')
            game = Game(self.ROWS)
            _, error = self.run_with(game)
            self.assertEqual((error.kind, game.place, path.read_text('utf-8')), ('damaged', HOME, text))


@unittest.skipIf(importer is None, '需要 NumPy 与 OpenCV')
class StartTests(unittest.TestCase):
    """页面怎样把导入交给任务：启动、取消、别的任务正在运行。"""

    def setUp(self):
        self.task = NS(enabled=False, order=None, disable=Mock(side_effect=lambda: setattr(self.task, 'enabled', False)))
        self.controller = NS(starting=False, start=self.start, cancel_task=Mock(return_value=False))
        self.og = NS(app=NS(start_controller=self.controller), executor=NS(get_task_by_class_name=lambda name: self.task))
        self.after = lambda order: None

    def start(self, task):
        self.after(task.order)

    def run_it(self, stop=None, busy=False):
        with patch.dict(sys.modules, {'ok': NS(og=self.og)}), patch('src.start_queue.busy', return_value=busy):
            return importer.run('存处', lambda *_: None, stop or threading.Event())

    def test_the_task_brings_the_result(self):
        def done(order):
            order.result.uid = UID
            order.begun.set()
            order.over.set()
        self.after = done
        self.assertEqual(self.run_it(), importer.Result(UID))

    def test_another_task_is_running(self):
        self.assertEqual(self.run_it(busy=True).problem, PROBLEMS['busy'])
        self.assertIsNone(self.task.order)

    def test_the_game_does_not_come_up(self):
        self.assertEqual(self.run_it().problem, PROBLEMS['start'])

    def test_a_refusal_before_reading_keeps_its_own_reason(self):
        told = ('子会话操作已发出，但没有收到结果', '看清子会话是否已进入游戏后再点「一键导入」。')
        self.after = lambda order: setattr(order.result, 'problem', told)
        self.assertEqual(self.run_it().problem, told)
        stop = threading.Event()        # 随后点了取消，也不盖掉
        stop.set()
        self.assertEqual(self.run_it(stop).problem, told)

    def test_cancelled_while_waiting_and_while_reading(self):
        stop = threading.Event()
        stop.set()
        self.after = lambda order: setattr(self.controller, 'starting', True)
        self.controller.cancel_task.side_effect = lambda task: setattr(self.controller, 'starting', False) or True
        self.assertEqual(self.run_it(stop).problem, PROBLEMS['stopped'])
        self.task.disable.assert_not_called()
        self.controller.cancel_task.side_effect = None

        def reading(order):
            self.task.enabled = True
            order.begun.set()
            self.task.disable.side_effect = lambda: (setattr(order.result, 'problem', PROBLEMS['stopped']), order.over.set())
        self.after = reading
        self.assertEqual(self.run_it(stop).problem, PROBLEMS['stopped'])
        self.task.disable.assert_called_once()

    @unittest.skipUnless(HAS_OK, '需要 ok-script')
    def test_the_task_says_on_the_page_why_it_stopped(self):
        from ok import TaskDisabledException
        from src.tasks.GachaTask import GachaTask
        for outcome, problem in (
                ('抽卡记录导入完成，新增 3 条', ()), (TaskDisabledException(), PROBLEMS['stopped']),
                (GachaError('damaged'), PROBLEMS['damaged']), (GachaError('empty'), PROBLEMS['empty']),
                (RuntimeError('游戏一直提示「网络繁忙」：停在「限定武器」第 2 页'),
                 ('游戏一直提示「网络繁忙」', '停在「限定武器」第 2 页。过几分钟再点「一键导入」。')),
                (RuntimeError('没有打开破幕页'), ('没有打开破幕页', '回到大世界，再点「一键导入」。')),
                (RuntimeError('有卡池没有读出来：「常驻武器」（固定独白）第 1 页没有显示出来'),
                 ('有卡池没有读出来', '「常驻武器」（固定独白）第 1 页没有显示出来。还没抽过的卡池不用管；抽过的，再点一次「一键导入」。')),
                (RuntimeError('有卡池没有读全：「限定武器」（限时独白）第 1 页没有显示出来；「首演角色」（首演剧目）第 2 页没有翻过去，读到的 5 条先留着，还差 41 到 45 条'),
                 ('有卡池没有读全', '「限定武器」（限时独白）第 1 页没有显示出来；「首演角色」（首演剧目）第 2 页没有翻过去，读到的 5 条先留着，还差 41 到 45 条。'
                  '过几分钟再点「一键导入」，助手会从第一页重读。')),
                (RuntimeError('有卡池没有读全：「限定角色」（限时剧目）第 23 页的页码没有认清，读到的 110 条先留着，还差 31 到 35 条'),
                 ('有卡池没有读全', '「限定角色」（限时剧目）第 23 页的页码没有认清，读到的 110 条先留着，还差 31 到 35 条。'
                  '再点「一键导入」可从第一页重读。如果还停在这里，可把提示和遮住 UID 的本页截图发到交流群。'))):
            with self.subTest(outcome):
                native = NS()
                native.hwnd_window = NS(visible_monitors=[native])
                task = GachaTask(executor=NS(scene=None, interaction=NS(foreground_input=lambda: native)), app=None)
                order = task.order = importer.Order(None)
                failed = isinstance(outcome, Exception)
                work = Mock(side_effect=outcome) if failed else Mock(return_value=outcome)
                with patch.object(importer, 'GachaRun', return_value=NS(run=work)):
                    if failed:
                        with self.assertRaises(type(outcome)):
                            task.run()
                    else:
                        task.run()
                self.assertEqual((order.result.problem, order.over.is_set(), task.order), (problem, True, None))
                self.assertEqual(native.hwnd_window.visible_monitors, [])
                self.assertFalse(task.visible)

    def test_nothing_here_reads_game_files_or_talks_to_the_network(self):
        root = Path(importer.__file__).parents[1]
        for path in (*(root/'gacha').glob('*.py'), root/'tasks/GachaTask.py'):
            text = path.read_text('utf-8')
            for word in ('http', 'socket', 'urllib', 'requests', 'ssl', 'winreg', 'AppData', 'environ', 'subprocess', 'ctypes'):
                self.assertNotIn(word, text, path.name)


class RecordTests(unittest.TestCase):
    GAP = dict(page=3, why='没有翻过去', least=6, most=10, cut=True)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name)/'gacha')

    def pull(self, second, name='短剑', pool='2001'):
        return {'pool': pool, 'name': name, 'time': f'2026-12-20 10:00:{second:02}', 'star': 3, 'up': False}

    def fragments(self):
        part = self.store.partial(UID)['2001']
        return [part['pulls']]+[other['pulls'] for other in part.get('others', [])]

    def test_separate_readings_can_be_joined_by_a_third(self):
        rows = [self.pull(n) for n in range(15)]
        for window in (rows[:5], rows[10:], rows[:5]):
            self.store.keep(UID, '2001', window, self.GAP)
        self.assertCountEqual(self.fragments(), [rows[:5], rows[10:]])
        stats = summarize([], self.store.partial(UID)).pools[0]
        self.assertEqual(stats.staged, 10)
        self.store.keep(UID, '2001', rows[4:11], self.GAP)
        self.assertEqual(self.fragments(), [rows])

    def test_a_different_group_or_order_does_not_replace_a_reading(self):
        group = [self.pull(2, name) for name in ('甲', '乙', '甲')]
        rows = [self.pull(1), *group, self.pull(3)]
        for other in (group[1:], group[1:]+group[:1], [*group[:-1], dict(group[-1], up=True)], []):
            self.store.delete(UID)
            changed = [rows[0], *other, rows[-1], self.pull(4)]
            self.store.keep(UID, '2001', rows, self.GAP)
            self.store.keep(UID, '2001', changed, self.GAP)
            self.assertCountEqual(self.fragments(), [rows, changed])
            self.store.add(UID, changed, '2001')
            self.assertEqual(self.fragments(), [group])
            self.assertEqual(summarize(self.store.load(UID)[0], self.store.partial(UID)).total, len(changed))

    def test_the_oldest_group_may_start_halfway_through_a_ten(self):
        group = [self.pull(2, str(n)) for n in range(10)]
        old, new = [self.pull(1), *group], [*group[5:], self.pull(3)]
        for first, second in ((old, new), (new, old)):
            self.store.delete(UID)
            self.store.keep(UID, '2001', first, self.GAP)
            self.store.keep(UID, '2001', second, self.GAP)
            self.assertEqual(self.fragments(), [old+new[-1:]])
        self.store.keep(UID, '2001', group[:5]+new[-1:], self.GAP)
        self.assertCountEqual(self.fragments(), [old+new[-1:], group[:5]+new[-1:]])

    def test_removing_a_match_does_not_turn_the_next_group_into_a_page_edge(self):
        group = [self.pull(2, str(n)) for n in range(10)]
        rows = [self.pull(1), *group[5:], self.pull(3)]
        self.store.keep(UID, '2001', rows, self.GAP)
        for _ in range(2):
            self.store.add(UID, [self.pull(1), *group, self.pull(3)], '2001')
            self.assertEqual(self.fragments(), [group[5:]])

    def test_out_of_order_groups_do_not_join_at_one_end(self):
        old = [self.pull(n) for n in (1, 2, 3)]
        for order in ((3, 2, 4), (3, 4, 5, 4)):
            new = [self.pull(n) for n in order]
            self.store.delete(UID)
            self.store.keep(UID, '2001', old, self.GAP)
            self.store.keep(UID, '2001', new, self.GAP)
            self.assertCountEqual(self.fragments(), [old, new])

    def test_old_file_and_interrupted_write(self):
        rows = [self.pull(n) for n in range(20)]
        path = self.store.folder/f'{UID}.json'
        path.parent.mkdir()
        data = dict(uid=UID, savedAt=1234, pulls=[], partial={'2001': dict(pulls=rows[:10], gap=self.GAP)})
        path.write_text(json.dumps(data), 'utf-8')
        self.store.keep(UID, '2001', rows[5:15], self.GAP)
        with patch('src.gacha.records.os.replace', side_effect=OSError), self.assertRaises(GachaError):
            self.store.add(UID, rows[5:], '2001')
        self.store = Store(path.parent)
        self.assertEqual((self.store.load(UID)[0], self.fragments()), ([], [rows[:15]]))
        self.store.add(UID, rows[5:], '2001')
        self.assertEqual((self.store.load(UID)[0], self.fragments()), (rows[5:], [rows[:5]]))

    def test_random_windows_keep_every_pull_once(self):
        rng = random.Random(392)
        groups = [[self.pull(n, str(i)) for i in range(rng.choice((1, 1, 10)))] for n in range(60)]
        history = [row for group in groups for row in group]
        # 从任一组的最新一条往前读，读到一半也可能停下。
        windows = [(rng.randrange(max(0, end-25), end), end) for end, row in enumerate(history, 1)
                   if end == len(history) or row['time'] != history[end]['time']]
        rng.shuffle(windows)
        seen = set()
        for start, end in windows:
            self.store.keep(UID, '2001', history[start:end], self.GAP)
            seen.update(range(start, end))
            kept = [row for fragment in self.fragments() for row in fragment]
            self.assertCountEqual(kept, [history[i] for i in seen])

    def test_merge_only_adds(self):
        ten = [self.pull(1, str(n)) for n in range(10)]
        self.assertEqual(merge(ten, ten), ten)
        self.assertEqual(merge(ten, ten[4:]), ten)  # 游戏里只剩半组，留完整的
        self.assertEqual(merge(ten[4:], ten), ten)
        self.assertEqual(merge([self.pull(1)], [self.pull(1, '改名')]), [self.pull(1)])
        other, later = self.pull(1, pool='3001'), self.pull(5)
        self.assertEqual(merge([later], [other, self.pull(1)]), [self.pull(1), other, later])

    def test_one_file_per_uid(self):
        self.assertEqual(self.store.accounts(), [])
        self.assertEqual(self.store.load(UID), ([], 0))
        self.assertEqual(self.store.add(UID, [self.pull(1)]), 1)
        self.assertEqual(self.store.add('42', [self.pull(1), self.pull(2)]), 2)
        self.assertEqual(self.store.add(UID, [self.pull(2)]), 1)
        self.assertEqual(set(self.store.accounts()), {UID, '42'})
        self.assertEqual(self.store.load(UID)[0], [self.pull(1), self.pull(2)])
        self.assertEqual({path.name for path in self.store.folder.iterdir()}, {f'{UID}.json', '42.json'})
        self.store.delete('42')
        self.assertEqual(self.store.accounts(), [UID])

    def test_a_half_read_pool_stays_apart_until_it_is_whole(self):
        gap = dict(page=2, why='没有翻过去', least=1, most=5, cut=True)
        old, new = [self.pull(1)], [self.pull(second) for second in (5, 9)]
        self.store.add(UID, old)
        path = self.store.folder/f'{UID}.json'
        self.assertNotIn('partial', path.read_text('utf-8'))    # 都读全时，文件和以前一样
        self.assertTrue(self.store.keep(UID, '2001', new, gap))
        self.assertEqual((self.store.load(UID)[0], self.store.partial(UID)), (old, {'2001': {'pulls': new, 'gap': gap}}))
        self.assertFalse(self.store.keep(UID, '2001', new[1:], gap))    # 上次读到的更多
        self.store.add(UID, [self.pull(3, pool='3001')], '3001')
        self.assertEqual(list(self.store.partial(UID)), ['2001'])
        self.assertEqual(self.store.add(UID, [self.pull(4), *new], '2001'), 3)
        self.assertEqual((len(self.store.load(UID)[0]), self.store.partial(UID)), (5, {}))
        for broken in ('[]', '{"2001":{}}', '{"2001":{"pulls":[{}],"gap":{}}}', '{"2001":{"pulls":[],"gap":{}}}'):
            path.write_text('{"uid":"%s","savedAt":1,"pulls":[],"partial":%s}' % (UID, broken), 'utf-8')
            with self.subTest(broken), self.assertRaises(GachaError) as caught:
                self.store.partial(UID)
            self.assertEqual(caught.exception.kind, 'damaged')

    def test_a_failed_write_keeps_the_old_file(self):
        self.store.add(UID, [self.pull(1)])
        with patch('src.gacha.records.os.replace', side_effect=OSError), self.assertRaises(GachaError) as caught:
            self.store.add(UID, [self.pull(2)])
        self.assertEqual(caught.exception.kind, 'disk')
        self.assertEqual(self.store.load(UID)[0], [self.pull(1)])

    def test_no_error_names_the_file(self):
        """文件名就是 UID。没人接住的报错会整段写进日志，所以系统报错里的路径不能跟着出来。"""
        self.store.add(UID, [self.pull(1)])
        refused = PermissionError(13, '另一个程序正在使用此文件', str(self.store.folder/f'{UID}.json'))
        for broken, work, kind in (('Path.stat', self.store.accounts, 'damaged'),
                                   ('Path.read_text', lambda: self.store.load(UID), 'damaged'),
                                   ('os.replace', lambda: self.store.add(UID, [self.pull(2)]), 'disk'),
                                   ('Path.unlink', lambda: self.store.delete(UID), 'kept')):
            with self.subTest(broken):
                with patch('src.gacha.records.'+broken, side_effect=refused), self.assertRaises(GachaError) as caught:
                    work()
                self.assertEqual(caught.exception.kind, kind)
                self.assertNotIn(UID, ''.join(traceback.format_exception(caught.exception)))
        self.assertEqual(self.store.load(UID)[0], [self.pull(1)])


class StatsTests(unittest.TestCase):
    """期望值来自小程序 utils/view.js 对同一份编造记录的输出。"""

    @staticmethod
    def pulls(plan):
        """{卡池: [(名字, 第几抽出, 是否 UP)…, 末尾垫的抽数]}"""
        found = []
        for pool, (*golds, rest) in plan.items():
            stars = [star for name, count, up in golds for star in [('短剑', 3, False)]*(count-1)+[(name, 5, up)]]
            for order, (name, star, up) in enumerate(stars+[('短剑', 3, False)]*rest):
                time = f'2026-12-{order//1440+1:02} {order//60%24:02}:{order%60:02}:00'
                found.append({'pool': pool, 'name': name, 'time': time, 'star': star, 'up': up})
        return sorted(found, key=lambda pull: pull['time'])

    def test_same_numbers_as_the_mini_program(self):
        summary = summarize(self.pulls({
            '2001': [('红蔷薇', 34, True), ('海基', 62, False), ('灰姑娘', 38, True), ('灰姑娘', 18, True),
                     ('雾宁', 12, False), 41],
            '3001': [('石中流火之谜', 46, True), ('秩序与罚之谜', 22, False), ('血洗礼之谜', 58, True), 14],
            '1001': [('库拉蒂', 65, False), 7], '1002': [3], '4001': [('雷可司', 27, False), 23]}))
        self.assertEqual((summary.title, summary.note), ('小欧皇', '5 个 UP 花了 278 抽，按概率平均要 348 抽'))
        self.assertEqual([(number, name) for number, _, name in summary.scores],
                         [('470', '总抽数'), ('63%', '限定池 UP 占比'), ('10', '五星数'), ('50.7', '平均每个 UP 角色'),
                          ('63', '平均每把 UP 武器')])
        self.assertEqual([(s.pool.name, s.total, s.pity, s.since, s.status) for s in summary.pools], [
            ('限定角色', 205, 53, 41, 'UP 保底最多还差 47 抽'), ('限定武器', 140, 14, 14, 'UP 保底最多还差 66 抽'),
            ('常驻角色', 72, 7, 7, '五星保底最多还差 73 抽'), ('常驻武器', 3, 3, 3, '五星保底最多还差 77 抽'),
            ('首演角色', 50, 23, 23, '首演已抽满')])
        self.assertEqual([(g.name, g.pulls, g.tone, '满' if g.full else '歪' if g.off else '') for g in summary.golds], [
            ('雾宁', 12, 'low', '歪'), ('灰姑娘', 18, 'low', ''), ('灰姑娘', 38, 'low', '满'), ('血洗礼之谜', 58, 'mid', '满'),
            ('海基', 62, 'mid', '歪'), ('秩序与罚之谜', 22, 'low', '歪'), ('库拉蒂', 65, 'high', ''),
            ('石中流火之谜', 46, 'mid', ''), ('红蔷薇', 34, 'low', ''), ('雷可司', 27, 'mid', '')])
        self.assertEqual([gold.cycle for gold in summary.golds if gold.full], [
            [('海基', 62, True), ('灰姑娘', 38, False)], [('秩序与罚之谜', 22, True), ('血洗礼之谜', 58, False)]])

    def test_what_was_not_read_is_never_counted_as_known(self):
        """缺口后面第一个五星、第一个 UP 不知道一共用了几抽：写成「只多不少」，也不拿来算平均。"""
        plan = {'2001': [('红蔷薇', 34, True), ('海基', 62, False), ('灰姑娘', 38, True), ('雾宁', 12, False), 41]}
        rows, gap = self.pulls(plan), dict(page=23, why='没有翻过去', least=31, most=35, cut=True)
        for before, known in ((0, []), (40, rows[:40])):    # 以前一条没存过；存过的和这次读到的接不上
            summary = summarize(known, {'2001': {'pulls': rows[60:], 'gap': gap}})
            role = summary.pools[0]
            self.assertEqual([(gold.name, gold.count, gold.full) for gold in role.golds][:3],
                             [('雾宁', '12', False), ('灰姑娘', '38', False), ('海基', '36+', False)])
            self.assertEqual((role.total, role.since, role.pity, role.least), (before+127, 41, 53, False))
            self.assertEqual((role.status, summary.note), ('没读全，还差 31 到 35 条', '限定角色没读全，先按读到的算'))
            self.assertEqual((role.average, role.per_up), ((12+38+34*bool(before))/(2+bool(before)), 34 if before else None))
        late = summarize([], {'2001': {'pulls': rows[-50:], 'gap': gap}}).pools[0]    # 读到的里面没有 UP
        self.assertEqual((late.pity, late.least, late.per_up, late.average), (50, True, None, None))
        odd = summarize([], {'2001': {'pulls': rows, 'gap': {**gap, 'cut': False, 'most': 7}}}).pools[0]    # 一页没漏，抽数照算
        self.assertEqual((odd.status, odd.per_up, odd.least), ('没读全，可能少 7 条', 67, False))

    def test_nothing_yet(self):
        summary = summarize([])
        self.assertEqual((summary.title, summary.total, summary.golds), ('等待 UP', 0, []))
        self.assertEqual([number for number, *_ in summary.scores], ['0', '—', '0', '—', '—'])
        self.assertEqual({s.status for s in summary.pools}, {'还没有这个卡池的记录'})


if __name__ == '__main__':
    unittest.main()
