"""只核对发给谁、发了几次和怎样松开。游戏有没有响应要另行实测。"""
from contextlib import nullcontext
import importlib.util
from itertools import product
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from src import child_session_runtime as child
from src.daily_flow.window_retry import INTERRUPTIONS, blocked
from tests.child_agent_fakes import FakeAgentClient

try:
    from src import estate_live as live
    from ok.device.interaction_methods import post_message
except ImportError:
    live = None


def check_dismount(test, driver):
    guard = Mock()
    for seconds, release in ((.05, None), (.07, None), (.06, guard)):
        with test.assertRaisesRegex(RuntimeError, '不支持的操作'):
            driver.activity_keys(('v',), seconds, guard, release)
        guard.assert_not_called()
    driver.activity_keys(('v',), .06, driver.check)


@unittest.skipUnless(importlib.util.find_spec('ok'), '需要 OK 的子会话协议')
class ChildInputTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('ok.og', SimpleNamespace()))
        self.enterContext(patch.object(child, '_f10_pressed', return_value=False))
        self.enterContext(patch.object(child, 'LOCK')).exists.return_value = False
        self.client = FakeAgentClient()
        window = SimpleNamespace(hwnd=0, visible_monitors=[])
        capture = SimpleNamespace(hwnd_window=window, client=self.client)
        self.driver = child.ChildSessionAdapter(capture).foreground_input()
        self.addCleanup(self.driver.on_destroy)
        self.client.calls.clear()

    def test_unsupported_actions_refused_before_guard_or_command(self):
        guard = Mock()
        for keys, seconds, callback in ((('4',), .06, None), (('1',), .12, None), (('1',), .06, guard), (('1', '2'), .06, None),
                                        (('f',), 2.2, None), (('f',), 2.1, guard)):
            with self.subTest(keys=keys), self.assertRaisesRegex(RuntimeError, '不支持的操作'):
                self.driver.activity_keys(keys, seconds, guard, callback)
            guard.assert_not_called()
            self.assertEqual(self.client.calls, [])

    def test_short_w_and_esc_each_go_to_child_once(self):
        for key in ('w', 'esc'):
            self.driver.activity_keys((key,), .06, self.driver.check)
        self.assertEqual([(cmd, args['key']) for cmd, args in self.client.calls if cmd != 'ok_probe'],
                         [('key_down', 'w'), ('key_up', 'w'), ('key_down', 'esc'), ('key_up', 'esc')])
        self.assertFalse(self.client.owned)

    def test_short_dismount_only(self):
        check_dismount(self, self.driver)
        self.assertEqual([(cmd, args['key']) for cmd, args in self.client.calls if cmd != 'ok_probe'],
                         [('key_down', 'v'), ('key_up', 'v')])
        self.assertFalse(self.client.owned)

    def test_w_and_a_together_go_to_child_and_both_come_up(self):
        self.driver.activity_keys(('w', 'a'), .18, self.driver.check, lambda: False)
        sent = [(cmd, args['key']) for cmd, args in self.client.calls if cmd != 'ok_probe']
        self.assertEqual(sorted(sent), [('key_down', 'a'), ('key_down', 'w'), ('key_up', 'a'), ('key_up', 'w')])
        self.assertFalse(self.client.owned)

    def test_turn_only_moves_and_recenters(self):
        self.driver.view_turn(-300, self.driver.check)
        # 两次移动都要带上核对过的窗口
        bound = dict(hwnd=self.driver.identity.hwnd, game_pid=self.driver.identity.pid, width=1920, height=1080)
        self.assertEqual([(cmd, args) for cmd, args in self.client.calls if cmd != 'ok_probe'],
                         [('move_relative', dict(dx=-300, dy=0, expected_window=bound)),
                          ('move', dict(x=960, y=540, expected_window=bound))])


