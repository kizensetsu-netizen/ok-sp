"""#143：重启后重新打开漫游页，核对上次没看清结果的足迹礼盒。

真的一键日常任务、总调度、漫游模块、读帧检查、网关和记录文件，只替换画面识别与键鼠。合成测试，不连接游戏。"""
import ast
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import cache
import importlib.util
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

try:
    import numpy as np
except ImportError:
    np = None
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.daily_plan import TIERS
from src.daily_flow.journal import ARCHIVE_DIR_NAME, ActionJournal, PendingArchiveError, archive_checked_record
from src.daily_flow.modules import pc_ui, roam
from src.daily_flow.modules.detective import DetectiveModule
from src.daily_flow.modules.reward_cycle import Counts
from src.daily_flow.modules.reward_types import (
    CLOSE, ESC, HOME, MENU, OVERLAY, PC, ROAM, TODO_TRAINING,
)
from src.daily_flow.modules.reward_ui import Profile
from src.daily_flow.window_retry import INTERRUPTIONS, blocked, hard_stop
from tests.test_daily_flow_estate import load_task
from tests.test_pending_records import Fixture, Kill, daily_record

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 26, 8, tzinfo=timezone(timedelta(hours=8)))
UID, OTHER = '100200300', '100200301'
SPOTS = {100: 342, 80: 429, 60: 515, 40: 601, 20: 688}
RECORD = 'daily-pending-roam.json'
LOST = object()     # 点击送达、游戏已发奖，助手没来得及核对
DROPPED = object()  # 点击没有生效


class Game:
    """假游戏。礼盒档位只由游戏自己改，助手只能打开页面、点按钮。"""

    def __init__(self, total=60, done=(20, 40), uid=UID):
        self.total, self.done, self.uid = total, set(done), uid
        self.page, self.landing, self.rows = HOME, ROAM, ()
        self.sent, self.shots, self.uids = [], 0, []
        self.uid_error = None              # 识别账号时抛出
        self.unreadable = self.covered = self.recovers = self.blank = False
        self.entry = 'shown'               # 主菜单的漫游入口：shown、missing、locked
        self.late, self.queue, self.gone = {}, [], []   # 第几次按键晚多少张画面才生效，None 是丢了
        self.native = None                 # 换成真的驱动时由用例给出
        self.refuse = self.fail = lambda number: None   # 第几次按键在按下前被拒、按下后出错
        self.on_shot = self.on_click = self.on_check = lambda *_: None

    def read_uid(self, frame):
        if not frame[0, 0, 0]:
            raise AssertionError('只能从漫游页的画面读账号')
        if self.uid_error:
            raise self.uid_error()
        return self.uids.pop(0) if self.uids else self.uid

    # 页面一律由真的 read_pc 和 read_roam 读出，这里只给模板命中、文字和像素。
    def hit(self, frame, features, spec, *_, **__):
        name = spec.name[len('sp_auto_'):]
        x, y, right, bottom = (round(v*n) for v, n in zip(spec.region, (1920, 1080)*2))
        center = (x+right)//2, (y+bottom)//2
        shown = {HOME: {'hud_h', 'hud_tab', 'hud_esc'}, MENU: {'menu_anchor', 'pass_entry', 'roam_entry'},
                 OVERLAY: {'obtained', 'close_text'}, ROAM: {'roam', 'foot'},
                 TODO_TRAINING: {'todo_training', 'training_on'} | (set() if self.unreadable else {'roam_off'}),
                 }.get(self.page, set())
        if self.blank:
            return None
        if self.page == MENU and self.entry != 'shown':
            shown = shown - {'roam_entry'}
            if name == 'menu_label' and self.entry == 'locked' and x == 720:
                return center
        if name in shown:
            return (559, 481) if name == 'roam_entry' else center
        if self.page != ROAM:
            return None
        if name == 'roam_claim':
            return (1542, 390) if self.rows and y <= 390 <= bottom else None
        tier = next((t for t, spot in SPOTS.items() if spot == center[1]), None)
        state = 'gift_locked' if tier and tier > self.total else 'gift_done' if tier in self.done else 'gift'
        return center if tier and name == state else None

    def look(self):
        """画面由什么决定。没有要画的内容时都算同一张。"""
        return self.page in (ROAM, TODO_TRAINING) and (
            self.page, self.covered, self.total, tuple(sorted(self.done)), bool(self.rows))

    def paint(self, frame):
        if self.page not in (ROAM, TODO_TRAINING):
            return
        light = 100 if self.covered else 200
        if self.page == TODO_TRAINING:
            frame[24:110, 26:222] = frame[205:276, 520:710] = light
            return
        frame[0, 0] = 1
        frame[191:281, 290:497] = light
        for tier, y in SPOTS.items():
            if tier <= self.total and tier not in self.done:
                frame[y-19:y+19, 309:347] = 200
                frame[y-27:y-15, 346:358] = 0, 0, 200
        if self.rows:
            frame[377:404, 1488:1503] = 200

    def number(self, crop, det):
        """足迹总数，单行识别。"""
        return [[(str(self.total), .5 if self.unreadable else .99)]]

    def words(self, frame, **_):
        """任务列表的文字，坐标换算回裁下来的那一块。"""
        height, width = frame.shape[:2]
        rows = self.rows or (('未完成', 20),)
        texts = [(rows[0][0], 700, 380), ('进度1/1' if self.rows else '进度0/1', 700, 432),
                 (f'+{rows[0][1]}', 1300, 390), ('领取' if self.rows else '前往', 1542, 390)]
        return [SimpleNamespace(name=text, x=(x-516)/1129*width, y=(y-285)/581*height, width=0, height=0)
                for text, x, y in texts]

    def press(self, key):
        self.sent.append(key)
        self.on_click(key)
        wait = self.late.get(len(self.sent), 0)
        if wait is None:
            self.gone.append(key)
        elif wait or self.queue:  # 按键按先后生效，后一下不会超过还没生效的前一下
            self.queue.append((max(self.shots + wait, self.queue[-1][0] + 3 if self.queue else 0), key))
        else:
            self.act(key)

    def arrive(self):
        due, self.queue = [k for n, k in self.queue if n <= self.shots], [q for q in self.queue if q[0] > self.shots]
        for key in due:
            self.act(key)

    def act(self, key):
        if key == ESC:
            self.page = {HOME: MENU, MENU: HOME, ROAM: MENU, TODO_TRAINING: MENU}.get(self.page, self.page)
        elif key == 'roam_entry':
            self.page = self.landing
        elif key == 'roam_tab':
            self.page = ROAM
        elif key == 'pass_entry':
            self.page = 'pass'
        elif key == 'footprint_claim':
            self.done.add(max(t for t in TIERS if t <= self.total and t not in self.done))
            self.page = OVERLAY
        elif key == CLOSE:
            self.page = ROAM

    @property
    def claims(self):
        return self.sent.count('footprint_claim')


