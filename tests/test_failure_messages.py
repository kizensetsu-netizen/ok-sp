"""#149 统一失败提示：合成测试和离屏界面测试，不连接游戏。"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from threading import Event
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import patch

import numpy as np

from src import tasks
from src.daily_flow import activities
from src.daily_flow.actions import ActionGateway, WindowLeaseManager
from src.daily_flow.contracts import ActionPlan, EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.journal import ActionJournal, NoPendingJournal, PendingOperationError
from src.daily_flow.modules import coffee_reward
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.report import DailyReport, result_rows
from src.daily_flow.window_retry import INTERRUPTIONS, WindowTemporarilyBlocked, blocked, hard_stop

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = ('清空日志', '清日志', '删除', '重装', '重新运行任务', '重跑')
SECRETS = {
    'windows': 'C:\\Users\\Some One (work)\\ok-sp\\configs\\x.json',
    'unix': '/home/someone/ok-sp/reports',
    'uid': 'UID：12345 6789',
    'digits': '700123456',
    'name': '昵称：夜航星',
    'token': 'token=abcDEF123456789',
    'mail': 'night.star@example.com',
    'ocr': '识别到：亲爱的玩家您好，本期活动奖励，请尽快领取附件',
    'long': '长文本' * 40,
}
LEAKS = ('Some One', 'work', 'someone', '12345', '6789', '700123456', '夜航星', 'abcDEF', 'night.star', 'example.com',
         '亲爱的', '本期活动', '请尽快', '长文本长文本')


def failure():
    from src.daily_flow import failure as module
    return module


def load_activity(case):
    """用替身 OK 导入真实 ActivityTask；info_set 与 OK 一样写入 info。"""
    class Base:
        def __init__(self):
            self.default_config, self.config_type, self.info, self.logs = {}, {}, {}, []

        def info_set(self, key, value):
            self.info[key] = value

        def log_info(self, text):
            self.logs.append(text)

        def log_warning(self, text, screenshot=False):
            self.logs.append(text)

    ok, kit = ModuleType('ok'), ModuleType('ok.ui.qt.kit')
    shown = []
    ok.BaseTask = Base
    ok.og = NS(my_app=NS(ready=NS(emit=lambda frame, view: shown.append(view))))
    kit.icon = lambda name: name
    modules = {'ok': ok, 'ok.ui.qt.kit': kit}
    # 只还原替身涉及的键。整表回滚会删掉执行期间首次导入的模块，
    # 但父包和其他模块仍引用原对象，下次导入就会产生两份单例。
    for name in (*modules, 'src.tasks.BaseSPTask'):
        if name in sys.modules:
            case.addCleanup(sys.modules.__setitem__, name, sys.modules[name])
        else:
            case.addCleanup(sys.modules.pop, name, None)
    case.enterContext(patch.object(tasks, 'BaseSPTask', None, create=True))
    sys.modules.update(modules)
    sys.modules.pop('src.tasks.BaseSPTask', None)
    spec = importlib.util.spec_from_file_location('test_failure_activity', ROOT / 'src/tasks/ActivityTask.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, shown


class TaskDisabledException(Exception):
    """与 OK 的同名异常一致：按类型名识别。"""


class CoffeeRunTests(unittest.TestCase):
    """真实 CoffeeTask.run → run_activity → claim_once；只替换画面识别、时钟和输入驱动。"""

    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.journal = ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')
        self.module, self.shown = load_activity(self)
        self.enterContext(patch.object(self.module, 'ActionJournal', lambda: self.journal))
        self.enterContext(patch.object(self.module, 'acquire_window_lease', WindowLeaseManager().acquire))
        self.now = 0.
        self.enterContext(patch.object(activities, 'monotonic', lambda: self.now))
        self.enterContext(patch.object(activities, 'unique_hit', lambda *a: None))
        self.clicks, self.on_click, self.check = [], None, lambda: None

    def task(self, states, config=None, rewards=None):
        window = NS(hwnd=7, visible_monitors=[])
        test = self

        class Native:
            hwnd_window, target, size, point = window, 7, (1920, 1080), None

            def check(self):
                test.check()

            def click_client(self, key, point, guard):
                guard()
                if test.on_click:
                    test.on_click(key)
                self.point = point
                try:
                    guard()
                finally:
                    self.point = None
                test.clicks.append(key)

        stream = iter(states)

        class Player:
            last = {'page': 'unknown'}

            def step(self, frame, task, hit):
                Player.last = next(stream, Player.last)
                return dict(Player.last)

        task = self.module.CoffeeTask()
        task.player, task.templates = Player, ()
        native = Native()
        executor = NS(method=NS(hwnd_window=window), feature_set=NS(check_size=lambda f: True), _last_frame_time=0,
                      check_enabled=lambda **k: None, exit_event=Event(), interaction=NS(foreground_input=lambda: native))
        task.executor = executor

        def next_frame():
            executor._last_frame_time += 1
            return np.zeros((1080, 1920, 3), np.uint8)

        def sleep(seconds):
            self.now += seconds
        task.next_frame, task.sleep, task.ocr = next_frame, sleep, lambda **k: []
        task.config = {**task.default_config, **(config or {})}
        if rewards is not None:
            feed = iter(rewards)
            last = [None]

            def read(*args, **kwargs):
                last[0] = next(feed, last[0])
                return last[0]
            self.enterContext(patch.object(coffee_reward, 'read_reward', read))
        return task

    def go(self, task, error=None):
        if error:
            with self.assertRaises(error) as caught:
                task.run()
            self.error = caught.exception
        else:
            task.run()
        line = str(task.info['结果'])
        for word in FORBIDDEN:
            self.assertNotIn(word, line)
        return line

    BEANS = {'page': 'beans', 'click': (1506, 277), 'label': '冰块', 'cards': ('ice',)}
    RESULT = {'page': 'result', 'won': True, 'again': None, 'next': None, 'last': None, 'exit': None, 'layout': 'two'}
    READY = coffee_reward.Reward('ready', 260, 20, (1298, 988), 0)
    PAID = coffee_reward.Reward('paid', 240, 0, None, 20000)

    def paid_states(self):
        return [{'page': 'beans'}, self.RESULT]

    def test_focus_lost_shows_actual_rechecks_and_limit(self):
        def check():
            raise blocked('所选窗口不在前台，已停止输入。')
        self.check = check
        line = self.go(self.task([]))
        self.assertTrue(line.startswith('咖啡工坊 · 启动阶段｜窗口失焦：'), line)
        self.assertIn('窗口复核 3/3 次', line)
        self.assertIn('｜建议：把游戏窗口切回前台', line)
        self.assertEqual(self.clicks, [])

    def test_manual_takeover_keeps_the_original_exception(self):
        def check():
            raise hard_stop('按下 F10，停止本次前台操作')
        self.check = check
        line = self.go(self.task([]), RuntimeError)
        self.assertEqual(str(self.error), '按下 F10，停止本次前台操作')
        self.assertIn('｜手动接管：按下 F10', line)
        self.assertEqual(len(self.shown), 1)

    def test_takeover_is_read_from_the_signal_not_the_text(self):
        def check():
            raise hard_stop('连续多次尝试归位光标仍发生偏移，停止点击。')
        self.check = check
        self.assertIn('｜手动接管：连续多次尝试归位光标', self.go(self.task([]), RuntimeError))

    def test_a_stale_takeover_signal_is_not_reused(self):
        INTERRUPTIONS.hard_stop = '按下 F10，停止本次前台操作'

        def check():
            raise RuntimeError('WGC 截图目标已切换，停止本次前台操作')
        self.check = check
        self.assertIn('｜运行停止：WGC 截图目标已切换', self.go(self.task([]), RuntimeError))

    def test_a_recovered_focus_loss_is_not_blamed_for_a_later_failure(self):
        calls = [0]

        def check():
            calls[0] += 1
            if calls[0] == 1:
                raise blocked('所选窗口不在前台，已停止输入。')
        self.check = check
        line = self.go(self.task([{'page': 'beans'}]))
        self.assertIn('「咖啡豆与杯型」｜等待超时', line)
        self.assertIn('窗口遮挡复核（最近一次）：1/3 次', self.shown[0].detail)

    def test_focus_loss_outside_the_recheck_loop_does_not_invent_retries(self):
        calls = [0]

        def check():
            calls[0] += 1
            if calls[0] == 2:
                raise blocked('所选窗口不在前台，已停止输入。')
        self.check = check
        line = self.go(self.task([{'page': 'beans'}]), WindowTemporarilyBlocked)
        self.assertIn('｜窗口失焦：所选窗口不在前台，已停止输入｜', line)
        self.assertNotIn('窗口复核', line)

    def test_unrecognised_page_before_and_after_a_click(self):
        self.assertIn('· 启动阶段｜页面未识别：启动后未认出活动画面', self.go(self.task([])))
        self.now = 0.
        states = [self.BEANS] * 4 + [{'page': 'unknown'}]
        line = self.go(self.task(states))
        self.assertEqual(self.clicks, ['activity_beans'])
        self.assertIn('· 「冰块」之后｜页面未识别：', line)

    def test_conflict_before_a_click_never_claims_it_was_clicked(self):
        changed = {**self.BEANS, 'label': '牛奶'}
        line = self.go(self.task([self.BEANS, self.BEANS, changed]), RuntimeError)
        self.assertEqual(self.clicks, [])
        self.assertIn('· 启动阶段｜识别冲突：咖啡订单或选中状态变化，未点击', line)
        self.assertNotIn('冰块', line + self.shown[0].detail)

    def test_one_unreadable_look_before_a_click_only_looks_again(self):
        unread = {'page': 'unknown'}
        half = {**self.BEANS, 'cards': ('ice', '?')}
        for blink in (unread, {'page': 'transition'}, half):
            with self.subTest(blink):
                self.now, self.clicks[:] = 0., []
                line = self.go(self.task([self.BEANS, self.BEANS, blink, self.BEANS, self.BEANS, self.BEANS, unread]))
                self.assertEqual(self.clicks, ['activity_beans'])
                self.assertIn('· 「冰块」之后｜页面未识别：', line)

    def test_looks_that_stay_unreadable_stop_without_a_click(self):
        line = self.go(self.task([self.BEANS, self.BEANS, {'page': 'unknown'}] * 4))
        self.assertEqual(self.clicks, [])
        self.assertIn('识别冲突：发送前复核未通过，没有再点击', line)

    def test_waiting_and_total_timeouts(self):
        self.assertIn('· 「咖啡豆与杯型」｜等待超时：画面在时限内没有变化', self.go(self.task([{'page': 'beans'}])))
        self.now = 0.
        line = self.go(self.task([{'page': 'beans'}], {'总超时（秒）': 10}), RuntimeError)
        self.assertIn('｜等待超时：达到总超时｜建议：在高级设置调大', line)

    def test_unconfirmed_reward_is_not_submitted(self):
        line = self.go(self.task(self.paid_states(), {'领取次数': 2}, [None]))
        self.assertIn('｜未提交：领奖按钮、价格或行程未确认，本笔未提交，已核验领取 0/2', line)
        self.assertEqual(self.clicks, [])
        self.assertFalse(self.journal.coffee_reward().has_pending())

    def test_unconfirmed_reward_names_the_item(self):
        task = self.task(self.paid_states(), {'领取次数': 2})
        with patch.object(coffee_reward, 'read_reward', lambda *args, why=None: why.append('空闲行程余额')):
            line = self.go(task)
        self.assertIn('｜未提交：领奖按钮、价格或行程未确认（空闲行程余额），本笔未提交，已核验领取 0/2', line)
        self.assertIn('空闲行程余额', task.info['领奖前复核'])
        self.assertEqual(self.clicks, [])
        self.assertFalse(self.journal.coffee_reward().has_pending())

    def test_submitted_but_not_seen_arriving(self):
        line = self.go(self.task(self.paid_states(), {'领取次数': 1}, [self.READY]), RuntimeError)
        self.assertEqual(self.clicks, ['coffee_claim'])
        self.assertIn('· 结算领奖｜已提交待核验：领奖已点击，未核验到账画面', line)
        self.assertIn('「待核验记录」', line)
        self.assertTrue(self.journal.coffee_reward().has_pending())
        self.assertEqual([view.prompted for view in self.shown], [True])  # 详情交给 #143 的提示，不另弹窗

    def test_claim_interrupted_before_the_click_is_unclear_not_submitted(self):
        def on_click(key):
            raise blocked('点击位置被遮挡，未点击。')
        self.on_click = on_click
        line = self.go(self.task(self.paid_states(), {'领取次数': 1}, [self.READY]), RuntimeError)
        self.assertEqual(self.clicks, [])
        self.assertIn('｜提交结果不明：领奖过程中断，无法确认是否已点击', line)
        self.assertNotIn('已提交', line)
        self.assertIn('先在游戏内核对，再到主界面左侧「待核验记录」处理这一笔，核对前不要重复领取', line)

    def test_record_kept_by_a_failed_journal_write_is_still_reported(self):
        def on_click(key):
            self.enterContext(patch.object(ActionJournal, 'mark_uncertain', side_effect=OSError('C:\\Users\\someone')))
            raise RuntimeError('坐标不一致')
        self.on_click = on_click
        line = self.go(self.task(self.paid_states(), {'领取次数': 1}, [self.READY]), OSError)
        self.assertIn('｜提交结果不明：', line)
        self.assertNotIn('someone', line)

    NO_RECORD = '没有留下待核验记录，重复领取不受保护；先在游戏内核对空闲行程和道具，确认前不要再启动'

    def claim(self, hook):
        """真实 claim_once：hook 在领奖点击送出时改动记录文件。"""
        path = self.journal.coffee_reward().path

        def on_click(key):
            if key == 'coffee_claim':
                hook(path)
        self.on_click = on_click
        task = self.task(self.paid_states(), {'领取次数': 1}, [self.READY] * 3 + [self.PAID])
        with self.assertRaises(Exception) as caught:
            task.run()
        self.error = caught.exception
        self.assertEqual(self.clicks, ['coffee_claim'])
        return task.info['结果']

    def test_a_clicked_claim_is_never_not_submitted_when_its_record_vanishes(self):
        line = self.claim(Path.unlink)
        self.assertIsInstance(self.error, PendingOperationError)
        self.assertIn('· 结算领奖｜提交结果不明：', line)
        self.assertNotIn('未提交', line)
        self.assertIn(self.NO_RECORD, line)
        self.assertEqual(len(self.shown), 1)
        self.assertIsNone(self.shown[0].record)

    def test_a_clicked_claim_is_doubtful_whatever_the_final_error_is(self):
        def broken(path):
            path.unlink()
            self.enterContext(patch.object(ActionJournal, 'mark_uncertain', side_effect=OSError('disk')))
        line = self.claim(broken)
        self.assertIsInstance(self.error, OSError)
        self.assertIn('· 结算领奖｜提交结果不明：', line)
        self.assertIn(self.NO_RECORD, line)

    def test_the_original_error_is_found_behind_a_later_record_error(self):
        def on_click(key):
            self.journal.coffee_reward().path.unlink()
            raise blocked('点击位置被遮挡，未点击。')
        self.on_click = on_click
        line = self.go(self.task(self.paid_states(), {'领取次数': 1}, [self.READY]), PendingOperationError)
        self.assertIn('｜提交结果不明：', line)
        self.assertIn('首次原因：窗口失焦：点击位置被遮挡，未点击', self.shown[0].detail)

    def test_a_replaced_record_does_not_read_as_not_submitted(self):
        def swap(path):
            data = json.loads(path.read_text(encoding='utf8'))
            path.write_text(json.dumps({**data, 'token': 'coffee:coffee_reward:1'}), encoding='utf8')
        line = self.claim(swap)
        self.assertIn('｜提交结果不明：', line)
        shown = self.shown[0]
        self.assertNotIn('未提交', shown.headline + shown.detail)
        self.assertIn('首次原因：运行停止：待核验记录在领奖期间被改动或无法读取', shown.detail)

    def test_a_new_record_alone_is_enough_for_doubt(self):
        for outcome in ('未确认活动画面，停止操作', RuntimeError('坐标不一致')):
            result = failure().coffee_result(outcome, {}, kept=True)
            self.assertIs(result.kind, failure().Kind.UNCLEAR)
            self.assertEqual(result.record, 'daily-pending-coffee.json')

    def test_a_corrupted_record_names_the_record_as_first_cause(self):
        line = self.claim(lambda path: path.write_text('{', encoding='utf8'))
        self.assertIn('｜提交结果不明：', line)
        self.assertIn('首次原因：运行停止：待核验记录在领奖期间被改动或无法读取', self.shown[0].detail)
        self.assertEqual(self.shown[0].record, 'daily-pending-coffee.json')

    def test_a_record_that_was_not_there_at_the_start_is_doubtful(self):
        message = '存在未核验的日常操作记录，禁止新的自动输入；请先人工核对（待核文件=configs/daily-pending.json（非日志））。'
        result = failure().coffee_result(PendingOperationError(message), {})
        self.assertIs(result.kind, failure().Kind.UNCLEAR)
        result = failure().coffee_result(PendingOperationError(message), {}, start={'daily-pending.json'})
        self.assertIs(result.kind, failure().Kind.NOT_SUBMITTED)
        result = failure().coffee_result(PendingOperationError('待核验记录无法读取，保留原记录并停止输入。'), {},
                                         start={'daily-pending.json'})
        self.assertIs(result.kind, failure().Kind.UNCLEAR)

    def test_an_old_coffee_record_in_the_shared_file_counts_as_there_at_the_start(self):
        record = self.journal.coffee_reward()
        record.begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程', mutating=True))
        record.path.rename(self.journal.path)
        line = self.go(self.task([], {'领取次数': 1}), PendingOperationError)
        self.assertIn('｜未提交：已有操作尚未核验', line)

    def test_first_cause_of_an_interrupted_claim_is_in_the_details(self):
        def on_click(key):
            self.check = covered
            covered()

        def covered():
            raise blocked('点击位置被遮挡，未点击。')
        self.on_click = on_click
        self.go(self.task(self.paid_states(), {'领取次数': 1}, [self.READY]), RuntimeError)
        self.assertIn('首次原因：窗口失焦：点击位置被遮挡，未点击', self.shown[0].detail)

    def test_verified_and_free_finish_need_no_window(self):
        line = self.go(self.task(self.paid_states(), {'领取次数': 1}, [self.READY] * 3 + [self.PAID]))
        self.assertIn('· 本轮结束｜已核验：领奖到账画面已核验，共消耗 20 点空闲行程（已核验 1/1 次）｜建议：无需操作', line)
        self.now = 0.
        line = self.go(self.task(self.paid_states()))
        self.assertIn('｜已结束：到达结算页，未领奖｜建议：想接着打下一关，打开「通关后进入下一关」，从营业列表启动', line)
        self.assertEqual(self.shown, [])

    def test_coffee_start_names_its_own_reward_before_global_and_broken_files(self):
        coffee = self.journal.coffee_reward()
        coffee.begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程'))
        self.journal.begin(ActionPlan('mail', 'mail_all', 'MAIL', 'mail_all', '领邮件'))
        self.journal.vine_shop().path.write_text('{', encoding='utf8')
        for count, expected in ((1, coffee.path), (0, self.journal.path)):
            line = self.go(self.task([], {'领取次数': count}), PendingOperationError)
            self.assertIn('未提交', line)
            self.assertIn(expected.name, str(self.error))
            self.assertEqual(self.shown[-1].record, expected.name)
            self.assertTrue(self.shown[-1].prompted)
        self.assertEqual(self.clicks, [])

    def test_migrated_trip_record_still_counts_as_an_existing_block(self):
        vine = self.journal.for_module('vine')
        vine.begin(ActionPlan('vine', 'vine_reward', 'result', 'vine_claim', '核对行程'))
        vine.path.rename(self.journal.path)
        line = self.go(self.task([], {'领取次数': 1}), PendingOperationError)
        self.assertIn('未提交', line)
        self.assertEqual(self.shown[-1].record, vine.path.name)

    def test_existing_record_blocks_and_points_to_the_manager(self):
        self.journal.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程',
                                                      mutating=True))
        line = self.go(self.task([], {'领取次数': 1}), PendingOperationError)
        self.assertIn('daily-pending-coffee.json', str(self.error))  # #143 靠原文定位，不改写
        self.assertIn('· 启动阶段｜未提交：已有操作尚未核验', line)
        self.assertIn('「待核验记录」', line)
        self.assertNotIn(str(self.dir), line)

    def test_unknown_error_stays_unknown(self):
        def check():
            raise RuntimeError('识别到 夜航星 ' + SECRETS['windows'])
        self.check = check
        line = self.go(self.task([]), RuntimeError)
        self.assertIn('｜原因未确定：没有可识别的原因（RuntimeError）', line)
        self.assertNotIn('夜航星', line)

    def test_user_stop_shows_a_line_without_a_window(self):
        def check():
            raise TaskDisabledException()
        self.check = check
        self.assertIn('｜手动接管：任务已手动停止', self.go(self.task([]), TaskDisabledException))
        self.assertEqual(self.shown, [])

    def test_display_failure_never_replaces_the_result(self):
        with patch.object(self.module, 'coffee_result', side_effect=ValueError('bad')):
            self.task([]).run()

            def check():
                raise hard_stop('按下 F10，停止本次前台操作')
            self.check = check
            with self.assertRaisesRegex(RuntimeError, 'F10'):
                self.task([]).run()

    def test_every_route_is_redacted(self):
        for name, secret in SECRETS.items():
            for outcome in (f'未知提示 {secret}', RuntimeError(secret), OSError(secret)):
                with self.subTest(name, outcome=type(outcome).__name__):
                    task = self.task([])
                    task.info.update({'当前操作': secret, '已核验领取': secret})
                    self.shown.clear()
                    task.show_outcome(outcome)
                    routes = [*map(str, task.logs), task.info['结果'], *map(repr, self.shown)]
                    self.assertEqual(len(self.shown), 1)
                    for leak in LEAKS:
                        self.assertNotIn(leak, ''.join(routes))


class Step:
    def __init__(self, module_id, title, order, *results):
        self.module_id, self.title, self.config_key, self.order = module_id, title, title, order
        self.evidence_level, self.results = EvidenceLevel.LIVE_VERIFIED, list(results)

    def run(self, task, lease, gateway):
        result = self.results.pop(0) if self.results else ModuleStatus.COMPLETED
        if callable(result) and not isinstance(result, type):
            result = result(gateway)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, ModuleResult):
            return result
        return ModuleResult(self.module_id, result, self.title, self.evidence_level, 1, 1, returned_home=True)


def outcome(status, note, title='邮件', **fields):
    return ModuleResult('mail', status, title, EvidenceLevel.LIVE_VERIFIED, note=note, returned_home=True, **fields)


class DailyTests(unittest.TestCase):
    """真实编排器跑模拟失败序列。"""

    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)

    def run_daily(self, *results, journal=None, ready=True, timeout=0, clock=lambda: 0.):
        task = NS(wait_window_ready=lambda lease, gateway: ready)
        steps = [Step('mail', '邮件', 30, *results), Step('roam', '城中漫游/足迹', 40)]
        gateway = ActionGateway(task, journal or NoPendingJournal())
        return DailyOrchestrator(task, steps, gateway, config={'自动执行授权': True, '总超时（秒）': timeout},
                                 lease_manager=WindowLeaseManager(), clock=clock).run()

    def view(self, report):
        view = report.to_observation()
        for word in FORBIDDEN:
            self.assertNotIn(word, view.headline + view.detail)
        return view

    @staticmethod
    def popup(gateway):
        return blocked('所选窗口不在前台，已停止输入。')

    def test_focus_lost_until_the_resume_limit(self):
        view = self.view(self.run_daily(*[self.popup] * 3))
        self.assertTrue(view.headline.startswith('一键日常 · 邮件｜窗口失焦：'), view.headline)
        self.assertIn('窗口恢复后继续 2/2 次', view.headline)
        self.assertEqual(view.note.count('被打断（'), 1)  # 两次打断合并成一条
        self.assertIn('首次原因：所选窗口不在前台', view.note)

    def test_merged_interruptions_keep_the_first_cause_and_the_last_count(self):
        def covered(gateway):
            return blocked('目标被遮挡，停止点击。')
        view = self.view(self.run_daily(self.popup, covered, ModuleStatus.COMPLETED))
        self.assertIn('「邮件」被打断（首次原因：所选窗口不在前台，已停止输入；之后：目标被遮挡，停止点击），窗口恢复后继续 2/2 次。',
                      view.note)
        self.assertIn('首次原因：窗口失焦：所选窗口不在前台，已停止输入；之后：目标被遮挡，停止点击', view.detail)

    def test_window_not_back_in_time(self):
        view = self.view(self.run_daily(self.popup, ready=False))
        self.assertIn('｜窗口失焦：窗口被打断后，在等待时限内没有恢复', view.headline)
        self.assertNotIn('继续 1/2', view.headline)  # 没有真正重进，不写成重试过

    def test_resumed_then_verified_keeps_first_cause_and_final_result(self):
        view = self.view(self.run_daily(self.popup, ModuleStatus.COMPLETED))
        self.assertIn('｜已核验：', view.headline)
        self.assertIn('首次原因：窗口失焦：所选窗口不在前台', view.detail)
        self.assertIn('次数：窗口恢复后继续 1/2 次', view.detail)

    def test_takeover(self):
        view = self.view(self.run_daily(lambda g: hard_stop('按下 F10，停止本次前台操作')))
        self.assertIn('一键日常 · 邮件｜手动接管：按下 F10', view.headline)

    def test_held_input_keeps_names_and_advice_in_daily_result(self):
        text = '检测到按键或鼠标按下（鼠标左键、Shift），停止输入。'
        view = self.view(self.run_daily(lambda g: hard_stop(text)))
        self.assertIn('手动接管：' + text.rstrip('。'), view.headline)
        self.assertIn('松开', view.headline)
        self.assertIn('按一下再松开', view.detail)

    def test_recognition_states(self):
        cases = [('未取得连续一致的页面证据，本项已停止', '页面未识别'), ('提交前复读与已确认页面不一致 3 次，未发送，本项已停止', '识别冲突'),
                 ('总超时，本项已停止', '等待超时'),
                 ('未确认稳定主界面或主菜单的城中动向入口（起始页未知；读取 8 帧，只读复核 3 轮），未发送输入。', '页面未识别'),
                 ('领取阶段停止：用户接管或手动停止；最后确认页：纪事页；预期：提交前确认可领取按钮；未发出领取，本项已停止', '手动接管')]
        for note, kind in cases:
            with self.subTest(note):
                self.assertIn(f'｜{kind}：', self.view(self.run_daily(outcome(ModuleStatus.FAILED, note))).headline)
        self.assertIn('邮件（领取）', self.view(self.run_daily(outcome(ModuleStatus.FAILED, cases[-1][0]))).headline)

    def test_program_errors_are_named_by_type_only(self):
        view = self.view(self.run_daily(KeyError('夜航星')))
        self.assertIn('｜原因未确定：运行异常（KeyError）', view.headline)
        view = self.view(self.run_daily(RuntimeError('动作前页面或目标变化，本次未发送。')))
        self.assertIn('｜识别冲突：动作前页面或目标变化，本次未发送', view.headline)
        view = self.view(self.run_daily(outcome(ModuleStatus.FAILED, 'RuntimeError，本项已停止')))
        self.assertIn('｜原因未确定：', view.headline)
        view = self.view(self.run_daily(outcome(ModuleStatus.FAILED, '')))
        self.assertIn('｜原因未确定：没有给出原因', view.headline)
        view = self.view(self.run_daily(outcome(ModuleStatus.FAILED, '某种新的说明')))
        self.assertIn('｜运行停止：某种新的说明', view.headline)

    def test_uncertain_claims_only_say_submitted_with_evidence(self):
        def text(note, **fields):
            return self.view(self.run_daily(outcome(ModuleStatus.UNCERTAIN, note, **fields))).headline
        self.assertIn('｜已提交待核验：', text('领取后复核阶段停止：x；已发出领取，结果未核验，保留待核验记录，领取结果不明，未重试'))
        self.assertIn('｜已提交待核验：', text('漫游领取后复核 44 帧未确认到账（x），领取结果不明，未重试'))
        # 历练在点击之前就把回执记为已提交，动作数不能当作已发出的证据。
        for line in (text('历练领取结果不明，未重试', actions=1), text('未取得连续一致的页面证据，领取结果不明，未重试')):
            self.assertIn('｜提交结果不明：', line)
            self.assertNotIn('已提交', line)
        line = text('领取阶段停止：x；未发送领取，保留待核验记录，领取结果不明，未重试')
        self.assertIn('｜未提交：领取没有发出', line)
        self.assertIn('「待核验记录」', line)

    def journal(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return ActionJournal(Path(folder.name) / 'daily-pending.json', Path(folder.name) / 'estate-pending.txt')

    def test_record_from_an_earlier_round_links_to_that_record(self):
        journal = self.journal()
        journal.begin(ActionPlan('mail', 'mail_all', 'MAIL', 'mail_all', '领取', mutating=True))
        view = self.view(self.run_daily(journal=journal))
        self.assertIn('一键日常 · 开始前｜未提交：上轮操作尚未核验', view.headline)
        self.assertEqual(view.record, 'daily-pending.json')
        self.assertNotIn(str(journal.path.parent), repr(view))

    def test_record_left_mid_round_takes_priority_over_an_earlier_failure(self):
        journal = self.journal()

        def leave(gateway):
            journal.begin(ActionPlan('mail', 'mail_all', 'MAIL', 'mail_all', '领取', mutating=True))
            return outcome(ModuleStatus.FAILED, '未确认返回主界面。')
        view = self.view(self.run_daily(leave, journal=journal))
        self.assertIn('一键日常 · 邮件｜提交结果不明：这一项之后出现待核验记录，无法确认操作是否已发出', view.headline)
        self.assertEqual(view.record, 'daily-pending.json')
        self.assertIn('首次原因：页面未识别：未确认返回主界面', view.detail)
        self.assertIn('未提交：已有操作尚未核验，本项没有执行', dict(view.hints)['城中漫游/足迹'])

    def test_not_submitted_needs_proof_that_the_item_did_not_run(self):
        for note in ('操作模式检查后有待核验记录', '上次领取结果未核实，已阻止重复操作。请先人工核账，见 README。',
                     '待核验记录无法读取，保留原记录并停止输入。',
                     '存在未核验的日常操作记录，禁止新的自动输入（待核文件=configs/daily-pending.json）'):
            for status in (ModuleStatus.UNCERTAIN, ModuleStatus.FAILED):
                with self.subTest(note, status=status):
                    line = self.view(self.run_daily(outcome(status, note))).headline
                    self.assertIn('｜提交结果不明：', line)
                    self.assertNotIn('｜未提交', line)
        line = self.view(self.run_daily(PendingOperationError('待核验记录与本次回执不匹配，保留原记录。'))).headline
        self.assertIn('｜提交结果不明：', line)

    def test_an_unverified_claim_comes_before_an_earlier_failure(self):
        task = NS()
        steps = [Step('mail', '邮件', 30, outcome(ModuleStatus.FAILED, '未取得连续一致的页面证据，本项已停止')),
                 Step('roam', '城中漫游/足迹', 40, ModuleResult('roam', ModuleStatus.UNCERTAIN, '城中漫游/足迹',
                                                          note='未取得连续一致的页面证据，领取结果不明，未重试'))]
        report = DailyOrchestrator(task, steps, ActionGateway(task, NoPendingJournal()),
                                   config={'自动执行授权': True}, lease_manager=WindowLeaseManager()).run()
        self.assertIn('一键日常 · 城中漫游/足迹｜提交结果不明：', self.view(report).headline)

    def test_training_receipt_without_a_verified_match_is_doubtful(self):
        from src.daily_flow.modules.daily_training import TrainingResult
        result = TrainingResult('mail', ModuleStatus.FAILED, '历练', EvidenceLevel.LIVE_VERIFIED, 1, 0, True,
                                '未确认历练下一步，停止操作', submitted_receipts=frozenset({1}),
                                verified_receipts=frozenset())
        line = self.view(self.run_daily(result)).headline
        self.assertIn('｜提交结果不明：', line)
        self.assertIn('没有留下待核验记录', line)

    def test_a_cause_with_its_own_count_keeps_the_resume_count(self):
        note = '提交前复读与已确认页面不一致 3 次，未发送，本项已停止'
        line = self.view(self.run_daily(self.popup, outcome(ModuleStatus.FAILED, note))).headline
        self.assertIn('（提交前复读 3 次；窗口恢复后继续 1/2 次）', line)

    def test_note_differing_only_by_a_full_stop_is_not_repeated(self):
        detail = self.view(self.run_daily(outcome(ModuleStatus.FAILED, '某种新的说明。'))).detail
        self.assertEqual(detail.count('某种新的说明'), 1)

    def test_total_timeout_and_grouped_details(self):
        times = iter([0., 0., 700.])
        view = self.view(self.run_daily(timeout=600, clock=lambda: next(times, 700.)))
        self.assertIn('一键日常 · 城中漫游/足迹｜等待超时：整轮达到总超时，本项未开始｜建议：在高级设置调大', view.headline)

    def test_all_verified(self):
        view = self.view(self.run_daily())
        self.assertEqual(view.headline, '一键日常 · 本轮结束｜已核验：已核验 2 项，无可领或冷却中 0 项｜建议：无需操作')
        self.assertEqual(view.hints, ())

    def test_every_route_is_redacted_and_files_keep_their_format(self):
        for name, secret in SECRETS.items():
            for note in (f'未完成 {secret}', f'ValueError: {secret}', f'未完成；{secret}'):
                with self.subTest(name, note=note[:12]), tempfile.TemporaryDirectory() as folder:
                    report = self.run_daily(outcome(ModuleStatus.FAILED, note, title='邮件'))
                    report.notes.append(note)
                    view = report.to_observation()
                    path = report.save(folder)
                    saved = path.read_text(encoding='utf8')
                    routes = repr(view) + repr(result_rows(report)) + view.report() + saved
                    for leak in LEAKS:
                        self.assertNotIn(leak, routes)
                    data, raw = json.loads(saved), report.as_dict()
                    self.assertEqual(list(data), list(raw))
                    self.assertEqual([list(m) for m in data['modules']], [list(m) for m in raw['modules']])
                    self.assertEqual(data['modules'][0]['status'], 'failed')


class HaltPriorityTests(unittest.TestCase):
    """首行指向哪一项（PR #161 复核）：让整轮停下的项 > 需核验的项 > 第一个未完成项。全部经真实编排器。"""

    NAMES = (('estate', '城市地产', 10), ('training', '历练', 20), ('mail', '邮件', 30), ('roam', '城中漫游/足迹', 40))

    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)

    @staticmethod
    def result(name, status, note='', home=True, **fields):
        return ModuleResult(name, status, dict((m, t) for m, t, _ in HaltPriorityTests.NAMES)[name],
                            EvidenceLevel.LIVE_VERIFIED, note=note, returned_home=home, **fields)

    def partial(self, name='estate'):
        return self.result(name, ModuleStatus.PARTIAL, '部分领取已核验，仍有未完成项目。', actions=2, verified_actions=1)

    def not_returned(self, name='mail'):
        return self.result(name, ModuleStatus.NOT_RETURNED, '未确认返回主界面。', home=False)

    @staticmethod
    def doubtful():
        """回执已登记但没有核验，已回主界面：编排器会继续下一项。"""
        from src.daily_flow.modules.daily_training import TrainingResult
        return TrainingResult('training', ModuleStatus.FAILED, '历练', EvidenceLevel.LIVE_VERIFIED, 1, 0, True,
                              '未确认历练下一步，停止操作', submitted_receipts=frozenset({1}), verified_receipts=frozenset())

    def run_round(self, timeout=0, clock=lambda: 0., ready=True, **results):
        task = NS(wait_window_ready=lambda lease, gateway: ready)
        steps = [Step(name, title, order, *results[name]) for name, title, order in self.NAMES if name in results]
        report = DailyOrchestrator(task, steps, ActionGateway(task, NoPendingJournal()),
                                   config={'自动执行授权': True, '总超时（秒）': timeout},
                                   lease_manager=WindowLeaseManager(), clock=clock).run()
        return report

    def check(self, report, step, kind, halted=None):
        """首行、停在、界面提示和保存的报告指向同一项。"""
        view = report.to_observation()
        self.assertTrue(view.headline.startswith(f'一键日常 · {step}｜{kind}：'), view.headline)
        self.assertIn(f'\n停在：{step}\n', view.detail)
        self.assertIn(f'\n状态：{kind}\n', view.detail)
        self.assertEqual(view.headline.partition('｜建议：')[2], view.detail.partition('\n建议：')[2].partition('\n')[0])
        with tempfile.TemporaryDirectory() as folder:
            saved = json.loads(report.save(folder).read_text(encoding='utf8'))
        if halted:
            self.assertTrue(any(halted in note and step in note for note in saved['notes']), saved['notes'])
        return view

    def test_partial_then_a_later_halt(self):
        report = self.run_round(estate=[self.partial()], mail=[self.not_returned()], roam=[])
        view = self.check(report, '邮件', '页面未识别', '未确认返回主界面，停止后续自动模块')
        self.assertIn('部分领取已核验', dict(view.hints)['城市地产'])
        self.assertNotIn('邮件', dict(view.hints))
        self.assertEqual(view.detail.count('未确认返回主界面'), 1)

    def test_doubtful_claim_then_a_later_halt_names_both(self):
        report = self.run_round(training=[self.doubtful()], mail=[self.not_returned()], roam=[])
        view = self.check(report, '邮件', '页面未识别', '停止后续自动模块')
        self.assertIn('｜另需先核对：「历练」提交结果不明｜', view.headline)
        advice = view.headline.partition('｜建议：')[2]
        self.assertTrue(advice.startswith('先核对「历练」：没有留下待核验记录'), advice)
        self.assertLess(advice.index('历练'), advice.index('手动回到大世界主界面'))
        self.assertIn('\n另需先核对：「历练」提交结果不明\n', view.detail)
        self.assertIn('【历练】', view.detail)
        self.assertTrue(view.pending)

    def test_doubtful_claim_then_uncertain_halt_names_both(self):
        halt = self.result('mail', ModuleStatus.UNCERTAIN, '未取得连续一致的页面证据，领取结果不明，未重试', home=False)
        view = self.check(self.run_round(training=[self.doubtful()], mail=[halt], roam=[]), '邮件', '提交结果不明',
                          '结果不明，停止后续自动输入')
        self.assertIn('｜另需先核对：「历练」提交结果不明｜', view.headline)
        self.assertNotIn('没有留下待核验记录', view.headline)  # 整轮有记录，不说没有

    def test_halt_in_the_first_module(self):
        report = self.run_round(estate=[self.not_returned('estate')], mail=[], roam=[])
        view = self.check(report, '城市地产', '页面未识别', '停止后续自动模块')
        self.assertNotIn('另需先核对', view.headline)

    def test_partials_without_a_halt_name_the_first(self):
        report = self.run_round(estate=[self.partial()], mail=[self.partial('mail')], roam=[])
        self.check(report, '城市地产', '运行停止')

    def test_without_a_halt_a_doubtful_claim_comes_first(self):
        report = self.run_round(estate=[self.partial()], training=[self.doubtful()], mail=[self.partial('mail')])
        view = self.check(report, '历练', '提交结果不明')
        self.assertNotIn('另需先核对', view.headline)

    def test_two_doubtful_claims_are_both_named(self):
        broken = self.result('mail', ModuleStatus.FAILED, '待核验记录无法读取，保留原记录并停止输入。')
        view = self.check(self.run_round(training=[self.doubtful()], mail=[broken]), '历练', '提交结果不明')
        self.assertIn('｜另需先核对：「邮件」提交结果不明｜', view.headline)
        self.assertIn('｜建议：先核对「邮件」、「历练」：没有留下待核验记录', view.headline)

    def test_every_doubtful_claim_before_a_halt_keeps_its_advice(self):
        broken = self.result('mail', ModuleStatus.FAILED, '待核验记录无法读取，保留原记录并停止输入。')
        view = self.check(self.run_round(training=[self.doubtful()], mail=[broken], roam=[self.not_returned('roam')]),
                          '城中漫游/足迹', '页面未识别')
        self.assertIn('｜建议：先核对「历练」、「邮件」：没有留下待核验记录', view.headline)

    def test_total_timeout_names_the_item_it_stopped_before(self):
        now = [0.]

        def slow(gateway):
            now[0] = 700.
            return self.partial()
        report = self.run_round(timeout=600, clock=lambda: now[0], estate=[slow], mail=[], roam=[])
        view = self.check(report, '邮件', '等待超时', '超过总超时，未开始')
        self.assertIn('本项未开始', view.headline)

    def test_f10_after_an_earlier_partial(self):
        report = self.run_round(estate=[self.partial()], mail=[lambda g: hard_stop('按下 F10，停止本次前台操作')], roam=[])
        self.check(report, '邮件', '手动接管', '停止整轮自动输入')

    def test_f10_is_named_even_when_that_item_finished(self):
        def done(gateway):
            hard_stop('按下 F10，停止本次前台操作')
            return self.result('mail', ModuleStatus.COMPLETED)
        report = self.run_round(estate=[self.partial()], mail=[done], roam=[])
        self.assertIn('本项已核验', self.check(report, '邮件', '手动接管', '停止整轮自动输入').headline)

    def test_a_finished_item_that_did_not_return_is_the_halt(self):
        for status, said in ((ModuleStatus.COMPLETED, '本项已核验'), (ModuleStatus.SKIPPED_NO_WORK, '已跳过（无可领）'),
                             (ModuleStatus.NOT_AUTHORIZED, '已跳过（未授权）')):
            with self.subTest(status):
                report = self.run_round(estate=[self.partial()], mail=[self.result('mail', status, home=False)], roam=[])
                self.assertIn(said, self.check(report, '邮件', '页面未识别', '停止后续自动模块').headline)

    def test_resumed_round_names_the_item_that_finally_halted(self):
        def popup(gateway):
            return blocked('所选窗口不在前台，已停止输入。')
        report = self.run_round(estate=[popup, self.partial()], mail=[self.not_returned()], roam=[])
        view = self.check(report, '邮件', '页面未识别', '停止后续自动模块')
        self.assertNotIn('窗口恢复后继续', view.headline)  # 那是城市地产的次数
        self.assertIn('窗口恢复后继续 1/2 次', view.detail)
        report = self.run_round(estate=[self.partial()], mail=[popup], roam=[], ready=False)
        self.check(report, '邮件', '窗口失焦', '停止后续自动输入')

    @unittest.skipUnless(importlib.util.find_spec('PySide6'), '离屏界面测试需要 PySide6（Windows 运行环境自带）')
    def test_window_and_copied_text_agree_with_the_headline(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from src.overview import Overview
        self.app = QApplication.instance() or QApplication([])
        result = self.run_round(training=[self.doubtful()], mail=[self.not_returned()], roam=[]).to_observation()
        with tempfile.TemporaryDirectory() as folder:
            view = Overview()
            self.addCleanup(view.deleteLater)
            view.pending_journal = ActionJournal(Path(folder) / 'daily-pending.json', Path(folder) / 'estate-pending.txt')
            view.show_observation(result)
            self.assertIn(result.headline, view.toPlainText())
            self.assertIn('现在没有待核验记录', view.toPlainText())
            view.copy_detail()
            self.assertEqual(QApplication.clipboard().text(), f'{result.headline}\n\n{result.detail}')
            self.assertIn('停在：邮件', QApplication.clipboard().text())


class FormatterFailureTests(unittest.TestCase):
    """展示代码出错时，仍有原来的文字、保存的报告和结果窗口。"""

    def test_every_formatter_failure_keeps_rows_file_and_window(self):
        from src.daily_flow import report as module
        from tests import test_daily_result_view as daily
        for name in ('report_failure', 'module_failures', 'report_detail', 'compact_notes', 'note_cause', 'redact',
                     'safe_note'):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                entry, emit = daily.load_task()
                report = DailyReport.create()
                report.modules.append(ModuleResult('mail', ModuleStatus.FAILED, '邮件', note=SECRETS['windows']))
                report.notes.append('「邮件」被打断；' + SECRETS['windows'])
                report.finish('failed')
                task = entry.DailyUnifiedTask()
                task.config = dict(task.default_config)
                save = DailyReport.save
                broken = patch.object(module, name, side_effect=KeyError('bad'))
                also = patch.object(entry, name, side_effect=KeyError('bad'), create=True)
                with patch.object(entry, 'load_local_profiles', return_value={}), broken, also, \
                        patch.object(entry, 'DailyOrchestrator', lambda *a, **k: NS(run=lambda: report)), \
                        patch.object(DailyReport, 'save', lambda self: save(self, folder)):
                    task.run()
                saved = [path.read_text(encoding='utf8') for path in Path(folder).glob('*.json')]
                self.assertEqual(len(saved), 1)
                self.assertNotIn('Some One', saved[0] + repr(emit.call_args) + repr(task.info))
                emit.assert_called_once()
                self.assertIn('结果 · 邮件', task.info)
                self.assertIn('结论', task.info)
                self.assertIn('任务结果', task.info)


# (来源文件, 源码中的原文片段, 实际文字, 状态)。原文变化时这里先失败，不会悄悄变成「原因未确定」。
SITES = [
    ('activities.py', '未确认活动画面，停止操作', None, 'UNRECOGNIZED'),
    ('activities.py', '后界面未变化，已停止', '「冰块」后界面未变化，已停止', 'TIMEOUT'),
    ('activities.py', '等待活动状态变化超时', None, 'TIMEOUT'),
    ('activities.py', '操作目标超出已确认区域', None, 'CONFLICT'),
    ('activities.py', '结算位置不明确', None, 'CONFLICT'),
    ('activities.py', '重试按钮超出已验证区域', None, 'CONFLICT'),
    ('activities.py', '结算按钮未确认', None, 'CONFLICT'),
    ('activities.py', '下一关按钮超出结算底栏', None, 'CONFLICT'),
    ('activities.py', '下一关附近有其他提示，未点击', None, 'CONFLICT'),
    ('activities.py', '咖啡按键与制作阶段不匹配', None, 'CONFLICT'),
    ('activities.py', '按键与活动不匹配', None, 'CONFLICT'),
    ('activities.py', '咖啡机入口未变化，已停止', None, 'STOPPED'),
    ('activities.py', '当前停在结算页，不重复提交', None, 'NOT_SUBMITTED'),
    ('activities.py', '未确认咖啡到账后的结算页，停止续局', None, 'UNRECOGNIZED'),
    ('activities.py', '，未确认重新挑战，停止', '已核验领取 1/3，未确认重新挑战，停止', 'UNRECOGNIZED'),
    ('activities.py', '领取次数须为 0 到 10 的整数', None, 'NOT_SUBMITTED'),
    ('activities.py', '末关额外次数须为 0 到 30 的整数', None, 'NOT_SUBMITTED'),
    ('activities.py', '旧版其他营业模式的领奖设置未迁移；请先把领取次数设为 0', None, 'NOT_SUBMITTED'),
    ('activities.py', '领取次数已变更，停止本轮', None, 'STOPPED'),
    ('activities.py', '缺少活动识别模板，请完整解压或修复安装后重启助手。', None, 'STOPPED'),
    ('activities.py', '咖啡结算或结束提示已变化，停止点击', None, 'CONFLICT'),
    ('activities.py', '需要受支持的16:9尺寸，窗口重连后请重启任务。',
     '活动截图 1600×900，客户区 (1, 2)。需要受支持的16:9尺寸，窗口重连后请重启任务。', 'STOPPED'),
    ('modules/activity_nav.py', '后未确认下一步，已停止导航', '城中动向后未确认下一步，已停止导航', 'TIMEOUT'),
    ('modules/activity_nav.py', '活动导航模板不完整，请从活动现场启动', None, 'STOPPED'),
    ('modules/activity_nav.py', '未找到活动交互提示，已停止前进', None, 'UNRECOGNIZED'),
    ('modules/activity_nav.py', '活动导航按钮位置异常', None, 'CONFLICT'),
    ('modules/hotel_roster.py', '秒没有进展，停在「', '选人页 20 秒没有进展，停在「上阵2号位（第1排第5个）」。', 'TIMEOUT'),
    ('modules/hotel.py', '没有认出现在停在哪个画面', '没有认出现在停在哪个画面，去不了旅馆，已停止。请回到大世界再启动。', 'UNRECOGNIZED'),
    ('modules/hotel.py', '现在这场战斗不在旅馆里', '现在这场战斗不在旅馆里，已停止。请回到大世界再启动。', 'STOPPED'),
    ('modules/hotel.py', '都没有打开。请先在游戏里点一下，看看是不是还没解锁。',
     '点了几次「摩登时代层级」都没有打开。请先在游戏里点一下，看看是不是还没解锁。', 'STOPPED'),
    ('modules/hotel_wait.py', '」的进度，打开的却是「', '保留的是「窃语与秘辛」的进度，打开的却是「摩登时代」，没有续订。', 'CONFLICT'),
    ('modules/coffee_nav.py', '，已停止以免来回横移', '纠偏后咖啡柜台越过正前方（1→2），已停止以免来回横移', 'STOPPED'),
    ('modules/coffee_nav.py', '纠偏后咖啡柜台偏差增大', '纠偏后咖啡柜台偏差增大（1→2），已停止', 'STOPPED'),
    ('modules/coffee_nav.py', '次无进展', '纠偏连续 3 次无进展（1→2），已停止', 'STOPPED'),
    ('modules/coffee_nav.py', '咖啡柜台纠偏已达', '咖啡柜台纠偏已达 12 次，仍未对正，已停止', 'STOPPED'),
    ('modules/coffee_nav.py', '咖啡柜台纠偏超过', '咖啡柜台纠偏超过 20 秒，仍未对正，已停止', 'TIMEOUT'),
    ('modules/coffee.py', '已关闭下一关或调整领奖设置，停止自动连关', None, 'STOPPED'),
    ('modules/coffee.py', '未确认本关通关，不自动进入下一关', None, 'UNRECOGNIZED'),
    ('modules/coffee.py', '已到末关「理论与实践」结算，未领奖', None, 'FINISHED'),
    ('modules/coffee.py', '，成绩未确认', '已到末关「理论与实践」结算，未领奖，成绩未确认', 'FINISHED'),
    ('modules/coffee.py', '当前订单已超时，停止配料', None, 'TIMEOUT'),
    ('modules/coffee_business.py', '未发现已解锁且未通关的关卡，停止营业', None, 'FINISHED'),
    ('modules/coffee_business.py', '未确认「理论与实践」已解锁', None, 'UNRECOGNIZED'),
    ('modules/coffee_reward.py', '咖啡工坊领奖记录缺失，未提交', None, 'NOT_SUBMITTED'),
    ('key_runtime.py', '活动已暂停，停止按键', None, 'TAKEOVER'),
    ('key_runtime.py', '助手正在退出，已停止活动按键', None, 'STOPPED'),
    ('frame_gate.py', '重复画面对象，停止读取。', None, 'STOPPED'),
    ('actions.py', '动作超时，未发送。', None, 'TIMEOUT'),
    ('actions.py', '超过总超时，禁止新的输入。', None, 'TIMEOUT'),
    ('modules/reward_cycle.py', '预期页面状态变化，与提交前确认不一致', None, 'CONFLICT'),
    ('modules/reward_cycle.py', '缺少唯一目标', None, 'CONFLICT'),
    ('modules/reward_cycle.py', '持续未识别页面', None, 'UNRECOGNIZED'),
    ('modules/pc_cycle.py', 'Esc 后未确认离开原页', 'Esc 后未确认离开原页（已补按 2 次）', 'UNRECOGNIZED'),
    ('modules/pc_cycle.py', '菜单入口未匹配，未点击', None, 'UNRECOGNIZED'),
    ('modules/detective.py', '窗口失焦或被遮挡', None, 'FOCUS'),
    ('estate_runner.py', '点击前复读超时（超过本步时限），本次未发送。', None, 'TIMEOUT'),
    ('estate_runner.py', '点击前地产状态已变化，本次未点击。', None, 'CONFLICT'),
    ('../estate_live.py', '检测到手动按键，停止活动输入', None, 'TAKEOVER'),
    ('../estate_live.py', '检测到按键或鼠标按下（', '检测到按键或鼠标按下（鼠标左键、Shift），停止输入。', 'TAKEOVER'),
    ('../estate_live.py', '检测到按键或鼠标持续按下（', '检测到按键或鼠标持续按下（Ctrl），停止输入。', 'TAKEOVER'),
    ('../estate_live.py', '等待游戏窗口切换到前台超时，未发送输入。', None, 'FOCUS'),
    ('../estate_live.py', '窗口、进程或客户区发生变化，已停止输入。', None, 'STOPPED'),
]


# 应隐藏：(文字, 不得残留的片段)。
LEAK_TABLE = [
    ('C:\\Users\\Zhang San\\a b.txt', 'San'), ('\\\\server\\share\\Zhang San\\f.txt', 'San'),
    ('\\\\server\\Zhang San', 'San'), ('//server/share/Zhang San', 'San'), ('目录 /home/zhang san/x', 'san'),
    ('/mnt/c/Users/zhangsan', 'zhangsan'), ('Users\\zhangsan', 'zhangsan'), ('~zhangsan/ok', 'zhangsan'),
    ('~zhangsan', 'zhangsan'), ('C%3A%5CUsers%5Czhangsan%5Cx', 'zhangsan'), ('%2Fhome%2Fzhangsan%2Fx', 'zhangsan'),
    ('%252Fhome%252Fzhangsan', 'zhangsan'), ('file:///C%3A/Users/zhangsan/x', 'zhangsan'),
    ('Ｃ：＼Users＼zhangsan＼x', 'zhangsan'), ('／home／zhangsan／x', 'zhangsan'), ('C:\\Users/zhang san\\x', 'san'),
    ('UID(70012)', '70012'), ('UID（70012）', '70012'), ('用户ID：70012', '70012'), ('角色 ID=70012', '70012'),
    ('ＵＩＤ：７００１２', '７００'), ('UID 7001 2345 6', '2345'), ('UID：１２３ ４５６ ７８９', '７８９'),
    ('uid' + ' ' * 50 + '70012', '70012'), ('7001 2345 6', '2345'), ('70012-3456', '3456'), ('700,123,456', '123'),
    ('700.123.456', '123'), ('700_123_456', '123'), ('700·123·456', '123'), ('7001 - 23456', '23456'),
    ('7001\u200b2345', '2345'), ('缺少 /opt/zhang san/x', 'san'), ('sk-abc123', 'abc123'), ('sk-abcdefghijklmnopqrstuvwxyzabcd', 'abcdefgh'),
    ('ghp_abcdefghijklmnopqrstuv1234567890', 'abcdefgh'), ('key abcdefghijklmnopqrstuvwxyzabcd', 'abcdefgh'),
    ('Authorization: Bearer abc.def', 'abc.def'), ('token: abc123', 'abc123'), ('a.b＠c.com', 'c.com'),
    ('a.b at c.com', 'c.com'), ('昵称夜航星', '夜航星'), ('昵称 夜航星', '夜航星'), ('昵称：未来 之星', '之星'),
    ('账号 夜航星', '夜航星'), ('识别文字“亲爱的玩家”', '亲爱的'), ('识别为 亲爱的玩家', '亲爱的'), ('OCR原文 亲爱的', '亲爱的'),
    ('700123456 次', '123456')]
# 应原样保留的程序文字。
KEEP_TABLE = [
    '已核验1/2、领取3/4', '第1/2：进度3/4', '精力 120/300，消耗 40/60/80', '回中/边缘=12/12，无变化=12/12',
    '消耗 200000 金币', '获得 200,000 金币', '奖励 1234567 经验', '账号 未登录', 'token 失效', '正文 未显示',
    '识别结果 未通过，读到 3 个目标', '未读到 数字', 'OCR 与原门跟踪位置不一致', '左侧仅识别到 12 名角色，不足 2 人',
    '2026-12-22 10:30:15', 'v0.0.28-beta.3', '城中漫游/足迹', '香草/榛果/焦糖', 'WindowTemporarilyBlocked',
    '点击位置 (1298, 990)', '截图 1600×900，需要 16:9', '记录文件 daily-pending-archiving-1734567890123456789-ab12.json']


class ClassificationTests(unittest.TestCase):
    def test_redaction_table(self):
        for text, leak in LEAK_TABLE:
            for wrapped in (text, f'未完成：{text}；已停止'):
                with self.subTest(wrapped):
                    self.assertNotIn(leak, failure().redact(wrapped))
        for text in KEEP_TABLE:
            with self.subTest(text):
                self.assertEqual(failure().redact(text), text)

    def test_text_around_free_text_is_not_shown(self):
        shown = failure().safe_note('未完成 昵称 夜航星 金币不足；已停止')
        self.assertNotIn('金币不足', shown)
        self.assertIn('已停止', shown)

    def test_very_long_text_is_cut(self):
        self.assertLess(len(failure().redact('好，' * 5000)), 4100)

    def test_hostile_text_is_handled_quickly(self):
        cases = ('uid' + ' ' * 4000, 'uid ' * 5000, 'a' * 20000, '/a' * 5000, '//' * 5000, '1 ' * 5000 + 'x', '后' * 5000,
                 'a-' * 5000, 'a.' * 5000, 'a@' * 5000, '「' * 3000, '\\' * 5000, '%2F' * 5000, '昵称' * 5000,
                 '（' * 5000, '；' * 5000)
        for text in cases:
            with self.subTest(text[:6]):
                began = time.perf_counter()
                failure().redact(text)
                failure().safe_note(text)
                failure().known_cause(text)
                self.assertLess(time.perf_counter() - began, 1.5)

    def test_known_messages_still_exist_and_keep_their_state(self):
        module = failure()
        for path, fragment, text, kind in SITES:
            with self.subTest(fragment):
                self.assertIn(fragment, (ROOT / 'src/daily_flow' / path).read_text(encoding='utf8'))
                found = module.known_cause(text or fragment)
                self.assertIsNotNone(found)
                self.assertIs(found.kind, module.Kind[kind])
                self.assertNotIn('{', found.reason + found.retries)

    def test_held_input_only_accepts_known_names_and_keeps_old_messages(self):
        module = failure()
        for duration in ('', '持续'):
            for names in ('', '（鼠标左键、鼠标右键、鼠标中键、Shift、Ctrl、Alt、Esc、左 Win 键、右 Win 键）'):
                text = f'检测到按键或鼠标{duration}按下{names}，停止输入'
                cause = module.known_cause(text + '。')
                self.assertEqual((cause.kind, cause.reason), (module.Kind.TAKEOVER, text))
                self.assertIn('按一下再松开', cause.action)
                self.assertIn('常驻', cause.action)
        self.assertIsNone(module.known_cause('检测到按键或鼠标按下（其他文字），停止输入。'))

    def test_cause_of_an_aborted_round_is_the_cause_inside(self):
        inner = '保留进度重进超时，已停止输入。'
        self.assertEqual(failure().known_cause('第 2/3 轮中止：'+inner), failure().known_cause(inner))
        self.assertIsNotNone(failure().known_cause(inner))

    def test_similar_text_is_not_guessed(self):
        for text in ('', '窗口失焦测试', '也许等待超时', '玩家说：总超时了', '已核验领取 很多'):
            self.assertIsNone(failure().known_cause(text), text)

    def test_useful_text_survives_redaction(self):
        for text in ('存在记录 daily-pending-coffee.json，时间 2026-12-20T09:15:42+08:00', '城中漫游/足迹 未完成',
                     '独立新帧复核 3/12 次；已核验 1/3 场', '未识别到稳定的下一位箭头，未点击', '未识别到 下一位箭头',
                     'daily-pending-blocked-20261220091542-ab12cd34.json'):
            self.assertEqual(failure().redact(text), text)

    def test_a_record_name_does_not_shield_its_folder(self):
        self.assertNotIn('someone', failure().redact('待核文件=C:\\Users\\someone\\configs\\daily-pending.json'))
        self.assertNotIn('someone', failure().redact('待核文件=/home/someone/configs/daily-pending.json'))


@unittest.skipUnless(importlib.util.find_spec('PySide6'), '离屏界面测试需要 PySide6（Windows 运行环境自带）')
class WindowTests(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from src import overview
        self.app, self.overview = QApplication.instance() or QApplication([]), overview
        overview.theme.stylesheet()  # 框架用到时才导入样式表；有的用例会把 ok 换成空壳，要先导入
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.journal = ActionJournal(Path(folder.name) / 'daily-pending.json', Path(folder.name) / 'estate-pending.txt')

    def show(self, result, width=700, height=500, points=None):
        view = self.overview.Overview()
        self.addCleanup(view.deleteLater)
        view.pending_journal = self.journal
        if points:
            font = view.font()
            font.setPointSize(points)
            view.setFont(font)
        view.resize(width, height)
        view.show_observation(result)
        view.show()
        self.app.processEvents()
        return view

    def click(self, view, text):
        """对链接文字发送真实的视口鼠标事件。"""
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication
        cursor = view.document().find(text)
        self.assertFalse(cursor.isNull(), text)
        rect = view.cursorRect(cursor)
        point = QPointF(rect.x() - 6, rect.center().y())
        for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            buttons = Qt.MouseButton.LeftButton if kind == QEvent.Type.MouseButtonPress else Qt.MouseButton.NoButton
            QApplication.sendEvent(view.viewport(), QMouseEvent(
                kind, point, QPointF(view.viewport().mapToGlobal(point.toPoint())), Qt.MouseButton.LeftButton, buttons,
                Qt.KeyboardModifier.NoModifier))

    def coffee(self, outcome='「冰块」后未确认活动画面，已停止', **fields):
        module = failure()
        return module.activity_view(module.coffee_result(outcome, {'已核验领取': '1/3'}, **fields))

    def daily(self):
        report = DailyReport.create()
        report.modules += [
            outcome(ModuleStatus.FAILED, '未确认返回主界面。'),
            *[ModuleResult(str(i), ModuleStatus.PENDING, name, note='前序步骤停止，未执行。')
              for i, name in enumerate(('城中漫游/足迹', '侦探行令'))]]
        return report.finish('not_returned').to_observation()

    def test_expand_and_copy(self):
        from PySide6.QtWidgets import QApplication
        for result in (self.coffee(), self.daily()):
            with self.subTest(result.page):
                view = self.show(result)
                self.assertIn(result.headline, view.toPlainText())
                self.assertNotIn('首次原因', view.toPlainText())
                last = result.detail.split('\n')[-1]
                self.assertNotIn('停在：', view.toPlainText())
                self.click(view, '展开详情')
                self.assertIn('停在：', view.toPlainText())
                self.assertIn(last, view.toPlainText())
                self.click(view, '复制诊断')
                self.assertEqual(QApplication.clipboard().text(), result.headline + '\n\n' + result.detail)
                self.assertIn('已复制', view.toPlainText())
                self.click(view, '收起详情')
                self.assertNotIn('停在：', view.toPlainText())

    def test_repeated_not_started_items_are_merged(self):
        text = self.show(self.daily()).toPlainText()
        self.assertIn('未开始（2 项）', text)
        self.assertEqual(text.count('前序步骤停止，未执行。'), 1)

    def test_narrow_windows_and_large_fonts_keep_the_first_line_readable(self):
        for result in (self.coffee(), self.daily()):
            for width, points in ((260, None), (320, 20), (700, 28)):
                with self.subTest(result.page, width=width, points=points):
                    view = self.show(result, width, 420, points)
                    self.click(view, '展开详情')
                    self.assertEqual(view.horizontalScrollBar().maximum(), 0)
                    self.assertLessEqual(view.document().idealWidth(), view.viewport().width() + 1)
                    cursor = view.document().find('建议：')
                    self.assertFalse(cursor.isNull())
                    self.assertLess(view.cursorRect(cursor).bottom(), view.viewport().height())

    @unittest.skipUnless(importlib.util.find_spec('ok'), '需要 ok-script 才能导入 src.preview')
    def test_a_kept_claim_offers_first_cause_and_details_in_the_one_prompt(self):
        """真实路径：CoffeeTask.run → ready 信号 + OK 的报错通知 → Preview → #143 的提示。"""
        run = CoffeeRunTests('test_claim_interrupted_before_the_click_is_unclear_not_submitted')
        self.addCleanup(run.doCleanups)
        run.setUp()

        def on_click(key):
            raise blocked('点击位置被遮挡，未点击。')
        run.on_click = on_click
        run.go(run.task(run.paid_states(), {'领取次数': 1}, [run.READY]), RuntimeError)
        shown = self.preview()
        prompts = []
        real = self.overview.show_blocked_prompt

        def prompt(message, **kwargs):
            prompts.append(real(message, run.journal, None, **kwargs))
            return prompts[-1]
        with patch.object(self.preview_module, 'show_blocked_prompt', prompt):
            for view in run.shown:
                shown.ready.emit(None, view)
            shown._on_notification(str(run.error), '咖啡工坊', True)
            self.app.processEvents()
        self.assertEqual(len(prompts), 1)
        self.assertIsNone(shown.dialog)  # 只有一个窗口
        box = prompts[0]
        self.addCleanup(box.close)
        self.assertIn('首次原因：窗口失焦：点击位置被遮挡，未点击', box.outcome.text())
        self.assertFalse(box.full.isVisible())
        box.expand_button.click()
        self.assertTrue(box.full.isVisible())
        self.assertIn('状态：提交结果不明', box.full.toPlainText())
        box.copy_button.click()
        from PySide6.QtWidgets import QApplication
        self.assertIn('首次原因：窗口失焦', QApplication.clipboard().text())

    @unittest.skipUnless(importlib.util.find_spec('ok'), '需要 ok-script 才能导入 src.preview')
    def test_a_vanished_record_still_gets_a_window(self):
        run = CoffeeRunTests('test_a_clicked_claim_is_never_not_submitted_when_its_record_vanishes')
        self.addCleanup(run.doCleanups)
        run.setUp()
        run.claim(Path.unlink)
        shown = self.preview()
        real = self.overview.show_blocked_prompt
        with patch.object(self.preview_module, 'show_blocked_prompt',
                          lambda message, **kwargs: real(message, run.journal, None, **kwargs)):
            for view in run.shown:
                shown.ready.emit(None, view)
            shown._on_notification(str(run.error), '咖啡工坊', True)
            self.app.processEvents()
        self.assertIsNotNone(shown.dialog)
        self.assertIn('没有留下待核验记录', shown.dialog.findChild(self.overview.Overview).toPlainText())
        shown.dialog.close()

    def test_a_daily_record_that_is_gone_says_so(self):
        report = DailyReport.create()
        report.pending = True
        report.modules.append(outcome(ModuleStatus.UNCERTAIN, '历练领取结果不明，未重试'))
        text = self.show(report.finish('uncertain').to_observation()).toPlainText()
        self.assertIn('现在没有待核验记录', text)

    def preview(self):
        from PySide6.QtWidgets import QWidget
        stub = ModuleType('ok.ui.qt.debug.diagnosis_page')
        stub.ScreenshotView = QWidget
        with patch.dict(sys.modules, {'ok.ui.qt.debug.diagnosis_page': stub}):
            sys.modules.pop('src.preview', None)
            from src import preview
        self.addCleanup(sys.modules.pop, 'src.preview', None)
        self.preview_module = preview
        shown = preview.Preview(Event())
        shown.window = QWidget()
        self.addCleanup(shown.window.deleteLater)
        return shown

    def test_daily_links_only_to_the_records_in_the_report(self):
        from src.daily_flow.journal import list_pending_records
        self.journal.for_module('mail').begin(ActionPlan('mail', 'mail-1', 'reward_mail', 'mail_all', '领邮件'))
        self.journal.for_module('gift').begin(ActionPlan('gift', 'gift_give', 'gift', 'gift_submit', '送礼'))
        report = DailyReport.create()
        report.locked(list_pending_records(self.journal))
        result = report.finish('uncertain').to_observation()
        self.journal.coffee_reward().path.write_text('{', encoding='utf8')
        view = self.show(result)
        self.assertIsNone(result.record)
        for name in ('daily-pending-mail.json', 'daily-pending-gift.json'):
            self.assertIn(self.overview.PENDING_LINK + '#' + name, view.toHtml())
        self.assertNotIn('daily-pending-coffee.json', view.toHtml())

    def test_global_notice_cannot_be_redirected_by_an_old_error_in_the_record(self):
        self.journal.begin(ActionPlan('mail', 'mail_all', 'MAIL', 'mail_all',
                                     '咖啡工坊，旧的 estate-pending.txt，待核文件=daily-pending-coffee.json'))
        self.journal.for_module('coffee').path.write_text('{', encoding='utf8')
        task = NS(config={'自动执行授权': True})
        report = DailyOrchestrator(task, [], ActionGateway(task, self.journal)).run()
        result = report.to_observation()
        self.assertEqual(result.record, self.journal.path.name)
        self.assertIn('记录文件 daily-pending.json', result.items[0].evidence)
        self.assertNotIn('咖啡工坊', result.items[0].evidence)
        html = self.show(result).toHtml()
        self.assertIn(self.overview.PENDING_LINK + '#daily-pending.json', html)
        self.assertNotIn(self.overview.PENDING_LINK + '#daily-pending-coffee.json', html)

    def test_result_view_links_to_the_record_it_names(self):
        self.journal.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程',
                                                      mutating=True))
        module = failure()
        error = RuntimeError(module.COFFEE_KEPT)
        error.__cause__ = RuntimeError(module.COFFEE_WAITED)
        view = self.show(self.coffee(error, kept=True))
        self.assertIn(self.overview.PENDING_LINK + '#daily-pending-coffee.json', view.toHtml())
        opened = []
        view.open_pending_manager = lambda *a: opened.append(a)
        self.click(view, 'coffee:coffee_reward')
        self.assertEqual(opened, [(None, None, 'daily-pending-coffee.json')])

    @unittest.skipUnless(importlib.util.find_spec('ok'), '需要 ok-script 才能导入 src.preview')
    def test_result_window_reuses_the_preview_dialog_without_taking_focus(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QWidget
        stub = ModuleType('ok.ui.qt.debug.diagnosis_page')
        stub.ScreenshotView = QWidget
        with patch.dict(sys.modules, {'ok.ui.qt.debug.diagnosis_page': stub}):
            sys.modules.pop('src.preview', None)
            from src import preview
        self.addCleanup(sys.modules.pop, 'src.preview', None)
        window = QWidget()
        self.addCleanup(window.deleteLater)
        shown = preview.Preview(Event())
        shown.window = window
        for result, title, quiet in ((self.coffee(), '咖啡工坊 · 执行结果', True), (self.daily(), '日常总览 · 一键日常', False)):
            shown.show_result(None, result)
            self.assertEqual(shown.dialog.windowTitle(), title)
            self.assertEqual(shown.dialog.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating), quiet)
            self.assertIn(result.headline, shown.dialog.findChild(self.overview.Overview).toPlainText())
        shown.dialog.close()

    def test_no_record_no_link(self):
        self.assertNotIn(self.overview.PENDING_LINK, self.show(self.coffee()).toHtml())


if __name__ == '__main__':
    unittest.main()