@unittest.skipIf(live is None, '需要 Windows 和 OK 输入库')
class DesktopInputTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(INTERRUPTIONS.clear)
        self.driver = driver = object.__new__(live.LiveInput)
        driver.target, driver.size = 101, (1920, 1080)
        driver.hwnd_window = SimpleNamespace(hwnd=101, top_hwnd=101, top_offset_x=0, top_offset_y=0,
                                             visible_monitors=[])
        driver.capture = SimpleNamespace(capture_hwnd=101, get_abs_cords=lambda x, y: (x, y))
        driver.identity = self.enterContext(patch.object(live.Window, 'identify')).return_value
        self.enterContext(patch('ok.og', SimpleNamespace()))
        self.enterContext(patch.object(live, '_reclaim_enabled', return_value=False))
        self.foreground = self.enterContext(patch.object(live.win32gui, 'GetForegroundWindow', return_value=101))
        self.state = self.enterContext(patch.object(live.win32api, 'GetAsyncKeyState', return_value=0))
        self.front = Mock()
        self.controller = self.enterContext(patch.object(live.PynputInteraction, '_key_controller'))
        self.controller.return_value = self.front, 'w'
        driver._post = self.back = Mock()

    def test_short_dismount_only(self):
        self.driver.is_background = False
        self.controller.return_value = self.front, 'v'
        check_dismount(self, self.driver)
        self.controller.assert_called_once_with('v')
        self.assertEqual(self.front.method_calls, [call.press('v'), call.release('v')])

    def test_held_map_and_dismount_keys_are_never_sent(self):
        self.driver.is_background = False
        for key, code in (('v', 86), ('m', 77)):
            with self.subTest(key=key):
                self.state.side_effect = lambda vk: 0x8000 if vk == code else 0
                with self.assertRaisesRegex(RuntimeError, '手动按键'):
                    self.driver.activity_keys((key,), .06, self.driver.check)
                self.controller.assert_not_called()

    def test_only_selected_sender_even_after_lost_reply(self):
        for background in (False, True):
            for lost in (False, True):
                with self.subTest(background=background, lost=lost):
                    self.driver.is_background = background
                    self.front.reset_mock()
                    self.back.reset_mock()
                    error = OSError('回执丢失') if lost else None
                    self.front.press.side_effect = self.back.send_key_down.side_effect = error
                    with self.assertRaises(OSError) if lost else nullcontext():
                        self.driver.activity_keys(('w',), .1, self.driver.check, lambda: True)
                    self.assertEqual(self.front.method_calls, [] if background else [call.press('w'), call.release('w')])
                    if background:
                        self.back.send_key_down.assert_called_once_with('w', activate=False)
                        self.back.send_key_up.assert_called_once_with('w')
                    else:
                        self.assertEqual(self.back.method_calls, [])

    def test_one_sender_per_desktop_call_no_fallback_on_timeout(self):
        for method, args in (('move', (400, 300)), ('click', (400, 300)), ('scroll', (400, 300, -1)),
                             ('mouse_down', (400, 300)), ('mouse_up', ()), ('send_key', ('esc',))):
            for background in (False, True):
                with (self.subTest(method=method, background=background),
                      patch.object(live.PynputInteraction, method) as front):
                    self.driver.is_background = background
                    back = getattr(self.back, method)
                    selected, other = (back, front) if background else (front, back)
                    selected.side_effect = TimeoutError
                    with self.assertRaises(TimeoutError):
                        getattr(self.driver, method)(*args)
                    selected.assert_called_once()
                    other.assert_not_called()

    def test_walking_round_the_table_holds_both_keys(self):
        """每日送礼绕沙盘：侧向键和 W 一样一直按着，不是点一下。看到人、离开大世界、断线或失焦，两个键都马上松开。"""
        from src.daily_flow import key_runtime, reconnect
        from src.daily_flow.modules import gift
        now, keys = [0.], []

        def device(key):
            return SimpleNamespace(press=lambda k: keys.append((round(now[0], 1), '按', k)),
                                   release=lambda k: keys.append((round(now[0], 1), '松', k))), key

        def around(event=None, at=99.):
            """走一遍；at 秒时发生 event。返回每个键的按下和松开。"""
            now[0], self.foreground.return_value = 0., 101
            keys.clear()
            run = gift.GiftRun(Mock(), self.driver, None, None, None)
            run.guard, run.wait = self.driver.check, lambda check, seconds: check(run.frame())

            def frame():
                now[0] += .05
                if now[0] >= at and event == '失焦':
                    self.foreground.return_value = 202
                if now[0] >= at and event == '断线' and not lost:
                    lost.append(now[0])
                    reconnect.wait(run.task, lambda: True, lambda: None)
                run.guard()
                return now[0]
            lost, run.frame = [], frame
            run.task.in_world = lambda frame, mode: not (event == '读盘' and frame >= at)
            return run.around(lambda frame: (0, 540) if event == '看到人' and frame >= at else None)
        self.controller.side_effect = device
        self.enterContext(patch.object(key_runtime, 'monotonic', lambda: now[0]))
        self.enterContext(patch.object(key_runtime, 'sleep', lambda seconds: now.__setitem__(0, now[0]+seconds)))
        self.enterContext(patch.object(reconnect, 'wall_time', lambda: now[0]))

        self.assertIsNone(around())
        self.assertEqual([(way, key) for _, way, key in keys],
                         [('按', 'w'), ('按', 'd'), ('松', 'd'), ('松', 'w'), ('按', 'w'), ('按', 'a'), ('松', 'a'), ('松', 'w')])
        for first, seconds in ((0, 1.2), (4, 2.)):
            (a, *_), (b, *_), (c, *_), (d, *_) = keys[first:first+4]
            self.assertEqual((a, c), (b, d))
            self.assertAlmostEqual(c-a, seconds, delta=.11)
        self.assertEqual(around('看到人', 2.), (0, 540))
        self.assertAlmostEqual(keys[-1][0], 2., delta=.11)
        for event, (at, legs) in product(('读盘', '断线', '失焦'), ((.5, 1), (2., 2))):   # 第一段就出事的不再走第二段
            with self.subTest(event=event, at=at):
                with self.assertRaisesRegex(RuntimeError, '不在前台') if event == '失焦' else nullcontext():
                    around(event, at)
                self.assertEqual([sum(way == one for _, way, _ in keys) for one in '按松'], [2*legs]*2)
                self.assertLess(keys[-1][0], at+.2)
        self.assertEqual(self.back.method_calls, [])

    def test_focus_loss_releases_original_foreground_key(self):
        def interrupt():
            self.foreground.return_value = 202
            self.controller.return_value = Mock(), 'w'
            self.driver.check()

        with self.assertRaisesRegex(RuntimeError, '不在前台'):
            self.driver.activity_keys(('w',), .3, self.driver.check, interrupt)
        self.assertEqual(self.front.method_calls, [call.press('w'), call.release('w')])
        self.assertEqual(self.back.method_calls, [])

    def key_targets(self, reason):
        driver = self.driver
        driver.is_background = True
        driver._post = post_message.PostMessageInteraction(driver.capture, driver.hwnd_window)
        wm = post_message.win32con
        targets = []

        def send(hwnd, message, *args):
            if message in (wm.WM_KEYDOWN, wm.WM_KEYUP):
                targets.append((hwnd, message))

        def interrupt():
            if reason == '遮挡':
                raise blocked('目标被遮挡，停止点击。')
            if reason == '异常':
                raise RuntimeError('回调异常')
            if reason == 'F10':
                self.state.return_value = 0x8000
            elif reason == 'WGC':
                driver.capture.capture_hwnd = 202
                driver._post = self.back
            elif reason == '发生变化':
                driver.hwnd_window.top_hwnd = 202
            driver.check()

        with (patch.object(post_message.win32gui, 'PostMessage', send),
              patch.object(post_message.win32api, 'MapVirtualKey', return_value=17),
              patch.object(post_message.win32api, 'VkKeyScan', return_value=87),
              self.assertRaisesRegex(RuntimeError, reason)):
            driver.activity_keys(('w',), .3, driver.check, interrupt)
        self.assertFalse(driver.acting)
        self.assertEqual(self.back.method_calls, [])
        self.assertEqual([message for hwnd, message in targets], [wm.WM_KEYDOWN, wm.WM_KEYUP])
        return [hwnd for hwnd, message in targets]

    def test_interruptions_release_on_original_window(self):
        for reason in ('遮挡', '异常', 'WGC', 'F10'):
            with self.subTest(reason=reason):
                self.driver.capture.capture_hwnd = self.driver.target
                self.assertEqual(self.key_targets(reason), [101, 101])

    def test_rebuilt_top_window_must_not_receive_key_up(self):
        self.assertEqual(self.key_targets('发生变化'), [101, 101])

    def background_messages(self):
        driver = self.driver
        driver.is_background = True
        driver.hwnd_window.get_top_window_cords = lambda x, y: (x, y)
        driver._post = post_message.PostMessageInteraction(driver.capture, driver.hwnd_window)
        self.enterContext(patch.object(live.win32api, 'VkKeyScan', side_effect=lambda k: ord(k.upper())))
        self.enterContext(patch.object(live.win32api, 'MapVirtualKey', return_value=17))
        self.enterContext(patch.object(live.win32gui, 'ClientToScreen', side_effect=lambda h, p: p))
        self.enterContext(patch.object(live.win32gui, 'ScreenToClient', side_effect=lambda h, p: p))
        self.enterContext(patch.object(live.win32gui, 'IsWindow', return_value=True))
        return self.enterContext(patch.object(live.win32gui, 'PostMessage'))

    def test_two_keys_release_in_reverse_order_even_if_old_window_is_gone(self):
        send = self.background_messages()
        wm = live.win32con

        def replace():
            self.driver.hwnd_window.top_hwnd = 202
            send.side_effect = OSError('原窗口已关闭')
            return True

        with patch.object(post_message.logger, 'error'):
            self.driver.activity_keys(('w', 'a'), .3, self.driver.check, replace)
        self.assertEqual([c.args[:3] for c in send.call_args_list
                          if c.args[1] in (wm.WM_KEYDOWN, wm.WM_KEYUP)],
                         [(101, wm.WM_KEYDOWN, 87), (101, wm.WM_KEYDOWN, 65),
                          (101, wm.WM_KEYUP, 65), (101, wm.WM_KEYUP, 87)])
        self.assertFalse(self.driver.acting)

    def test_mouse_up_keeps_child_window_and_its_coordinates(self):
        send = self.background_messages()
        driver = self.driver
        driver.hwnd_window.hwnds = [(303, None, 100, 100, 300, 200)]
        live.win32gui.ScreenToClient.side_effect = lambda h, p: (p[0]-300, p[1]-200) if h == 303 else p
        wm = live.win32con
        driver.mouse_down(320, 240)
        driver.send_key_down('a')
        driver.move(700, 500)
        mouse, button = driver._key_controller('right')
        mouse.press(button)
        driver.send_key_down('w')
        driver.hwnd_window.top_hwnd = 202
        send.reset_mock()
        driver.send_key_up('w')
        mouse.release(button)
        driver.send_key_up('a')
        driver.mouse_up()
        self.assertEqual([c.args[:3] for c in send.call_args_list if c.args[1] != wm.WM_ACTIVATE],
                         [(101, wm.WM_KEYUP, 87), (101, wm.WM_RBUTTONUP, 0),
                          (303, wm.WM_KEYUP, 65), (303, wm.WM_LBUTTONUP, 0)])
        self.assertIn(call(303, wm.WM_LBUTTONUP, 0, live.win32api.MAKELONG(20, 40)), send.call_args_list)
        self.assertIn(call(101, wm.WM_RBUTTONUP, 0, live.win32api.MAKELONG(700, 500)), send.call_args_list)
        self.assertTrue(all(c.args[0] in (101, 303) for c in send.call_args_list))

    def test_f10_and_manual_takeover_release_on_original_window(self):
        from src.daily_flow.player_input import PlayerInput
        send = self.background_messages()
        driver = self.driver

        def guard():
            if player.acting():
                raise RuntimeError('检测到手动操作键盘或鼠标')
            driver.check()

        def interrupt():
            driver.hwnd_window.top_hwnd = 202
            if reason == 'F10':
                self.state.return_value = 0x8000
            else:
                player._press(('key', 69), True, 0)
            guard()

        for reason in ('F10', '手动操作'):
            with self.subTest(reason=reason):
                player = PlayerInput()
                self.state.return_value = 0
                driver.hwnd_window.top_hwnd = 101
                send.reset_mock()
                with self.assertRaisesRegex(RuntimeError, reason):
                    driver.activity_keys(('w',), .3, guard, interrupt)
                self.assertEqual([c.args[0] for c in send.call_args_list if c.args[1] == live.win32con.WM_KEYUP],
                                 [101])
                self.assertTrue(all(c.args[0] == 101 for c in send.call_args_list))

    def test_direct_key_up_and_refused_repeat_after_change(self):
        send = self.background_messages()
        driver = self.driver
        wm = live.win32con
        driver.send_key_down('e')
        driver.send_key_up('e')
        driver.send_key_down('e')
        driver.hwnd_window.top_hwnd = 202
        with self.assertRaisesRegex(RuntimeError, '发生变化'):
            driver.send_key_down('e')
        driver.send_key_up('e')
        self.assertEqual([c.args[:2] for c in send.call_args_list if c.args[1] != wm.WM_ACTIVATE],
                         [(101, wm.WM_KEYDOWN), (101, wm.WM_KEYUP)] * 2)
        self.assertTrue(all(c.args[0] == 101 for c in send.call_args_list))

    def test_short_press_and_click_keep_actual_down_target(self):
        send = self.background_messages()
        driver = self.driver
        wm = live.win32con

        def replace(hwnd, message, *args):
            if message in (wm.WM_KEYDOWN, wm.WM_LBUTTONDOWN):
                driver.hwnd_window.top_hwnd = 202
                live.win32gui.IsWindow.return_value = False

        send.side_effect = replace
        driver.send_key('e', down_time=0)
        driver.hwnd_window.top_hwnd = 101
        driver.click(300, 400, down_time=0)
        self.assertEqual([c.args[:2] for c in send.call_args_list
                          if c.args[1] not in (wm.WM_ACTIVATE, wm.WM_MOUSEMOVE)],
                         [(101, wm.WM_KEYDOWN), (101, wm.WM_KEYUP),
                          (101, wm.WM_LBUTTONDOWN), (101, wm.WM_LBUTTONUP)])

    def test_view_turn_never_clicks_even_with_background_selected(self):
        import win32con
        for background in (False, True):
            self.driver.is_background = background
            with (patch.object(live.win32gui, 'ClientToScreen', side_effect=lambda hwnd, pt: pt),
                  patch.object(live.win32gui, 'WindowFromPoint', return_value=101),
                  patch.object(live.win32api, 'mouse_event') as event,
                  patch.object(live.win32api, 'SetCursorPos') as center,
                  patch.object(live.PynputInteraction, 'click') as click,
                  patch.object(live.PynputInteraction, 'mouse_down') as down):
                self.driver.view_turn(300, self.driver.check)
                event.assert_called_once_with(win32con.MOUSEEVENTF_MOVE, 300, 0, 0, 0)
                center.assert_called_once_with((960, 540))
                click.assert_not_called()
                down.assert_not_called()
                self.assertEqual(self.back.method_calls, [])