PICTURES = OrderedDict()


def picture(game):
    """同样的画面只画一次。每次取图给独立的只读副本。"""
    key = game.look()
    if key not in PICTURES:
        frame = np.zeros((1080, 1920, 3), np.uint8)
        game.paint(frame)
        PICTURES[key] = frame
        if len(PICTURES) > 12:
            PICTURES.popitem(last=False)
    PICTURES.move_to_end(key)
    frame = PICTURES[key].copy()
    frame.flags.writeable = False
    return frame


@cache
def entry_class():
    """一键日常任务的源码只载入一次，每轮仍新建一个任务。"""
    return type(load_task()[0])


class Native:
    """方法名和参数与 LiveInput 一致，见 StandInTests。"""

    def __init__(self, game):
        self.game, self.target, self.size = game, 7, (1920, 1080)
        self.hwnd_window = SimpleNamespace(hwnd=7, visible_monitors=[])

    def check(self):
        self.game.on_check()
        return True

    def send_reward_esc(self, guard):
        self.send(ESC, guard)

    def send_reward_point(self, action, point, guard):
        self.send(action, guard)

    def send(self, key, guard):
        guard()
        self.game.refuse(len(self.game.sent)+1)
        self.game.press(key)
        self.game.fail(len(self.game.sent))


class Executor:
    """属性名与 OK TaskExecutor 一致，见 StandInTests。"""

    def __init__(self, game):
        native = game.native or Native(game)
        self.game, self._last_frame_time = game, 0
        self.interaction = SimpleNamespace(foreground_input=lambda: native)
        self.method = SimpleNamespace(hwnd_window=native.hwnd_window)
        self.feature_set = SimpleNamespace(check_size=lambda _: True, feature_exists=lambda _: True, feature_dict={
            f'sp_auto_{name}': SimpleNamespace(mat=np.full((40, 120, 3), 200, np.uint8)) for name in ('roam', 'todo_training')})
        self.ocr_lib = lambda name: SimpleNamespace(ocr=game.number)
        self.exit_event, self.check_enabled = SimpleNamespace(is_set=lambda: False), lambda: None

    def next_frame(self):
        self.game.shots += 1
        self.game.arrive()
        self.game.on_shot(self.game.shots)
        self._last_frame_time += 1
        return picture(self.game)


@contextmanager
def swapped(modules):
    """只换回自己放进去的模块。patch.dict 会把期间首次载入的模块一起清掉，每轮都要重新编译。"""
    kept = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    try:
        yield
    finally:
        for name, old in kept.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def stop_types():
    names = entry_class().run.__globals__
    return names['FinishedException'], names['TaskDisabledException']


def play(game, folder, now=lambda: NOW, *, fail_unchecked=False, **config):
    """从真的一键日常入口跑一轮，只开足迹。返回日报。"""
    task = entry_class()()
    task.config = dict(task.default_config)
    task.executor = Executor(game)
    task.config = {key: False if type(value) is bool else value for key, value in task.config.items()}
    task.config.update({'自动执行授权': True, '城中漫游/足迹': True, **config})
    task.show_results = Mock()
    task.ocr = game.words
    task.wait_window_ready = lambda *_: game.recovers
    clock = Mock(wraps=datetime)
    clock.now.side_effect = lambda *_: now()
    journal = ActionJournal(folder / 'daily-pending.json', folder / 'estate-pending.txt')

    def archive(*args, **kwargs):
        # 原核对用例要求逐字节保留无结论的记录，模拟仅未核对归档写入失败。
        # 核对有依据时走真实归档。新一轮用例允许两种归档。
        if fail_unchecked and kwargs.get('status') == '已归档，结果未核对':
            raise PendingArchiveError('未核对归档写入失败')
        return archive_checked_record(*args, **kwargs)

    entry = {'ActionJournal': lambda: journal,
             'load_local_profiles': lambda: {k: Profile(execution_scope=PC) for k in ('reputation', 'achievement', 'roam', 'detective')}}
    errors = ModuleType('ok.task.exceptions')
    errors.FinishedException, errors.TaskDisabledException = stop_types()
    INTERRUPTIONS.clear()
    with patch('src.daily_flow.journal.archive_checked_record', archive), \
            patch.dict(type(task).run.__globals__, entry), \
            swapped({errors.__name__: errors}), patch.object(roam, 'datetime', clock, create=True), \
            patch('src.daily_flow.journal._now', lambda: now().isoformat(timespec='seconds')), \
            patch('src.daily_flow.daily_checkpoint_runtime.DEFAULT_CHECKPOINT_PATH', folder.parent / 'resume.json'), \
            patch('src.daily_flow.battle_mode.ensure_simple'), \
            patch('src.daily_flow.mode_prompt.next_frame', lambda task, take: take()), \
            patch.object(pc_ui, 'unique_hit', game.hit), patch.object(pc_ui, 'hud_key', lambda *_: None), \
            patch.object(pc_ui, '_estate_home', lambda *_: False), \
            patch.object(roam, 'uid', lambda frame, _: game.read_uid(frame), create=True):
        task.run()
    return task.show_results.call_args.args[0]


def crash(folder):
    """子进程入口：点下礼盒后进程立刻没了。"""
    game = Game()

    def die(key):
        if key == 'footprint_claim':
            os._exit(9)
    game.on_click = die
    play(game, Path(folder))
    os._exit(1)


class Refused:
    """第 number 次按键第一次要按下时拒绝，之后窗口恢复。"""

    def __init__(self, number, error):
        self.number, self.error, self.hits = number, error, 0

    def __call__(self, number):
        if number == self.number and not self.hits:
            self.hits += 1
            raise self.error()


def lost_focus():
    return blocked('所选窗口不在前台，已停止输入。')


def released_badly():
    return OSError('松开按键失败')


