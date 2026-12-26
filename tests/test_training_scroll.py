"""只用模拟窗口及鼠标控制器验证 OK 原生滚轮，不访问桌面。"""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    from src import estate_live as live
except ImportError:
    live = None


@unittest.skipIf(live is None, '需要 Windows OK 运行库')
class TrainingScrollTests(unittest.TestCase):
    point = (1160, 672)

    def setUp(self):
        self.mouse = Mock()
        self.mouse.position = (10, 15)
        fake = SimpleNamespace(mouse=SimpleNamespace(
            Controller=lambda: self.mouse,
            Button=SimpleNamespace(left='left', right='right', middle='middle'),
        ))
        self.enterContext(patch.dict(sys.modules, {'pynput': fake}))
        self.enterContext(patch('ok.device.interaction_methods.pynput.time', SimpleNamespace(sleep=lambda _: None)))
        window = SimpleNamespace(hwnd=42, top_hwnd=42, top_offset_x=0, top_offset_y=0)
        native = self.native = live.LiveInput.__new__(live.LiveInput)
        native.target = 42
        native.identity = object()
        native.size = (1920, 1080)
        native.point = None
        native._click_tol = 0
        native._training_scrolled = False
        native.hwnd_window = window
        native.capture = SimpleNamespace(hwnd_window=window, capture_hwnd=42,
                                         get_abs_cords=lambda x,y:(x+250,y+125))
        self.enterContext(patch.object(live.Window, 'identify', return_value=native.identity))
        self.enterContext(patch.object(live, 'time', SimpleNamespace(sleep=lambda _:None)))
        self.enterContext(patch.object(live.win32api, 'GetAsyncKeyState', return_value=0))
        self.enterContext(patch.object(live.win32gui, 'ClientToScreen',
                                       side_effect=lambda _, p:(p[0]+250,p[1]+125)))
        self.enterContext(patch.object(live.win32gui, 'GetCursorPos', side_effect=lambda:self.mouse.position))
        self.focus = self.enterContext(patch.object(live.win32gui, 'GetForegroundWindow', return_value=42))
        self.owner = self.enterContext(patch.object(live.win32gui, 'WindowFromPoint', return_value=42))
        self.guard = Mock()

    def test_native_scroll_is_single_down_not_click(self):
        self.native.training_scroll(self.point, self.guard)
        self.assertEqual(self.mouse.position, (1410, 797))
        self.mouse.scroll.assert_called_once_with(0, -1)
        self.mouse.press.assert_not_called()
        self.mouse.click.assert_not_called()
        self.assertIsNone(self.native.point)
        self.assertEqual(self.guard.call_count, 2)
        with self.assertRaisesRegex(RuntimeError, '不重复'):
            self.native.training_scroll(self.point, self.guard)
        self.mouse.scroll.assert_called_once()

    def test_hotel_scroll_checks_every_tick_and_aborts_on_page_change(self):
        self.assertEqual(self.native.hotel_scroll(self.guard, 3, Mock(side_effect=[True, True, False])), 2)
        self.assertEqual(self.mouse.position, (440, 865))
        self.assertEqual(self.mouse.scroll.call_count, 2)
        self.assertIsNone(self.native.point)
        self.assertFalse(self.native._training_scrolled)
        self.mouse.scroll.side_effect = lambda *_: setattr(self.focus, 'return_value', 99)
        with self.assertRaisesRegex(RuntimeError, '不在前台'):
            self.native.hotel_scroll(self.guard, 3, lambda: True)
        self.assertEqual(self.mouse.scroll.call_count, 3)
        self.assertIsNone(self.native.point)
        with self.assertRaises(RuntimeError):
            self.native.hotel_scroll(self.guard, 4, lambda: True)

    def test_hand_hover_guard_only_sees_current_click_position(self):
        seen = []
        self.native.point = (581,965)
        with patch.object(self.native, 'click') as click:
            self.native.click_client('activity_hand', (691,965), lambda: seen.append(self.native.point))
            self.assertEqual(seen, [None,(691,965)])
            click.assert_called_once()

    def test_hotel_side_pulse_releases_while_forward_continues_and_on_failure(self):
        keyboard = Mock()
        self.native._key_controller = lambda key: (keyboard, key)
        ticks = iter(range(100))
        live.time.monotonic = lambda: next(ticks) * .02
        def check():
            if keyboard.release.called:
                keyboard.release.assert_called_once_with('d')
                return True
            return False
        self.native.activity_keys(('w','d'), .5, self.guard, release_when=check)
        expected = [('press', 'w'), ('press', 'd'), ('release', 'd'), ('release', 'w')]
        self.assertEqual([(k,args[0]) for k,args,_ in keyboard.method_calls],expected)
        keyboard.reset_mock()
        with self.assertRaises(RuntimeError):
            self.native.activity_keys(('w','d'), .5, self.guard, release_when=Mock(side_effect=RuntimeError))
        self.assertEqual([(k,args[0]) for k,args,_ in keyboard.method_calls],expected)

    def test_long_press_needs_a_release_check_and_lets_go_when_it_fails(self):
        keyboard = Mock()
        self.native._key_controller = lambda key: (keyboard, key)
        with self.assertRaises(RuntimeError):
            self.native.activity_keys(('w',), 2.1, self.guard)
        with self.assertRaises(RuntimeError):
            self.native.activity_keys(('w',), 6.1, self.guard, release_when=lambda:False)
        keyboard.press.assert_not_called()
        lost = Mock(side_effect=RuntimeError('lost focus'))
        for hold in (self.native.activity_keys, self.native.run):
            with self.subTest(hold.__name__):
                keyboard.reset_mock()
                with self.assertRaisesRegex(RuntimeError, 'lost focus'):
                    hold(('w',), 6., self.guard, release_when=lost)
                keyboard.press.assert_called_once_with('w')
                keyboard.release.assert_called_once_with('w')

    def pointer(self):
        """光标跟着横移和回位走；返回每次横移 (单位数, 落点在客户区的横坐标)。"""
        sent = []
        def shift(_, dx, *__):
            x, y = self.mouse.position
            self.mouse.position = x+dx, y
            sent.append((dx, x+dx-250))
        self.enterContext(patch.object(live.win32gui, 'ScreenToClient', side_effect=lambda _, p: (p[0]-250, p[1]-125)))
        self.enterContext(patch.object(live.win32api, 'mouse_event', side_effect=shift))
        self.enterContext(patch.object(live.win32api, 'SetCursorPos',
                                       side_effect=lambda p: setattr(self.mouse, 'position', p)))
        return sent

    def test_chest_turns_use_measured_angles(self):
        from src.daily_flow import turn_rate
        sent = self.pointer()
        with patch.object(turn_rate, 'TURN', turn_rate.TurnRate()) as rate:
            for gain in (.2, .4, 1, 2, 4.2, 8.4):
                rate.learn(1000, 6.2*gain)
                for direction, angle, divisor in (('right', 6.2, 1), ('left_small', -6.2, 8),
                                                  ('left_edge', -18.6, 1), ('right_far', 18.6, 2)):
                    with self.subTest(gain=gain, direction=direction):
                        sent.clear()
                        self.native.training_turn(direction, self.guard, divisor=divisor)
                        self.assertAlmostEqual(sum(dx for dx, _ in sent)*rate.value, angle/divisor, delta=.05)

    def test_turns_are_the_same_at_every_window_size_and_stay_inside(self):
        """转多少度只跟横移量有关。以前按窗口宽度缩放，1080p 只转 4K 的一半，24 次补找转不满一圈。"""
        sent, pauses = self.pointer(), []
        live.time.sleep = pauses.append
        for size in ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720)):
            self.native.size = size
            for turn, units in ((lambda: self.native.training_turn('right', self.guard), 1000),
                                (lambda: self.native.training_turn('left_small', self.guard, divisor=8), -125),
                                (lambda: self.native.training_turn('right_far', self.guard), 3000),
                                (lambda: self.native.training_turn('left_edge', self.guard), -3000)):
                with self.subTest(size=size, units=units):
                    sent.clear(), pauses.clear()
                    self.mouse.position = (250+size[0]-20, 665)   # 上一次点击停在右边
                    self.assertEqual(turn(), 'turned')
                    self.assertEqual(sum(dx for dx, _ in sent), units)
                    self.assertTrue(all(0 <= x < size[0] for _, x in sent), sent)
                    self.assertEqual(pauses, [.07]*len(sent))   # 每次横移前都隔开
                    self.assertEqual(self.mouse.position, (250+size[0]//2, 125+size[1]//2))
            for step in (420, -1600):
                with self.subTest(size=size, step=step):
                    sent.clear()
                    self.assertEqual(self.native.hotel_turn_step(step, self.guard), 'turned')
                    self.assertEqual(sum(dx for dx, _ in sent), step*2)
                    self.assertEqual(max(abs(dx) for dx, _ in sent), 120)
                    self.assertTrue(all(0 <= x < size[0] for _, x in sent), sent)

    def test_training_turn_stops_without_focus_and_rejects_unknown_steps(self):
        sent = self.pointer()
        for direction, divisor in (('up', 1), ('right', 3)):
            with self.assertRaisesRegex(RuntimeError, '方向、步长'):
                self.native.training_turn(direction, self.guard, divisor=divisor)
        self.focus.return_value = 93
        with self.assertRaises(RuntimeError):
            self.native.training_turn('right', self.guard)
        self.assertEqual(sent, [])

    def test_training_turn_is_not_sent_unless_the_pointer_is_surely_on_the_game(self):
        sent = self.pointer()
        for covered, why in ((lambda p: True, '被遮挡'), (lambda p: p[0] > 2000, '转向落点被其他窗口遮挡')):
            self.owner.side_effect = lambda p: 7 if covered(p) else 42
            with self.assertRaisesRegex(RuntimeError, why):
                self.native.training_turn('right_far', self.guard)
        self.owner.side_effect = None
        with patch.object(live.win32gui, 'GetCursorPos', return_value=(300, 300)):   # 放不到正中，或一直被人移动
            with self.assertRaisesRegex(RuntimeError, '归位光标仍发生偏移'):
                self.native.training_turn('right_far', self.guard)
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=lambda k: 0x8000 if k == 1 else 0):
            with self.assertRaisesRegex(RuntimeError, '持续按下'):
                self.native.training_turn('right_far', self.guard)
        self.assertEqual(sent, [])
        nudged = iter([(300, 300)])                                                  # 被碰了一下：放回正中再转
        with patch.object(live.win32gui, 'GetCursorPos', side_effect=lambda: next(nudged, self.mouse.position)):
            self.assertEqual(self.native.training_turn('right', self.guard), 'turned')
        self.assertEqual(sum(dx for dx, _ in sent), 1000)

    def test_hotel_turn_step_chunks_large_turn_and_recenters_near_edge(self):
        self.mouse.position = (1210, 665)  # client (960, 540)
        with patch.object(live.win32gui, 'ScreenToClient',
                          side_effect=lambda _, p: (p[0]-250, p[1]-125)), \
             patch.object(live.win32api, 'mouse_event') as send:
            self.assertEqual(self.native.hotel_turn_step(160, self.guard), 'turned')
            self.assertEqual([call.args[1] for call in send.call_args_list], [120, 120, 80])

            send.reset_mock()
            self.mouse.position = (2130, 665)  # client (1880, 540), 1880+120 >= 1920
            self.assertEqual(self.native.hotel_turn_step(60, self.guard), 'turned')
            self.assertEqual(self.mouse.position, (730, 665))  # recentered to client (480, 540)
            self.assertEqual([call.args[1] for call in send.call_args_list], [120])

            send.reset_mock()
            self.assertEqual(self.native.hotel_steer(-40, self.guard), 'turned')
            self.assertEqual([call.args[1] for call in send.call_args_list], [-80])
            for bad in (0, 61, -61, True, 20.5):
                with self.assertRaises(RuntimeError):
                    self.native.hotel_steer(bad, self.guard)

            for bad in (0, 1601, -1601, True, 50.5):
                with self.assertRaises(RuntimeError):
                    self.native.hotel_turn_step(bad, self.guard)

            self.focus.return_value = 93
            with self.assertRaises(RuntimeError):
                self.native.hotel_turn_step(60, self.guard)
            self.assertEqual(send.call_count, 1)

    def test_view_turn_is_one_move_and_puts_the_cursor_back_to_the_middle(self):
        self.mouse.position = (260, 130)
        with (patch.object(live.win32api, 'mouse_event') as send,
              patch.object(live.win32api, 'SetCursorPos') as home):
            for units in (2400, -60):
                self.native.view_turn(units, self.guard)
            self.assertEqual([call.args[1:3] for call in send.call_args_list], [(2400, 0), (-60, 0)])
            self.assertEqual([call.args for call in home.call_args_list], [((1210, 665),)]*2)
            for bad in (0, 20001, True, 50.5):
                with self.assertRaises(RuntimeError):
                    self.native.view_turn(bad, self.guard)
            self.owner.return_value = 7
            with self.assertRaisesRegex(live.blocked('').__class__, '被遮挡'):
                self.native.view_turn(60, self.guard)
            self.owner.return_value, self.focus.return_value = 42, 93
            with self.assertRaises(RuntimeError):
                self.native.view_turn(60, self.guard)
            self.assertEqual(send.call_count, 2)

    def test_view_turn_also_goes_up_and_down(self):
        self.mouse.position = (260, 130)
        with patch.object(live.win32api, 'mouse_event') as send, patch.object(live.win32api, 'SetCursorPos'):
            self.native.view_turn(300, self.guard, down=-80)
            self.native.view_turn(0, self.guard, down=80)
            self.assertEqual([call.args[1:3] for call in send.call_args_list], [(300, -80), (0, 80)])
            for bad in (0, 20001, -20001, True, 50.5):
                with self.assertRaises(RuntimeError):
                    self.native.view_turn(0, self.guard, down=bad)
            self.assertEqual(send.call_count, 2)

    def test_view_turn_while_observing_ignores_only_the_right_button(self):
        self.mouse.position = (260, 130)
        down = {2}
        with (patch('win32con.VK_RBUTTON', 2),
              patch.object(live.win32api, 'GetAsyncKeyState', side_effect=lambda key: 0x8000 if key in down else 0),
              patch.object(live.win32api, 'mouse_event') as send, patch.object(live.win32api, 'SetCursorPos')):
            with self.assertRaisesRegex(RuntimeError, '检测到按键或鼠标按下（鼠标右键）'):
                self.native.view_turn(300, self.guard)
            self.native.view_turn(300, self.guard, observing=True)
            for other, name in ((1, '鼠标左键'), (27, 'Esc')):
                down.add(other)
                with self.assertRaisesRegex(RuntimeError, f'检测到按键或鼠标按下（{name}）'):
                    self.native.view_turn(300, self.guard, observing=True)
                down.remove(other)
            self.assertEqual(send.call_count, 1)

    def test_only_our_own_w_allows_a_short_space(self):
        held, events = set(), []
        def press(key):
            events.append('+'+key)
            held.add({'w': 87, 'space': 32}[key])

        def release(key):
            events.append('-'+key)
            held.remove({'w': 87, 'space': 32}[key])

        keyboard = SimpleNamespace(press=press, release=release)
        self.native._key_controller = lambda key: (keyboard, key)
        def jump():
            self.native.activity_keys(('space',), .07, self.guard)
            return True
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=lambda k: 0x8000 if k in held else 0):
            self.native.activity_keys(('w',), 1., self.guard, release_when=jump)
            self.assertEqual(events, ['+w', '+space', '-space', '-w'])
            def manual():
                held.add(65)
                return jump()
            with self.assertRaisesRegex(RuntimeError, '手动按键'):
                self.native.activity_keys(('w',), 1., self.guard, release_when=manual)
            self.assertEqual(held, {65})
            held.clear()
            held.add(87)
            with self.assertRaisesRegex(RuntimeError, '手动按键'):
                jump()
            self.assertEqual(events[4:], ['+w', '-w'])

    def test_run_holds_both_keys_until_told_to_release(self):
        controller = Mock()
        self.native._key_controller = lambda key: (controller, key)
        looks = iter((False, False, True))
        self.native.run(('w', 'd'), 6, self.guard, lambda: next(looks))
        self.assertEqual([(call[0], call.args[0]) for call in controller.mock_calls],
                         [('press', 'w'), ('press', 'd'), ('release', 'd'), ('release', 'w')])
        for keys, seconds, release in ((('w',), 6.1, bool), (('a',), 2.6, bool), (('s',), 1.3, bool), (('w',), 0, bool),
                                       (('w', 's'), 1, bool), (('space',), 1, bool), (('w',), 1, None)):
            with self.assertRaisesRegex(RuntimeError, '不支持的操作'):
                self.native.run(keys, seconds, self.guard, release)



    def test_rejects_card_action_area_other_sizes_and_wgc_mismatch(self):
        for point in ((1240, 672), (800, 812), (1160., 672), None):
            with self.assertRaises(RuntimeError):
                self.native.training_scroll(point, self.guard)
        self.native.size = (1280, 800)
        with self.assertRaises(RuntimeError):
            self.native.training_scroll(self.point, self.guard)
        self.native.size = (1920, 1080)
        self.native.capture.capture_hwnd = 10
        with self.assertRaisesRegex(RuntimeError, 'WGC'):
            self.native.training_scroll(self.point, self.guard)
        self.assertEqual(self.mouse.position, (10, 15))
        self.mouse.scroll.assert_not_called()

    def test_supported_resolution_maps_scroll_point(self):
        self.native.size = (1280, 720)
        self.native.training_scroll(self.point, self.guard)
        self.assertEqual(self.mouse.position, (1023, 573))
        self.mouse.scroll.assert_called_once_with(0, -1)

    def test_unguarded_move_or_covered_target_never_scrolls(self):
        self.owner.return_value = 17
        with self.assertRaisesRegex(RuntimeError, '遮挡'):
            self.native.training_scroll(self.point, self.guard)
        self.owner.return_value = 42
        with patch.object(self.native, 'move'):
            with self.assertRaisesRegex(RuntimeError, '偏移'):
                self.native.training_scroll(self.point, self.guard)
        self.assertIsNone(self.native.point)
        self.mouse.scroll.assert_not_called()

    def test_changed_coordinates_and_guard_cancellation(self):
        with patch.object(self.native.capture, 'get_abs_cords', return_value=(1420, 798)):
            with self.assertRaisesRegex(RuntimeError, '坐标'):
                self.native.training_scroll(self.point, self.guard)
        self.guard.side_effect = [None, RuntimeError('已取消')]
        with self.assertRaisesRegex(RuntimeError, '已取消'):
            self.native.training_scroll(self.point, self.guard)
        self.assertIsNone(self.native.point)
        self.mouse.scroll.assert_not_called()

    def test_focus_loss_after_move_and_backend_error_are_not_retried(self):
        self.focus.side_effect = [42, 42, 10]
        with self.assertRaisesRegex(RuntimeError, '不在前台'):
            self.native.training_scroll(self.point, self.guard)
        self.mouse.scroll.assert_not_called()
        self.focus.side_effect = None
        self.mouse.scroll.side_effect = OSError('模拟滚轮错误')
        with self.assertRaises(OSError):
            self.native.training_scroll(self.point, self.guard)
        with self.assertRaisesRegex(RuntimeError, '不重复'):
            self.native.training_scroll(self.point, self.guard)
        self.mouse.scroll.assert_called_once_with(0, -1)
        self.assertIsNone(self.native.point)

    def test_click_client_tolerates_jitter_and_retries_cursor_drift(self):
        with patch.object(self.native, 'click') as click:
            # 1080p 下 ±4px 内抖动直接通过，不重试 move。
            with patch.object(live.win32gui, 'GetCursorPos', return_value=(250+691+3, 125+965-4)), \
                 patch.object(self.native, 'move') as move:
                self.native.click_client('activity_hand', (691, 965), self.guard)
                move.assert_called_once_with(691, 965)
                click.assert_called_once()

            click.reset_mock()
            # 前 2 次晃动偏离，第 3 次归位后成功点击一次。
            positions = iter([
                (100, 100),  # attempt 1 after move
                (120, 120),  # attempt 2 after move
                (250+691, 125+965),  # attempt 3 before guard
                (250+691, 125+965),  # attempt 3 after guard
            ])
            with patch.object(live.win32gui, 'GetCursorPos', side_effect=lambda: next(positions)), \
                 patch.object(self.native, 'move') as move:
                self.native.click_client('activity_hand', (691, 965), self.guard)
                self.assertEqual(move.call_count, 3)
                click.assert_called_once()

            click.reset_mock()
            # 持续偏移 6 次后停止，绝不盲点。
            with patch.object(live.win32gui, 'GetCursorPos', return_value=(0, 0)), \
                 patch.object(self.native, 'move') as move:
                with self.assertRaisesRegex(RuntimeError, '连续多次尝试归位光标仍发生偏移'):
                    self.native.click_client('activity_hand', (691, 965), self.guard)
                self.assertEqual(move.call_count, 6)
                click.assert_not_called()

            # 目标被其他窗口遮挡时立即停止。
            self.owner.return_value = 99
            with patch.object(self.native, 'move') as move:
                with self.assertRaisesRegex(RuntimeError, '遮挡'):
                    self.native.click_client('activity_hand', (691, 965), self.guard)
                move.assert_not_called()
                click.assert_not_called()

    def test_clickable_names_only_the_keys_currently_down(self):
        keys = {1: '鼠标左键', 2: '鼠标右键', 4: '鼠标中键', 16: 'Shift', 17: 'Ctrl', 18: 'Alt',
                27: 'Esc', 91: '左 Win 键', 92: '右 Win 键'}
        for code, name in keys.items():
            with self.subTest(name=name), patch.object(live.win32api, 'GetAsyncKeyState',
                                                       side_effect=lambda k: 0x8001 if k == code else 1):
                with self.assertRaisesRegex(RuntimeError, f'^检测到按键或鼠标按下（{name}），停止输入。$'):
                    self.native.clickable()
        with patch.object(live.win32api, 'GetAsyncKeyState', return_value=1) as read:
            self.assertTrue(self.native.clickable())
            self.assertEqual([call.args[0] for call in read.call_args_list], [0x79, *keys])

    def test_wait_names_the_last_sample_without_polling_again(self):
        down = {18}
        def guard():
            down.clear()
            down.update((1, 16))
        live.time.sleep = Mock()
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=lambda k: 0x8000 if k in down else 0) as read:
            with self.assertRaisesRegex(RuntimeError, '^检测到按键或鼠标持续按下（鼠标左键、Shift），停止输入。$'):
                self.native._wait_keys_clear(guard)
        self.assertEqual([call.args for call in live.time.sleep.call_args_list], [(.08,)] * 15)
        self.assertEqual([call.args[0] for call in read.call_args_list].count(1), 16)
        self.assertEqual(self.mouse.method_calls, [])

    def test_cursor_stops_before_click_if_key_goes_down_while_hovering(self):
        down = set()
        live.time.sleep = lambda _: down.add(17)
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=lambda k: 0x8000 if k in down else 0):
            with self.assertRaisesRegex(RuntimeError, '检测到按键或鼠标按下（Ctrl），停止输入。'):
                self.native._settle_cursor(self.point, .09, max_attempts=1)
        self.mouse.press.assert_not_called()
        self.mouse.release.assert_not_called()

    def test_wait_keys_clear_allows_brief_hold_then_stops_if_persistent(self):
        self.assertFalse(self.native._wait_keys_clear())
        states = iter([
            0x8000, 0, 0, 0, 0, 0, 0, 0, 0,  # attempt 0: LMB held
            0x8000, 0, 0, 0, 0, 0, 0, 0, 0,  # attempt 1: LMB held
            0, 0, 0, 0, 0, 0, 0, 0, 0,       # attempt 2: cleared
        ])
        def fake_key(k):
            return 0 if k == 0x79 else next(states)
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=fake_key):
            self.assertTrue(self.native._wait_keys_clear())

        def always_held(k):
            return 0 if k == 0x79 else 0x8000
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=always_held):
            with self.assertRaisesRegex(RuntimeError, '持续按下'):
                self.native._wait_keys_clear()

    def test_real_pynput_click_chain_handles_0_3_and_20px_drift(self):
        # 保留真实 PynputInteraction.move / click 调用链，只替换底层鼠标和 Win32。
        for drift in (0, 3):
            with self.subTest(drift=drift):
                self.mouse.reset_mock()
                self.mouse.position = (10, 15)
                with patch.object(live.win32gui, 'GetCursorPos',
                                  side_effect=lambda d=drift: (self.mouse.position[0] + d, self.mouse.position[1] - d)):
                    self.native.click_client('activity_hand', (691, 965), self.guard)
                self.mouse.press.assert_called_once_with('left')
                self.mouse.release.assert_called_once_with('left')
                self.assertEqual(self.native._click_tol, 0)

        # 20px 偏移：第一次悬停偏离，重试时受控清旧目标后通过真实 move() 归位并点击一次。
        self.mouse.reset_mock()
        self.mouse.position = (10, 15)
        cursor_calls = 0
        def drift_once():
            nonlocal cursor_calls
            cursor_calls += 1
            return (self.mouse.position[0] + 20, self.mouse.position[1]) if cursor_calls == 1 else self.mouse.position
        moves = 0
        orig_move = self.native.move
        def count_move(x, y):
            nonlocal moves
            moves += 1
            return orig_move(x, y)
        with patch.object(live.win32gui, 'GetCursorPos', side_effect=drift_once), \
             patch.object(self.native, 'move', side_effect=count_move):
            self.native.click_client('activity_hand', (691, 965), self.guard)
        self.assertEqual(moves, 2)
        self.mouse.press.assert_called_once_with('left')
        self.mouse.release.assert_called_once_with('left')
        self.assertEqual(self.native._click_tol, 0)

        # 持续 20px 偏移：6 次归位后停止，绝不按下鼠标。
        self.mouse.reset_mock()
        moves = 0
        with patch.object(live.win32gui, 'GetCursorPos',
                          side_effect=lambda: (self.mouse.position[0] + 20, self.mouse.position[1])), \
             patch.object(self.native, 'move', side_effect=count_move):
            with self.assertRaisesRegex(RuntimeError, '连续多次尝试归位光标仍发生偏移'):
                self.native.click_client('activity_hand', (691, 965), self.guard)
        self.assertEqual(moves, 6)
        self.mouse.press.assert_not_called()
        self.assertEqual(self.native._click_tol, 0)

        # 直接调用 clickable() 仍保持 0px 严格校验，不全局放宽其他动作。
        self.native.point = (691, 965)
        self.mouse.position = (250 + 691 + 3, 125 + 965)
        with self.assertRaisesRegex(RuntimeError, '光标偏移'):
            self.native.clickable()

    def test_window_move_during_hover_or_click_revalidates_screen_coordinates(self):
        origin = [250, 125]
        moved = [False]
        pressed_at = []
        self.mouse.press.side_effect = lambda _: pressed_at.append(self.mouse.position)

        def sleep_and_move(seconds):
            if not moved[0] and seconds in (.045, .09):
                moved[0] = True
                origin[0] = 350

        with patch.object(live.win32gui, 'ClientToScreen',
                          side_effect=lambda _, p: (p[0] + origin[0], p[1] + origin[1])), \
             patch.object(self.native.capture, 'get_abs_cords',
                          side_effect=lambda x, y: (x + origin[0], y + origin[1])), \
             patch.object(live, 'time', SimpleNamespace(sleep=sleep_and_move)):
            self.native.click_client('activity_hand', (691, 965), self.guard)
        self.assertEqual(pressed_at, [(350 + 691, 125 + 965)])

        # 窗口移动但 capture.get_abs_cords 未同步：必须停止且不按下鼠标。
        origin[0] = 250
        moved[0] = False
        pressed_at.clear()
        with patch.object(live.win32gui, 'ClientToScreen',
                          side_effect=lambda _, p: (p[0] + origin[0], p[1] + origin[1])), \
             patch.object(self.native.capture, 'get_abs_cords',
                          side_effect=lambda x, y: (x + 250, y + 125)), \
             patch.object(live, 'time', SimpleNamespace(sleep=sleep_and_move)):
            with self.assertRaisesRegex(RuntimeError, '坐标不一致'):
                self.native.click_client('activity_hand', (691, 965), self.guard)
        self.assertEqual(pressed_at, [])

        # _settle_cursor 返回后、最终 PynputInteraction.click() 前窗口移动：必须拦截。
        origin[0] = 250
        pressed_at.clear()
        orig_click = self.native.click
        def shift_before_click(**kwargs):
            origin[0] = 350
            return orig_click(**kwargs)
        with patch.object(live.win32gui, 'ClientToScreen',
                          side_effect=lambda _, p: (p[0] + origin[0], p[1] + origin[1])), \
             patch.object(self.native.capture, 'get_abs_cords',
                          side_effect=lambda x, y: (x + origin[0], y + origin[1])), \
             patch.object(self.native, 'click', side_effect=shift_before_click):
            with self.assertRaisesRegex(RuntimeError, '光标偏移'):
                self.native.click_client('activity_hand', (691, 965), self.guard)
        self.assertEqual(pressed_at, [])

    def test_key_held_during_guard_rechecks_guard_after_release(self):
        # 悬停后的 guard 期间按下鼠标，松键后必须重跑 guard；若重跑失败则不得点击。
        held = [False]
        guard_calls = 0
        def fake_key(k):
            return 0x8000 if (held[0] and k == 1) else 0
        def fake_guard():
            nonlocal guard_calls
            guard_calls += 1
            if guard_calls == 2:
                held[0] = True
            elif guard_calls == 3:
                held[0] = False
                raise RuntimeError('页面已变')
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=fake_key):
            with self.assertRaisesRegex(RuntimeError, '页面已变'):
                self.native.click_client('activity_hand', (691, 965), fake_guard)
        self.assertEqual(guard_calls, 3)
        self.mouse.press.assert_not_called()

        # send_reward_esc 等待松键后同样必须重跑 guard；失败则不得发送 Esc。
        held[0] = False
        esc_guard_calls = 0
        def esc_guard():
            nonlocal esc_guard_calls
            esc_guard_calls += 1
            if esc_guard_calls == 1:
                held[0] = True
            elif esc_guard_calls == 2:
                held[0] = False
                raise RuntimeError('页面已变')
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=fake_key), \
             patch.object(self.native, 'send_key') as send_key:
            with self.assertRaisesRegex(RuntimeError, '页面已变'):
                self.native.send_reward_esc(esc_guard)
        self.assertEqual(esc_guard_calls, 2)
        send_key.assert_not_called()

    def test_hotel_scroll_rechecks_still_list_after_key_release_and_rehome(self):
        # 场景 1：第一次 still_list 为真，等松键期间页面切走 -> 滚轮 0 次、返回 0。
        self.mouse.reset_mock()
        still_states = iter([True, False])
        held = [False]
        key_polls = 0
        def fake_still():
            ok = next(still_states)
            if ok:
                held[0] = True
            return ok
        def fake_key(k):
            nonlocal key_polls
            if k == 0x79:
                return 0
            if held[0] and k == 1:
                key_polls += 1
                if key_polls >= 2:
                    held[0] = False
                return 0x8000
            return 0
        with patch.object(live.win32api, 'GetAsyncKeyState', side_effect=fake_key):
            sent = self.native.hotel_scroll(self.guard, 1, fake_still)
        self.assertEqual(sent, 0)
        self.mouse.scroll.assert_not_called()

        # 场景 2：光标偏移 20px 触发重归位，期间页面切走 -> 滚轮 0 次、返回 0。
        self.mouse.reset_mock()
        still_states = iter([True, False])
        pos_calls = 0
        def drift_before_scroll():
            nonlocal pos_calls
            pos_calls += 1
            # 第一次 _settle_cursor 两次检查通过，随后在滚动前复核中偏离 20px 触发重归位。
            return (self.mouse.position[0] + 20, self.mouse.position[1]) if pos_calls == 3 else self.mouse.position
        with patch.object(live.win32gui, 'GetCursorPos', side_effect=drift_before_scroll):
            sent = self.native.hotel_scroll(self.guard, 1, lambda: next(still_states))
        self.assertEqual(sent, 0)
        self.mouse.scroll.assert_not_called()

        # 场景 3：3px 抖动经真实 PynputInteraction.scroll() -> move() -> clickable() 正常滚 1 格。
        self.mouse.reset_mock()
        with patch.object(live.win32gui, 'GetCursorPos',
                          side_effect=lambda: (self.mouse.position[0] + 3, self.mouse.position[1] - 2)):
            sent = self.native.hotel_scroll(self.guard, 1, lambda: True)
        self.assertEqual(sent, 1)
        self.mouse.scroll.assert_called_once_with(0, -1)
        self.assertEqual(self.native._click_tol, 0)
