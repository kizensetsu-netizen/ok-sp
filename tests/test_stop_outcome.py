"""#149 第二部分：战斗、旅馆、历练（单项和队列）、红藤接入统一失败提示。

都从真实任务的 run() 进入，只替换画面识别、时钟和输入驱动；不连接游戏。
"""
import importlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import patch

import numpy as np

from src.daily_flow import battle_mode as combat_modes
from src.daily_flow.actions import WindowLeaseManager
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.idle_balance import Balance
from src.daily_flow.journal import ActionJournal, PendingOperationError
from src.daily_flow.modules import combat, hotel, training_nav, training_queue as tq, training_run as tr
from src.daily_flow.modules import vine_reward, vine_sale, vine_shop
from src.daily_flow.modules.training_vision import Scene
from src.daily_flow.window_retry import INTERRUPTIONS, RetryExhausted, blocked, hard_stop
from tests import test_combat_entries as fights
from tests import test_hotel_flow as hotels
from tests import test_training_queue as queues
from tests import test_vine_campaign as campaigns

try:  # 旧源码没有这个模块，对照时用例应因行为失败，而不是整个文件无法导入
    from src.daily_flow import stop_outcome  # noqa: F401
except ImportError:
    pass

A, B, C = queues.A, queues.B, queues.C
FORBIDDEN = ('清空日志', '清日志', '删除', '重装', '重新运行', '重跑')
SECRETS = ('C:\\Users\\Some One\\x', 'UID：12345 6789', '昵称：夜航星', '识别到：亲爱的玩家您好')
LEAKS = ('Some One', '12345', '6789', '夜航星', '亲爱的')
CHECK_FIRST = '先在游戏内核对'
STUBS = ('src.tasks.BaseSPTask', 'src.tasks.CombatTask', 'src.tasks.HotelTask', 'src.tasks.TrainingTask', 'src.tasks.ActivityTask',
         'src.tasks.StreetHuntTask')


class TaskDisabledException(Exception):
    pass


class RunCase(unittest.TestCase):
    """真实任务类 + OK 替身。info_set 写入 info，结果窗口信号收进 shown。"""

    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.journal = ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')
        self.leases = WindowLeaseManager()
        self.shown, self.window = [], NS(hwnd=7, visible_monitors=[])

        class Base:
            def __init__(self):
                self.default_config, self.config_type, self.config_description = {}, {}, {}
                self.info, self.logs, self.description = {}, [], ''
                self.exit_after_task = False

            def info_set(self, key, value):
                self.info[key] = value

            def log_info(self, text):
                self.logs.append(text)

            def log_warning(self, text, screenshot=False):
                self.logs.append(text)

        ok, kit, errors = ModuleType('ok'), ModuleType('ok.ui.qt.kit'), ModuleType('ok.task.exceptions')
        ok.BaseTask = Base
        ok.og = NS(my_app=NS(ready=NS(emit=lambda frame, view: self.shown.append(view))),
                   global_config=NS(get_config=lambda name: {}))
        kit.icon = lambda name: name
        errors.TaskDisabledException = TaskDisabledException
        modules = {'ok': ok, 'ok.ui.qt.kit': kit, 'ok.task': ModuleType('ok.task'), 'ok.task.exceptions': errors}
        # 任务文件还会挂在 src.tasks 上。只还原 sys.modules，别的测试用 from src.tasks import 仍会拿到替身。
        self.enterContext(patch.dict(vars(importlib.import_module('src.tasks'))))
        self.enterContext(patch.dict(sys.modules, modules))
        for name in STUBS:
            sys.modules.pop(name, None)

    def make(self, name, cls=None, **config):
        module = importlib.import_module('src.tasks.' + name)
        for target in {module, importlib.import_module('src.tasks.CombatTask')}:
            if hasattr(target, 'ActionJournal'):
                self.enterContext(patch.object(target, 'ActionJournal', lambda: self.journal))
            if hasattr(target, 'acquire_window_lease'):
                self.enterContext(patch.object(target, 'acquire_window_lease', self.leases.acquire))
        task = getattr(module, cls or name)()
        task.config = {**task.default_config, **config}
        return task

    def bind(self, task, native, executor):
        """像 OK 一样提供 executor；foreground_input 登记驱动，任务结束须移除。"""
        native.hwnd_window.visible_monitors = []

        def foreground():
            native.hwnd_window.visible_monitors.append(native)
            return native
        executor.interaction = NS(foreground_input=foreground, on_run=lambda: None)
        executor.exit_after_task = False
        task.executor = executor
        self.native = native

    def finish(self, task, error=None):
        """核对异常原样抛出、租约释放、驱动移除，返回结果行。"""
        if error:
            with self.assertRaises(error) as caught:
                task.run()
            self.error = caught.exception
        else:
            task.run()
        self.leases.acquire().release()  # 仍被占用时会抛 LeaseBusy
        self.assertEqual(self.native.hwnd_window.visible_monitors, [])
        line = task.info['结果']
        for word in FORBIDDEN:
            self.assertNotIn(word, line)
        return line

    def assert_safe(self, task):
        routes = repr(self.shown) + repr(task.logs) + str(task.info.get('结果'))
        for leak in LEAKS:
            self.assertNotIn(leak, routes)


class PendingStartTests(RunCase):
    def test_paid_task_and_stop_notice_name_the_same_file_before_input(self):
        for name, mode, option, target in (
                ('HotelTask', 'hotel', '自动领取宝箱奖励', '双倍领取'),
                ('StreetHuntTask', 'street', '领取次数', 'street_claim'),
                ('ActivityTask', 'vine', '领取次数', 'vine_claim')):
            with self.subTest(name):
                journal = self.journal.for_module(mode)
                journal.begin(ActionPlan(mode, mode + '_reward', 'result', target, '核对奖励'))
                self.journal.path.write_text('{', encoding='utf8')
                task = self.make(name, 'VineTask' if mode == 'vine' else name)
                self.bind(task, NS(hwnd_window=self.window), NS())
                task.executor.interaction.foreground_input = lambda: self.fail('受阻时不应取得输入驱动')
                for enabled, expected in ((True, journal.path), (False, self.journal.path)):
                    task.config[option] = enabled if mode == 'hotel' else int(enabled)
                    line = self.finish(task, PendingOperationError)
                    self.assertIn('未提交', line)
                    self.assertIn(expected.name, str(self.error))
                    self.assertTrue(self.shown[-1].prompted)
                    self.assertEqual(self.shown[-1].record, expected.name)
                    self.assertIn(expected.name, self.shown[-1].detail)
                self.journal.path.unlink()
                journal.path.unlink()

    def test_hotel_refresh_pending_blocks_restart_even_after_player_disables_refresh(self):
        refresh = self.journal.for_module('hotel_refresh')
        token = refresh.begin(ActionPlan('hotel_refresh', 'refresh', '催化剂选择', '刷新',
                                         '核对入住招待券 200 → 180', mutating=True))
        refresh.mark_uncertain(token, '付费刷新次数或扣费未核验')
        before = refresh.path.read_bytes()
        for enabled in (True, False):
            with self.subTest(enabled):
                task = self.make('HotelTask', **{'自动刷新三选一': enabled})
                self.bind(task, NS(hwnd_window=self.window), NS())
                task.executor.interaction.foreground_input = lambda: self.fail('旧刷新待核时不得取得输入驱动')
                line = self.finish(task, PendingOperationError)
                self.assertIn('未提交', line)
                self.assertEqual(self.shown[-1].record, refresh.path.name)
                self.assertEqual(refresh.path.read_bytes(), before)
        self.journal.for_module('training').assert_clear()
        self.journal.for_module('mail').assert_clear()

    def test_two_other_records_do_not_pick_one_for_the_player(self):
        run = stop_outcome.Run.begin(self.journal)
        self.journal.for_module('mail').begin(ActionPlan('mail', 'mail-1', 'reward_mail', 'mail_all', '领邮件'))
        self.journal.for_module('gift').begin(ActionPlan('gift', 'gift_give', 'gift', 'gift_submit', '送礼'))
        result = stop_outcome.combat_result('战斗', '已识别目标完成，已停止单场任务', {}, run)
        self.assertIn('邮件', result.also)
        self.assertIn('每日送礼', result.also)
        self.assertIsNone(result.record)

    def test_new_damaged_file_does_not_replace_the_tasks_own_record(self):
        run = stop_outcome.Run.begin(self.journal)
        hotel = self.journal.for_module('hotel')
        hotel.begin(ActionPlan('hotel', 'hotel_reward', 'result', '双倍领取', '核对精力'))
        self.journal.path.write_text('{', encoding='utf8')
        self.journal.coffee_reward().path.write_text('{', encoding='utf8')
        result = stop_outcome.hotel_result('旅馆', PendingOperationError(hotel.pending_message()), {}, run)
        self.assertEqual(result.record, hotel.path.name)
        self.assertIn('日常操作记录', result.also)
        self.assertIn('咖啡工坊', result.also)


