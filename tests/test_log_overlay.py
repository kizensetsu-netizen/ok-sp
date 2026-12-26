import importlib.util
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src import log_overlay as lo
from src.overlay_keys import F10, Hotkeys, assisting


class LogOverlayTests(unittest.TestCase):
    def test_translate_keeps_progress_and_drops_noise(self):
        for text, expected in (
                ('info_set 当前模块 城市地产', (lo.GOOD, '▶ 开始：城市地产')),
                ('info_set 结果 · 城市地产 已完成：已领取', (lo.GOOD, '城市地产：已完成：已领取')),
                ('info_set 结果 自动悬赏 · 本轮结束｜已结束：做完了', (lo.GOOD, '结果：自动悬赏 · 本轮结束｜已结束：做完了')),
                ('info_set 结果 自动悬赏 · 走路｜原因未确定：卡住了', (lo.INFO, '结果：自动悬赏 · 走路｜原因未确定：卡住了')),
                ('info_set 状态 没点上，请移动一下鼠标，动了会自动继续', (lo.WARN, '状态：没点上，请移动一下鼠标，动了会自动继续')),
                ('info_set 状态 先让开：检测到手动操作键盘或鼠标', (lo.WARN, '状态：先让开：检测到手动操作键盘或鼠标')),
                ('info_set 状态 先让开：检测到按键或鼠标持续按下（鼠标左键、Shift），停止输入。请松开按键。',
                 (lo.WARN, '先让开：松开鼠标左键、Shift后自动继续。没按住就按一下再松开')),
                ('vine_score_audit {"action": "play", "kind": "同族"}', None),
                ('info_set 识别页面 world', None), ('info_set 技能回执 x', None), ('screen captured', None)):
            with self.subTest(text=text):
                self.assertEqual(lo.translate('DailyUnifiedTask', text), expected)

    def test_fight_counts_share_one_line(self):
        lo.reset()
        for text in ('状态 看到战斗，接手', '右键派发次数 1', 'Shift 派发次数 1', '右键派发次数 2', 'F 追击次数 1'):
            grade, line = lo.translate('CombatAssist', 'info_set '+text)
            lo.push(line, grade)
        self.assertEqual([line for _, _, line in lo._lines], ['状态：看到战斗，接手', '战斗中：化解 2 次，闪避 1 次，追击 1 次'])
        lo.reset()

    def test_f10_starts_only_while_the_window_is_on(self):
        for on in (True, False):
            keys = Hotkeys(Mock(), lambda: on)
            keys.logic = Mock(step=Mock(return_value='start'))
            with patch.dict('sys.modules', win32api=Mock(GetAsyncKeyState=Mock(return_value=0)), win32con=Mock()), \
                    patch('src.overlay_keys.running_task', return_value=None), \
                    patch('src.overlay_keys.assisting', return_value=False), patch.object(keys, 'start') as start:
                keys.poll(lambda: True)
            self.assertEqual(start.called, on)

    def test_hidden_frame_task_is_not_live_assist(self):
        """只有取帧任务开着时，长按 F10 是开启一键日常，不是停止。"""
        class DailyUnifiedTask:
            name = '一键日常'
        daily, pump = DailyUnifiedTask(), SimpleNamespace(enabled=True, visible=False)
        assist = SimpleNamespace(enabled=True, live_assist=True)
        executor = SimpleNamespace(paused=False, trigger_tasks=[pump], onetime_tasks=[daily], current_task=None,
                                   pause=Mock())
        held, now = [False], [0.]
        win32api = Mock(GetAsyncKeyState=lambda key: 0x8000 if key == F10 and held[0] else 0)
        with patch.dict('sys.modules', ok=Mock(og=SimpleNamespace(executor=executor)), win32api=win32api,
                        win32con=Mock()), patch('src.overlay_keys.time.monotonic', lambda: now[0]):
            keys = Hotkeys(Mock(), lambda: True)
            with patch.object(keys, 'start') as start:
                for now[0], held[0] in ((10., False), (10.1, True), (10.9, True), (11., False)):
                    keys.poll(lambda: True)
                start.assert_called_once()
            self.assertFalse(assisting())
            self.assertIs(keys.next_task(), daily)
            executor.pause.assert_not_called()
            executor.trigger_tasks = [pump, assist]
            self.assertTrue(assisting())
            self.assertIsNone(keys.next_task())

    def test_alert_box_fits_any_window_shape(self):
        for w, h in ((1920, 1080), (1920, 1200), (2880, 1800), (3440, 1440), (3840, 2160), (1280, 800), (1024, 768),
                     (640, 360), (400, 300)):
            for rows in (1, 2, 3):
                with self.subTest(size=(w, h), rows=rows):
                    left, top, width, height = lo.alert_box(w, h, rows, 24)
                    self.assertTrue(0 <= left and left+width <= w)
                    self.assertTrue(h*.09 <= top and top+height <= h*.41)
                    if w >= 640:
                        self.assertGreaterEqual(round(height/(rows*1.6+.8)), 18, '字要看得清')