class DriverCases:
    """按键和页面路线。用简单驱动和真的 LiveInput 各跑一遍。"""

    def setUp(self):
        super().setUp()
        self.addCleanup(INTERRUPTIONS.clear)
        self.path, self.now = self.dir / RECORD, NOW

    def play(self, game, **config):
        return play(game, self.dir, lambda: self.now, **config)

    def leave(self, outcome=LOST, **state):
        """上一轮点下 60 档后中断，沿用它实际写下的记录。返回（重启后的游戏，记录原文）。"""
        game = Game(**state)

        def die(key):
            if key == 'footprint_claim':
                raise Kill()
        game.on_click = die
        with self.assertRaises(Kill):
            self.play(game)
        raw = self.path.read_bytes()
        again = Game(**{**state, 'done': (20, 40, 60) if outcome is LOST else (20, 40)})
        return again, raw

    def settled(self, raw, evidence):
        self.assertFalse(self.path.exists())
        result, = (self.dir / ARCHIVE_DIR_NAME).glob('*.result.json')
        detail = json.loads(result.read_bytes())
        self.assertEqual((result.parent / detail['archived_file']).read_bytes(), raw)
        self.assertIn(evidence, detail['basis'])
        self.assertNotIn('人工', detail['note'])

    def locked(self, report, raw, game, *, opened=True, reason=''):
        self.assertTrue(report.pending)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(self.archived(), [])
        self.assertEqual(game.claims, 0)
        self.assertEqual(game.sent, [ESC, 'roam_entry', ESC, ESC] if opened else [])
        self.assertIn(reason, '\n'.join(report.notes))
        self.assertIn('足迹旧记录没有自动核对', '\n'.join(report.notes))

    def test_claimed_after_restart_is_settled_without_another_click(self):
        game, raw = self.leave()
        report = self.play(game)
        self.settled(raw, '60 档已领取')
        self.assertEqual(game.claims, 0)
        self.assertEqual(game.sent, [ESC, 'roam_entry', ESC, ESC, ESC, 'roam_entry', ESC])   # 最后停在主菜单
        self.assertFalse(report.pending)
        self.assertEqual((report.verified_count, report.modules[0].verified_actions), (0, 0))
        self.assertIn('足迹 60 档的旧记录已核对：已领取。', report.notes)

    def test_still_claimable_is_settled_then_claimed_once_by_the_normal_flow(self):
        game, raw = self.leave(DROPPED)
        seen = []
        game.on_click = lambda key: seen.append((key, self.path.exists()))
        report = self.play(game)
        self.settled(raw, '60 档仍可领取')
        self.assertIn('现在仍可领取，按上次没有领到处理', '\n'.join(report.notes))
        self.assertEqual(game.claims, 1)
        # 核对期间原记录一直在。点礼盒时在的是本轮新写的那一笔。
        self.assertEqual(seen, [(ESC, True), ('roam_entry', True), (ESC, True), (ESC, True), (ESC, False),
                                ('roam_entry', False),
                                ('footprint_claim', True), (CLOSE, True), (ESC, False)])
        self.assertEqual((report.pending, report.verified_count), (False, 1))

    def test_page_left_open_is_reopened_before_it_counts(self):
        game, raw = self.leave()
        game.page = ROAM
        self.play(game)
        self.assertEqual(game.sent[:3], [ESC, 'roam_entry', ESC])
        self.settled(raw, '60 档已领取')

    def test_training_tab_is_switched_first(self):
        game, raw = self.leave()
        game.landing = TODO_TRAINING
        self.play(game)
        self.assertEqual(game.sent[:4], [ESC, 'roam_entry', 'roam_tab', ESC])
        self.settled(raw, '60 档已领取')

    def test_not_back_at_the_menu_stops_the_round(self):
        game, raw = self.leave()
        original = game.press

        def press(key):
            original(key)
            if game.sent[-2:] == ['roam_entry', ESC]:
                game.page = 'elsewhere'
        game.press = press
        report = self.play(game, 侦探行令=True)
        self.assertEqual((self.path.read_bytes(), self.archived(), game.claims), (raw, [], 0))
        self.assertEqual(game.sent, [ESC, 'roam_entry', ESC])
        self.assertTrue(report.round_stopped)
        self.assertIn('核对中途停止', '\n'.join(report.notes))

    def test_f10_or_focus_loss_while_checking_stops_the_round(self):
        for signal in (lambda: hard_stop('按下 F10，停止本次前台操作'), lambda: blocked('窗口被遮挡')):
            for shot in (3, 5, 7):    # 菜单、漫游页读数、退出时
                with self.subTest(str(signal()), shot=shot):
                    game, raw = self.leave()

                    def stop(count):
                        if count == shot:
                            raise signal()
                    game.on_shot = stop
                    report = self.play(game, 侦探行令=True)
                    self.assertTrue(report.pending)
                    self.assertTrue(report.round_stopped)
                    self.assertEqual((self.path.read_bytes(), self.archived(), game.claims), (raw, [], 0))
                    self.assertNotIn('pass_entry', game.sent)
                    self.assertIn('核对中途停止', '\n'.join(report.notes))
                    self.path.unlink()

    def kept_and_went_on(self, report, game, raw):
        self.assertTrue(report.pending)
        self.assertEqual((self.path.read_bytes(), self.archived(), game.claims), (raw, [], 0))
        self.assertEqual(game.sent, [ESC, 'roam_entry', ESC, ESC, ESC, 'pass_entry'])
        self.assertIn('已退回大世界', '\n'.join(report.notes))
        self.assertEqual(set(report.locks), {RECORD})

    def stopped(self, report, game, raw, sent):
        self.assertTrue(report.pending)
        self.assertTrue(report.round_stopped)
        self.assertEqual((self.path.read_bytes(), self.archived()), (raw, []))
        self.assertEqual(game.sent, sent)
        self.assertIn('核对中途停止', '\n'.join(report.notes))

    def test_unreadable_page_is_left_and_the_other_items_go_on(self):
        game, raw = self.leave()
        game.unreadable = True
        self.kept_and_went_on(self.play(game, fail_unchecked=True, 侦探行令=True), game, raw)

    def test_unreadable_training_tab_is_left_too(self):
        game, raw = self.leave()
        game.landing, game.unreadable = TODO_TRAINING, True
        self.kept_and_went_on(self.play(game, fail_unchecked=True, 侦探行令=True), game, raw)

    def test_header_seen_through_the_world_or_menu_is_not_a_page_to_leave(self):
        reader = roam.LeaveReader('roam')
        for shown in ((1, None, None), (None, 1, None), (None, None, 1)):
            self.assertIsNone(reader(None, None, lambda *_: self.fail('不该再认标题'), *shown))

    def test_flickering_numbers_are_left_and_the_other_items_go_on(self):
        game, raw = self.leave()

        def flicker(count):
            if game.page == ROAM:
                game.total = 60 + count % 2
        game.on_shot = flicker
        self.kept_and_went_on(self.play(game, fail_unchecked=True, 侦探行令=True), game, raw)

    def test_unreadable_page_under_a_popup_gets_no_blind_key(self):
        game, raw = self.leave()
        game.unreadable = game.covered = True
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry'])
        game = Game()
        game.unreadable = True
        with patch.object(roam, 'dialog_buttons', lambda _: True):
            self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry'])

    def test_unknown_page_without_a_menu_stops(self):
        game, raw = self.leave()
        game.landing = 'elsewhere'
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry'])

    def test_entry_click_without_effect_is_not_followed_by_a_key(self):
        game, raw = self.leave()
        game.landing = MENU
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry'])

    def test_late_esc_is_waited_for_instead_of_sent_again(self):
        # 第 3 次按键：从漫游页退出。第一段等 52 张，收尾再看几张，都还没生效。
        game, raw = self.leave()
        game.late = {3: 80}
        self.kept_and_went_on(self.play(game, fail_unchecked=True, 侦探行令=True), game, raw)

    def test_late_esc_from_the_menu_is_not_sent_again(self):
        game, raw = self.leave()
        game.late = {4: 80}
        self.kept_and_went_on(self.play(game, fail_unchecked=True, 侦探行令=True), game, raw)

    def test_late_esc_that_never_lands_stops(self):
        for press in (3, 4):
            with self.subTest(press=press):
                game, raw = self.leave()
                game.late = {press: 9999}
                self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry', ESC, ESC][:press])
                self.path.unlink()

    def test_world_seen_before_the_late_esc_lands_is_not_home_yet(self):
        # 打开菜单的 Esc 晚到：等待期间一直是大世界，不能当作已经退回。
        game, raw = self.leave()
        game.late = {1: 80}
        report = self.play(game, fail_unchecked=True, 侦探行令=True)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(game.sent, [ESC, ESC, ESC, 'pass_entry'])   # 晚到的打开菜单，退回，再由行令打开
        self.assertIn('已退回大世界', '\n'.join(report.notes))
        self.path.unlink()
        game, raw = self.leave()
        game.late = {1: 9999}
        self.stopped(self.play(game, fail_unchecked=True, 侦探行令=True), game, raw, [ESC])

    def test_one_stray_frame_does_not_count_as_the_esc_landing(self):
        game, raw = self.leave()
        game.late, after = {3: 9999}, []

        def flash(_):
            if len(game.sent) == 3:
                after.append(1)
                game.page = MENU if len(after) == 70 else ROAM
        game.on_shot = flash
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry', ESC])
        self.assertGreater(len(after), 80)

    def test_tab_click_without_effect_is_not_followed_by_a_key(self):
        game, raw = self.leave()
        game.landing, game.late = TODO_TRAINING, {3: 9999}
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry', 'roam_tab'])

    def test_late_esc_sent_by_the_cleanup_before_the_check_began(self):
        """停在漫游页，开头 36 次读数一直跳，收尾先退到主菜单，再退出的 Esc 迟到。"""
        game, raw = self.leave()
        game.page, game.late = ROAM, {2: 50}
        game.on_shot = lambda shot: setattr(game, 'total', 60 + (shot % 2 if shot < 39 else 0))
        report = self.play(game, fail_unchecked=True, 侦探行令=True)
        self.assertEqual((self.path.read_bytes(), self.archived()), (raw, []))
        self.assertEqual(game.sent, [ESC, ESC, ESC, 'pass_entry'])
        self.assertIn('已退回大世界', '\n'.join(report.notes))

    def test_menu_without_a_matched_entry_is_still_left(self):
        for entry in ('missing', 'locked'):
            with self.subTest(entry=entry):
                game, raw = self.leave()
                game.unreadable = True

                def hide(key):
                    if game.sent.count(ESC) == 2:
                        game.entry = entry
                game.on_click = hide
                self.kept_and_went_on(self.play(game, fail_unchecked=True, 侦探行令=True), game, raw)
                self.path.unlink()

    def test_focus_lost_before_any_key_skips_only_this_item(self):
        game, raw = self.leave()
        game.page, game.recovers, lost = 'elsewhere', True, []

        def lose():
            if not lost:
                lost.append(1)
                raise lost_focus()
        game.on_check = lose
        report = self.play(game, fail_unchecked=True, 侦探行令=True)
        self.assertEqual((game.sent, self.path.read_bytes()), ([], raw))
        self.assertIn('没有按键', '\n'.join(report.notes))
        self.assertNotIn('核对中途停止', '\n'.join(report.notes))

    def test_world_that_only_flashes_is_not_confirmed(self):
        for odd in (0, 1):
            with self.subTest(odd=odd):
                game, raw = self.leave()
                game.on_shot = lambda shot: setattr(
                    game, 'blank', len(game.sent) == 4 and game.page == HOME and shot % 2 == odd)
                self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry', ESC, ESC])
                self.path.unlink()

    def test_world_that_only_flashes_after_a_read_error_is_not_confirmed(self):
        for odd in (0, 1):
            with self.subTest(odd=odd):
                game, raw = self.leave()

                def shake(shot):
                    game.blank = shot % 2 == odd
                    if shot == 3:
                        raise OSError('松开按键失败')
                game.on_shot = shake
                self.stopped(self.play(game, 侦探行令=True), game, raw, [])
                self.path.unlink()

    def test_popup_error_while_reading_needs_the_world_confirmed(self):
        """取帧时会自动点「模式切换」弹窗。点到一半出错，不能当作什么都没按。"""
        for start, sent in ((HOME, [ESC, 'pass_entry']), ('elsewhere', [])):
            with self.subTest(start=start):
                game, raw = self.leave()
                game.page = start

                def fail(shot):
                    if shot == 3:
                        raise OSError('松开按键失败')
                game.on_shot = fail
                report = self.play(game, fail_unchecked=True, 侦探行令=True)
                self.assertEqual((game.sent, self.path.read_bytes()), (sent, raw))
                self.assertEqual('核对中途停止' in '\n'.join(report.notes), not sent)
                self.path.unlink()

    def test_without_a_record_the_same_keys_are_sent_as_before(self):
        for start, keys in ((HOME, [ESC, 'roam_entry', 'footprint_claim', CLOSE, ESC]),
                            (MENU, ['roam_entry', 'footprint_claim', CLOSE, ESC]),
                            (ROAM, ['footprint_claim', CLOSE, ESC]),
                            (TODO_TRAINING, ['roam_tab', 'footprint_claim', CLOSE, ESC])):
            with self.subTest(start=start):
                game = Game()
                game.page = start
                self.play(game)
                self.assertEqual(game.sent, keys)

    def test_left_open_on_the_training_tab(self):
        game, raw = self.leave()
        game.page = TODO_TRAINING
        self.play(game)
        self.assertEqual(game.sent[:5], ['roam_tab', ESC, 'roam_entry', ESC, ESC])
        self.settled(raw, '60 档已领取')

    def test_f10_or_takeover_while_leaving_an_unreadable_page_stops(self):
        for shown in (40, 61, 63, 65):      # 还在等读数；开始认标题；确认页面；按 Esc 前复读
            with self.subTest(shown=shown):
                game, raw = self.leave()
                game.unreadable, seen = True, []

                def stop(_):
                    seen.append(game.page == ROAM)
                    if sum(seen) == shown:
                        raise hard_stop('按下 F10，停止本次前台操作')
                game.on_shot = stop
                game.recovers = True
                self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry'])
                self.assertEqual(sum(seen), shown)
                self.path.unlink()

    def test_focus_that_comes_back_leaves_the_page_and_goes_on(self):
        for recovers in (True, False):
            with self.subTest(recovers=recovers):
                game, raw = self.leave()
                game.recovers, lost = recovers, []

                def lose(_):
                    if game.page == ROAM and not lost:
                        lost.append(1)
                        raise blocked('窗口被遮挡')
                game.on_shot = lose
                report = self.play(game, fail_unchecked=True, 侦探行令=True)
                if recovers:
                    self.kept_and_went_on(report, game, raw)
                else:
                    self.stopped(report, game, raw, [ESC, 'roam_entry'])
                self.path.unlink()

    def test_start_page_not_recognised_is_only_skipped_as_before(self):
        game, raw = self.leave()
        game.page = 'elsewhere'
        report = self.play(game, fail_unchecked=True, 侦探行令=True)
        self.assertEqual((game.sent, self.path.read_bytes()), ([], raw))
        self.assertNotIn('核对中途停止', '\n'.join(report.notes))
        self.assertGreater(len(report.modules), 1)
        self.assertNotIn('前序步骤停止', report.modules[1].note)

    def test_focus_lost_just_before_the_press_goes_on(self):
        for number in (1, 2, 3, 4):     # 开菜单、点入口、退出漫游、退出菜单
            with self.subTest(number=number):
                game, raw = self.leave()
                game.refuse, game.recovers = Refused(number, lost_focus), True
                report = self.play(game, fail_unchecked=True, 侦探行令=True)
                self.assertEqual(game.refuse.hits, 1)
                self.went_on(report, game, raw)
                self.path.unlink()

    def went_on(self, report, game, raw):
        self.assertEqual((self.path.read_bytes(), self.archived(), game.claims), (raw, [], 0))
        self.assertEqual(game.sent[-2:], [ESC, 'pass_entry'])
        # 第一下就被拒时什么都没按过，不用退。
        self.assertIn('已退回大世界' if len(game.sent) > 2 else '没有按键', '\n'.join(report.notes))
        self.assertNotIn('核对中途停止', '\n'.join(report.notes))

    def test_error_after_the_press_waits_and_never_presses_twice(self):
        keys = [ESC, 'roam_entry', ESC, ESC]
        for number in (1, 2, 3, 4):
            with self.subTest(number=number):
                game, raw = self.leave()
                game.fail, game.late = Refused(number, released_badly), {number: 9999}
                self.stopped(self.play(game, 侦探行令=True), game, raw, keys[:number])
                self.path.unlink()

    def test_focus_lost_after_the_press_still_waits_for_that_key(self):
        game, raw = self.leave()
        game.recovers, game.late, lost = True, {3: 9999}, []

        def lose(_):
            if len(game.sent) == 3 and not lost:
                lost.append(1)
                raise lost_focus()
        game.on_shot = lose
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry', ESC])
        self.assertTrue(lost)

    def test_other_refusals_are_not_taken_as_unpressed(self):
        game, raw = self.leave()
        game.refuse = Refused(3, lambda: RuntimeError('坐标不一致'))
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry'])