class CombatTests(RunCase):
    def test_interrupted_restore_preserves_original_conclusion(self):
        from src.daily_flow import battle_mode as mode
        from src.daily_flow.window_retry import hard_stop

        def attempt(entry, reason, interruption):
            INTERRUPTIONS.clear()
            self.shown.clear()
            task = self.make('CombatTask' if entry == 'combat' else 'TrainingTask', **{
                mode.RESTORE: bool(interruption), tr.ALLOW: True, tr.BUDGET: 120,
                tr.TARGET: '日常筹备', '日常筹备': A, '按培养目标选副本': False,
                tq.ENABLE: entry == 'queue', tq.QUEUE: [queues.item(A, 1)]})
            task.start_time, task.sleep = object(), lambda seconds: None
            reached = []

            def run(*args, **kwargs):
                if interruption:
                    task._restore_mode = 7
                INTERRUPTIONS.blocked = '已恢复的遮挡'
                if reason:
                    raise RuntimeError(reason)
                return '已识别目标完成，已停止单场任务'

            def check():
                reached.append((len(self.shown), len(self.window.visible_monitors)))
                if interruption == 'mouse':
                    raise hard_stop('检测到按键或鼠标按下（左键）')
                if interruption == 'error':
                    raise RuntimeError('窗口失焦')
                task._f10_run = task.start_time
                mode.check_key_runtime(task)

            native = NS(hwnd_window=self.window, identity=7, check=check)
            self.bind(task, native, NS(check_enabled=lambda **kw: None, feature_set=None, next_frame=None))
            task.run_flow = run
            with (patch('src.daily_flow.player_input.PlayerInput') as listen,
                  patch.object(tr, 'run_training', run), patch.object(tq, 'run_queue', run)):
                listen.return_value.__enter__.return_value.any_input = False
                line = self.finish(task, RuntimeError if reason else None)
            if reason:
                self.assertEqual(str(self.error), reason)
            if interruption:
                self.assertEqual(reached, [] if reason else [(0, 1)])
                # 途中的急停留着，结论不变；只是出错的不算急停
                self.assertEqual(bool(INTERRUPTIONS.hard_stop), not reason and interruption != 'error')
                self.assertEqual(INTERRUPTIONS.blocked, '已恢复的遮挡')
                self.assertEqual(task.info['操作模式'], mode.REMINDER)
                self.assertEqual(line, task.outcome.headline())
            return line

        for entry in ('combat', 'single', 'queue'):
            for reason in (None, '限时战斗任务达到总超时', '页面已切换，未发送历练操作'):
                original = attempt(entry, reason, None)
                for interruption in ('f10', 'mouse', 'error'):
                    with self.subTest(entry=entry, reason=reason, interruption=interruption):
                        self.assertEqual(attempt(entry, reason, interruption), original)

    def fight(self, sequence='30A', **options):
        """用 tests/test_combat_entries.py 的画面和按键替身，但从 CombatTask.run 进入。"""
        real = combat.run_combat
        task = self.make('CombatTask')
        self.task = task
        self.enterContext(patch.object(importlib.import_module('src.tasks.CombatTask').battle_mode, 'available',
                                       return_value=False))

        def run(double, native, lease, journal, **kwargs):
            self.assertEqual(kwargs, {})
            self.bind(task, native, double.executor)
            task.next_frame, task.sleep, task.ocr = double.next_frame, double.sleep, double.ocr
            with patch.object(combat, 'run_combat', real):
                try:
                    task.run()
                except RuntimeError as error:
                    self.raised = error
                    raise
        self.raised = None
        with patch.object(combat, 'run_combat', autospec=True, side_effect=run):
            sim, result, _ = fights.play('独立战斗', fights.frames(sequence), config=task.config, **options)
        if not options.get('fail_release'):
            self.assertEqual(sim.down, set(), '停止后仍有键按住')
        self.leases.acquire().release()
        self.assertEqual(self.native.hwnd_window.visible_monitors, [])
        self.assertIs(result, self.raised)  # 异常对象原样抛出
        return task.info['结果']

    def test_ended_fight_is_not_a_fault(self):
        line = self.fight()
        self.assertTrue(line.startswith('自动战斗 · 本轮结束｜已结束：'), line)
        self.assertIn('｜建议：无需操作', line)
        self.assertEqual(self.shown, [])

    def test_focus_takeover_and_timeout(self):
        for event, error, kind in (('focus', '失焦', '窗口失焦'), ('identity', '窗口、进程', '原因未确定')):
            with self.subTest(event):
                line = self.fight(event=event, at=.3)
                self.assertIn(f'自动战斗 · 战斗中｜{kind}：', line)
                self.assertIn(error, str(self.raised))
        self.assertEqual(len(self.shown), 2, self.task.logs)

    def test_cover_shows_actual_rechecks(self):
        line = self.fight('250A', covers=[(.3, 9)])
        self.assertIsInstance(self.raised, RetryExhausted)
        self.assertIn('｜窗口失焦：窗口被遮挡或不在前台，复核后仍未恢复（窗口复核 3/3 次）', line)

    def test_release_failure_is_reported_with_the_original_error(self):
        line = self.fight('30A', event='error', at=.3, fail_release=9)
        self.assertIsNotNone(self.raised)
        self.assertNotIn('已结束', line)
        self.assertIn('普攻释放：曾发生释放异常', self.shown[0].detail)

    def test_no_fight_found(self):
        line = self.fight('1300U')
        self.assertIn('自动战斗 · 启动阶段｜页面未识别：没有认出限时战斗，未发送战斗按键', line)

    def outcome(self, value):
        """只替换执行器的结束方式，其余仍走真实 run()。"""
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())

        def run(*args):
            if isinstance(value, BaseException):
                raise value
            return value
        task.run_flow = run
        self.task = task
        return self.finish(task, type(value) if isinstance(value, BaseException) else None)

    def test_each_known_ending(self):
        cases = [
            (hard_stop('按下 F10，停止本次前台操作'), '手动接管'), (RuntimeError('检测到手动技能按键，停止战斗任务'), '手动接管'),
            (RuntimeError('检测到手动操作键盘或鼠标'), '手动接管'),
            (RuntimeError('限时战斗任务达到总超时'), '等待超时'), (RuntimeError('重复的画面对象，停止输入'), '运行停止'),
            (RuntimeError('缺少本地限时战斗模板'), '运行停止'), (RuntimeError('普攻释放失败，停止战斗任务'), '运行停止'),
            (combat.CursorCovered('鼠标所在位置被其他窗口遮挡'), '窗口失焦'),
            (RuntimeError('操作模式未确认，不继续执行'), '页面未识别'), (RuntimeError('设置页面或按钮已变化，未继续点击'), '识别冲突'),
            ('已识别目标完成，已停止单场任务', '已结束'), ('战斗目标类型发生变化，停止当前场次', '运行停止'), ('看到战斗失败提示，已松键，交回旅馆复核', '已结束'),
            ('某种新的结束原因', '原因未确定')]
        for value, kind in cases:
            INTERRUPTIONS.clear()
            if kind == '手动接管' and 'F10' in str(value):
                value = lambda: None  # noqa: E731  占位，下面在租约内产生真实信号
            with self.subTest(kind=kind, value=str(value)[:20]):
                if callable(value):
                    line = self.signal()
                else:
                    line = self.outcome(value)
                    if isinstance(value, BaseException):
                        self.assertIs(self.error, value)
                self.assertIn(f'｜{kind}：', line)

    def test_held_key_signal_keeps_the_key_and_advice(self):
        line = self.signal('检测到按键或鼠标持续按下（Shift），停止输入。')
        self.assertIn('手动接管：检测到按键或鼠标持续按下（Shift）', line)
        self.assertIn('按一下再松开', line)
        self.assertIn('Shift', self.shown[0].detail)

    def signal(self, message='没有登记过的接管说明'):
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())

        def run(*args):
            raise hard_stop(message)
        task.run_flow = run
        return self.finish(task, RuntimeError)

    def test_record_before_the_start_blocks_and_one_appearing_later_is_doubtful(self):
        plan = ActionPlan('mail', 'mail_all', 'MAIL', 'mail_all', '领取', mutating=True)
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())

        def late(*args):
            self.journal.begin(plan)
            self.journal.assert_clear()
        task.run_flow = late
        line = self.finish_late(task)
        self.assertIn('｜运行停止：被运行期间出现的「日常操作记录（mail:mail_all）」拦下，没有继续操作', line)
        self.assertNotIn('未提交', line)
        self.assertIn(CHECK_FIRST, line)
        self.assertTrue(self.shown[-1].prompted)  # 详情放进 #143 的提示
        self.assertEqual(self.shown[-1].record, 'daily-pending.json')
        line = self.finish_late(task)  # 记录仍在：这次在启动时就被拦下
        self.assertIn('自动战斗 · 启动阶段｜未提交：已有操作尚未核验', line)

    def finish_late(self, task):
        task.info.clear()
        with self.assertRaises(PendingOperationError):
            task.run()
        self.leases.acquire().release()
        return task.info['结果']

    def test_a_new_record_is_enough_for_doubt_and_an_unnamed_one_too(self):
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())

        def leave(*args):
            self.journal.begin(ActionPlan('mail', 'mail_all', 'MAIL', 'mail_all', '领取', mutating=True))
            return '已识别目标完成，已停止单场任务'
        task.run_flow = leave
        line = self.finish(task)  # 战斗自己不写记录：结果照常显示，另外点名那份记录
        self.assertIn('｜已结束：已识别目标完成', line)
        self.assertIn('｜另需先核对：「日常操作记录（mail:mail_all）」提交结果不明｜建议：先核对「日常操作记录', line)
        self.assertNotIn('无需操作', line)
        self.assertEqual(self.shown[-1].record, 'daily-pending.json')
        self.journal.path.unlink()
        self.journal.legacy_path.write_text('2026-12-23 10:00:00 当前可领取', encoding='utf8')
        task.run_flow = lambda *a: '已识别目标完成，已停止单场任务'
        self.journal.legacy_path.unlink()

        def estate(*args):
            self.journal.legacy_path.write_text('2026-12-23 10:00:00 当前可领取', encoding='utf8')
            return '已识别目标完成，已停止单场任务'
        task.run_flow = estate
        self.assertIn('「地产领取记录（estate-pending.txt）」提交结果不明', self.finish(task))
        self.journal.legacy_path.unlink()
        line = self.outcome(PendingOperationError('待核验记录无法读取，保留原记录并停止输入。'))
        self.assertIn('｜提交结果不明：', line)
        self.assertNotIn('未提交', line)

    def test_program_written_errors_show_their_sentence(self):
        cases = [('游戏权限高于助手，未发送输入。请退出助手后以管理员身份运行。', '未提交', '以管理员身份运行'),
                 ('WGC 正在重连游戏窗口，请等画面稳定后重新运行任务', '运行停止', '重新连上游戏窗口'),
                 ('游戏已重启，请等窗口重新连接后再启动任务', '运行停止', '重新连上游戏窗口'),
                 ('客户区 800×600 不是 16:9，请调整为无黑边的 16:9 窗口。未发送输入，也未改变分辨率。', '未提交', '16:9'),
                 ('截图尺寸 (1, 2) 与绑定客户区 (3, 4) 不一致，停止输入。', '运行停止', '重新连上游戏窗口'),
                 ('画面布局由 (0, 0)@(1, 2) 变为 (0, 0)@(3, 4)，停止输入。', '运行停止', '重新连上游戏窗口')]
        for text, kind, advice in cases:
            with self.subTest(text[:12]):
                line = self.outcome(RuntimeError(text))
                self.assertIn(f'｜{kind}：', line)
                self.assertIn(advice, line.partition('｜建议：')[2])

    def test_an_unlisted_error_from_our_code_shows_a_redacted_sentence(self):
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())

        def raised(text, name='src.daily_flow.modules.new', kind='RuntimeError'):
            space = {'__name__': name}
            exec(f'def run(*args):\n    raise {kind}({text!r})', space)  # 从指定模块抛出
            task.run_flow = space['run']
            return self.finish(task, Exception)
        self.assertIn('｜原因未确定：某个新的停止原因（RuntimeError）', raised('某个新的停止原因'))
        for secret in SECRETS:
            raised(secret)
            self.assert_safe(task)
        self.assertNotIn('金币不足', raised('未完成 昵称 夜航星 金币不足'))
        for line in (raised('库里的说明', 'numpy.core'), raised('系统说明', kind='OSError'), raised('键', kind='KeyError')):
            self.assertIn('｜原因未确定：没有可识别的原因（', line)

    def test_a_record_that_cannot_be_attributed_is_treated_as_our_own(self):
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())

        def broken(*args):
            self.journal.path.write_text('{', encoding='utf8')
            return '已识别目标完成，已停止单场任务'
        task.run_flow = broken
        line = self.finish(task)
        self.assertIn('｜提交结果不明：', line)
        self.assertNotIn('已结束', line)

    def test_a_window_that_cannot_open_never_replaces_the_error(self):
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())
        self.shown = None  # 信号处理抛出 AttributeError
        error = RuntimeError('限时战斗任务达到总超时')
        task.run_flow = lambda *a: (_ for _ in ()).throw(error)
        self.assertIn('｜等待超时：', self.finish(task, RuntimeError))
        self.assertIs(self.error, error)

    def test_disabled_task_and_broken_formatter_keep_the_old_behaviour(self):
        task = self.make('CombatTask')
        task.exit_after_task = True
        with self.assertRaises(TaskDisabledException):
            task.run()
        self.assertNotIn('结果', task.info)
        self.assertEqual(self.shown, [])
        for name in ('hotel_result', 'combat_result'):
            with patch(f'src.daily_flow.stop_outcome.{name}', side_effect=KeyError('bad')):
                self.assertEqual(self.outcome('战斗画面消失，已停止。共操作 3 次'), '战斗画面消失，已停止。共操作 3 次') \
                    if name == 'combat_result' else None
                error = RuntimeError('限时战斗任务达到总超时')
                task = self.make('CombatTask')
                self.bind(task, NS(hwnd_window=self.window), NS())
                task.run_flow = lambda *a: (_ for _ in ()).throw(error)
                with self.assertRaises(RuntimeError) as caught:
                    task.run()
                self.assertIs(caught.exception, error)

    def test_a_broken_log_or_window_never_replaces_the_error(self):
        def broken(*args, **kwargs):
            raise AttributeError('logger')
        task = self.make('CombatTask')
        self.bind(task, NS(hwnd_window=self.window), NS())
        task.log_info = task.log_warning = broken
        error = RuntimeError('限时战斗任务达到总超时')
        task.run_flow = lambda *a: (_ for _ in ()).throw(error)
        self.finish(task, RuntimeError)
        self.assertIs(self.error, error)
        self.assertEqual(len(self.shown), 1)
        with patch('src.daily_flow.stop_outcome.combat_result', side_effect=KeyError('bad')):
            self.finish(task, RuntimeError)
        self.assertIs(self.error, error)

    def test_every_route_is_redacted(self):
        for secret in SECRETS:
            for value in (f'未知 {secret}', RuntimeError(secret)):
                with self.subTest(secret, kind=type(value).__name__):
                    self.shown.clear()
                    line = self.outcome(value)
                    self.assertIn('｜原因未确定：', line)
                    self.assert_safe(self.task)