@unittest.skipUnless(importlib.util.find_spec('PySide6'), '离屏界面测试需要 PySide6（Windows 运行环境自带）')
class AlertTests(unittest.TestCase):
    """分辨率不对的大字提醒。小窗用真实代码离屏绘制，只替换窗口查询。"""
    LINES = (lo.BAD, '分辨率不对：现在是 1920×1200，只认 16:9'), (lo.WARN, '正在帮你改成 1920×1080…')
    GAME, OTHER, OURS = 7, 8, 9

    def setUp(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        self.client, self.on_top, self.switch, self.now = (1920, 1200), self.GAME, False, 100.
        gui = SimpleNamespace(
            IsWindow=bool, IsIconic=lambda h: False, IsWindowVisible=lambda h: True, GetClientRect=lambda h: (0, 0, *self.client),
            ClientToScreen=lambda h, p: p, WindowFromPoint=lambda p: self.on_top, GetAncestor=lambda h, flag: h,
            GetWindowRect=lambda h: None, SetWindowPos=lambda *a: None)
        con = SimpleNamespace(GA_ROOT=2, HWND_TOPMOST=-1, SWP_NOACTIVATE=16, SWP_NOOWNERZORDER=512)
        self.enterContext(patch.dict(sys.modules, win32gui=gui, win32con=con, win32process=SimpleNamespace(
            GetWindowThreadProcessId=lambda h: (1, os.getpid() if h == self.OURS else 1))))
        self.enterContext(patch.object(lo.time, 'monotonic', lambda: self.now))
        self.enterContext(patch.object(lo, '_alert', ((), 0.)))
        self.enterContext(patch('src.overlay_keys.running_task', return_value=None))
        self.enterContext(patch('src.overlay_keys.assisting', return_value=False))
        keys = SimpleNamespace(opening=lambda: False, next_name=lambda: '一键日常')
        self.widget = lo._build_widget(lambda: self.GAME, lambda: self.switch, keys)
        self.widget.timer.stop()
        self.addCleanup(self.widget.deleteLater)

    def look(self):
        self.widget.follow()
        return self.widget.isVisible()

    def test_shown_although_the_switch_is_off_and_gone_when_it_expires(self):
        self.assertFalse(self.look())
        self.assertFalse(lo.alert(self.LINES), '还没画出来')
        self.assertTrue(self.look())
        self.assertTrue(lo.alert(self.LINES))
        self.now += 1.9
        self.assertTrue(self.look())
        self.now += .2
        self.assertFalse(self.look())
        self.assertFalse(lo.alert(()))

    def test_normal_window_comes_back_after_the_alert(self):
        self.switch = True
        self.assertTrue(self.look())
        normal = self.widget.rect_now
        lo.alert(self.LINES)
        self.assertTrue(self.look())
        self.assertNotEqual(self.widget.rect_now, normal)
        self.now += 3
        self.assertTrue(self.look())
        self.assertEqual((self.widget.rect_now, self.widget.notice), (normal, ()))

    def test_our_own_window_may_cover_the_game_but_other_programs_hide_it(self):
        lo.alert(self.LINES)
        for self.on_top, visible in ((self.OURS, True), (self.OTHER, False), (self.GAME, True)):
            self.assertEqual(self.look(), visible)
            self.assertEqual(lo.alert(self.LINES), visible)

    def test_every_line_is_drawn_at_any_window_shape(self):
        def has(image, color, top, bottom):
            want = (0xFF, 0x4D, 0x4F) if color == lo.BAD else (0xFF, 0xC5, 0x3D)
            return any(max(abs(a-b) for a, b in zip(image.pixelColor(x, y).getRgb(), want)) < 40
                       for y in range(top, bottom) for x in range(image.width()//20, image.width()//2))
        for self.client in ((1920, 1200), (3440, 1440), (1280, 800), (1024, 768), (640, 480)):
            with self.subTest(client=self.client):
                lo.alert(self.LINES)
                self.assertTrue(self.look())
                x, y, right, bottom = self.widget.rect_now
                self.widget.resize(right-x, bottom-y)
                image = self.widget.grab().toImage()
                h = image.height()
                self.assertTrue(has(image, lo.BAD, h//6, h//2))
                self.assertTrue(has(image, lo.WARN, h//2, h*5//6))


if __name__ == '__main__':
    unittest.main()