@unittest.skipIf(np is None, '需要 NumPy')
class RoamPendingTests(DriverCases, Fixture):
    """加上只看记录、日期、账号和归档的用例。它们与用哪种驱动无关，只跑一遍。"""

    def test_killed_process_then_new_process(self):
        for arrived in (True, False):
            with self.subTest(arrived=arrived):
                done = subprocess.run([sys.executable, '-c', 'import sys; from tests.test_roam_pending import crash; '
                                       'crash(sys.argv[1])', str(self.dir)], cwd=ROOT, capture_output=True)
                self.assertEqual(done.returncode, 9, done.stderr[-800:])
                game = Game(done=(20, 40, 60) if arrived else (20, 40))
                self.assertFalse(self.play(game).pending)
                self.assertEqual((game.claims, self.path.exists()), (0 if arrived else 1, False))

    def test_claimed_by_hand_is_not_counted_as_ours(self):
        game, raw = self.leave(DROPPED)
        game.done.add(60)
        report = self.play(game)
        self.settled(raw, '60 档已领取')
        self.assertEqual((game.claims, report.verified_count), (0, 0))
        result, = (self.dir / ARCHIVE_DIR_NAME).glob('*.result.json')
        self.assertIn('不区分是助手还是玩家领的', json.loads(result.read_bytes())['note'])

    def test_later_progress_the_same_day_does_not_matter(self):
        game, raw = self.leave()
        game.total, self.now = 100, NOW.replace(day=27, hour=3)
        self.assertFalse(self.play(game).pending)
        self.settled(raw, '60 档已领取')
        self.assertEqual(game.claims, 2)    # 100、80 是新到的档位，60 不再点

    def test_new_round_files_yesterdays_record_without_claiming_success(self):
        game, raw = self.leave()
        self.now += timedelta(days=1)
        report = self.play(game)
        self.settled(raw, '未确认游戏到账')
        self.assertFalse(report.pending or report.verified_count or game.claims)
        self.assertIn('roam_entry', game.sent)
        self.assertIn('不是同一个游戏日', '\n'.join(report.notes))

    def test_another_day_or_unclear_hour_opens_nothing(self):
        game, raw = self.leave()
        for when in (NOW + timedelta(days=1), NOW.replace(day=27, hour=5), NOW.replace(day=27, hour=4, minute=30),
                     NOW - timedelta(hours=1), NOW - timedelta(days=1)):
            with self.subTest(when=when):
                self.now = when
                self.locked(self.play(game, fail_unchecked=True), raw, game, opened=False, reason='不是同一个游戏日')

    def test_written_day_must_agree_with_the_time_of_the_record(self):
        game, raw = self.leave()
        changed = self.write(RECORD, {**json.loads(raw), 'created_at': '2026-12-25T08:00:00+08:00'})
        self.locked(self.play(game, fail_unchecked=True), changed, game, opened=False, reason='不是同一个游戏日')

    def test_fewer_points_than_before_keeps_the_record(self):
        game, raw = self.leave(total=75)
        game.total = 65
        self.locked(self.play(game, fail_unchecked=True), raw, game, reason='对不上')

    def test_claim_made_in_the_unclear_hour_cannot_be_matched(self):
        self.now = NOW.replace(hour=4, minute=30)
        game, raw = self.leave()
        self.assertIn('游戏日 未确认', json.loads(raw)['expected_effect'])
        self.now = NOW
        self.locked(self.play(game, fail_unchecked=True), raw, game, opened=False)

    def test_reset_while_checking_keeps_the_record(self):
        self.now = NOW.replace(hour=3, minute=59)
        game, raw = self.leave()
        game.on_click = lambda key: setattr(self, 'now', NOW.replace(hour=5))
        self.locked(self.play(game, fail_unchecked=True), raw, game, reason='换了游戏日')

    def test_page_already_reset_keeps_the_record_even_if_the_clock_says_same_day(self):
        game, raw = self.leave()
        for total, done in ((0, ()), (40, (20, 40)), (60, (20,)), (60, (40, 60)), (100, ())):
            with self.subTest(total=total, done=done):
                game = Game(total, done)
                self.locked(self.play(game, fail_unchecked=True), raw, game, reason='对不上')

    def test_other_or_unreadable_account_keeps_the_record(self):
        for outcome in (LOST, DROPPED):
            game, raw = self.leave(outcome)
            for uids in ([OTHER, OTHER], [None, None], [UID, OTHER], [OTHER, UID], [UID, None]):
                with self.subTest(uids=uids):
                    game.sent, game.uids, game.page = [], list(uids), HOME
                    self.locked(self.play(game, fail_unchecked=True), raw, game, reason='账号不同或没读清')
            self.path.unlink()

    def test_missing_or_damaged_salt_is_never_recreated(self):
        game, raw = self.leave()
        salt = self.dir / 'gift.salt'
        for change in (lambda: salt.write_bytes(b''), salt.unlink):
            change()
            game.sent, game.page = [], HOME
            self.locked(self.play(game, fail_unchecked=True), raw, game, reason='账号不同或没读清')
        self.assertFalse(salt.exists())

    def test_account_unread_when_claiming_still_claims_but_is_not_checked_later(self):
        game, raw = self.leave(uid=None)
        self.assertIn('账号 未读到', json.loads(raw)['expected_effect'])
        game.uid = UID
        self.locked(self.play(game, fail_unchecked=True), raw, game, opened=False, reason='没有可核对的')

    def test_text_engine_failure_does_not_stop_a_normal_claim(self):
        game = Game()
        with patch.object(roam, 'account_mark', side_effect=ValueError):
            report = self.play(game)
        self.assertEqual((game.claims, report.pending, report.verified_count), (1, False, 1))

    def test_records_that_do_not_name_one_tier_are_left_alone(self):
        game, raw = self.leave()
        entry = json.loads(raw)
        good = entry['expected_effect']
        self.assertRegex(good, r'^足迹礼盒 60 档，足迹 60，已领 40/20，游戏日 cn:2026-12-26，账号 [0-9a-f]{24}$')
        for effect in ('等待界面回执', good + '。', good.replace('60 档', '80 档'), good.replace('60 档', '40 档'),
                       good.replace('60 档', '50 档'), good.replace('40/20', '100/20'), good.replace('40/20', ''),
                       good.replace('60 档', '６０ 档')):
            with self.subTest(effect=effect):
                changed = self.write(RECORD, {**entry, 'expected_effect': effect})
                game.sent = []
                self.locked(self.play(game, fail_unchecked=True), changed, game, opened=False)

    def test_task_row_claim_is_not_guessed_from_the_list(self):
        game = Game(40, (20, 40))
        game.rows = (('任务甲', 20),)

        def die(key):
            if key == 'roam_claim':
                raise Kill()
        game.on_click = die
        with self.assertRaises(Kill):
            self.play(game)
        raw = self.path.read_bytes()
        self.assertEqual(json.loads(raw)['expected_effect'], '等待界面回执')
        game = Game(60, (20, 40))
        self.locked(self.play(game, fail_unchecked=True), raw, game, opened=False)

    def test_damaged_record_blocks_everything(self):
        self.path.write_bytes(b'{')
        game = Game(done=(20, 40, 60))
        self.assertTrue(self.play(game).pending)
        self.assertEqual((game.sent, self.path.read_bytes()), ([], b'{'))

    def test_record_replaced_while_checking_is_not_archived(self):
        game, raw = self.leave()
        other = {**json.loads(raw), 'token': 'roam:roam-9:456', 'action_id': 'roam-9'}
        game.on_click = lambda key: self.write(RECORD, other)
        report = self.play(game)
        self.assertTrue(report.pending)
        self.assertEqual(json.loads(self.path.read_bytes()), other)
        self.assertEqual((game.claims, self.archived()), (0, []))

    def test_record_gone_while_checking_stops_the_round(self):
        game, raw = self.leave()
        game.on_click = lambda key: self.path.unlink(missing_ok=True)
        report = self.play(game, 侦探行令=True)
        self.assertEqual((game.claims, self.archived()), (0, []))
        self.assertNotIn('pass_entry', game.sent)
        self.assertTrue(report.round_stopped)

    def test_only_this_record_is_unlocked(self):
        game, raw = self.leave()
        mail = self.write('daily-pending-mail.json', daily_record(expected_page='reward_mail'))
        report = self.play(game, fail_unchecked=True)
        self.settled(raw, '60 档已领取')
        self.assertEqual((self.dir / 'daily-pending-mail.json').read_bytes(), mail)
        self.assertTrue(report.pending)
        self.assertEqual(set(report.locks), {'daily-pending-mail.json'})

    def test_unattributed_record_beside_it_allows_no_input(self):
        game, raw = self.leave()
        self.write('daily-pending.json', daily_record(module_id='unknown', action_id='x', token='unknown:x:1'))
        before = self.tree()
        self.assertTrue(self.play(game).pending)
        self.assertEqual((self.tree(), game.sent), (before, []))

    def test_crash_while_archiving_never_loses_the_record(self):
        for step in ('copy_written', 'result_written', 'guard_written', 'moved', 'checked'):
            with self.subTest(step=step):
                game, raw = self.leave()

                def die(now, step=step):
                    if now == step:
                        raise Kill()
                with patch('src.daily_flow.journal._crash_point', die), self.assertRaises(Kill):
                    self.play(game)
                copies = [p for p in self.dir.rglob('daily-pending-roam*.json') if p.read_bytes() == raw]
                self.assertTrue(copies)
                game = Game(done=(20, 40, 60))
                self.play(game)
                self.assertEqual(game.claims, 0)
                self.assertFalse(self.path.exists())
                for item in sorted(self.dir.rglob('daily-pending*')):
                    item.unlink()

    def test_cannot_archive_keeps_the_lock(self):
        game, raw = self.leave()
        with patch('src.daily_flow.journal._write_new_bytes', side_effect=OSError):
            report = self.play(game)
        self.assertTrue(report.pending)
        self.assertEqual((self.path.read_bytes(), game.claims), (raw, 0))

    def test_no_authorization_or_switched_off_reads_nothing(self):
        game, raw = self.leave()
        for config in ({'自动执行授权': False}, {'城中漫游/足迹': False}):
            self.play(game, fail_unchecked=True, **config)
            self.assertEqual((game.sent, game.shots, self.path.read_bytes()), ([], 0, raw))

    def test_record_holds_no_account_number(self):
        _, raw = self.leave()
        self.assertNotIn(UID.encode(), raw)

    def test_text_engine_failure_while_checking_skips_only_this_item(self):
        game, raw = self.leave()
        game.uid_error = lambda: ValueError('识别引擎出错')
        report = self.play(game, fail_unchecked=True, 侦探行令=True)
        self.locked_and_went_on(report, raw, game)

    def locked_and_went_on(self, report, raw, game):
        self.assertTrue(report.pending)
        self.assertEqual((self.path.read_bytes(), self.archived(), game.claims), (raw, [], 0))
        self.assertEqual(game.sent, [ESC, 'roam_entry', ESC, ESC, ESC, 'pass_entry'])
        self.assertIn('账号不同或没读清', '\n'.join(report.notes))
        self.assertNotIn('核对中途停止', '\n'.join(report.notes))

    def test_stop_at_the_same_point_ends_the_whole_daily(self):
        for kind in stop_types():
            with self.subTest(kind=kind.__name__):
                game, raw = self.leave()
                game.uid_error = kind
                with self.assertRaises(kind):
                    self.play(game, 侦探行令=True)
                self.assertEqual((self.path.read_bytes(), self.archived()), (raw, []))
                self.assertEqual(game.sent, [ESC, 'roam_entry', ESC, ESC])
                self.path.unlink()

    def test_f10_at_the_same_point_stops_the_round(self):
        game, raw = self.leave()
        game.uid_error = lambda: hard_stop('按下 F10，停止本次前台操作')
        report = self.play(game, 侦探行令=True)
        self.assertEqual((self.path.read_bytes(), self.archived()), (raw, []))
        self.assertEqual(game.sent, [ESC, 'roam_entry', ESC, ESC])
        self.assertTrue(report.round_stopped)

    def test_stop_while_reading_the_account_before_a_claim_sends_no_click(self):
        for kind in stop_types():
            with self.subTest(kind=kind.__name__):
                game = Game()
                game.uid_error = kind
                with self.assertRaises(kind):
                    self.play(game)
                self.assertEqual((game.claims, self.path.exists()), (0, False))
        game = Game()
        game.uid_error = lambda: hard_stop('按下 F10，停止本次前台操作')
        self.play(game)
        self.assertEqual((game.claims, self.path.exists()), (0, False))


