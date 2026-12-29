"""从快捷键轮询到前台输入检查。按键、窗口和时间都用替身。"""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from src import overlay_keys
from src.daily_flow.window_retry import INTERRUPTIONS
from tests.test_vine_long_animation import HIDDEN, NEW_HAND, SUBMIT, Loop

try:
    from src import estate_live as live
except ImportError as error:
    raise unittest.SkipTest(f'需要 Windows 和 OK 运行库：{error}')


STOP = '按下 F10，停止本次前台操作'


class TapTests(unittest.TestCase):
    def setUp(self):
        self.game = game = Loop(lambda t: HIDDEN if t < 2 else NEW_HAND)
        self.task = game.task
        self.task.enabled, self.task.start_time = True, 100.
        self.executor = game.executor
        self.executor.current_task = self.task
        self.executor.onetime_tasks, self.executor.onetime_task_queue = [self.task], []
        self.executor.paused = False
        # 离屏环境的 win32con 可能只提供空替身，与下面模拟的虚拟键码保持一致。
        self.enterContext(patch.multiple('win32con', VK_SHIFT=16, VK_CONTROL=17, VK_MENU=18,
                                         VK_LWIN=91, VK_RWIN=92))
        self.keys = set()
        self.hotkeys = overlay_keys.Hotkeys(lambda: None, lambda: False)
        self.enterContext(patch('ok.og.executor', self.executor))
        self.enterContext(patch.object(overlay_keys, 'quick_toggle_enabled', return_value=False))
        self.enterContext(patch.object(overlay_keys, 'time', NS(monotonic=lambda: game.clock.now)))
        self.enterContext(patch.object(live.win32api, 'GetAsyncKeyState', lambda k: 0x8000 if k in self.keys else 0))
        self.enterContext(patch.object(live, 'host_input_ready', return_value=True))
        self.enterContext(patch.object(live, '_selected', game.window))
        self.enterContext(patch.object(live.Window, 'identify', return_value=game.window))
        self.enterContext(patch.object(live.win32gui, 'GetForegroundWindow', return_value=game.window.hwnd))
        game.native.check_window = lambda window: None
        game.native.capture = NS()
        game.native.check = lambda: live.LiveInput._check_binding(game.native)
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)

    def poll(self, *keys):
        self.keys = set(keys)
        self.hotkeys.poll(lambda: True)
        self.game.sleep(.04)

    def tap(self):
        self.poll(overlay_keys.F10)
        self.poll(overlay_keys.F10)
        self.poll()

    def test_feedback_waits_for_task_exit(self):
        self.tap()
        self.assertIsNone(self.hotkeys.stop_feedback[1])
        self.executor.current_task = None
        self.poll()
        self.assertIsNotNone(self.hotkeys.stop_feedback[1])

    def test_released_f10_stops_the_next_key_check(self):
        from src.daily_flow.key_runtime import check_key_runtime
        self.tap()
        self.keys.clear()
        with self.assertRaisesRegex(RuntimeError, f'^{STOP}$'):
            check_key_runtime(self.task)
        self.assertEqual(INTERRUPTIONS.hard_stop, STOP)

    def test_vine_tap_between_checks_stops_before_next_card(self):
        game = self.game
        self.enterContext(patch('src.daily_flow.activities.unique_hit', new=lambda *a: None))

        def sleep(seconds):
            if seconds == .2 and game.elapsed() < 1:
                # 等演出这一帧共用 2 秒。中途按 80 毫秒，下一次检查时早已松开。
                for tick in range(50):
                    if tick in (20, 21):
                        self.poll(overlay_keys.F10)
                    else:
                        self.poll()
            else:
                game.sleep(seconds)

        game.task.sleep = sleep
        with self.assertRaisesRegex(RuntimeError, f'^{STOP}$'):
            game.run()
        self.assertAlmostEqual(game.elapsed(), 2.3)
        self.assertEqual(game.inputs, [SUBMIT])
        self.assertEqual(INTERRUPTIONS.hard_stop, STOP)

    def test_tap_before_start_and_after_end(self):
        self.executor.current_task = None
        self.tap()
        self.executor.current_task = self.task
        self.game.native.check()
        self.poll()
        self.executor.current_task = None
        self.tap()
        self.task.start_time += 1
        self.executor.current_task = self.task
        self.game.native.check()

    def test_restart_during_key_read(self):
        def read(key):
            if key == overlay_keys.F10:
                self.task.start_time += 1
                return 0x8000
            return 0

        with patch.object(live.win32api, 'GetAsyncKeyState', read):
            self.poll()
        self.game.native.check()

    def test_same_task_restarts_between_polls(self):
        self.poll(overlay_keys.F10)
        self.executor.current_task = None
        self.task.start_time = float('100.0')  # 即使两轮的时钟读数相同
        self.executor.current_task = self.task
        self.poll(overlay_keys.F10)
        self.poll()
        self.game.native.check()
        self.tap()
        with self.assertRaisesRegex(RuntimeError, STOP):
            self.game.native.check()

    def test_other_task_does_not_consume_tap(self):
        self.tap()
        other = NS(enabled=True, start_time=self.task.start_time)
        self.executor.onetime_tasks.append(other)
        self.executor.current_task = other
        self.game.native.check()
        self.executor.current_task = self.task
        with self.assertRaisesRegex(RuntimeError, STOP):
            self.game.native.check()

    def test_every_check_stops_until_the_next_run(self):
        """停止的错误可能被中间某一步接住，这一轮之后的每次检查都还要停。"""
        self.tap()
        for _ in range(2):
            for check in (live.window_ready, self.game.native.check):
                with self.assertRaisesRegex(RuntimeError, STOP):
                    check()
        self.task.start_time += 1
        self.assertIsNone(live.window_ready())
        self.game.native.check()

    def test_queued_tasks_are_cancelled_too(self):
        ended = []
        for name in ('刷狼人', '悬赏'):
            queued = NS(enabled=True, name=name)
            queued.disable = lambda queued=queued: (ended.append(queued.name), self.executor.onetime_task_queue.remove(queued))
            self.executor.onetime_task_queue.append(queued)
        self.poll(overlay_keys.F10, 17)     # Ctrl+F10 是别的软件的
        self.poll()
        self.assertEqual(ended, [])
        self.tap()
        self.assertEqual(ended, ['刷狼人', '悬赏'])

    def test_a_tap_with_ctrl_alt_or_win_belongs_to_other_programs(self):
        for key in (17, 18, 91, 92):
            with self.subTest(key=key):
                self.poll(overlay_keys.F10, key)
                self.poll()
                self.game.native.check()
                self.assertIsNone(live.window_ready())

    def test_shift_held_by_the_helper_never_hides_the_stop(self):
        """助手冲刺、闪避时自己按着 Shift。这时短按、按住都要停。"""
        self.poll(overlay_keys.F10, 16)
        self.poll(16)
        self.assertIsNone(self.hotkeys.stop_feedback[1])
        with self.assertRaisesRegex(RuntimeError, STOP):
            self.game.native.check()
        self.keys = {overlay_keys.F10, 16}
        with self.assertRaisesRegex(RuntimeError, STOP):
            live.window_ready()

    def test_holding_without_poll(self):
        self.keys.add(overlay_keys.F10)
        for check in (self.game.native.check, live.window_ready):
            with self.assertRaisesRegex(RuntimeError, STOP):
                check()

    def test_released_after_a_check_while_held_still_stops(self):
        self.poll(overlay_keys.F10)
        for held in (True, False):
            with self.subTest(held=held), self.assertRaisesRegex(RuntimeError, STOP):
                self.game.native.check()
            self.poll()
        self.task.start_time += 1
        self.assertIsNone(live.window_ready())