class HotelTests(RunCase):
    def test_door_handoff_alerts_keep_their_text_level_and_duration(self):
        from src import log_overlay
        task = self.make('HotelTask')
        with patch.object(log_overlay, 'alert') as alert:
            task.show_hotel_handoff(waiting=True)
            alert.assert_called_once_with(((log_overlay.WARN, '请手动走进下一扇门'),
                                           (log_overlay.INFO, '进门后松手就接着打（最多等 3 分钟）')), 4.)
            alert.reset_mock()
            task.show_hotel_handoff(waiting=False)
            alert.assert_called_once_with([(log_overlay.GOOD, '自动接着打了，键盘鼠标先别动')], 5.)

    def stay(self, scenes, error=None, info=None, settings=None, **options):
        """用 tests/test_hotel_flow.py 的画面替身，但从 HotelTask.run 进入真实 run_hotel。"""
        real = hotel.run_hotel
        task = self.task = self.make('HotelTask', **(settings or {}))
        case = hotels.HotelFlowTests()

        def run(double, native, lease, journal):
            native.hwnd_window = NS(hwnd=17)
            double.executor.method.hwnd_window = native.hwnd_window
            self.bind(task, native, double.executor)
            task.next_frame, task.sleep, task.ocr = double.next_frame, double.sleep, lambda **k: []
            task.info.update(info or {})
            with patch.object(hotel, 'run_hotel', real):
                return self.finish(task, error)
        with patch.object(hotel, 'run_hotel', run):
            return case.simulate(scenes, **options)[0]

    def test_unconfirmed_next_step_names_the_last_operation(self):
        scene = hotels.scene
        line = self.stay([scene('home'), scene('unknown')])
        self.assertTrue(line.startswith('希尔伯特旅馆（实验） · 「打开主菜单」之后｜等待超时：'), line)
        self.assertEqual(len(self.shown), 1)

    def test_paid_dialog_is_not_submitted(self):
        scene = hotels.scene
        line = self.stay([scene('start', (1, 10), 'I')]*2 + [scene('paid', (1, 10), 'I')]*3)
        self.assertNotIn('已提交', line)
        self.assertIn('希尔伯特旅馆', line)

    def test_focus_loss_keeps_the_exception(self):
        line = self.stay([hotels.scene('door', (1, 10), 'I')], RuntimeError, lose_on_move=True)
        self.assertEqual(str(self.error), 'lost focus')
        self.assertIn('｜原因未确定：', line)

    def outcome(self, value, info=()):
        task = self.task = self.make('HotelTask')
        self.bind(task, NS(hwnd_window=self.window), NS())

        def run(*args):
            task.info.update(info)
            if isinstance(value, BaseException):
                raise value
            return value
        with patch.object(importlib.import_module('src.tasks.HotelTask'), 'run_hotel', run):
            return self.finish(task, type(value) if isinstance(value, BaseException) else None)

    def test_chest_search_result_keeps_the_actual_ending(self):
        for note, ending, kind in (
                ('未找到宝箱，继续走门', '保留进度重进超时，已停止输入。', '等待超时'),
                ('未找到宝箱，继续退房', '已点击退房结算页退出，未操作奖励或重新挑战。', '已结束')):
            with self.subTest(note):
                line = self.outcome(ending, {'旅馆奖励': note})
                self.assertIn(f'{kind}：{note}。{ending.rstrip("。")}', line)
                self.assertNotIn('已领取', line)

    def test_each_known_ending(self):
        cases = [
            ('已点击退房结算页退出，未操作奖励或重新挑战。', '已结束'), ('旅馆战斗失败，未终止结算或重新挑战', '已结束'),
            ('住宿中止，不视为通关，未退出或重新挑战', '已结束'),
            ('已完成旅馆选人排位（目标阵容已核验到位（未启用自动登记）），等待外部脚本接管。', '已结束'),
            ('住宿激励可能消耗 60/120 精力，未领取或放弃，请手动处理', '未提交'), ('这是终止结算确认，未提交，请手动处理', '未提交'),
            ('已点击登记入住，未核实房间进度，未重复提交。', '等待超时'),
            ('已尝试进入希尔伯特旅馆（重试 3/3），未核实加载完成或旅馆大厅，已停止按键。', '等待超时'),
            ('当前显示难度 II，与目标难度 III 不符，已停止。', '识别冲突'), ('房号或总数与已确认进度不符，未继续输入。', '识别冲突'),
            ('续订后应在 2/12 或 3/12，实际房号为 4/12，已停止输入。', '识别冲突'),
            ('未确认旅馆难度 III。请从旅馆大厅或显示房间进度和难度的页面启动。', '页面未识别'),
            ('点了几次「摩登时代层级」都没有打开。请先在游戏里点一下，看看是不是还没解锁。', '运行停止'),
            ('保留的是「窃语与秘辛」的进度，打开的却是「摩登时代」，没有续订。', '识别冲突'),
            ('难度 III 还没有配队，「旅馆自动选人」又是关着的。', '未提交'),
            ('难度 IV 的「自选奖励」还没挑。请先在游戏里挑好，再启动。', '未提交'),
            ('未找到旅馆的新提示。', '原因未确定'), (RuntimeError('旅馆任务达到总超时'), '等待超时'),
            ('已点击退房结算页退出，住宿激励已领取 2 次，未重新挑战。', '已结束'),
            ('已点击退房结算页退出，住宿激励已领取 1 次，未重新挑战。精力 11 不够单倍领取的 60，未领取住宿激励。', '已结束'),
            ('住宿激励的倍率、费用或精力没有核对上，未领取，请手动处理', '未提交'),
            ('点领取前弹窗、费用或精力一直在变，没有点击，未领取，请手动处理', '未提交'),
            ('精力 19 不够单倍领取的 60，未领取住宿激励', '未提交'),
            ('没有走到开启战斗的沙漏旁（换了几个地方环视，都没看到要找的标记），已停在本局。', '运行停止'),
            ('没有走到随机事件旁（走过 3 趟都没成功），已停在本局。', '运行停止'),
            ('没有走到开启战斗的沙漏旁（走了 60 秒一直没看到标记，最后在做：环视找走向开战点），已停在本局。', '运行停止'),
            ('没有走到住宿激励宝箱旁（走了 60 秒还没有出现 F 提示，最后在做：前面挡住了，往左绕），未领奖，已停在本局。', '运行停止'),
            ('没有走到退房离店旁（画面换了，没有走到要去的东西旁边），已停在末房。', '运行停止'),
            ('换了几个地方环视，都没看到门标，已停下', '页面未识别'), ('走向门超过 60 秒，已停下', '等待超时'),
            ('几次走过门口仍在原来的房间，已停下。', '运行停止'), ('在门口试了几次都没走进去，已停下', '运行停止'),
            ('绕了 15 次仍被挡住，离门还有 6 米，已停下', '运行停止'),
            ('已点击退出结算，未确认回到旅馆或大世界，本局不计入完成。', '等待超时'),
            ('选牌页没有进展，已停止输入。', '等待超时'),
            (hotel.TAKEN_OVER, '手动接管')]
        for value, kind in cases:
            with self.subTest(str(value)[:24]):
                self.assertIn(f'｜{kind}：', self.outcome(value))
        self.assertIn('（重试 3/3 次）', self.outcome(cases[7][0]))

    def test_next_round_starts_only_after_a_complete_one(self):
        full, broken = '四层速刷完成：已按设置处理奖励并退出结算页。', '没有走到住宿激励宝箱旁（走过 3 趟都没成功），未领奖，已停在本局。'
        room = (5, 12)
        rounds = {'胜利并领奖': dict(won={room}, claimed={room: 60}, left=True), '关闭领奖': dict(won={room}, skipped={room}, left=True),
                  '没打赢': dict(left=True), '没领到': dict(won={room}, left=True), '没确认退出': dict(won={room}, claimed={room: 60})}
        module = importlib.import_module('src.tasks.HotelTask')
        for name, state in rounds.items():
            with self.subTest(name):
                task = self.task = self.make('HotelTask', **{module.CFG_RUN_COUNT: 3})
                self.bind(task, NS(hwnd_window=self.window), NS())
                task.sleep, played = lambda n: None, []
                done = name in ('胜利并领奖', '关闭领奖')

                def run(task, native, lease, journal, receipt):
                    played.append(receipt)
                    vars(receipt).update(state)
                    return full if done else broken
                with patch.object(module, 'run_hotel', run):
                    line = self.finish(task)
                self.assertEqual(len(played), 3 if done else 1)
                self.assertEqual([r.collect_free for r in played], [False, False, True] if done else [False])
                self.assertIn('已完成 3/3 轮旅馆' if done else '没有走到住宿激励宝箱旁', line)
                self.assertEqual('停在第 1/3 轮' in line, not done)
                self.assertEqual('无需操作' in line, done)

    def test_a_stay_joined_after_its_last_fight_is_followed_by_the_next(self):
        """末房早就打完才接手：没有要领的宝箱，退房后第 2 轮照样登记入住。末房是自己打的、没领到宝箱，仍停在第 1 轮。"""
        scene, special, last = hotels.scene, hotel.hotel_special, (12, 12)
        after = [scene('unknown'), scene('register'), scene('unknown'), scene('start', (1, 10), 'I'), scene('paid')]
        for name, pages, lap in (('从末房接手', [scene('check', last, 'I'), scene('end')], '2/2'),
                                 ('从退房结算页接手', [scene('end')], '2/2'),
                                 ('末房是自己打的', [scene('start', last, 'I'), scene('battle'), scene('end')], '1/2')):
            with self.subTest(name), \
                 patch.object(special, 'checkout_prompt', side_effect=lambda f, *a: f[0] == 'check'), \
                 patch.object(special, 'checkout_action', side_effect=lambda f, *a, **k: f[0] == 'check' and ('退房离店', 'f')), \
                 patch.object(special, 'summary_exit', side_effect=lambda f, *a: f[0] == 'end' and special.SUMMARY_EXIT):
                self.stay(pages + after, settings={'刷取次数': 2, special.CFG_CLAIM_REWARD: True, '领取旅馆免费奖励': False})
                self.assertEqual(self.task.info['旅馆轮次'], lap)

    def test_rounds_left_are_named_with_what_to_do(self):
        for value, advice in (('旅馆战斗失败，未终止结算或重新挑战', '重新启动'), ('住宿中止，不视为通关，未退出或重新挑战', '重新启动'),
                              ('已点击退房结算页退出，未操作奖励或重新挑战。', '重新启动'),
                              ('四层速刷完成：精力 11 不够单倍领取的 60，未领取住宿激励，已退出结算页。', '补充精力'),
                              (RuntimeError('旅馆任务达到总超时'), '总超时（秒）')):
            with self.subTest(str(value)[:12]):
                task = self.task = self.make('HotelTask', 刷取次数=3)
                self.bind(task, NS(hwnd_window=self.window), NS())

                def run(*args):
                    if isinstance(value, BaseException):
                        raise value
                    return value
                with patch.object(importlib.import_module('src.tasks.HotelTask'), 'run_hotel', run):
                    line = self.finish(task, RuntimeError if isinstance(value, BaseException) else None)
                self.assertIn('（停在第 1/3 轮）', line)
                self.assertIn(advice, line.partition('｜建议：')[2])

    def test_a_single_round_names_the_setting_for_more(self):
        for value in ('已点击退房结算页退出，未操作奖励或重新挑战。', '已点击退房结算页退出，住宿激励已领取 1 次，未重新挑战。',
                      '四层速刷完成：已按设置处理奖励，已退出。', '旅馆已完成，免费奖励已领取。已点击退房结算页退出，未操作奖励或重新挑战。'):
            with self.subTest(value[:12]):
                self.assertIn('（刷取次数 1，已打完 1 轮）｜建议：想连着刷几局，在高级设置调大「刷取次数」',
                              self.outcome(value))
        self.assertIn('1 只刷一轮', self.task.config_description['刷取次数'])

    def test_hotel_free_rewards_off(self):
        task = self.task = self.make('HotelTask', **{'领取旅馆免费奖励': False})
        self.bind(task, NS(hwnd_window=self.window), NS())

        def run(task, native, lease, journal, receipt):
            self.assertFalse(receipt.collect_free)
            receipt.left = True
            receipt.won.add((12, 12))
            receipt.skipped.add((12, 12))
            return '已点击退房结算页退出，未操作奖励或重新挑战。'
        with patch.object(importlib.import_module('src.tasks.HotelTask'), 'run_hotel', run):
            self.assertIn('已结束', self.finish(task))

    def test_unclear_reward_names_the_record_and_never_starts_another_round(self):
        from src.daily_flow.modules import hotel_reward
        module = importlib.import_module('src.tasks.HotelTask')
        task = self.task = self.make('HotelTask', **{module.CFG_RUN_COUNT: 3, '自动领取宝箱奖励': True})
        clicks = []
        self.bind(task, NS(hwnd_window=self.window, click_client=lambda *a: clicks.append(a)), NS())
        task.sleep = lambda n: None

        def run(task, native, lease, journal, receipt):
            task.info['旅馆奖励'] = '未找到宝箱，继续走门'
            return hotel_reward.claim_once(task, native, journal, lambda: None, lambda: None)
        with patch.object(module, 'run_hotel', run), \
             patch.object(hotel_reward, 'read_offer', return_value=hotel_reward.Offer(79, 240, 60, (1007, 760))), \
             patch.object(hotel_reward, 'energy', return_value=Balance(79, 240)):
            line = self.finish(task, RuntimeError)
        self.assertEqual(len(clicks), 1)
        self.assertIn('住宿激励', line)
        self.assertIn('领奖已点击，未核验结果', line)
        self.assertNotIn('继续走门', line)
        self.assertEqual(self.shown[-1].record, 'daily-pending-hotel.json')

    def test_claim_that_was_not_clicked_is_not_reported_later(self):
        """按下前弹窗变了，记录已撤回；接着因别的原因停下，不能说还有一笔领奖没核对。"""
        from src.daily_flow.modules import hotel_reward
        module = importlib.import_module('src.tasks.HotelTask')
        task = self.task = self.make('HotelTask', **{module.CFG_RUN_COUNT: 3, '自动领取宝箱奖励': True})
        point = (1007, 760)
        self.bind(task, NS(hwnd_window=self.window, point=point, click_client=lambda label, at, guard: guard()), NS())
        task.sleep = lambda n: None
        offer = hotel_reward.Offer(79, 240, 60, point)
        with patch.object(module, 'run_hotel', lambda task, native, lease, journal, receipt: hotel_reward.claim_once(
                task, native, journal, lambda: None, lambda: None)), \
             patch.object(hotel_reward, 'read_offer', side_effect=[offer]*3 + [None, RuntimeError('旅馆任务达到总超时')]):
            line = self.finish(task, RuntimeError)
        self.assertIn('等待超时', line)
        self.assertNotIn('住宿激励', line)
        self.assertFalse(self.shown[-1].record)

    def test_hotel_stop_keeps_the_full_room_reading(self):
        scene = hotels.scene
        self.stay([scene('unknown', (9, 12), 'II'), scene('unknown'), scene('paid')], settings={'旅馆难度': '难度 II'})
        evidence = '本帧房号未读到；确认房号=(9, 12)，本帧=None，本帧难度=未读到；'
        self.assertEqual(self.task.info['旅馆定位'], evidence)
        self.assertIn('停止前证据：' + evidence, self.shown[0].detail)

    def test_evidence_row_is_redacted_before_the_details(self):
        evidence = '没读到选门提示，直接找门；确认房号=(1, 10)，本帧=(1, 10)；'
        for secret in SECRETS:
            with self.subTest(secret):
                self.shown.clear()
                self.outcome('换了几个地方环视，都没看到门标，已停下', {'旅馆停止前证据': evidence + secret, '旅馆重试': '登记 2/3'})
                self.assertIn('停止前证据：没读到选门提示', self.shown[0].detail)
                self.assertIn('旅馆重试：登记 2/3', self.shown[0].detail)
                self.assert_safe(self.task)