@unittest.skipIf(np is None, '需要 NumPy')
class NextModuleTests(Fixture):
    """不管从哪一页开始、画面怎么跳、哪一次按键迟到或丢失，下一项开始时都不能有还没生效的键。"""
    STARTS = {'大世界': {}, '主菜单': dict(page=MENU), '主菜单没认出入口': dict(page=MENU, entry='missing'),
              '主菜单未解锁': dict(page=MENU, entry='locked'), '从大世界打开也没有入口': dict(entry='missing'),
              '漫游': dict(page=ROAM), '漫游读不清': dict(page=ROAM, unreadable=True),
              '打开后读不清': dict(unreadable=True), '历练页签': dict(page=TODO_TRAINING),
              '历练页签读不清': dict(page=TODO_TRAINING, unreadable=True), '打开后是历练': dict(landing=TODO_TRAINING),
              '奖励弹层': dict(page=OVERLAY), '认不出': dict(page='elsewhere')}

    @staticmethod
    def steady(game):
        return lambda shot: None

    @staticmethod
    def early(game):
        """开头一直跳，之后稳定。"""
        entry = game.entry

        def shake(shot):
            odd = shot < 40 and shot % 2
            game.total, game.entry = 60 + odd, 'missing' if odd else entry
        return shake

    @staticmethod
    def always(game):
        entry = game.entry

        def shake(shot):
            game.total, game.entry = 60 + shot % 2, 'missing' if shot % 2 else entry
        return shake

    @staticmethod
    def gaps(game):
        """每三张有一张认不出。"""
        return lambda shot: setattr(game, 'blank', shot % 3 == 0)

    def round(self, raw, salt, state, reads, late):
        for item in sorted(self.dir.rglob('*'), reverse=True):
            item.unlink() if item.is_file() else item.rmdir()
        self.write(RECORD, raw)
        self.write('gift.salt', salt)
        game = Game(done=(20, 40, 60))
        for name, value in state.items():
            setattr(game, name, value)
        shake, shown, starts = reads(game), [], []

        def shot(number):
            shake(number)
            shown.append(None if game.blank else game.page)
        game.on_shot, game.late = shot, late
        real = roam.RoamModule.run

        def begin(module, *args, **options):
            if type(module) not in (roam.RoamModule, DetectiveModule):
                return real(module, *args, **options)
            starts.append((list(game.sent), game.queue + game.gone, shown[-2:]))
            return module.result(ModuleStatus.COMPLETED, Counts(), True, '')
        with patch.object(roam.RoamModule, 'run', begin), patch.object(DetectiveModule, 'run', begin):
            report = play(game, self.dir, 侦探行令=True)
        self.assertTrue(starts or report.round_stopped)
        self.bad += [(sent, waiting, last) for sent, waiting, last in starts
                     if sent and (waiting or last != [HOME, HOME])]
        return game, starts

    def test_nothing_is_on_its_way_and_the_world_is_confirmed(self):
        game = Game()

        def die(key):
            if key == 'footprint_claim':
                raise Kill()
        game.on_click = die
        with self.assertRaises(Kill):
            play(game, self.dir)
        raw, salt = (self.dir / RECORD).read_bytes(), (self.dir / 'gift.salt').read_bytes()
        went_on = stopped = 0
        self.bad = []
        for name, state in self.STARTS.items():
            for reads in (self.steady, self.early, self.always, self.gaps):
                with self.subTest(start=name, reads=reads.__name__):
                    game, starts = self.round(raw, salt, state, reads, {})
                    self.assertTrue(starts)     # 没有按键迟到时，总能接着做
                    keys = len(game.sent)
                for number in range(1, keys + 1):
                    for wait in (20, 80, None):
                        with self.subTest(start=name, reads=reads.__name__, key=number, wait=wait):
                            _, starts = self.round(raw, salt, state, reads, {number: wait})
                            went_on, stopped = went_on + bool(starts), stopped + (not starts)
        print(f'迟到或丢失一次按键：接着做 {went_on} 种，停下 {stopped} 种')
        self.assertEqual(self.bad[:3], [], f'共 {len(self.bad)} 次开始下一项时，还有没生效的键或没确认大世界')
        self.assertTrue(went_on and stopped)


