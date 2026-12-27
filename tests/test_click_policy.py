"""对照普通桌面和子会话的点击约定。无真实桌面输入，不启动子会话。"""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src import child_session_runtime as child
from src.daily_flow import click_policy
from tests.test_child_session_runtime import make_adapter

if sys.platform == 'win32':
    from src.estate_live import LiveInput


# 固定改动前的边界。两端若一起误改，不会因为恰好仍一致而漏检。
AREAS = {
    'rep_entry': (880, 168, 1040, 257),
    'rep_level': (1765, 670, 1836, 906),
    'rep_claim': (1380, 960, 1700, 1020),
    'menu_arrow': (1652, 490, 1706, 544),
    'menu_back': (214, 490, 268, 544),
    'achievement_entry': (1420, 398, 1514, 510),
    'training_tab': (547, 200, 775, 276),
    'settings_menu': (1519, 281, 1600, 359),
    'settings_settings': (1194, 31, 1256, 96),
    'settings_classic': (1544, 510, 1715, 587),
    'settings_fold': (1544, 510, 1715, 587),
    'settings_pick_simple': (1550, 680, 1715, 737),
    'settings_fixed': (1790, 181, 1860, 255),
    'settings_pick_view': (1544, 270, 1715, 340),
    'settings_simple': (1793, 15, 1896, 111),
    'roam_entry': (501, 445, 619, 515),
    'roam_tab': (279, 201, 484, 277),
    'roam_claim': (1470, 342, 1601, 781),
    'footprint_claim': (291, 308, 365, 722),
    'pass_entry': (1395, 392, 1535, 516),
    'pass_tasks_tab': (850, 27, 931, 103),
    'pass_track_tab': (760, 25, 836, 102),
    'pass_track_claim': (1314, 950, 1498, 1025),
    'pass_tasks_claim': (1314, 950, 1498, 1025),
}
FULL = ('events_entry', 'sign_entry', 'calendar_entry', 'mail_entry', 'signin_claim',
        'mail_claim', 'reward_close_overlay', 'calendar_claim', 'mail_all')


