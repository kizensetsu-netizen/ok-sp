"""设置页用已有的小模板和画出的键帽拼成，窗口、键鼠和时间都是替身。"""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow import battle_mode as mode, click_policy, failure
from tests.test_training_reward_glow import template


class Features:
    def __init__(self):
        self.feature_dict = {}

    def check_size(self, frame):
        return True

    def feature_exists(self, name):
        return name in self.feature_dict

    def find_feature(self, frame, name, *, x, y, to_x, to_y, threshold, template=None, **kw):
        mark = self.feature_dict[name].mat if template is None else template
        left, top = round(x*1920), round(y*1080)
        area = frame[top:round(to_y*1080), left:round(to_x*1920)]
        scores = cv2.matchTemplate(area, mark, cv2.TM_CCOEFF_NORMED)
        _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
        if score < threshold:
            return []
        h, w = mark.shape[:2]
        scores[max(0, dy-h+1):dy+h, max(0, dx-w+1):dx+w] = 0
        if scores.max() >= threshold:
            return [NS(), NS()]
        px, py = left+dx, top+dy
        return [NS(x=px, y=py, width=w, height=h, center=lambda: (px+w/2, py+h/2))]


class SettingsPageTests(unittest.TestCase):
    def setUp(self):
        self.now, self.actions = 0., []
        self.enterContext(patch.object(mode, 'monotonic', lambda: self.now))
        self.features = Features()
        self.frame = np.full((1080, 1920, 3), 18, np.uint8)
        self.put('title', 108, 37)
        self.put('close', 1815, 30)
        window = NS(hwnd=7)
        executor = NS(feature_set=self.features, method=NS(hwnd_window=window), check_enabled=lambda **kw: None)
        self.task = NS(executor=executor, next_frame=lambda: self.frame.copy(), sleep=self.advance,
                       info_set=lambda *_: None)
        self.native = NS(size=(1920, 1080), target=7, hwnd_window=window, check=lambda: None,
                         clickable=lambda: None, send_reward_point=self.click)

    def advance(self, seconds):
        self.now += seconds

    def put(self, name, x, y, blur=0):
        mark = template('settings_'+name)
        self.features.feature_dict['sp_auto_settings_'+name] = NS(mat=mark)
        h, w = mark.shape[:2]
        self.frame[y:y+h, x:x+w] = cv2.GaussianBlur(mark, (0, 0), blur) if blur else mark

    def battle(self):
        self.put('battle_title', 108, 63)
        self.put('mode_row', 64, 529)
        self.put('simple', 1574, 529)

    def click(self, action, point, check):
        check()
        self.actions.append(click_policy.check_reward(action, point))
        self.battle()

    def start(self):
        lease = NS(assert_valid=lambda: None)
        journal = NS(assert_clear=lambda: None)
        return mode.ensure_simple(self.task, self.native, lease, journal, before_close=lambda *_: None)

    def stopped(self, reason):
        with self.assertRaisesRegex(RuntimeError, reason) as caught:
            self.start()
        cause = failure.error_cause(caught.exception)
        self.assertIn(reason, cause.reason)
        self.assertIn('大世界', cause.action)
        self.assertNotIn('战斗中', cause.action)
        self.assertEqual(self.actions, [])

    def test_last_tab_moves_the_swords_left(self):
        self.put('battle_tab', 1067, 42)
        self.start()
        self.assertEqual(self.actions, [(1087, 64)])

    def test_two_swords_stop_before_any_click(self):
        self.put('battle_tab', 1067, 42)
        self.put('battle_tab', 1205, 42)
        with self.assertRaisesRegex(RuntimeError, '多个匹配'):
            self.start()
        self.assertEqual(self.actions, [])

    def test_a_whole_and_a_covered_pair_of_swords_stop_too(self):
        """一处完整、一处被红点或鼠标盖住右半：左右都试，都不点。"""
        for whole, covered in ((1067, 1205), (1205, 1067)):
            for cover in ('红点', '鼠标'):
                with self.subTest(whole=whole, cover=cover):
                    self.setUp()
                    self.put('battle_tab', whole, 42)
                    self.put('battle_tab', covered, 42)
                    if cover == '红点':
                        cv2.circle(self.frame, (covered+32, 50), 12, (20, 30, 240), -1)
                    else:
                        cv2.fillPoly(self.frame, [np.int32([(20, 20), (23, 41), (30, 37), (39, 34)])+(covered, 42)], (245,)*3)
                    with self.assertRaisesRegex(RuntimeError, '多个匹配'):
                        self.start()
                    self.assertEqual(self.actions, [])

    def test_red_dot_keeps_the_original_centre(self):
        self.put('battle_tab', 1205, 42)
        cv2.circle(self.frame, (1237, 50), 12, (20, 30, 240), -1)
        self.start()
        self.assertEqual(self.actions, [(1225, 64)])

    def test_cursor_covers_the_right_sword(self):
        self.put('battle_tab', 1205, 42)
        pointer = np.int32([(1225, 62), (1228, 83), (1235, 79), (1244, 76)])
        cv2.fillPoly(self.frame, [pointer], (245,)*3)
        self.start()
        self.assertEqual(self.actions, [(1225, 64)])

    def test_half_a_tab_without_a_badge_or_cursor_is_not_a_target(self):
        self.put('battle_tab', 1205, 42)
        self.frame[42:85, 1225:1245] = 18
        self.stopped('战斗页签')

    def dropdown(self):
        self.battle()
        self.put('classic_selected', 1574, 616, blur=1.365)
        self.put('simple_option', 1574, 690)
        self.put('checked', 1816, 696)
        self.put('empty', 1816, 621)

        def fold(action, point, check):
            self.assertEqual(action, 'settings_fold')
            self.click(action, point, check)
            self.frame[600:740] = 18

        self.native.send_reward_point = fold

    def test_restore_from_menu_with_real_option_templates(self):
        self.restore_template_path(False)

    def test_restore_from_world_with_real_option_templates(self):
        self.restore_template_path(True)

    def test_confirmed_classic_but_close_failed(self):
        self.restore_template_path(False, fail_close=True)

    def restore_template_path(self, world, fail_close=False):
        self.task.executor.next_frame = self.task.next_frame
        self.frame[:] = 18
        for name, x, y in (('menu_anchor', 274, 287), ('pass_entry', 1424, 425)):
            mark = template(name)
            self.features.feature_dict['sp_auto_'+name] = NS(mat=mark)
            h, w = mark.shape[:2]
            self.frame[y:y+h, x:x+w] = mark
        self.put('gear', 1537, 303)
        menu = self.frame.copy()
        if world:
            self.frame[:] = 18
            for name, x, y in (('hud_h', 322, 41), ('hud_tab', 1822, 1026), ('hud_esc', 1812, 92)):
                mark = template(name)
                self.features.feature_dict['sp_auto_'+name] = NS(mat=mark)
                h, w = mark.shape[:2]
                self.frame[y:y+h, x:x+w] = mark
            home = self.frame.copy()

            def esc(check):
                check()
                self.frame[:] = home if self.actions else menu
                self.actions.append('esc')

            self.native.send_reward_esc = esc

        def click(action, point, check):
            check()
            click_policy.check_reward(action, point)
            self.actions.append(action)
            if action == 'settings_menu':
                self.frame[:] = 18
                self.put('title', 108, 37)
                self.put('close', 1815, 30)
                self.battle()
            elif action == 'settings_open_simple':
                self.dropdown()
                self.native.send_reward_point = click
            elif action == 'settings_pick_classic':
                self.frame[510:740, 1544:] = 18
                self.put('classic_current', 1574, 529)
            elif action == 'settings_close_classic':
                if fail_close:
                    raise RuntimeError('窗口失焦')
                self.frame[:] = menu
            else:
                self.fail(action)

        self.native.send_reward_point = click
        if fail_close:
            self.task.config = {mode.RESTORE: True}
            self.native.identity = 7
            info = {}
            self.task.info_set = info.__setitem__
            self.task._restore_mode = 7
            with patch('src.daily_flow.player_input.PlayerInput') as listener:
                listener.return_value.__enter__.return_value.any_input = False
                mode.put_back(self.task, self.native, NS(assert_valid=lambda: None), NS(assert_clear=lambda: None))
            reminder = info['操作模式']
            self.assertIn('已确认经典模式', reminder)
            self.assertIn('设置页', reminder)
            self.assertNotIn('还是简化模式', reminder)
        else:
            mode.ensure_simple(self.task, self.native, NS(assert_valid=lambda: None),
                               NS(assert_clear=lambda: None), restore=True)
        expected = ['settings_menu', 'settings_open_simple', 'settings_pick_classic', 'settings_close_classic']
        self.assertEqual(self.actions, ['esc', *expected, 'esc'] if world else expected)

    def test_cold_white_in_the_open_list(self):
        self.dropdown()
        self.frame = cv2.transform(self.frame, np.diag([1.15, 1., .85]))
        self.start()
        self.assertEqual(self.actions, [(1630, 547)])

    def test_empty_ring_between_pixels(self):
        self.dropdown()
        ring = self.frame[612:659, 1800:1858]
        ring[:] = cv2.warpAffine(ring, np.float32([[1, 0, .5], [0, 1, .5]]), (58, 47), flags=cv2.INTER_CUBIC)
        self.start()
        self.assertEqual(self.actions, [(1630, 547)])

    def hints(self, x):
        white = (220,)*3
        cv2.circle(self.frame, (x, 63), 34, white, 3)
        for cx in (501, 1275):
            cv2.rectangle(self.frame, (cx-12, 53), (cx+12, 77), (150,)*3, 1, cv2.LINE_AA)
        cv2.ellipse(self.frame, (501, 64), (6, 7), 0, 0, 360, white, 2, cv2.LINE_AA)
        cv2.line(self.frame, (500, 68), (507, 74), white, 2, cv2.LINE_AA)
        cv2.line(self.frame, (1272, 58), (1272, 72), white, 2, cv2.LINE_AA)
        for y in (58, 65, 72):
            cv2.line(self.frame, (1270, y), (1279, y), white, 1, cv2.LINE_AA)

    def test_e_from_first_tab_until_swords_visible(self):
        self.hints(597)

        def key(letter, down_time):
            self.actions.append(letter)
            self.frame[:110, 524:1256] = 18
            if len(self.actions) == 1:
                self.hints(687)
            else:
                self.put('battle_tab', 1100, 42)

        self.native.send_key = key
        self.start()
        self.assertEqual(self.actions, ['e', 'e', (1120, 64)])

    def test_q_from_last_tab(self):
        self.hints(1179)

        def key(letter, down_time):
            self.actions.append(letter)
            self.battle()

        self.native.send_key = key
        self.start()
        self.assertEqual(self.actions, ['q'])

    def test_no_second_key_before_the_tab_changes(self):
        self.hints(597)
        self.native.send_key = lambda key, down_time: self.actions.append(key)
        with self.assertRaisesRegex(RuntimeError, '战斗页签'):
            self.start()
        self.assertEqual(self.actions, ['e'])

    def test_stop_when_the_tabs_loop_back(self):
        self.hints(597)

        def key(letter, down_time):
            self.actions.append(letter)
            self.frame[:110, 524:1256] = 18
            self.hints(687 if len(self.actions) == 1 else 597)

        self.native.send_key = key
        with self.assertRaisesRegex(RuntimeError, '战斗页签'):
            self.start()
        self.assertEqual(self.actions, ['e', 'e'])

    def test_no_key_without_both_hints_or_a_unique_ring(self):
        self.hints(597)
        self.hints(687)
        self.stopped('战斗页签')
        self.frame[:110, 650:740] = 18
        self.frame[:110, 1256:1300] = 18
        self.stopped('战斗页签')

    def test_scroll_back_only_while_battle_list_is_displaced(self):
        self.put('battle_title', 108, 63)
        self.frame[400:820, 1884:1887] = 100

        def scroll(point, guard, ticks, upward, still_list):
            self.assertTrue(upward)
            for _ in range(ticks):
                guard()
                if not still_list():
                    break
                self.actions.append(point)
                self.frame[400:820, 1884:1887] = 18
                if len(self.actions) == 1:
                    self.put('mode_row', 64, 449)
                else:
                    self.frame[449:485] = 18
                    self.battle()

        self.native._scroll_once = scroll
        self.start()
        self.assertEqual(self.actions, [(960, 540)]*2)

    def test_missing_row_on_unscrolled_page(self):
        self.put('battle_title', 108, 63)
        self.frame[120:540, 1884:1887] = 100
        self.stopped('操作模式行')

    def test_missing_title_does_not_suggest_a_fight(self):
        self.frame[:62, :180] = 18
        self.stopped('设置页标题')

    def test_missing_close_button(self):
        self.frame[:110, 1793:] = 18
        self.stopped('设置页关闭按钮')

    def test_missing_value_never_scrolls(self):
        self.battle()
        self.frame[510:587, 1544:1715] = 18
        self.stopped('操作模式选项')

    def test_target_disappears_on_hover_outside_resident_combat(self):
        self.put('battle_tab', 1205, 42)

        def move(action, point, check):
            check()
            self.frame[31:96, 1194:1256] = 18
            self.click(action, point, check)

        self.native.send_reward_point = move
        with self.assertRaisesRegex(RuntimeError, '按钮已变化'):
            self.start()
        self.assertEqual(self.actions, [])

    def test_fading_title_extends_wait_but_never_indefinitely(self):
        self.frame[:62, :180] = 18
        def fade(seconds):
            self.advance(seconds)
            self.frame[45:55, 110:130] = int(self.now*10) % 255
        self.task.sleep = fade
        self.stopped('设置页标题')
        self.assertTrue(15.9 <= self.now <= 16.2)

    def test_dimmer_page_matches_early_but_waits_for_light(self):
        self.put('battle_tab', 1205, 42)
        full = self.frame.copy()
        self.task.next_frame = lambda: (cv2.convertScaleAbs(full, alpha=.2+.05*self.now)
                                        if self.now < 8 else self.frame.copy())
        self.start()
        self.assertGreaterEqual(self.now, 8)
        self.assertEqual(self.actions, [(1225, 64)])

    def test_already_open_dropdown_after_menu(self):
        pages = iter(('menu', 'fold', 'simple', 'world'))
        self.page = next(pages)

        def send(key, point):
            self.actions.append(key)
            self.page = next(pages)

        mode.switch_mode(lambda: (self.page, None), send, self.advance)
        self.assertEqual(self.actions, ['menu', 'fold', 'simple'])

    def test_slow_menu_and_settings_open_then_fold(self):
        def read():
            return self.page, None

        def advance(seconds):
            self.advance(seconds)
            if self.now >= self.ready:
                self.page = self.destination

        def send(key, point):
            self.actions.append(key)
            self.ready = self.now + (7 if key in ('world', 'menu') else .1)
            self.destination = {'world': 'menu', 'menu': 'fold', 'fold': 'simple', 'simple': 'world'}[key]

        self.page, self.ready = 'world', 99
        mode.switch_mode(read, send, advance)
        self.assertEqual(self.actions, ['world', 'menu', 'fold', 'simple'])