class Pad:
    """pynput 的键盘和鼠标。按下就交给假游戏，光标位置只记下来。"""
    spot = (0, 0)

    def __init__(self, game):
        self.game, self.down = game, []

    def modules(self):
        pad = self

        class Mouse:
            position = property(lambda _: pad.spot, lambda _, spot: setattr(pad, 'spot', tuple(spot)))
            press = staticmethod(lambda button: pad.press(pad.game.native.action))
            release = staticmethod(lambda button: pad.release())

        keyboard = ModuleType('pynput.keyboard')
        keyboard.Key, keyboard.Controller = {'esc': ESC}, lambda: SimpleNamespace(
            press=pad.press, release=lambda key: pad.release())
        mouse = ModuleType('pynput.mouse')
        mouse.Controller, mouse.Button = Mouse, SimpleNamespace(left='left')
        whole = ModuleType('pynput')
        whole.keyboard, whole.mouse = keyboard, mouse
        return {'pynput': whole, 'pynput.keyboard': keyboard, 'pynput.mouse': mouse}

    def press(self, key):
        self.down.append(key)
        self.game.press(key)

    def release(self):
        self.down.pop()
        self.game.fail(len(self.game.sent))


def load_live():
    """真的 estate_live 源码，只把系统接口换成替身。Linux 上没有 pywin32，也用这一份。"""
    try:
        import src.estate_live  # noqa: F401  Windows 上先载入真的依赖，别让它们记住替身
    except ImportError:
        pass
    names = ('psutil', 'pywintypes', 'win32api', 'win32con', 'win32gui', 'win32process', 'win32security',
             'ok.device.capture_methods.windows_graphics')
    stubs = {name: MagicMock() for name in names}
    stubs['pywintypes'].error = type('error', (Exception,), {})
    stubs[names[-1]].WindowsGraphicsCaptureMethod = object
    spec = importlib.util.spec_from_file_location('roam_pending_live', ROOT / 'src/estate_live.py')
    module = importlib.util.module_from_spec(spec)
    with swapped({**stubs, spec.name: module}):
        spec.loader.exec_module(module)
    return module


