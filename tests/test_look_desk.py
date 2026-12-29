"""任务列和本次进度。用真的任务设置，手拨时钟，离屏检查交接的两帧。"""
import ctypes
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

if os.name == 'nt':
    ctypes.windll.kernel32.SetErrorMode(0x8007)

from src import look
from src.look.motion import clock
from tests.test_look import QT


@unittest.skipUnless(QT, '需要 OK 和 Qt')
class DeskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from PySide6.QtGui import QPainter
        from PySide6.QtWidgets import QWidget
        from ok import og
        from ok.core.events import communicate
        from ok.ui.qt.kit import theme
        from ok.ui.qt.tasks.tasks_page import TasksPage
        from ok.util.config import Config
        from src.look import controls, glass, melt, motion
        from src.tasks.AssistTask import StoryAssist
        from src.tasks.DailyUnifiedTask import DailyUnifiedTask
        from src.tasks.HotelTask import HotelTask
        from src.tasks.TrainingTask import TrainingTask

        self.moves = True
        for module in (motion, controls, melt):
            self.enterContext(patch.object(module, 'animations', lambda: self.moves))
        self.enterContext(patch.object(clock, 'manual', True))
        self.enterContext(patch.object(Config, 'config_folder', self.enterContext(TemporaryDirectory())))
        executor = MagicMock(paused=True, current_task=None, exclusive_owner=None, basic_options={})
        executor.active_trigger_task_count.return_value = 0
        executor.onetime_task_queue = []
        for key, value in dict(executor=executor, task_manager=None, app=SimpleNamespace(tr=lambda s: s),
                               config={'gui_title': 'ok-sp助手'}, device_manager=MagicMock()).items():
            self.enterContext(patch.object(og, key, value, create=True))
        tasks = [kind(executor=executor, app=None) for kind in (DailyUnifiedTask, TrainingTask, HotelTask, StoryAssist)]
        executor.onetime_tasks, executor.trigger_tasks = tasks[:3], tasks[3:]
        for task in tasks:
            task.load_config()
            task._enabled = False
        self.daily, self.training, self.hotel, self.story = tasks

        class Window(QWidget):
            def look_paint(self, p):
                p.fillRect(self.rect(), theme.color('window'))
                p.drawPixmap(0, 0, glass.sky(self.width(), self.height(), self.devicePixelRatioF(),
                                             glass.state['set'], glass.dark()))

            def paintEvent(self, _):
                with QPainter(self) as p:
                    self.look_paint(p)

        self.enterContext(patch.object(look, '_log'))
        self.assertTrue(look.install())
        self.win = Window()
        self.addCleanup(self.win.deleteLater)
        self.addCleanup(clock.settle)
        self.addCleanup(look.uninstall)
        self.addCleanup(self.win.hide)
        self.win.resize(1060, 720)
        self.page = TasksPage(self.win)
        self.addCleanup(self.assertNotIn, self.page._on_task_event, communicate.task._subscribers)
        self.addCleanup(self.page.dispose)
        self.page.setGeometry(self.win.rect())
        self.desk = self.page.desk
        self.win.show()
        self.app.processEvents()
        clock.settle()

    def pick(self, task):
        self.desk.list.picked.emit(task)
        self.assertIs(self.page.selected_task, task)
        self.assertIs(self.desk.list.chosen, task)

    def click(self, widget, at):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QMouseEvent
        for kind, down in (QEvent.MouseButtonPress, Qt.LeftButton), (QEvent.MouseButtonRelease, Qt.NoButton):
            self.app.sendEvent(widget, QMouseEvent(kind, at, widget.mapToGlobal(at), Qt.LeftButton, down, Qt.NoModifier))

    def tab(self, n):
        from PySide6.QtCore import QPointF
        tabs = self.desk.tabs
        self.click(tabs, QPointF((tabs.edges[n] + tabs.edges[n + 1]) / 2, tabs.height() / 2))
        self.assertEqual(tabs.current, n)

    def piece(self):
        job = clock.jobs[0]
        if next(job, job) is job:
            clock.drop(job)

    def full_board(self):
        from importlib import import_module
        from src import task_registry as registry
        from src.daily_flow import extras
        from src.look.desk import Board

        executor = self.daily.executor
        for item in registry.TASKS.values():
            module, name = item.entry
            if name in extras.TASKS.values() and name != 'HotelTask':
                task = getattr(import_module(module), name)(executor=executor, app=None)
                task.load_config()
                task._enabled = False
                executor.onetime_tasks.append(task)
        d = self.desk
        d.board.hide()
        d.board = Board(d, self.daily, d.right)
        for tile in d.board.tiles:
            if not tile.plain:
                self.daily.config[tile.key] = True
        d.board.resume()
        d.board.show()
        d.counted()
        d.arrange()
        clock.settle()
        self.assertGreaterEqual(len(d.board.tiles), 17)
        return d.board

    def size_window(self, w, h):
        self.win.resize(w, h)
        self.page.setGeometry(self.win.rect())
        self.app.processEvents()
        clock.settle()

    def wheel(self, board, pixels=False, settle=True, angle=-120):
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        at = QPointF(board.rect().center())
        event = QWheelEvent(at, board.mapToGlobal(at), QPoint(0, (55 if angle > 0 else -55) if pixels else 0),
                            QPoint(0, 0 if pixels else angle), Qt.NoButton, Qt.NoModifier,
                            Qt.ScrollUpdate, False)
        self.app.sendEvent(board, event)
        if settle:
            clock.settle()

    def smooth_move(self, b, action):
        tiles = [t for t in b.tiles if t.o.to]
        before = [t.rect().top() for t in tiles]
        action()
        self.assertEqual(before, [t.rect().top() for t in tiles])
        for _ in range(120):
            clock.step(1 / 120)
            after = [t.rect().top() for t in tiles]
            self.assertLess(max(abs(a - z) for a, z in zip(before, after)), 24)
            before = after
        clock.settle()

    def test_daily_board_shrinks_smoothly(self):
        b = self.full_board()
        self.size_window(900, 600)
        self.desk.choose(0)
        clock.settle()
        for index in (1, 0, 1):
            b.bar.setValue(b.bar.maximum())
            self.smooth_move(b, lambda: self.desk.choose(index))
            self.assertEqual(b.offset, 0)
        b.bar.setValue(b.bar.maximum())
        end = b.offset
        for _ in range(b.columns()[0]):
            last = [t for t in b.line() if b.picked(t)][-1]
            self.smooth_move(b, lambda: b.toggle(last))
            if b.offset < end:
                break
        self.assertLess(b.offset, end)
        self.assertEqual(b.offset, b.bar.maximum())

    def test_daily_board_scroll_while_sheet_closes(self):
        b = self.full_board()
        self.size_window(900, 600)
        self.desk.choose(0)
        clock.settle()
        b.open(next(t for t in b.tiles if t.keys and not t.plain))
        clock.settle()
        sheet = self.desk.sheet
        area = sheet.geometry().intersected(sheet.host.rect())
        self.wheel(b, settle=False)
        for frame in range(24):
            clock.step(1 / 60)
            image = sheet.host.grab(area).toImage()
            black = sum(image.pixelColor(x, y).lightness() < 3
                        for x in range(0, image.width(), 10) for y in range(0, image.height(), 10))
            self.assertLess(black, 10, frame)
        clock.settle()
        self.assertGreater(b.offset, 0)
        self.assertIsNone(self.desk.sheet)

    def test_scrolling_sheet_closes_in_place(self):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QKeyEvent, QMouseEvent
        from src.look.desk import TALL, SPACE_Y
        b = self.full_board()
        self.progress()
        for size in ((900, 600), (1200, 672)):
            for key, direction in (('城中漫游/足迹', 1), ('希尔伯特旅馆', -1)):
                for action in ('wheel', 'touchpad', 'bar-wheel', 'track', 'drag', 'esc', 'empty',
                               'press', 'tabs', 'progress', 'resize'):
                    with self.subTest(size=size, key=key, action=action):
                        self.desk.choose(0)
                        self.size_window(*size)
                        limit = b.bar.maximum()
                        start = 0 if direction > 0 else limit
                        b.bar.setValue(start)
                        b.open(next(t for t in b.tiles if t.key == key))
                        clock.settle()
                        sheet = self.desk.sheet
                        anchor = sheet.small()
                        if action == 'esc':
                            self.app.sendEvent(b, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
                        if action in ('empty', 'track'):
                            widget = b if action == 'empty' else b.bar
                            at = QPointF(4, 20 if direction < 0 else widget.height() - 20)
                            for kind, buttons in ((QEvent.MouseButtonPress, Qt.LeftButton),
                                                  (QEvent.MouseButtonRelease, Qt.NoButton)):
                                self.app.sendEvent(widget, QMouseEvent(kind, at, widget.mapToGlobal(at),
                                                                      Qt.LeftButton, buttons, Qt.NoModifier))
                        if action in ('track', 'drag'):
                            target = limit - start
                            if action == 'drag':
                                at = QPointF(4, 12 if direction > 0 else b.bar.height() - 12)
                                end = QPointF(4, b.bar.height() - at.y())
                                self.app.sendEvent(b.bar, QMouseEvent(QEvent.MouseButtonPress, at,
                                    b.bar.mapToGlobal(at), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                                self.assertTrue(b.bar.isSliderDown())
                                self.app.sendEvent(b.bar, QMouseEvent(QEvent.MouseMove, end,
                                    b.bar.mapToGlobal(end), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
                        else:
                            pixels = action == 'touchpad'
                            for _ in range(2):
                                self.wheel(b.bar if action == 'bar-wheel' else b, pixels, False, -120 * direction)
                            target = start + direction * min(limit, 2 * (55 if pixels else TALL + SPACE_Y))
                        self.assertFalse(sheet.on)
                        if action == 'press':
                            at = QPointF(2, 2)
                            self.app.sendEvent(b, QMouseEvent(QEvent.MouseButtonPress, at, b.mapToGlobal(at),
                                                              Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                            target = start
                        if action in ('tabs', 'progress', 'resize'):
                            if action == 'resize':
                                self.win.resize(1200, 1000)
                                self.page.setGeometry(self.win.rect())
                            else:
                                self.desk.choose(1 if action == 'tabs' else 2)
                            self.assertFalse(b.sheets)
                            self.assertIsNone(b.waiting)
                            self.assertLessEqual(b.offset, b.bar.maximum())
                            if action != 'progress':
                                self.assertEqual(b.offset, 0)
                            clock.settle()
                            self.desk.choose(0)
                            self.size_window(*size)
                            target = 0
                        for frame in range(30):
                            if not sheet.ready:
                                break
                            self.assertEqual(b.offset, start, frame)
                            self.assertEqual(b.bar.value(), start, frame)
                            self.assertEqual(sheet.small(), anchor, frame)
                            clock.step(1 / 60)
                        self.assertFalse(sheet.ready)
                        if action == 'drag':
                            self.assertTrue(b.bar.isSliderDown())
                            self.app.sendEvent(b.bar, QMouseEvent(QEvent.MouseButtonRelease, end,
                                b.bar.mapToGlobal(end), Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
                        for _ in range(30):
                            before = b.offset
                            clock.step(1 / 60)
                            self.assertGreaterEqual(direction * (b.offset - before), 0)
                            self.assertEqual(b.bar.value(), round(b.offset))
                        clock.settle()
                        self.assertEqual(b.offset, target)
                        self.assertEqual(b.bar.value(), target)

    def test_short_daily_board_wheel_and_touchpad(self):
        from PySide6.QtCore import QRectF
        b = self.full_board()
        for size in ((1200, 672), (900, 600)):
            self.size_window(*size)
            for only in (False, True):
                for pixels in (False, True):
                    with self.subTest(size=size, only=only, pixels=pixels):
                        self.desk.choose(int(not only))
                        self.desk.choose(int(only))
                        clock.settle()
                        visible = [t for t in b.tiles if t.o.to]
                        self.assertEqual(min(t.rect().top() for t in visible), b.TOP if only else b.TOP + 28)
                        reached = set()
                        for _ in range(24):
                            for t in visible:
                                if QRectF(b.rect()).contains(t.rect()):
                                    self.assertIs(b.hit(t.rect().center()), t)
                                    reached.add(t)
                            before = visible[0].rect().top()
                            self.wheel(b, pixels)
                            if visible[0].rect().top() == before:
                                break
                        self.assertEqual(reached, set(visible))
                        self.assertLessEqual(max(t.rect().bottom() for t in visible), b.height() - b.TOP)
                        if not only:
                            self.assertNotIn(b.scroll, clock.moving)
        self.size_window(1200, 1000)
        self.assertEqual(b.offset, 0)

    def test_scrolled_daily_board_progress_and_click(self):
        from PySide6.QtCore import QRect
        from ok.ui.qt.common.config import cfg
        from ok.ui.qt.kit import theme
        from src.look import glass, style
        self.enterContext(patch.object(cfg, 'save'))
        self.enterContext(patch.object(cfg, 'theme_mode', cfg.theme_mode))
        self.enterContext(patch.dict(glass.state, saved=None))
        self.addCleanup(theme.set_theme, theme.mode)
        b = self.full_board()
        self.size_window(900, 600)
        self.progress()
        for name, color, dark in glass.SETS:
            with self.subTest(theme=name):
                style.choose(color, dark)
                self.desk.choose(0)
                clock.settle()
                self.assertEqual(b.offset, 0)
                area = QRect(0, 0, self.win.width(), b.y())
                header = self.win.grab(area).toImage()
                b.bar.setValue(b.bar.maximum())
                self.assertEqual(header, self.win.grab(area).toImage())
                tile = next(t for t in b.tiles if t.key == '自动悬赏')
                was = b.picked(tile)
                self.click(b, tile.rect().center())
                clock.settle()
                self.assertNotEqual(was, b.picked(tile))
                self.desk.choose(2)
                clock.settle()
                self.desk.choose(1)
                clock.settle()
                self.assertEqual(b.offset, 0)

    def test_daily_board_fit_and_focus(self):
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtTest import QTest
        b = self.desk.board
        self.size_window(1200, 800)
        self.desk.choose(1)
        clock.settle()
        before = b.grab().toImage()
        self.wheel(b)
        self.assertEqual(before, b.grab().toImage())
        self.size_window(900, 600)
        self.desk.choose(0)
        clock.settle()
        for key in (Qt.Key_Right, Qt.Key_Left):
            for _ in b.tiles:
                QTest.keyClick(b, key)
                clock.settle()
                self.assertTrue(QRectF(b.rect()).contains(b.focus.rect()))

    def test_daily_board_drag_at_edges(self):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtTest import QTest
        b = self.full_board()
        self.size_window(900, 600)
        self.desk.choose(1)
        clock.settle()

        def mouse(kind, at):
            moving = kind == QEvent.MouseMove
            self.app.sendEvent(b, QMouseEvent(kind, at, b.mapToGlobal(at),
                               Qt.NoButton if moving else Qt.LeftButton,
                               Qt.NoButton if kind == QEvent.MouseButtonRelease else Qt.LeftButton, Qt.NoModifier))

        first, *_, last = [t for t in b.line() if b.picked(t)]
        order = list(b.order)
        mouse(QEvent.MouseButtonPress, first.rect().center())
        mouse(QEvent.MouseMove, QPointF(first.rect().center().x(), b.height() - 2))
        clock.settle()
        self.assertEqual(b.offset, b.bar.maximum())
        self.assertGreater(b.offset, 0)
        QTest.keyClick(b, Qt.Key_Escape)
        clock.settle()
        self.assertEqual(b.order, order)
        self.assertEqual(b.offset, 0)
        b.bar.setValue(b.bar.maximum())
        mouse(QEvent.MouseButtonPress, last.rect().center())
        at = QPointF(first.rect().center().x(), 2)
        mouse(QEvent.MouseMove, at)
        clock.settle()
        mouse(QEvent.MouseButtonRelease, at)
        clock.settle()
        self.assertEqual(b.offset, 0)
        self.assertEqual(last.no, 11)  # 接续任务仍排在十项日常之后
        self.assertIsNone(b.held)

    def test_daily_board_partial_sheet_and_return(self):
        from PySide6.QtCore import QRectF
        b = self.full_board()
        self.size_window(900, 600)
        self.desk.choose(0)
        clock.settle()
        tile = next(t for t in b.tiles if t.key == '希尔伯特旅馆')
        b.bar.setValue(round(tile.slot[1] - b.height() + 24))
        self.assertGreater(tile.rect().bottom(), b.height())
        def opening():
            b.open(tile)
            self.assertIsNone(self.desk.sheet)

        self.smooth_move(b, opening)
        self.assertTrue(QRectF(b.rect()).contains(tile.rect()))
        clock.settle()
        position = tile.rect()
        self.desk.unfold(self.desk.sheet)
        clock.settle()
        self.desk.fold()
        clock.settle()
        self.assertEqual(tile.rect(), position)

    def test_daily_schedule_opens_only_on_daily_page(self):
        self.pick(self.daily)
        clock.settle()
        button = self.desk.schedule
        self.assertTrue(button.isVisible())
        self.assertLess(button.geometry().right(), self.desk.reset.x())
        with patch('src.daily_timer_ui.show_settings') as show:
            button.click()
            show.assert_called_once_with(self.desk)
        self.pick(self.training)
        self.assertTrue(button.isHidden())

    def test_heading_and_buttons_lead_and_only_the_last_click_builds(self):
        from src.look import desk
        d = self.desk
        old = d.list.a.x
        with patch.object(desk, 'Field', wraps=desk.Field) as field:
            self.pick(self.story)
            self.assertTrue(d.power.isVisible() and d.go.isHidden())
            self.pick(self.training)
            self.assertTrue(d.go.isVisible() and d.power.isHidden())
            self.pick(self.hotel)
            self.assertEqual(d.title.now, '希尔伯特旅馆')
            self.assertEqual(d.sub.now, desk.summary(self.hotel))
            self.assertEqual(len(clock.jobs), 1)
            self.assertFalse(field.called)
            clock.step(1 / 60)
            self.assertNotEqual(d.list.a.x, old)
            self.assertTrue(.4 < d.title.move.x < 1)
            self.assertTrue(0 < d.stage.out.x < 1)
            self.assertGreaterEqual(d.stage.y(), 75)
            pieces = 0
            while clock.jobs:
                count = field.call_count
                self.assertFalse(d.stage.springs)
                self.piece()
                self.assertLessEqual(field.call_count - count, 1)
                pieces += 1
            self.assertGreater(pieces, field.call_count + 2)
            self.assertGreater(field.call_count, 1)
            self.assertTrue(all(call.args[0] is self.hotel for call in field.call_args_list))
            self.assertTrue(d.stage.springs)
        clock.settle()
        self.assertIs(d.cards.body.task, self.hotel)

    def test_hotel_advanced_groups_match_live_card_and_combat_settings(self):
        from src.look.desk import groups

        grouped = {name: keys for name, _, keys, _ in groups(self.hotel)}
        self.assertEqual(grouped['选人和选卡'], ['旅馆目标阵容', '选人后自动登记', '旅馆智能选卡',
                                                '自动刷新三选一', '伤害类型偏向', '优先牌名'])
        for key in ('大招 Q', '技能 E', '自动放支援技', '支援技顺序'):
            self.assertIn(key, grouped['战斗'])
        actual = [key for keys in grouped.values() for key in keys]
        self.assertCountEqual(actual, self.hotel.advanced_keys)

    def test_replacing_a_partial_page_and_rolling_back_cancel_work(self):
        from shiboken6 import isValid
        d = self.desk
        self.pick(self.training)
        while not d.making:
            self.piece()
        self.piece()
        partial = d.making
        self.pick(self.hotel)
        self.app.sendPostedEvents(None, 52)
        self.assertFalse(isValid(partial))
        clock.settle()
        self.assertIs(d.cards.body.task, self.hotel)
        self.pick(self.training)
        look.uninstall()
        self.assertFalse(clock.jobs)
        self.assertTrue(self.page.timer.isActive())

    def test_roam_sheet_shows_only_topup_and_its_enabled_options(self):
        from src.daily_flow import roam_topup as top
        self.pick(self.daily)
        clock.settle()
        board = self.desk.board
        board.open(next(t for t in board.tiles if t.key == '城中漫游/足迹'))
        sheet = self.desk.sheet
        for enabled in (False, True, False):
            sheet.fields[0].control.setChecked(enabled)
            clock.settle()
            self.assertEqual([f.key for f in sheet.fields], list(top.DEFAULTS) if enabled else [top.ENABLED_KEY])
            for field in sheet.fields:
                self.assertEqual((field.name, field.text), (field.key, top.DESCRIPTIONS[field.key]))
                self.assertTrue(field.parts().get('text'))

    def test_every_manual_task_opens(self):
        """左边能点的手动任务都点一遍，各自只显示自己的设置。"""
        from importlib import import_module
        from src import task_registry as registry
        self.enterContext(patch.object(clock, 'timer', MagicMock()))        # 手拨时钟时没有真的计时器
        for item in registry.TASKS.values():
            if item.kind != registry.MANUAL:
                continue
            with self.subTest(item.name):
                module, name = item.entry
                task = getattr(import_module(module), name)(executor=self.daily.executor, app=None)
                task.load_config()
                task._enabled = False
                self.pick(task)
                while clock.jobs:
                    clock.settle()
                clock.settle()
                self.assertEqual(self.desk.daily, name == 'DailyUnifiedTask')
                if not self.desk.daily:
                    keys = [f.key for f in self.desk.cards.body.fields]
                    self.assertTrue(keys)
                    self.assertLessEqual(set(keys), {*task.config, *task.config_type})
                    self.assertEqual('允许自动修改小地图锁定' in keys, name in ('StreetHuntTask', 'BountyTask', 'GatherTask'))

    def test_weekly_review_page_shows_its_own_settings(self):
        from src.daily_flow import consumption_plan as cp
        from src.daily_flow.modules import weekly_review_runner
        from src.tasks.WeeklyReviewTask import WeeklyReviewTask
        task = WeeklyReviewTask(executor=self.daily.executor, app=None)
        task.load_config()
        task._enabled = False
        task.config[cp.WEEK_MODE_KEY] = cp.MODE_COUNT
        self.pick(task)
        clock.settle()
        self.assertEqual(self.desk.words, ['设置', '本次进度'])
        self.assertLessEqual({cp.WEEK_MODE_KEY, *cp.WEEK_COUNT_KEYS.values(), weekly_review_runner.STAGE_KEY},
                             {f.key for f in self.desk.cards.body.fields})

    def test_recent_pages_refresh_settings_and_daily_choices(self):
        d, board = self.desk, self.desk.board
        self.pick(self.hotel)
        clock.settle()
        cards = d.cards
        field = next(f for f in cards.body.fields if f.key == '旅馆自动选人')
        self.pick(self.training)
        clock.settle()
        self.hotel.config[field.key] = True
        self.pick(self.hotel)
        self.assertIs(d.cards, cards)
        self.assertIn(field, d.cards.body.fields)
        self.assertTrue(field.control.isChecked())
        clock.settle()
        self.daily.config['邮件'] = False
        self.pick(self.daily)
        clock.settle()
        self.assertIs(d.board, board)
        mail = next(t for t in board.tiles if t.key == '邮件')
        self.assertEqual(mail.on.x, 0)
        self.assertIn('已选 5', d.tabs.options)

    # 提示条单独读取系统动画开关，确保点击时它还在收起。
    @patch('src.look.popups.animations', lambda: True)
    def test_idle_settings_clear_daily_buttons_in_window_buffer(self):
        from PySide6.QtCore import QEvent, QPoint, QRect, QRectF
        from PySide6.QtWidgets import QStackedWidget
        from ok.ui.qt.common.config import cfg
        from ok.ui.qt.kit import theme
        from ok.ui.qt.kit.feedback import show_toast, toast_host
        from src.look import glass, style
        from src.tasks.ActivityTask import CoffeeIdleTask

        self.enterContext(patch.object(cfg, 'save'))
        self.enterContext(patch.object(cfg, 'theme_mode', cfg.theme_mode))
        self.enterContext(patch.dict(glass.state, saved=None))
        self.addCleanup(theme.set_theme, theme.mode)
        d, win = self.desk, self.win
        win.stack = QStackedWidget(win)
        win.stack.hide()
        toast_host(win).top_margin = 56
        self.pick(self.hotel)
        clock.settle()
        idle = CoffeeIdleTask(executor=self.daily.executor, app=None)
        idle.load_config()
        idle._enabled = False
        self.daily.executor.onetime_tasks.append(idle)
        d.rebuild()
        self.pick(self.daily)
        clock.settle()
        tile = next(t for t in d.board.tiles if t.task is idle)
        buttons = d.resume_preview, d.presets, d.schedule, d.reset

        def pixels():
            self.app.processEvents()
            # QWidget.grab 会重画，读不到窗口里上一次留下的像素。
            frame = win.screen().grabWindow(win.winId()).toImage()
            scale = win.devicePixelRatioF()
            area = QRectF(strip.topLeft() * scale, strip.size() * scale).toAlignedRect()
            if not frame.rect().contains(area):
                # 离屏窗口在高分屏上可能只返回左上角，改读屏幕中的窗口范围。
                pos = win.mapToGlobal(QPoint())
                frame = win.screen().grabWindow(0, pos.x(), pos.y(), win.width(), win.height()).toImage()
            self.assertTrue(frame.rect().contains(area))
            return frame.copy(area)

        for name, color, dark in glass.SETS:
            style.choose(color, dark)
            for size in (1200, 800), (900, 560):
                with self.subTest(name=name, size=size):
                    win.resize(*size)
                    self.page.setGeometry(win.rect().adjusted(100, 60, 0, 0))
                    self.app.processEvents()
                    clock.settle()
                    strip = QRect(d.right.mapTo(win, QPoint()), d.right.size())
                    strip.setHeight(132)
                    strip.adjust(0, 0, -14, 0)  # 不比较窗口右边缘的淡出带
                    original = pixels()
                    positions = [b.geometry() for b in buttons]
                    self.assertTrue(all(b.isVisible() for b in buttons))
                    d.board.open(tile)
                    clock.settle()
                    self.app.processEvents()
                    # 收起提示条时会拍下标题栏。此时点「全部设置」，旧图不能盖住新标题。
                    toast = show_toast(win, '操作完成', title='提示', duration=0)
                    clock.settle()
                    toast.close()
                    self.app.sendPostedEvents(None, QEvent.DeferredDelete)
                    overlay = toast_host(win).twin
                    self.assertTrue(overlay.moving)
                    more = d.sheet.all
                    self.click(more, more.rect().center())
                    clock.step(.12)
                    self.assertTrue(d.stage.isVisible())
                    for moving in (True, False):
                        if not moving:
                            clock.settle()
                        actual = pixels()
                        self.assertTrue(all(b.isHidden() for b in buttons))
                        self.assertTrue(d.back.isVisible())
                        self.assertNotEqual(original, actual)
                        if moving:
                            overlay.live()  # 同一帧只去掉提示条的背景，保留提示文字
                        win.update(strip)
                        self.assertEqual(actual, pixels(), f'展开中={moving}')
                    d.back.click()
                    clock.settle()
                    self.assertTrue(all(b.isVisible() for b in buttons))
                    self.assertEqual(positions, [b.geometry() for b in buttons])
                    self.assertEqual(original, pixels())

    def test_list_editors_keep_names_and_modify_button_on_one_line(self):
        from src.daily_flow.modules import gift_plan as gift
        from src.daily_flow.modules import training_queue as queue
        from src.look.controls import Field

        board = self.desk.board
        tile = next(t for t in board.tiles if t.key == gift.ENABLED)
        tile.task.config[gift.ENABLED] = True
        board.open(tile)
        clock.settle()
        self.desk.unfold(self.desk.sheet)
        clock.settle()
        fields = {f.key: f for f in self.desk.cards.body.fields}
        names = ['阿斯特丽德', '馨西亚二世', '咯噔队长', '汀思黎']
        for key in (gift.ONLY, gift.SKIP):
            field = fields[key]
            editor = field.editor
            editor.options_available = names
            for count in (1, 4):
                editor._list_modified(names[:count])
                for size in ((1200, 800), (900, 560), (1600, 1000)):
                    with self.subTest(key=key, count=count, size=size):
                        self.win.resize(*size)
                        self.page.setGeometry(self.win.rect().adjusted(100, 60, 0, 0))
                        self.app.processEvents()
                        clock.settle()
                        label, button = editor.list_label, editor.modify_button
                        self.assertGreaterEqual(label.width(), label.fontMetrics().horizontalAdvance(names[0]))
                        self.assertGreaterEqual(button.width(), button.sizeHint().width())
                        self.assertEqual(button.mapTo(field, button.rect().topRight()).x(),
                                         fields[gift.ANY].control.geometry().right())
                        self.assertFalse(label.wordWrap())
                        self.assertTrue(label.text().startswith(names[0]))
                        self.assertTrue(label.text().endswith((names[count - 1], '…')))
        row = Field(self.training, queue.QUEUE, parent=self.win)
        row.resize(440, 76)
        row.show()
        item = next(iter(queue.OPTIONS))
        row.editor._list_modified([item] * 4)
        self.app.processEvents()
        self.assertTrue(row.editor.list_label.text().endswith('…'))
        self.assertEqual(self.training.config[queue.QUEUE], [item] * 4)

    def test_daily_full_settings_only_control_an_existing_run(self):
        from src.look.desk import base
        d, daily = self.desk, self.daily
        buttons = d.go, d.help, d.presets, d.resume_preview, d.schedule, d.reset
        start = self.enterContext(patch.object(base, 'start_task'))
        stop = self.enterContext(patch.object(base, 'stop_task'))
        for key in ('希尔伯特旅馆', '自动历练'):
            with self.subTest(key=key):
                positions = [b.geometry() for b in buttons]
                d.board.open(next(t for t in d.board.tiles if t.key == key))
                clock.settle()
                more = d.sheet.all
                self.click(more, more.rect().center())
                self.assertTrue(d.go.isHidden())
                clock.settle()
                d.refresh()
                self.assertTrue(d.back.isVisible())
                self.assertTrue(d.go.isHidden())
                d.go.click()
                start.assert_not_called()

                daily._enabled = daily.running = True
                daily._paused = False
                d.refresh()
                self.assertTrue(d.go.isVisible())
                self.assertEqual(d.go.accessibleName(), '停止')
                d.go.click()
                stop.assert_called_once_with(daily)
                daily._paused = True
                d.refresh()
                self.assertTrue(d.go.isVisible())
                self.assertEqual(d.go.accessibleName(), '继续')
                d.go.click()
                start.assert_called_once_with(daily, d)
                start.reset_mock()
                stop.reset_mock()
                daily._enabled = daily.running = daily._paused = False
                d.go.click()  # 日常刚结束，按钮还没刷新
                start.assert_not_called()
                self.assertTrue(d.go.isHidden())
                d.list.play.emit(self.training)  # 左边列表里的小三角照旧能开始
                start.assert_called_once_with(self.training, d)
                start.reset_mock()
                d.back.click()
                clock.settle()
                self.assertTrue(d.go.isVisible())
                self.assertEqual(d.go.accessibleName(), '运行')
                self.assertEqual(positions, [b.geometry() for b in buttons])

    def test_daily_hotel_lead_is_the_same_setting(self):
        board = self.desk.board
        tile = next(t for t in board.tiles if t.key == '希尔伯特旅馆')
        for keys in (tile.keys, tile.every):
            self.assertEqual(keys[keys.index('旅馆自动选人') + 1], '主 C')
        board.open(tile)
        field = next(f for f in self.desk.sheet.fields if f.key == '主 C')
        field.control.picked.emit(field.choices.index('侦探'))
        self.assertEqual(self.hotel.config['主 C'], '侦探')
        self.desk.close_sheet(True)
        self.pick(self.hotel)
        clock.settle()
        keys = [f.key for f in self.desk.cards.body.fields]
        self.assertEqual(keys[keys.index('旅馆自动选人') + 1], '主 C')

    def test_daily_training_goal_in_quick_and_full_settings(self):
        from src.daily_flow import consumption_plan as cp
        from src.look import desk
        self.daily.config['自动历练'] = True
        tile = next(t for t in self.desk.board.tiles if t.key == '自动历练')
        # 没有授权就不会打：卡片要写明，小窗里直接能打开，不用进「全部设置」找。
        self.assertIn('还没允许消耗精力', tile.words())
        self.desk.board.open(tile)
        allow = next(f for f in self.desk.sheet.fields if f.key == cp.ALLOW)
        allow.control.toggled.emit(True)
        self.assertIs(self.daily.config[cp.ALLOW], True)
        self.desk.close_sheet(True)
        self.assertIn('按培养目标', tile.words())
        self.daily.config[cp.ALLOW] = False
        self.assertIs(self.daily.config[cp.ONLY], True)
        for keys in (tile.keys, tile.every):
            self.assertIn(cp.GOAL, desk.shown(self.daily, keys))
            self.assertIn(cp.ONLY, desk.shown(self.daily, keys))
        self.daily.config[cp.GOAL] = False
        for keys in (tile.keys, tile.every):
            self.assertNotIn(cp.ONLY, desk.shown(self.daily, keys))
        self.assertIs(self.daily.config[cp.ALLOW], False)

    def test_cached_settings_add_or_remove_only_the_dependent_row(self):
        d = self.desk
        self.pick(self.training)
        clock.settle()
        body = d.cards.body
        kept = body.fields[0]
        for on in (False, True):
            self.pick(self.hotel)
            clock.settle()
            self.training.config['按培养目标选副本'] = on
            self.pick(self.training)
            clock.settle()
            self.assertIs(d.cards.body, body)
            self.assertIs(body.fields[0], kept)
            self.assertEqual('仅显示当前危情等级所需材料' in [f.key for f in body.fields], on)

    def test_scrolling_or_editing_discards_the_old_picture(self):
        d = self.desk
        self.pick(self.training)
        clock.settle()
        self.assertIsNotNone(d.stage.last)
        d.cards.verticalScrollBar().setValue(24)
        self.assertIsNone(d.stage.last)
        self.pick(self.hotel)
        clock.settle()
        self.assertIsNotNone(d.stage.last)
        next(f for f in d.cards.body.fields if f.key == '旅馆自动选人').control.click()
        self.assertIsNone(d.stage.last)

    def test_only_a_few_pages_without_running_timers_are_kept(self):
        from PySide6.QtCore import QTimer
        d = self.desk
        timer = QTimer(d.board, interval=10000)
        timer.start()
        self.pick(self.training)
        clock.settle()
        self.assertNotIn(self.daily, d.cache)
        for task in (self.hotel, self.story, self.daily, self.training):
            self.pick(task)
            clock.settle()
            self.assertLessEqual(len(d.cache), 3)
            self.assertTrue(all(v.isHidden() for v in d.cache.values()))

    def progress(self):
        self.desk.task.info['结果'] = '已完成'
        self.desk.refresh()
        clock.settle()

    def check_turn(self, n):
        from PySide6.QtCore import QPoint, QRect
        d, stage = self.desk, self.desk.stage
        thumb = d.tabs.a.x
        self.tab(n)
        self.assertTrue(stage.isVisible())
        self.assertGreater(stage.y(), d.tabs.geometry().bottom())
        self.assertTrue(d.tabs.ink.drops)
        clock.step(1 / 60)
        self.assertNotEqual(d.tabs.a.x, thumb)
        self.assertNotEqual(d.tabs.a.x, d.tabs.a.to)
        clock.toil(float('inf'))
        self.assertTrue(stage.springs)
        area = QRect(stage.mapTo(self.win, QPoint()), stage.size())
        last = None
        for _ in range(60):
            clock.step(1 / 60)
            frame = self.win.grab(area).toImage()
            if stage.isHidden():
                self.assertEqual(last, frame)
                break
            last = frame
        else:
            self.fail('一秒后还没有交还页面')
        clock.settle()

    def test_progress_keeps_the_tabs_live_and_hands_over_the_exact_last_frame(self):
        from ok.ui.qt.common.config import cfg
        from ok.ui.qt.kit import theme
        from src.look import glass, style
        self.enterContext(patch.object(cfg, 'save'))
        self.enterContext(patch.object(cfg, 'theme_mode', cfg.theme_mode))
        self.enterContext(patch.dict(glass.state, saved=None))
        self.addCleanup(theme.set_theme, theme.mode)
        for name, color, dark in glass.SETS:
            with self.subTest(name=name):
                style.choose(color, dark)
                self.pick(self.daily)
                clock.settle()
                self.progress()
                for n in (2, 1, 2, 0):
                    self.check_turn(n)
                self.pick(self.hotel)
                clock.settle()
                self.progress()
                for n in (1, 0):
                    self.check_turn(n)

    def test_quick_turns_and_a_click_on_a_returning_tile(self):
        d = self.desk
        self.progress()
        for n in (2, 0, 2, 1):
            self.tab(n)
            clock.toil(float('inf'))
            for _ in range(4):
                clock.step(1 / 60)
            self.assertTrue(d.stage.isVisible())
            self.assertEqual(d.info.isVisible(), n == 2)
        board = d.board
        self.assertTrue(board.only)
        self.assertEqual(board.count.x, 1)
        for t in board.tiles:
            self.assertEqual(t.o.x, int(board.picked(t)))
            if board.picked(t):
                self.assertEqual((t.x.x, t.y.x), t.slot)
        tile = next(t for t in board.tiles if t.key == '邮件')
        self.click(board, tile.rect().center())
        self.assertFalse(board.picked(tile))
        self.assertTrue(d.stage.isHidden())
        clock.settle()
        self.assertEqual(tile.o.x, 0)
        self.assertEqual(d.tabs.current, 1)

    def test_settings_can_turn_back_mid_frame_and_accept_an_edit(self):
        d = self.desk
        self.pick(self.hotel)
        clock.settle()
        self.progress()
        self.tab(1)
        for n in (0, 1, 0):
            clock.toil(float('inf'))
            for _ in range(4):
                clock.step(1 / 60)
            before = d.stage.grab().toImage()
            self.tab(n)
            self.assertEqual(before, d.stage.grab().toImage())
        field = next(f for f in d.cards.body.fields if f.key == '旅馆自动选人')
        field.control.click()
        self.assertTrue(self.hotel.config[field.key])
        self.assertTrue(d.stage.isHidden())
        clock.settle()
        self.assertTrue(d.cards.isVisible() and d.info.isHidden())

    def test_progress_can_appear_and_disappear_during_a_turn(self):
        d = self.desk
        self.pick(self.hotel)
        clock.toil(float('inf'))
        self.assertTrue(d.stage.isVisible())
        d.task.info['结果'] = '已完成'
        d.refresh()
        self.assertTrue(d.stage.isHidden())
        self.assertTrue(d.tabs.isVisible())
        self.tab(1)
        d.task.info.clear()
        d.refresh()
        clock.settle()
        self.assertTrue(d.tabs.isHidden() and d.info.isHidden() and d.cards.isVisible())
        self.assertEqual(d.cards.y(), 88)
        self.assertFalse(clock.jobs)

    def test_without_animations_the_target_is_ready_in_the_click(self):
        d = self.desk
        self.moves = False
        for task, tabs in ((self.training, (1, 0)), (self.daily, (2, 1, 2, 0))):
            self.pick(task)
            self.assertTrue((d.board or d.cards).isVisible())
            self.progress()
            for n in tabs:
                self.tab(n)
                self.assertTrue(d.stage.isHidden())
                self.assertFalse(clock.jobs or clock.moving)
                self.assertEqual(d.info.isVisible(), n == len(d.words) - 1)

    def test_trigger_task_help_button_is_not_covered_by_power_toggle(self):
        from src.tasks.AssistTask import AxisTask
        d = self.desk
        axis_task = AxisTask(executor=self.daily.executor, app=None)
        axis_task.load_config()
        axis_task._enabled = False
        d.show_task(axis_task, True)
        clock.settle()
        self.app.processEvents()
        self.assertTrue(d.power.isVisible() and d.help.isVisible())
        self.assertFalse(d.power.geometry().intersects(d.help.geometry()))
        self.assertLess(d.help.geometry().right(), d.power.geometry().left())
        self.assertLessEqual(d.room, d.help.x())
        self.assertIs(d.right.childAt(d.help.geometry().center()), d.help)
        d.help.click()
        clock.settle()
        self.assertIsNotNone(d.note)
        self.assertTrue(d.note.isVisible())
        self.assertIn('有倒计时的战斗', d.note.text.text())
        d.note.close_popover()
        clock.settle()