class ClickContractTests(unittest.TestCase):
    def drivers(self):
        yield child.ChildInputBase
        if sys.platform == 'win32':
            yield LiveInput

    def test_reward_gate_forwards_only_valid_targets_and_original_guard(self):
        for cls in self.drivers():
            driver = cls.__new__(cls)
            guard = Mock()
            driver.click_client = Mock()
            for action, (left, top, right, bottom) in AREAS.items():
                for pos in ((left, top), (right-1, bottom-1)):
                    driver.click_client.reset_mock()
                    driver.send_reward_point(action, pos, guard)
                    driver.click_client.assert_called_once_with(action, pos, guard)
                for pos in ((left-1, top), (left, top-1), (right, top), (left, bottom)):
                    with self.subTest(cls=cls.__name__, action=action, pos=pos):
                        driver.click_client.reset_mock()
                        with self.assertRaisesRegex(RuntimeError, '日常目标超出允许区域'):
                            driver.send_reward_point(action, pos, guard)
                        driver.click_client.assert_not_called()
            for action in FULL:
                for pos in ((0, 0), (1919, 1079)):
                    driver.click_client.reset_mock()
                    driver.send_reward_point(action, pos, guard)
                    driver.click_client.assert_called_once_with(action, pos, guard)
            driver.click_client.reset_mock()
            with self.assertRaisesRegex(RuntimeError, '不支持的日常输入'):
                driver.send_reward_point('mail_unknown', (100, 100), guard)
            driver.click_client.assert_not_called()
            guard.assert_not_called()

    def test_achievement_claim_excludes_upper_left_and_outside(self):
        for cls in self.drivers():
            driver = cls.__new__(cls)
            driver.click_client = Mock()
            guard = Mock()
            for pos in ((960, 0), (0, 540), (1919, 1079)):
                driver.send_reward_point('achievement_claim', pos, guard)
                driver.click_client.assert_called_once_with('achievement_claim', pos, guard)
                driver.click_client.reset_mock()
            for pos in ((959, 539), (-1, 540), (960, -1), (1920, 0), (0, 1080)):
                with self.assertRaisesRegex(RuntimeError, '日常目标超出允许区域'):
                    driver.send_reward_point('achievement_claim', pos, guard)
            driver.click_client.assert_not_called()
            guard.assert_not_called()

    def test_full_area_outside_stops_before_guard(self):
        for cls in self.drivers():
            driver = cls.__new__(cls)
            guard = Mock()
            reason = '日常目标超出允许区域' if cls is child.ChildInputBase else '目标超出客户区'
            for action in FULL:
                for pos in ((-1, 0), (0, -1), (1920, 0), (0, 1080)):
                    with self.assertRaisesRegex(RuntimeError, reason):
                        driver.send_reward_point(action, pos, guard)
            guard.assert_not_called()

    def test_rounding_after_reference_check(self):
        for width, height in ((1280, 720), (1366, 768), (1920, 1080), (2560, 1440), (3840, 2160)):
            for x, y in ((0, 0), (691, 965), (960, 540), (1919, 1079)):
                point = click_policy.check_point((x, y))
                self.assertEqual(click_policy.to_client(point, (width, height)),
                                 (round(x * width / 1920), round(y * height / 1080)))
        # 基准坐标合法，换算取整后正好越过右边界，两个驱动都应在移动前拦截。
        point = click_policy.check_point((1919.5, 800))
        with self.assertRaisesRegex(RuntimeError, '目标超出实际客户区'):
            click_policy.to_client(point, (1280, 720))

    def test_mutable_input_cannot_redirect_validated_reward(self):
        point = [600, 230]
        checked = click_policy.check_reward('training_tab', point)
        point[:] = [100, 100]
        self.assertEqual(click_policy.to_client(checked, (1920, 1080)), (600, 230))

    def test_child_aborted_hover_never_reserves_or_clicks(self):
        adapter, client, _ = make_adapter()
        self.addCleanup(adapter.on_destroy)
        driver = adapter.foreground_input()
        once = Mock()

        def guard():
            if driver.point is not None:
                raise RuntimeError('目标已变化')

        with patch.object(child, 'time', SimpleNamespace(sleep=lambda _: None)):
            with self.assertRaisesRegex(RuntimeError, '目标已变化'):
                driver.click_client('title_entry', (960, 540), guard, once=once)
        self.assertEqual(once.mock_calls, [])
        self.assertNotIn('click', [cmd for cmd, _ in client.calls])
        self.assertIsNone(driver.point)
        self.assertFalse(driver.acting)

    @unittest.skipUnless(sys.platform == 'win32', '需要普通桌面驱动')
    def test_desktop_keeps_validated_point_and_uses_size_after_guard(self):
        driver = SimpleNamespace(size=(1920, 1080), _wait_keys_clear=Mock(), _settle_cursor=Mock(),
                                 _cursor_tol=lambda: 3, click=Mock())
        point = [600, 230]

        def guard():
            point[:] = [10, 10]
            driver.size = (1280, 720)

        LiveInput.click_client(driver, 'training_tab', point, guard)
        self.assertEqual(driver._settle_cursor.call_args.args[0], (400, 153))
        driver.click.assert_called_once()

    @unittest.skipUnless(sys.platform == 'win32', '需要普通桌面驱动')
    def test_desktop_hover_and_press_timing(self):
        for action, y, hover, hold, retry in (
                ('activity_hand', 780, .045, .06, .35), ('activity_hand', 938, .045, .06, .35),
                ('activity_hand', 965, .045, .06, .35), ('activity_hand', 964, .09, .06, .35),
                ('hotel_event', 965, .09, .06, .35), ('story_next', 250, .02, .04, .1),
                ('map_confirm', 100, .02, .04, .1)):
            with self.subTest(action=action, y=y):
                driver = SimpleNamespace(size=(1280, 720), _wait_keys_clear=Mock(), _settle_cursor=Mock(),
                                         _cursor_tol=lambda: 3, click=Mock())
                guard = Mock()
                LiveInput.click_client(driver, action, (691, y), guard)
                driver._settle_cursor.assert_called_once_with((461, round(y*720/1080)), hover, guard,
                                                               retry_wait=retry)
                driver.click.assert_called_once_with(name=action, down_time=hold)
                self.assertFalse(driver.acting)
                self.assertEqual(driver._click_tol, 0)

    def test_child_retains_its_own_probe_and_timing(self):
        for action, hover in (('activity_hand', .045), ('story_next', .09), ('map_confirm', .09)):
            with self.subTest(action=action):
                adapter, client, _ = make_adapter()
                self.addCleanup(adapter.on_destroy)
                driver = adapter.foreground_input()
                client.state.update(width=1280, height=720)
                driver.size = (1280, 720)
                events = []
                with patch.object(child, 'time', SimpleNamespace(sleep=lambda t: events.append(t))):
                    driver.click_client(action, (691, 965), lambda: events.append(driver.point))
                self.assertEqual(events, [None, hover, (461, 643)])
                clicks = [kw for cmd, kw in client.calls if cmd == 'click']
                self.assertEqual(len(clicks), 1)
                self.assertEqual(clicks[0]['down_time'], .06)
                self.assertIsNone(driver.point)
                self.assertFalse(driver.acting)