class RealDriver:
    """LiveInput 和 OK 的 PynputInteraction 都是真的，走到 pynput 才换成假游戏。"""

    @classmethod
    def setUpClass(cls):
        cls.live = load_live()

        class Driver(cls.live.LiveInput):
            def check(self):
                self.game.on_check()
                super().check()

            def click(self, *args, name=None, **kwargs):
                self.action = name  # 假游戏按动作名响应，不按坐标
                super().click(*args, name=name, **kwargs)
        cls.Driver = Driver

    def setUp(self):
        super().setUp()
        live = self.live
        self.checks, self.lose = [], lambda: False
        live.win32api.GetAsyncKeyState = lambda key: 0
        live.win32gui.GetForegroundWindow = self.foreground
        live.win32gui.WindowFromPoint = lambda spot: 7
        live.win32gui.ClientToScreen = lambda hwnd, spot: tuple(spot)
        live.win32gui.GetCursorPos = lambda: self.pad.spot
        self.enterContext(patch.object(live, 'host_input_ready', lambda _: True))
        self.enterContext(patch.object(live, '_reclaim_enabled', lambda: False))
        still = SimpleNamespace(sleep=lambda _: None, monotonic=time.monotonic)
        self.enterContext(patch.object(live, 'time', still))
        # OK 按下和松开之间也会等
        self.enterContext(patch.object(sys.modules[live.PynputInteraction.__module__], 'time', still))

    def foreground(self):
        return 999 if self.game.native.acting and self.lose() else 7

    def play(self, game, *modes, **config):
        native = object.__new__(self.Driver)
        native.target, native.size, native.identity = 7, (1920, 1080), 'game'
        native.is_background, native.acting, native.point, native._click_tol = False, False, None, 0
        native.hwnd_window = SimpleNamespace(hwnd=7, top_hwnd=7, top_offset_x=0, top_offset_y=0, visible_monitors=[])
        native.capture = SimpleNamespace(capture_hwnd=7, get_abs_cords=lambda x, y: (x, y))
        self.game, game.native, self.pad, native.game = game, native, Pad(game), game
        with swapped(self.pad.modules()), \
                patch.object(self.live.Window, 'identify', lambda _: 'game'):
            report = super().play(game, *modes, **config)
        self.assertEqual(self.pad.down, [])
        return report