class Training(RunCase):
    """真实 TrainingTask.run → run_training / run_queue → execute；画面和输入用 FakeGame。"""

    def enter(self, game, error=None, before=None, **config):
        task = self.task = self.make('TrainingTask', **{
            tr.ALLOW: True, tr.RATE: tr.SINGLE, tr.TARGET: '日常筹备', '日常筹备': A, '按培养目标选副本': False, **config})
        self.game = game
        native = NS(click_client=game.click, activity_keys=game.keys, send_reward_esc=game.esc,
                    send_reward_point=game.point, training_scroll=game.training_scroll, hwnd_window=self.window)
        self.bind(task, native, NS())
        task.sleep = game.sleep
        for target, name, value in ((tr, 'open_session', game.open_session), (tq.training_return, 'back', game.back),
                                    (tr.combat, 'run_combat', game.combat), (tr, 'monotonic', game.clock),
                                    (training_nav, 'monotonic', game.clock),
                                    (combat_modes, 'available', lambda: False)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        if before:
            before(task)
        return self.finish(task, error)

    def play(self, **options):
        return queues.FakeGame(self, **options)


class TrainingSingleTests(Training):
    def test_verified_round_is_done(self):
        line = self.enter(self.play())
        self.assertIn('自动历练 · 本轮结束｜已核验：', line)
        self.assertIn('已核验 1/1 场', line)
        self.assertEqual(self.shown, [])

    def test_user_limits_are_a_normal_end(self):
        line = self.enter(self.play(), **{tr.RUNS: 3, tr.BUDGET: 60})
        self.assertIn('｜已核验：', line)
        self.assertIn('预算或剩余精力不足以领取下一场', line)
        self.assertIn('已核验 2/3 场', line)
        self.assertEqual(self.shown, [])
        line = self.enter(self.play(energy=60), **{tr.RESERVE: 45})
        self.assertIn('｜已结束：', line)
        self.assertIn('低于预留 45', line)

    def test_fewer_rounds_than_wanted_names_the_setting_to_change(self):
        cases = (('预算用完', dict(), {tr.RUNS: 3, tr.BUDGET: 60}, '2/3', tr.BUDGET),
                 ('精力不够', dict(energy=60), {tr.RUNS: 3, tr.BUDGET: 90}, '2/3', '精力不够就等恢复'),
                 ('留够预留', dict(energy=100), {tr.RUNS: 3, tr.BUDGET: 90, tr.RESERVE: 45}, '1/3', tr.RESERVE),
                 ('一场都没打', dict(energy=60), {tr.RUNS: 3, tr.BUDGET: 90, tr.RESERVE: 45}, '0/3', tr.RESERVE),
                 ('只填了预算', dict(), {tr.BUDGET: 240}, '1/1', tr.RUNS))
        for name, options, config, done, setting in cases:
            with self.subTest(name):
                line = self.enter(self.play(**options), **config)
                self.assertIn(f'已核验 {done} 场', line)
                self.assertIn(setting, line)
                self.assertNotIn('无需操作', line)
                self.assertTrue(setting in self.task.config or '精力' in setting)
        self.assertEqual(self.shown, [])

    def test_all_wanted_rounds_need_nothing_more(self):
        self.assertIn('｜建议：无需操作', self.enter(self.play(), **{tr.RUNS: 2, tr.BUDGET: 60}))

    def test_a_single_round_names_both_settings_for_more(self):
        for config in ({}, {tr.BUDGET: 30}):
            with self.subTest(config):
                line = self.enter(self.play(), **config)
                self.assertIn(f'｜建议：想多打几场，在高级设置调大「{tr.RUNS}」，并填写「{tr.BUDGET}」', line)

    def test_a_fight_taken_over_says_how_to_get_the_reward(self):
        for allow in (True, False):
            with self.subTest(允许消耗精力=allow):
                game = self.play()
                game.state = Scene('battle')
                line = self.enter(game, **{tr.ALLOW: allow, tr.RUNS: 3, tr.BUDGET: 90})
                self.assertIn(f'打开「{tr.ALLOW}」，从大世界启动', line)
                self.assertEqual(game.claims, {})

    def test_time_limit_covers_the_whole_run_and_says_so(self):
        self.enter(self.play())
        about = self.task.config_description['总超时（秒）']
        self.assertIn('整轮合计', about)
        self.assertLessEqual(len(about), 36)

    def test_unconfirmed_claim_is_submitted_only_after_the_click_returned(self):
        line = self.enter(self.play(unclear=(A, 1)), RuntimeError)
        self.assertEqual(self.game.claims, {A: 1})
        self.assertIn('自动历练 · 第 1 场领奖｜已提交待核验：', line)
        self.assertIn(CHECK_FIRST, line)
        self.assertEqual(self.shown[0].record, 'daily-pending-training.json')
        self.assertTrue(self.journal.for_module('training').has_pending())

    def test_claim_guard_refusal_after_record_before_click_is_unclear(self):
        def before(task):
            original_begin = ActionJournal.begin

            def begin(journal, plan):
                token = original_begin(journal, plan)
                if plan.action_id == 'training_reward':
                    task.config[tr.ALLOW] = False
                return token

            self.enterContext(patch.object(ActionJournal, 'begin', begin))

        line = self.enter(self.play(), RuntimeError, before=before)
        self.assertIn('提交结果不明', line)
        self.assertNotIn('已提交', line)
        self.assertEqual(self.game.claims, {})
        self.assertTrue(self.journal.for_module('training').has_pending())

    def test_claim_interrupted_during_the_click_is_unclear(self):
        def hook(game, name):
            if name == 'training_confirm':
                raise blocked('点击位置被遮挡，未点击。')
        line = self.enter(self.play(hook=hook), RuntimeError)
        self.assertIn('｜提交结果不明：', line)
        self.assertNotIn('已提交', line)
        self.assertIn('首次原因：窗口失焦：点击位置被遮挡，未点击', self.shown[0].detail)

    def test_claim_stays_doubtful_when_its_record_vanishes(self):
        def hook(game, name):
            if name == 'training_confirm':
                self.journal.for_module('training').path.unlink()
                raise blocked('点击位置被遮挡，未点击。')
        line = self.enter(self.play(hook=hook), PendingOperationError)
        self.assertIn('｜提交结果不明：', line)
        self.assertIn('没有留下待核验记录', line)

    def test_unconfirmed_restart_is_doubtful_after_a_verified_claim(self):
        game = self.play()
        click = game.click

        def press(name, point, guard):
            if name != 'training_retry':
                click(name, point, guard)
                if name == 'training_confirm':
                    game.state = Scene('result', (708, 988), retry_point=(1200, 988), retry_label_cost=30)
                return
            guard()
            game.state = Scene('unknown')
        game.click = press
        line = self.enter(game, RuntimeError, **{tr.RUNS: 2, tr.BUDGET: 60})
        self.assertIn('续战｜', line)
        self.assertNotIn('｜未提交', line)
        self.assertIn('已核验 1/2 场', line)
        self.assertEqual(self.shown[0].record, 'daily-pending-training.json')

    def test_refusals_before_any_input_are_not_submitted(self):
        line = self.enter(self.play(), **{tr.BUDGET: 20, tr.RUNS: 3})
        self.assertIn('自动历练 · 启动阶段｜未提交：本轮精力预算低于单场费用', line)
        self.assertEqual(self.game.moves, [])
        line = self.enter(self.play(), **{'日常筹备': '请选择副本'})
        self.assertIn('｜未提交：请先选择分类和副本', line)
        line = self.enter(self.play(missing_templates={A}))
        self.assertIn('｜未提交：本地历练或战斗模板不完整', line)

    def test_permission_off_from_the_open_world_is_a_setting_not_a_bug(self):
        line = self.enter(self.play(), RuntimeError, **{tr.ALLOW: False})
        self.assertIn('自动历练 · 启动阶段｜未提交：未开启「允许消耗精力领奖」', line)
        self.assertIn('｜建议：打开任务设置', line)
        self.assertEqual(self.game.moves, [])

    def test_another_tasks_record_does_not_change_this_result(self):
        real = tr.run_training

        def run(*args, **kwargs):
            result = real(*args, **kwargs)
            self.journal.legacy_path.write_text('2026-12-23 10:00:00 当前可领取', encoding='utf8')
            return result
        with patch.object(tr, 'run_training', run):
            line = self.enter(self.play())
        self.assertIn('自动历练 · 本轮结束｜已核验：', line)
        self.assertIn('｜另需先核对：「地产领取记录（estate-pending.txt）」提交结果不明', line)
        self.journal.legacy_path.unlink()
        real_queue = tq.run_queue

        def run_queue(*args, **kwargs):
            result = real_queue(*args, **kwargs)
            self.journal.legacy_path.write_text('2026-12-23 10:00:00 当前可领取', encoding='utf8')
            return result
        with patch.object(tq, 'run_queue', run_queue):
            line = self.enter(self.play(), **{tq.ENABLE: True, tr.BUDGET: 60, tq.QUEUE: [queues.item(A, 1)]})
        self.assertIn('自动历练 · 本轮结束｜已核验：', line)
        self.assertIn('｜另需先核对：「地产领取记录', line)

    def test_type_and_receipt_decide_when_the_text_is_new(self):
        def limit(*args, receipt, **kwargs):
            receipt.planned_runs = 2
            raise tr.LimitReached('新的上限说明')

        def entered(*args, receipt, **kwargs):
            receipt.planned_runs, receipt.entered = 1, True
            return '新的战后说明'
        with patch.object(tr, 'run_training', limit):
            self.assertIn('｜已结束：新的上限说明', self.enter(self.play()))
        with patch.object(tr, 'run_training', entered):
            self.assertIn('第 1 场领奖前｜原因未确定：新的战后说明', self.enter(self.play()))

    def test_second_run_does_not_reuse_the_first_receipt(self):
        self.enter(self.play())
        self.task.config['日常筹备'] = '请选择副本'
        line = self.finish(self.task)
        self.assertIn('自动历练 · 启动阶段｜未提交：请先选择分类和副本', line)
        self.assertNotIn('已核验', line)

    def test_takeover_without_permission_is_a_normal_end(self):
        game = self.play()
        game.state = Scene('battle')
        line = self.enter(game, **{tr.ALLOW: False})
        self.assertIn('｜已结束：', line)
        self.assertIn('未领取或放弃奖励', line)

    def test_f10_before_the_claim(self):
        def hook(game, name):
            if name == 'combat':
                raise AssertionError
            if name == 'training_enter':
                raise hard_stop('按下 F10，停止本次前台操作')
        line = self.enter(self.play(hook=hook), RuntimeError)
        self.assertIn('｜手动接管：按下 F10', line)
        self.assertFalse(self.journal.has_pending())

    def test_formatter_failure_keeps_text_and_exception(self):
        with patch('src.daily_flow.stop_outcome.training_result', side_effect=KeyError('bad')):
            self.assertIn('已按单倍提交', self.enter(self.play()))
            self.task.info.clear()
            task = self.task
            self.game = self.play(unclear=(A, 1))
            with self.assertRaisesRegex(RuntimeError, '未确认历练下一步'):
                with patch.object(tr, 'open_session', self.game.open_session):
                    self.native.click_client, self.native.activity_keys = self.game.click, self.game.keys
                    self.native.send_reward_esc, self.native.send_reward_point = self.game.esc, self.game.point
                    with patch.object(tr, 'monotonic', self.game.clock), patch.object(training_nav, 'monotonic', self.game.clock), \
                            patch.object(tr.combat, 'run_combat', autospec=True, side_effect=self.game.combat):
                        task.sleep = self.game.sleep
                        task.run()
        self.assertEqual(task.info[tr.STOP], '未确认历练下一步，停止操作')


class TrainingQueueTests(Training):
    def queue(self, items, game=None, error=None, budget=120, **config):
        return self.enter(game or self.play(), error, **{tr.BUDGET: budget, tq.ENABLE: True, tq.QUEUE: [
            queues.item(*entry) for entry in items], **config})

    def test_a_kept_record_is_never_a_normal_end(self):
        def run(task, native, lease, journal, plan, report, *, prepare):
            journal.begin(ActionPlan('training', 'training_reward', 'single', 'training_confirm', '领取', mutating=True))
            report.items[0].status = 'stopped'
            report.items[0].note = '预算或剩余精力不足以领取下一场，已停止'
            report.stop = '第 1 项未打满：预算或剩余精力不足以领取下一场，已停止'
            return report.text()
        with patch.object(tq, 'run_queue', run):
            line = self.queue([(A, 1)])
        self.assertIn('第 1 项 实战锻炼｜提交结果不明：', line)

    def test_all_done(self):
        line = self.queue([(A, 1), (B, 1)])
        self.assertIn('自动历练 · 本轮结束｜已核验：', line)
        self.assertIn('已核验 2/2 场', line)
        self.assertEqual(self.shown, [])

    def test_claim_doubt_halts_and_lists_every_item(self):
        line = self.queue([(A, 1), (B, 1), (C, 1)], self.play(unclear=(B, 1)), RuntimeError)
        self.assertIn('自动历练 · 第 2 项 资金筹集｜已提交待核验：', line)
        self.assertIn('已核验 1/3 场', line)
        detail = self.shown[0].detail
        for index, (target, kind) in enumerate(((A, '已核验'), (B, '已提交待核验'), (C, '未执行')), 1):
            rows = [row for row in detail.split('\n') if row.startswith(f'{index}. ')]
            self.assertEqual(len(rows), 1, detail)
            self.assertIn(f'·{target}：{kind}', rows[0])
        self.assertEqual(self.shown[0].record, 'daily-pending-training.json')

    def test_user_budget_is_a_normal_end(self):
        line = self.queue([(A, 2), (B, 2)], budget=60)
        self.assertIn('｜已核验：', line)
        self.assertIn('第 2 项起未开始', line)
        self.assertEqual(self.shown, [])

    def test_a_queue_cut_short_names_the_setting_to_change(self):
        cases = (('下一项的预算不够', [(A, 2), (B, 2)], 60, {}, {}, '2/4', tr.BUDGET),
                 ('打到一半预算不够', [(A, 2), (B, 2)], 90, {}, {}, '3/4', tr.BUDGET),
                 ('下一项的精力不够', [(A, 1), (B, 1)], 60, dict(energy=50), {}, '1/2', '等精力恢复或补充精力'),
                 ('留够预留', [(A, 3)], 90, dict(energy=100), {tr.RESERVE: 45}, '1/3', tr.RESERVE))
        for name, items, budget, options, config, done, setting in cases:
            with self.subTest(name):
                line = self.queue(items, self.play(**options), budget=budget, **config)
                self.assertIn(f'已核验 {done} 场', line)
                self.assertIn(setting, line)
                self.assertNotIn('无需操作', line)
        self.assertEqual(self.shown, [])

    def test_halting_item_is_named_after_a_skip(self):
        def hook(game, name):
            if game.target == C and name == 'training_enter':
                raise hard_stop('没有登记过的接管说明')
        line = self.queue([(A, 1), (B, 1), (C, 1)], self.play(unavailable={A}, hook=hook), RuntimeError)
        self.assertIn('自动历练 · 第 3 项 燃烧实验｜手动接管：', line)
        self.assertIn('1. 日常筹备·实战锻炼：未执行', self.shown[0].detail)

    def test_changed_settings_and_refusals_are_not_submitted(self):
        line = self.queue([(A, 1)], **{tr.ALLOW: False})
        self.assertIn('｜未提交：', line)
        line = self.queue([])
        self.assertIn('｜未提交：', line)
        self.assertIn('队列为空', line)
        line = self.queue([(A, 1), (B, 1)], self.play(edit_at_item=2), RuntimeError)
        self.assertIn('第 2 项 资金筹集｜运行停止：历练队列、倍率、授权、预算或预留精力变化', line)

    def drift(self):
        game = self.play()
        real = game.combat

        def fight(*args, **kwargs):
            result = real(*args, **kwargs)
            if game.claims.get(A) == 1:
                game.energy -= 7
            return result
        game.combat = fight
        return game

    def test_round_prefix_does_not_hide_a_known_cause(self):
        line = self.queue([(A, 3), (B, 1)], self.drift(), budget=240)
        self.assertIn('自动历练 · 第 1 项 实战锻炼｜识别冲突：战后精力与预算基线不一致', line)
        self.assertIn('在游戏内核对精力', line)

    def test_failure_between_items_names_the_next_item(self):
        def before(task):
            opened, real = [], tr.open_session

            def open_session(*args, **kwargs):
                opened.append(1)
                if len(opened) == 2:
                    raise RuntimeError('达到活动总超时')
                return real(*args, **kwargs)
            patcher = patch.object(tr, 'open_session', open_session)
            patcher.start()
            self.addCleanup(patcher.stop)
        line = self.enter(self.play(), RuntimeError, before, **{
            tr.BUDGET: 120, tq.ENABLE: True, tq.QUEUE: [queues.item(A, 1), queues.item(B, 1)]})
        self.assertIn('自动历练 · 第 2 项 资金筹集开始前｜等待超时：', line)
        self.assertIn('已核验 1/2 场', line)

    def test_a_queue_that_only_skipped_did_not_complete(self):
        line = self.queue([(A, 1), (B, 1)], self.play(unavailable={A, B}))
        self.assertIn('自动历练 · 本轮结束｜未执行：没有打任何一场，2 项都已跳过：没有副本直达按钮', line)
        for wrong in ('队列已完成', '无需操作'):
            self.assertNotIn(wrong, line)
        self.assertEqual(len(self.shown), 1)

    def test_a_new_refusal_text_is_still_not_submitted(self):
        with patch.object(tq, 'run_queue', side_effect=tr.TrainingSkip('未取得队列计划，未执行')):
            self.assertIn('｜未提交：未取得队列计划，未执行', self.queue([(A, 1)]))

    def test_plan_changed_after_it_was_shown_is_not_submitted(self):
        def before(task):
            show = task.info_set

            def info_set(key, value):
                show(key, value)
                if key == tq.PLAN:
                    task.config[tr.BUDGET] = 60
            task.info_set = info_set
        game = self.play()
        line = self.enter(game, before=before, **{tr.BUDGET: 120, tq.ENABLE: True, tq.QUEUE: [queues.item(A, 1)]})
        self.assertIn('｜未提交：显示计划后设置已变化', line)
        self.assertEqual(game.moves, [])

    def test_earlier_doubt_and_another_tasks_record_are_both_named(self):
        def run(task, native, lease, journal, plan, report, *, prepare):
            report.items[0].status, report.items[0].receipt = 'done', tr.TrainingReceipt(entered=True, submitted=True)
            report.items[1].status, report.items[1].note = 'stopped', '未确认历练入口或下一页'
            journal.legacy_path.write_text('2026-12-23 10:00:00 当前可领取', encoding='utf8')
            return report.text()
        with patch.object(tq, 'run_queue', run):
            line = self.queue([(A, 1), (B, 1)])
        for text in ('「第 1 项 实战锻炼」提交结果不明', '「地产领取记录（estate-pending.txt）」提交结果不明',
                     '没有留下待核验记录，重复领取不受保护', '处理这一笔，核对前不要重复领取'):
            self.assertIn(text, line)

    def test_an_earlier_doubtful_claim_is_never_hidden(self):
        """执行器目前不会这样继续；万一发生，首行仍要点名前面那一项。"""
        def run(task, native, lease, journal, plan, report, *, prepare):
            report.items[0].status, report.items[0].receipt = 'done', tr.TrainingReceipt(entered=True, submitted=True)
            report.items[1].status, report.items[1].note = 'stopped', '未确认历练入口或下一页'
            report.stop = '第 2 项未入场，队列停止：未确认历练入口或下一页'
            return report.text()
        with patch.object(tq, 'run_queue', run):
            line = self.queue([(A, 1), (B, 1)])
        self.assertIn('自动历练 · 第 2 项 资金筹集｜', line)
        self.assertIn('｜另需先核对：「第 1 项 实战锻炼」提交结果不明｜建议：先核对「第 1 项 实战锻炼」', line)

    def test_every_route_is_redacted(self):
        for secret in SECRETS:
            def run(task, native, lease, journal, plan, report, *, prepare):
                report.items[0].status, report.items[0].note = 'stopped', secret
                report.stop = '第 1 项：' + secret
                raise RuntimeError(secret)
            with self.subTest(secret), patch.object(tq, 'run_queue', run):
                self.shown.clear()
                self.queue([(A, 1)], error=RuntimeError)
                self.assert_safe(self.task)
                self.assertFalse(any(leak in self.task.info[tr.STOP] + self.task.info[tq.RESULT] for leak in LEAKS))


class VineTests(RunCase):
    capture, click, ready = campaigns.CampaignTests.capture, campaigns.CampaignTests.click, \
        campaigns.RewardReasonCampaignTests.ready

    def setUp(self):
        super().setUp()
        campaigns.CampaignTests.setUp(self)
        self.journal = ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')

    def play(self, states, error=None, reads=(), **config):
        task = self.make('ActivityTask', 'VineTask', **{**self.settings, **config})
        self.bound = task
        self.window.visible_monitors = []
        stream, values = iter(states), iter(reads)

        def player():
            made = campaigns.vine.Player()
            made.step = campaigns.CampaignTests.follow(self, stream)
            return made

        def read(frame, task, hit, *, why=None, **_):
            value = next(values, None)
            if isinstance(value, str):
                if why is not None:
                    why.append(value)
                return None
            return value
        task.player = player
        self.bind(task, self.native, self.executor)
        task.next_frame, task.ocr = self.capture, self.task.ocr
        now = [0.]
        task.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
        self.executor.feature_set = NS(check_size=lambda f: True, feature_exists=lambda k: True)
        with patch.object(vine_reward, 'read_reward', read), \
                patch('src.daily_flow.activities.unique_hit', lambda *a: None), \
                patch('src.daily_flow.activities.monotonic', lambda: now[0]), \
                patch('src.daily_flow.modules.activity_nav.observe', lambda *a, **k: None), \
                patch('src.daily_flow.activities.check_task_runtime', lambda task: None):
            return self.finish(task, error)

    def claim(self, reads, error=None, won=True):
        return self.play([self.start]*2 + [dict(page='result', won=won)]*2, error, reads, 领取次数=1)

    def test_reward_states(self):
        before, after = self.ready(True)
        line = self.claim([before]*4 + [after]*2)
        self.assertIn('红藤秘弈 · 本轮结束｜已核验：', line)
        self.assertEqual(self.shown, [])
        line = self.claim(['price'])
        self.assertIn('｜未提交：标价与份数不符，每份 5 点', line)
        self.assertIn('已核验领取 0/1', line)
        line = self.claim([before]*4 + [None]*30, vine_reward.RewardUncertain)
        self.assertIn('红藤秘弈 · 结算领奖｜已提交待核验：', line)
        self.assertTrue(self.shown[-1].prompted)
        self.assertIn(CHECK_FIRST, line)
        line = self.claim([before]*4, PendingOperationError)
        self.assertIn('｜未提交：已有操作尚未核验', line)

    def test_reward_click_interrupted_is_unclear_even_without_a_record(self):
        before, _ = self.ready(True)

        def refuse(key, point, guard):
            if key == 'vine_claim':
                raise blocked('点击位置被遮挡，未点击。')
            campaigns.CampaignTests.click(self, key, point, guard)
        self.native.click_client = refuse
        line = self.claim([before]*4, vine_reward.RewardUncertain)
        self.assertIn('｜提交结果不明：', line)
        self.assertIn('首次原因：窗口失焦：点击位置被遮挡', self.shown[-1].detail)
        self.journal.for_module('vine').path.unlink()

        def vanish(key, point, guard):
            if key == 'vine_claim':
                self.journal.for_module('vine').path.unlink()
            campaigns.CampaignTests.click(self, key, point, guard)
        self.native.click_client = vanish
        line = self.claim([before]*4 + [None]*30, PendingOperationError)
        self.assertIn('红藤秘弈 · 结算领奖｜提交结果不明：', line)
        self.assertIn('没有留下待核验记录', line)

    def shop(self, trade, states=(), error=None):
        page = dict(page='shop', label='离开商店', click=(1200, 960))
        with patch.object(vine_shop, 'handle_shop', trade), patch('src.daily_flow.activities.point_allowed', lambda *a: True):
            return self.play([self.start]*2 + [page]*3 + list(states), error, **{vine_shop.OPTION: True})

    def buy(self, task, native, lease, journal, read, guard, **kwargs):
        """真实 _buy_one：点击后画面一直没有回执。"""
        offer = NS(category='white', kind='white', name='知情者', clues=9, price=3, point=(900, 480), slot=(0, 0), owned=1)
        with patch.object(vine_shop, '_shop', lambda hit: False), patch.object(vine_shop, '_clues', lambda *a: None):
            vine_shop._buy_one(task, native, lease, journal, read, guard, offer, set())
        raise AssertionError('不应到达')

    def test_uncertain_purchase_is_not_hidden_by_a_later_ending(self):
        line = self.shop(self.buy)
        self.assertIn('结束', line)
        self.assertIn('｜另需先核对：「局内商店」提交结果不明｜建议：先核对「局内商店」', line)
        self.assertEqual(self.shown[-1].record, 'daily-pending-vine-shop.json')

    def test_two_uncertain_operations_keep_both_warnings(self):
        before, _ = self.ready(True)
        page = dict(page='shop', label='离开商店', click=(1200, 960))
        with patch.object(vine_shop, 'handle_shop', self.buy), patch('src.daily_flow.activities.point_allowed', lambda *a: True):
            line = self.play([self.start]*2 + [page]*3 + [dict(page='result', won=True)]*2, vine_reward.RewardUncertain,
                             [before]*4 + [None]*30, 领取次数=1, **{vine_shop.OPTION: True})
        self.assertIn('结算领奖｜已提交待核验：', line)
        advice = line.partition('｜建议：')[2]
        self.assertTrue(advice.startswith('先核对「局内商店」：先在本局商店核对'), advice)
        self.assertIn('再核对「结算领奖」：', advice)
        self.assertIn('核对前不要重复领取', advice)

    def test_shop_doubt_and_another_tasks_record_are_both_named(self):
        def click(key, point, guard):
            campaigns.CampaignTests.click(self, key, point, guard)
            if key == 'vine_upgrade':
                self.journal.legacy_path.write_text('2026-12-23 10:00:00 当前可领取', encoding='utf8')
        self.native.click_client = click
        line = self.shop(self.buy, error=vine_shop.VineShopUncertain)
        self.assertIn('局内商店｜提交结果不明：', line)
        self.assertIn('「地产领取记录（estate-pending.txt）」', line)
        self.assertIn('先在本局商店核对', line)

    def new_game(self, error=None, last='已到最后一个挑战角色，不重复循环'):
        """买入结果不明后在同一次运行里开新局：真实流程把旧记录留档。"""
        page = dict(page='shop', label='离开商店', click=(1200, 960))
        lost = dict(self.end)
        hand = dict(page='hand', label='等待', cards=tuple('12345678'), hand_size=8, selected=(), plays=4, discards=3)
        with patch.object(vine_shop, 'handle_shop', self.buy), patch('src.daily_flow.activities.point_allowed', lambda *a: True):
            return self.play([self.start]*2 + [page]*3 + [lost]*3 + [hand]*3 + [dict(page='stuck', label=last)], error,
                             **{vine_shop.OPTION: True})

    def test_an_archived_purchase_stays_visible_after_a_new_game(self):
        line = self.new_game()
        self.assertFalse(self.journal.vine_shop().path.exists())
        self.assertEqual(len(list((self.dir / 'vine-shop-history').iterdir())), 1)
        self.assertIn('｜已结束：已到最后一个挑战角色', line)
        self.assertNotIn('无需操作', line)
        self.assertIn('旧局商店有 1 笔买卖结果不明，记录已留档', line)
        self.assertIn('留档：旧局商店有 1 笔买卖结果不明', self.shown[-1].detail)
        self.shown.clear()
        self.assertNotIn('留档', self.outcome('已到最后一个挑战角色，不重复循环'))  # 以前留档的不再提
        self.assertEqual(self.shown, [])

    def test_vine_wording_does_not_mention_coffee(self):
        line = self.play([dict(page='result', won=True)]*400)
        self.assertIn('｜未提交：停在结算页，未确认是本次完成的牌局', line)
        self.assertNotIn('营业', line)

    def test_a_normal_end_still_shows_an_uncertain_purchase(self):
        line = self.shop(self.buy, [dict(page='stuck', label='已到最后一个挑战角色，不重复循环')])
        self.assertIn('｜已结束：', line)
        self.assertIn('｜另需先核对：「局内商店」提交结果不明', line)
        self.assertEqual(len(self.shown), 1)

    def test_the_exception_type_alone_is_enough_for_doubt(self):
        self.assertIn('局内商店｜提交结果不明：', self.outcome(vine_shop.VineShopUncertain('新的说明')))
        self.assertIn('结算领奖｜提交结果不明：', self.outcome(vine_reward.RewardUncertain('提交过程中断')))
        self.assertIn('结算领奖｜已提交待核验：', self.outcome(vine_reward.RewardUncertain('提交后回执不明')))

    def test_uncertain_purchase_whose_record_vanished_is_doubtful(self):
        def trade(*args, **kwargs):
            try:
                self.buy(*args, **kwargs)
            finally:
                self.journal.vine_shop().path.unlink()
        line = self.shop(trade, error=vine_shop.VineShopUncertain)
        self.assertIn('红藤秘弈 · 局内商店｜提交结果不明：', line)

    def test_uncertain_sale_is_doubtful(self):
        def sell(task, native, lease, journal, read, guard, **kwargs):
            task.config.update({vine_sale.SALE_OPTION: True})
            offer = NS(capacity=2, clues=9, matches=lambda other: True)
            task.ocr = lambda **k: [NS(name='知情者', center=lambda: (300, 230))]
            held = [{'name': '甲'}, {'name': '乙'}]
            with patch.object(vine_sale, 'stock', lambda *a: (2, 2)), \
                    patch.object(vine_sale, 'read_sale', lambda *a: vine_sale.Sale((900, 480), 2)):
                vine_sale.execute_sale(task, native, lease, journal, read, guard, offer=offer, index=0, held=held,
                                       all_offers=lambda *a, **k: [offer], shop=lambda *a: True,
                                       clues=lambda *a: 9, refund=2)
        line = self.shop(sell, error=RuntimeError)
        self.assertIn('红藤秘弈 · 局内商店｜提交结果不明：', line)
        self.assertIn('vine_sell', [key for key, _ in self.inputs])
        self.assertEqual(self.shown[-1].record, 'daily-pending-vine-shop.json')

    def test_page_and_card_states(self):
        self.assertIn('· 启动阶段｜页面未识别：启动后未认出活动画面｜建议：停在大世界、主菜单或红藤',
                      self.play([dict(page='unknown')]*400))
        line = self.play([self.start]*2 + [dict(page='unknown')]*400)
        self.assertIn('「回合开始」之后｜', line)
        self.assertIn('（已重挑战 1 次）', self.play(
            [self.start]*2 + [self.end]*3 + [self.start]*2 + [self.end]*3))
        self.assertEqual([view.headline for view in self.shown if '竞秘失败' in view.headline], [])

    def outcome(self, value):
        task = self.make('ActivityTask', 'VineTask', **self.settings)
        self.bound = task
        self.window.visible_monitors = []
        self.bind(task, self.native, self.executor)

        def run(*args):
            if isinstance(value, BaseException):
                raise value
            return value
        with patch.object(importlib.import_module('src.tasks.ActivityTask'), 'run_activity', run):
            return self.finish(task, type(value) if isinstance(value, BaseException) else None)

    def test_each_known_ending(self):
        cases = [
            ('当前挑战已全部通关。未重复进入已通关挑战，请切换到下一位已解锁角色。', '已结束'),
            ('已到最后一个挑战角色，不重复循环', '已结束'), ('到达结算页，未领取。本轮核验消耗 0 点空闲行程', '已结束'),
            ('新手牌确认超过提交后 20 秒（过场，复核 2 次），未接受迟到画面，停止操作', '等待超时'),
            ('出牌或弃牌后画面未恢复（等待演出，已等 30 秒，追加复核 3 轮，复核 1 次），停止操作', '等待超时'),
            ('已重新识别 3 次，手牌数量不清，停止操作', '页面未识别'), ('未确认出牌或弃牌次数减少，停止操作', '等待超时'),
            ('「继续」后界面未变化（已点但未换页，重试 3 次），已停止', '等待超时'),
            ('「继续」继续提示未确认（发送前复核 3 次未通过），未点击，停止操作', '识别冲突'),
            ('已核验红藤领奖，但未确认胜利退出按钮，未重复领奖', '页面未识别'),
            ('本次任务总时限已到：从启动算起已 900 秒，上限 900 秒；当前步骤：等待计分与新手牌', '运行停止'),
            ('牌局停滞：累计 300 秒没有新进展（停滞上限 300 秒）；当前步骤：选牌', '等待超时'),
            ('新手牌已确认，但抬起的牌不是本程序所选，未点击，停止操作', '识别冲突'),
            (RuntimeError('红藤牌面或选中位置变化，未提交（出牌：hand）'), '识别冲突'),
            (RuntimeError('红藤点击前牌桌证据不足，未点击（选择第1张：弃牌按钮字样未确认，已补读 3 张新帧）'), '页面未识别'),
            (RuntimeError('红藤点击前牌桌证据不足，未点击（弃牌：弃牌按钮字样未确认）'), '页面未识别'),
            (RuntimeError('红藤点击前复核未通过：stage → unknown，角色 (1, 8) → None，未点击'), '识别冲突')]
        for value, kind in cases:
            with self.subTest(str(value)[:24]):
                self.assertIn(f'｜{kind}：', self.outcome(value))

    def test_messages_of_an_unmerged_change_stay_readable(self):
        """PR #138 尚未合入：它的两句先归类；再有没见过的文字按原因未确定显示原句。"""
        for text, kind, count in (
                ('红藤角色页进度未确认：关卡页续局进度未确认（已读取 12 张新帧仍未恢复），未点击，停止操作', '页面未识别', '已读取 12 张新画面'),
                ('「挑战红蔷薇」角色未确认（发送前复核 3 次未通过），未点击，停止操作', '识别冲突', '发送前复核 3 次'),
                ('红藤又有新的说明，停止操作', '原因未确定', '红藤又有新的说明')):
            line = self.outcome(text)
            self.assertIn(f'｜{kind}：', line)
            self.assertIn(count, line)

    def test_every_route_is_redacted(self):
        for secret in SECRETS:
            for value in (f'未知 {secret}', RuntimeError(secret)):
                self.shown.clear()
                self.outcome(value)
                self.assert_safe(self.bound)

    def test_formatter_failure_keeps_text_and_exception(self):
        with patch('src.daily_flow.stop_outcome.vine_result', side_effect=KeyError('bad')):
            self.assertEqual(self.outcome('已到最后一个挑战角色，不重复循环'), '已到最后一个挑战角色，不重复循环')
            error = RuntimeError('达到活动总超时')
            task = self.make('ActivityTask', 'VineTask', **self.settings)
            self.bind(task, self.native, self.executor)
            with patch.object(importlib.import_module('src.tasks.ActivityTask'), 'run_activity', side_effect=error), \
                    self.assertRaises(RuntimeError) as caught:
                task.run()
            self.assertIs(caught.exception, error)


class KnownTextTests(unittest.TestCase):
    def test_idle_balance_messages_keep_the_same_result(self):
        from src.daily_flow.failure import Kind, known_cause
        for cap in (240, 300, 350):
            for text, kind in (
                    (f'已核验领取 0/15，消耗 0 点空闲行程；剩余 19/{cap}，已点击「退出」', Kind.FINISHED),
                    (f'已核验领取 1/1，消耗 20 点空闲行程；剩余 351/{cap}，已点击「退出」', Kind.VERIFIED),
                    (f'已核验领取 1/3，消耗 20 点空闲行程；共享额度剩余 3，不足 20，这一份没有领；剩余 351/{cap}，未确认跳过并退出', Kind.TIMEOUT)):
                self.assertIs(known_cause(text).kind, kind)
        for reason in ('精力上限前后不一致，已停止历练', '体力药页精力变化，未使用', '用药后精力上限变化，停止补充',
                       '体力药页精力或药数对不上（应为 10，读到 20），未使用',
                       '体力药页精力或药数对不上（应为 10/240，读到 10/350），未使用'):
            self.assertIs(known_cause(reason).kind, Kind.CONFLICT)
        for value in ('57', '57/350'):
            note = (f'已确认回到大世界，但未读到符合本次消耗 60 的精力扣减（领奖前 117，最后读到精力 {value}）；'
                    '不重试、未发送其他输入，已保留待核验记录，需人工核对精力与奖励到账。')
            self.assertIs(known_cause(note).kind, Kind.SUBMITTED)

    def test_training_goal_reasons(self):
        from src.daily_flow.failure import Kind, known_cause
        self.assertEqual(known_cause('培养目标里没有可打的副本，也没选备用副本').kind, Kind.NOT_RUN)
        for reason in ('未读到培养目标列表', '没能把游戏里的「仅显示当前危情等级所需材料」打开',
                       '资金筹集：没有副本直达按钮，且未确认回到大世界或主菜单，已停止'):
            self.assertIsNotNone(known_cause(reason), reason)

    def test_locked_todo_is_not_a_failure(self):
        from src.daily_flow.failure import Kind, known_cause
        from src.daily_flow.menu import TODO_LOCKED
        self.assertEqual(known_cause(TODO_LOCKED).kind, Kind.NOT_RUN)

    def test_estate_unstable_entry_stop_uses_shared_constant(self):
        from src.daily_flow.failure import Kind, known_cause
        from src.estate_run import ENTRY_UNSTABLE_NOTE
        self.assertEqual(known_cause(f'{ENTRY_UNSTABLE_NOTE}。').kind, Kind.NOT_SUBMITTED)

    def test_roam_topup_failure_reasons(self):
        from src.daily_flow import minimap_lock
        from src.daily_flow.failure import Kind, known_cause
        for raw, expect_advice in (
            (f'还差 30 足迹，刷狼人没做成：{minimap_lock.STOP}；初始 0，足迹 70，礼盒已领 3/5', '锁定玩家视角'),
            (f'还差 30 足迹，刷狼人没做成：页面未识别：{minimap_lock.MANUAL}', '锁定玩家视角'),
            ('还差 30 足迹，刷狼人没做成：没有找到狼人；初始 0，足迹 70', '足迹自动补满'),
            ('还差 40 足迹，补做历练没做成：未打开「允许消耗精力领奖」；初始 0，足迹 60', '允许消耗精力领奖'),
            ('还差 20 足迹，速清空闲行程没做成：空闲行程不够；初始 0，足迹 80', '空闲行程'),
            ('还差 30 足迹，足迹补满没做成：任务列表没读清；初始 0，足迹 70', '城中漫游'),
            ('还差 30 足迹，足迹补满没做成：没有允许的补法；初始 0，足迹 70', '足迹自动补满'),
            ('还差 40 足迹，打旅馆没做成：四层速刷完成：精力 30 不够双倍领取的 60，未领取住宿激励，已退出；初始 0，足迹 60', '补充精力'),
        ):
            with self.subTest(raw=raw[:32]):
                cause = known_cause(raw)
                self.assertIsNotNone(cause)
                self.assertIs(cause.kind, Kind.PARTIAL)
                self.assertIn(expect_advice, cause.action)
                self.assertNotIn('初始 0', cause.reason)
        leaked = known_cause('还差 30 足迹，刷狼人没做成：未知 C:\\Users\\Some One\\x；初始 0，足迹 70')
        self.assertIsNotNone(leaked)
        self.assertNotIn('Some One', leaked.reason)

    def test_every_known_message_still_exists_in_the_source(self):
        """原文改了就在这里失败，而不是悄悄变成「原因未确定」。"""
        import re
        from src.daily_flow import failure
        root = Path(failure.__file__).resolve().parents[1]
        source = '\n'.join(path.read_text(encoding='utf8') for path in root.rglob('*.py')
                           if path.name not in ('failure.py', 'stop_outcome.py', 'report.py'))
        # 源码里的长句会拆成相邻的字符串，先接起来。
        source = re.sub(r"'\s*\n\s*(?:\+ )?[rf]{0,2}'", '', source)
        self.assertGreater(len(failure.KNOWN), 90)
        for pattern, *_ in failure.KNOWN:
            runs = re.findall('[\u4e00-\u9fff，、「」]{4,}', re.sub(r'\(\?P<\w+>|\(\?:', '(', pattern.pattern))
            with self.subTest(pattern.pattern[:40]):
                self.assertTrue(runs)
                missing = [run for run in runs if run.strip('，、「」') not in source
                           and run not in ('红藤领奖未提交', '张新帧仍未恢复')]  # 由 Claim.text 拼成；来自未合入的 #138
                self.assertEqual(missing, [])


    # (文件, 哪些函数的返回文字会成为任务结果)。raise、stop()、skip() 和 reason= 一律核对。
    REACHABLE = {
        'daily_flow/activities.py': ('_play',), 'daily_flow/battle_mode.py': (), 'daily_flow/frame_gate.py': (),
        'daily_flow/mode_prompt.py': (), 'daily_flow/click_policy.py': (),
        'daily_flow/key_runtime.py': (), 'daily_flow/actions.py': (), 'resolution.py': (), 'config.py': (), 'estate_live.py': (),
        'daily_flow/modules/activity_nav.py': ('navigate',), 'daily_flow/modules/coffee_nav.py': ('check',),
        'daily_flow/modules/combat.py': ('run_combat',), 'daily_flow/modules/hotel_fight.py': ('handoff',),
        'daily_flow/modules/hotel.py': ('stop_reason',),
        'daily_flow/modules/hotel_wait.py': (),
        'daily_flow/modules/hotel_special.py': ('stop_reason',), 'daily_flow/modules/hotel_entry.py': (),
        'daily_flow/modules/hotel_difficulty.py': (), 'daily_flow/modules/hotel_door.py': (), 'daily_flow/modules/hotel_walk.py': (),
        'daily_flow/modules/training_run.py': ('execute', 'run_rounds', 'run_training'),
        'daily_flow/modules/training_queue.py': (), 'daily_flow/modules/training_nav.py': (),
        'daily_flow/modules/training_return.py': (), 'daily_flow/modules/training_reward_search.py': (),
        'daily_flow/modules/vine_wait.py': ('late_stop', '_hand_stop', '_timeout'),
        'daily_flow/modules/vine.py': (), 'daily_flow/modules/vine_nav.py': (), 'daily_flow/modules/vine_roles.py': (),
        'daily_flow/modules/vine_reward.py': (), 'daily_flow/modules/vine_shop.py': (), 'daily_flow/modules/vine_sale.py': (),
        'daily_flow/modules/coffee_reward.py': (), 'daily_flow/modules/marker_walk.py': (),
        'daily_flow/modules/bounty.py': ('finish',), 'daily_flow/modules/estate_assist.py': (),
        'daily_flow/modules/street_hunt.py': ('finish',),
        'daily_flow/window_lease.py': (),
        'daily_flow/modules/menu_rewards.py': (),
        'tasks/StreetHuntTask.py': (), 'tasks/GatherTask.py': (),
        'daily_flow/modules/gather.py': ('record', 'run'), 'daily_flow/modules/gather_routes.py': (),
        'gacha/importer.py': ('run',), 'tasks/GachaTask.py': ()}
    # 已逐条看过、不归类的文字。值为样例时表示原文由变量拼成，样例必须能归类；值为说明时按「原因未确定：原句」显示。
    GUARD, OTHER, DOUBT, RECEIPT = '程序内部防护，正常不会出现', '八个手动任务走不到', '由类型或记录判断', '由历练回执判断'
    REVIEWED = {
        '关闭动作没有固定的点击范围，未发送。': GUARD,
        '核对翻页旧记录时停止': '只让总调度停下整轮，不显示。原因已另写进日报备注',
        '检测到按键或鼠标按下（…），停止输入。': ['检测到按键或鼠标按下（鼠标右键），停止输入。'],
        '检测到按键或鼠标持续按下（…），停止输入。': ['检测到按键或鼠标持续按下（Shift、Ctrl），停止输入。'],
        # 共享额度或预留用完（#374），原因由 ResourceBudget 拼成。
        '…，没有开始': ['共享额度剩余 0，不足 20，没有开始'],
        '已核验领取 …/…，消耗 … 点空闲行程；…剩余 …，…': [
            '已核验领取 1/15，消耗 20 点空闲行程；共享额度剩余 0，不足 20，不再开下一局；剩余 180/300，已点击「退出」',
            '已核验领取 1/15，消耗 20 点空闲行程；余额 80 扣除 20 后低于预留 70，不再开下一局；剩余 80/300，未确认营业列表',
            '已核验领取 0/15，消耗 0 点空闲行程；剩余 19/300，已点击「退出」',
            '已核验领取 2/2，消耗 40 点空闲行程；剩余 151/300，已点击「退出」',
            '已核验领取 1/15，消耗 20 点空闲行程；剩余 8/300，未确认营业列表',
            '已核验领取 1/15，消耗 20 点空闲行程；剩余 8/300，未确认退出提示'],
        '已核验领取 …，消耗 … 点空闲行程；…，这一份没有领；剩余 …，…': [
            '已核验领取 0/3，消耗 0 点空闲行程；共享额度剩余 19，不足 20，这一份没有领；剩余 200/300，已点击「退出」',
            '已核验领取 1/3，消耗 6 点空闲行程；共享额度剩余 3，不足 6，这一份没有领；剩余 200/300，未确认跳过并退出'],
        '已核验领取 …，消耗 … 点空闲行程；…，不再开下一局': ['已核验领取 1/3，消耗 6 点空闲行程；共享额度剩余 5，不足 6，不再开下一局'],
        '已核验领取 …，消耗 … 点空闲行程；…，跳过领奖…': [
            '已核验领取 0/3，消耗 0 点空闲行程；余额 240 扣除 5 后低于预留 238，跳过领奖',
            '已核验领取 8/10，其中 1 笔道具数量未读清，消耗 40 点空闲行程；共享额度剩余 0，不足 5，跳过领奖；未确认「跳过」'],
        # 退出结果是动态文字，分别核对零消费、已到账及各个停手位置。
        '已核验领取 …/…，消耗 … 点空闲行程；剩余 …，…': [
            '已核验领取 0/15，消耗 0 点空闲行程；剩余 19/300，已点击「退出」',
            '已核验领取 2/2，消耗 40 点空闲行程；剩余 151/300，已点击「退出」',
            '已核验领取 0/15，消耗 0 点空闲行程；剩余 19/300，未确认跳过并退出',
            '已核验领取 1/15，消耗 20 点空闲行程；剩余 8/300，未确认营业列表',
            '已核验领取 1/15，消耗 20 点空闲行程；剩余 8/300，未确认退出提示'],
        '换了几个地方环视，都没看到要找的标记，已停下': '旅馆流程换成「没有走到…旁」再显示',
        '画面换了，没有走到要去的东西旁边，已停下': '同上',
        '走了 … 秒…，已停下': '同上',
        '…：「…」后未确认活动画面，已停止…': ['新回合未就绪：「回合开始」后未确认活动画面，已停止',
                                '当前选牌失败：「选择第1张」后未确认活动画面，已停止（缺少：弃牌按钮字样）'],
        '「…」后未确认活动画面…，已停止': [
            '「下一步」后未确认活动画面，已停止',
            '「跳过」后未确认活动画面（结算页未退出：仍显示付费消耗），已停止',
            '「下一步」后未确认活动画面（「大胆的新尝试」的订单没认全：第3格 · 最像热水 0.846，其次牛奶 0.606，热水证据不足），已停止'],
        '…，未点击，停止操作': ['新手牌已确认，但抬起的牌不是本程序所选，未点击，停止操作',
                       '剩余次数与已确认新手牌不一致（出牌 3、弃牌 2，确认时 4、2），未点击，停止操作'],
        '红藤领奖…。已核验领取 …，已核验消耗 … 点空闲行程': [
            '红藤领奖未提交：标价与份数不符，每份 5 点。已核验领取 0/1，已核验消耗 0 点空闲行程',
            '红藤领奖未提交：标价与份数不符，每份 5 点。已核验领取 8/10，其中 1 笔道具数量未读清，已核验消耗 40 点空闲行程'],
        '奖励或行程未确认（…），已核验领取 …，消耗 … 点空闲行程': [
            '奖励或行程未确认（没有读到「领取奖励」按钮），已核验领取 1/2，消耗 5 点空闲行程',
            '奖励或行程未确认（没有读到「领取奖励」按钮），已核验领取 8/10，其中 1 笔道具数量未读清，消耗 40 点空闲行程'],
        '奖励或行程未确认，已核验领取 …，消耗 … 点空闲行程': [
            '奖励或行程未确认，已核验领取 0/1，消耗 0 点空闲行程',
            '奖励或行程未确认，已核验领取 8/10，其中 1 笔道具数量未读清，消耗 40 点空闲行程'],
        '已核验领取 …，未确认重新挑战，停止': [
            '已核验领取 1/2，未确认重新挑战，停止', '已核验领取 8/10，其中 1 笔道具数量未读清，未确认重新挑战，停止'],
        '已核验领取 …，…，未确认可以重新挑战，停止': [
            '已核验领取 1/10，只认出「退出」，未确认可以重新挑战，停止',
            '已核验领取 8/10，其中 1 笔道具数量未读清，两个按钮都没认出，未确认可以重新挑战，停止'],
        '红藤…（已等 … 秒），未点击，停止操作': [
            '红藤回合胜利页已出现，继续提示未确认（已等 30 秒），未点击，停止操作',
            '红藤回合开始页已出现，标题未确认（已等 18 秒），未点击，停止操作'],
        '本次任务总时限已到：从启动算起已 … 秒，上限 … 秒…': [
            '本次任务总时限已到：从启动算起已 900 秒，上限 900 秒；当前步骤：等待计分与新手牌',
            '本次任务总时限已到：从启动算起已 7203 秒，上限 7200 秒（已是最大值）；当前步骤：局内商店'],
        '牌局停滞：累计 … 秒没有新进展（停滞上限 … 秒）': ['牌局停滞：累计 300 秒没有新进展（停滞上限 300 秒）；当前步骤：选牌'],
        '…，停止输入。': ['客户区 800×600 过小，至少需要 1280×720，停止输入。', '有效区域无效，停止输入。'],
        '…。未发送输入，也未改变分辨率。': ['客户区 800×600 不是 16:9，请调整为无黑边的 16:9 窗口。未发送输入，也未改变分辨率。'],
        '…，已停止单场任务': ['已识别目标完成，已停止单场任务', '单目标已完成，停止战斗，已停止单场任务'],
        '看到…，已松键，交回旅馆复核': ['看到战斗失败提示，已松键，交回旅馆复核'],
        '…超过 … 秒，已松键停下': ['看不到目标标记超过 4 秒，已松键停下', '读不到目标距离超过 4 秒，已松键停下'],
        '… …，扣除本场 … 后低于预留 …，…': ['读到余额 60，扣除本场 30 后低于预留 45，未进入',
                                 '预计余额（未核实） 60，扣除本场 30 后低于预留 45，未领奖'],
        '上次领取结果未核实，已阻止重复操作。请先人工核账，见 README。': DOUBT,
        '已有任务正在操作游戏窗口，本次未执行。': DOUBT, '红藤升级结果不明，已停止并保留记录，不重试': DOUBT,
        '出售派发边界未记录': DOUBT, '咖啡工坊领奖结果不明，保留待核验记录，不重试': DOUBT,
        '自动刷狼人领奖结果不明，保留待核验记录，不重试': DOUBT,
        '咖啡领取次数或剩余行程无效': DOUBT, '本轮已有历练领奖提交，不再重复': DOUBT,
        '已核验…奖励，通过「再来一次」进入下一场': RECEIPT, '历练成功，已显示双倍奖励并退出。未核对库存或剩余精力': RECEIPT,
        '已按单倍提交，确认历练成功、获得和退出。未核实实际倍率、数量或剩余精力': RECEIPT,
        '一键日常需从历练列表核对直达传送，未接管现场': OTHER, '子会话当前仅开放已核对的 1920×1080 分辨率': OTHER,
        '请填写任务管理器中的实际进程文件名（含 .exe），不要填写路径。': OTHER, '窗口标题必须是字符串或正则表达式。': OTHER,
        **dict.fromkeys((
            'stable_frames 至少为 2，单帧不能决定有效画面', '非法待核验续步', '目标超出识别区域或坐标无效', '未知的停靠方式 …，停止输入。',
            '目标超出有效画面', '客户区坐标无效', '客户区坐标不在识别范围内', '识别区域无效或越界', '日常目标超出允许区域', '不支持的日常输入',
            '目标超出客户区', '目标超出实际客户区', '历练视角方向、步长或尺寸不明', '旅馆视角步长或尺寸不明', '旅馆行进微调步长或尺寸不明',
            '历练滚动位置超出已确认区域', '旅馆滚动范围或目录复核无效', '培养目标滚动范围或列表复核无效', '不支持的操作', '战斗预警需指定已核实的局部区域',
            '同一技能仍在等待回执，未重复提交', '没有可执行的历练动作'), GUARD)}

    @classmethod
    def reachable(cls):
        """源码里会成为任务结果的文字：(位置, 带占位的原文)。占位在匹配时换成数字。"""
        import ast
        from src.daily_flow import failure
        root = Path(failure.__file__).resolve().parents[1]

        def text(node):
            if isinstance(node, ast.Constant):
                return node.value if isinstance(node.value, str) else '…'
            if isinstance(node, ast.JoinedStr):
                return ''.join(part.value if isinstance(part, ast.Constant) else '…' for part in node.values)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                return text(node.left) + text(node.right)
            return '…'

        def walk(node, inside, returns):
            for child in ast.iter_child_nodes(node):
                here = inside or isinstance(child, ast.FunctionDef) and child.name in returns
                if (isinstance(child, ast.Raise) and isinstance(child.exc, ast.Call) and child.exc.args
                        and not getattr(child.exc.func, 'id', '').startswith('_')):  # 下划线开头的只在循环内部接住
                    yield child.lineno, text(child.exc.args[0])
                elif isinstance(child, ast.Return) and here and child.value is not None:
                    yield child.lineno, text(child.value)
                elif isinstance(child, ast.Call):
                    if getattr(child.func, 'id', '') in ('stop', 'skip') and child.args:
                        yield child.lineno, text(child.args[0])
                    if getattr(child.func, 'id', '') == 'wait':
                        yield from ((child.lineno, text(word.value)) for word in child.keywords if word.arg == 'reason')
                yield from walk(child, here, returns)
        for name, returns in cls.REACHABLE.items():
            for line, said in walk(ast.parse((root / name).read_text(encoding='utf8')), False, returns):
                if sum('\u4e00' <= char <= '\u9fff' for char in said) >= 4:
                    yield f'{name}:{line}', said

    def test_every_reachable_message_is_known_or_reviewed(self):
        """源码新增的停止文字必须归类，或写进 REVIEWED 说明为什么保留原句。"""
        from src.daily_flow.failure import known_cause
        found = dict((said, where) for where, said in self.reachable())
        self.assertGreater(len(found), 200)
        unknown = {said: where for said, where in found.items()
                   if known_cause(said.replace('…', '5')) is None and said not in self.REVIEWED}
        self.assertEqual(unknown, {}, '未归类的停止文字')
        self.assertEqual([said for said in self.REVIEWED if said not in found], [], 'REVIEWED 里已不存在的文字')
        for samples in self.REVIEWED.values():
            for sample in samples if isinstance(samples, list) else ():
                self.assertIsNotNone(known_cause(sample), sample)


del Training  # 只供继承


if __name__ == '__main__':
    unittest.main()