@unittest.skipIf(np is None or not importlib.util.find_spec('ok'), '需要 NumPy 和 OK 输入库')
class RealDriverTests(RealDriver, DriverCases, Fixture):

    def test_focus_lost_just_before_the_press_goes_on(self):
        """一次按键里每一处前台核对都轮流失焦一次。"""
        for number in (1, 2, 3, 4):
            place = 0
            while True:
                place += 1
                game, raw = self.leave()
                game.recovers, seen, hits = True, [], []

                def lose():
                    if len(game.sent) == number-1 and not hits:
                        seen.append(1)
                        if len(seen) == place:
                            hits.append(1)
                            return True
                self.lose = lose
                report = self.play(game, fail_unchecked=True, 侦探行令=True)
                self.lose = lambda: False
                if not hits:
                    break
                with self.subTest(number=number, place=place):
                    self.went_on(report, game, raw)
                for item in sorted(self.dir.rglob('daily-pending*')):
                    item.unlink()
            for item in sorted(self.dir.rglob('daily-pending*')):
                item.unlink()
            self.assertGreaterEqual(place-1, 2 if number != 2 else 5)

    def test_other_refusals_are_not_taken_as_unpressed(self):
        game, raw = self.leave()
        stop = Refused(3, lambda: RuntimeError('窗口、进程或客户区发生变化，已停止输入。'))
        self.lose = lambda: stop(len(game.sent)+1)
        self.stopped(self.play(game, 侦探行令=True), game, raw, [ESC, 'roam_entry'])


class StandInTests(unittest.TestCase):
    def test_native_matches_live_input(self):
        tree = ast.parse((ROOT / 'src/estate_live.py').read_text(encoding='utf8'))
        live = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'LiveInput')
        real = {node.name: [a.arg for a in node.args.args] for node in live.body if isinstance(node, ast.FunctionDef)}
        for name in ('check', 'send_reward_esc', 'send_reward_point'):
            self.assertEqual(list(inspect.signature(getattr(Native, name)).parameters), real[name])
        kept = {node.attr for node in ast.walk(live) if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == 'self' and isinstance(node.ctx, ast.Store)}
        self.assertLessEqual({'target', 'size'}, kept)

    @unittest.skipUnless(importlib.util.find_spec('ok'), '需要 OK 运行环境')
    def test_executor_matches_ok(self):
        from ok.task.TaskExecutor import TaskExecutor
        source = inspect.getsource(TaskExecutor)
        for name in ('_last_frame_time', 'interaction', 'method', 'feature_set', 'exit_event'):
            self.assertRegex(source, rf'self\.{name}\b')
        for name in ('next_frame', 'check_enabled', 'ocr_lib'):
            self.assertTrue(callable(getattr(TaskExecutor, name)))


if __name__ == '__main__':
    unittest.main()
