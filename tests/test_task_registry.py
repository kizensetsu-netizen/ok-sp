"""#386 用改动前的入口表核对两套界面、无界面启动和计划任务。"""
import importlib
import importlib.util
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main
from src import start_queue, task_registry as registry
from src.config import build_config

# OK 登记顺序，含高级设置里的单场战斗。
MANUAL = ['DailyUnifiedTask', 'CombatTask', 'WeeklyReviewTask', 'TrainingTask', 'CoffeeTask', 'CoffeeIdleTask',
          'VineTask', 'HotelTask', 'BountyTask', 'StreetHuntTask', 'GatherTask', 'HerdTask']
ASSIST = ['CombatAssist', 'AxisTask', 'StoryAssist', 'TravelAssist']
TOOLS = ['ConnectionCheckTask', 'PreviewTask', 'ScreenReadTask', 'DailyReadTask', 'DailyRoundTask',
         'SignInTask', 'MailReadTask', 'TrainingReadTask', 'DailyInspectionTask', 'EstateTask']
GROUPS = [('日常', ['DailyUnifiedTask']), ('角色培养', ['WeeklyReviewTask', 'TrainingTask', 'HotelTask', 'GatherTask', 'HerdTask']),
          ('古董币获取', ['CoffeeTask', 'CoffeeIdleTask', 'VineTask', 'StreetHuntTask', 'BountyTask']),
          ('其他任务', ['CombatTask']), ('实时辅助', ASSIST)]
# 参数、框架单次任务、常驻开关、旧编号从 1 起。空位必须拒绝，不能交给框架按位置启动。
# v0.0.37 起普通桌面 1 只登录。活动 2 原为红藤，加入速清后误指速清，按旧约定恢复红藤。
ROUTES = [
    ([], ['LauncherTask', *MANUAL, 'GachaTask'], ASSIST,
     ['LauncherTask', None, 'CoffeeTask', 'VineTask', None, 'CombatTask', 'TrainingTask', 'HotelTask']),
    (['--child-session'], [*MANUAL, 'GachaTask'], ASSIST,
     ['DailyUnifiedTask', None, 'CoffeeTask', 'VineTask', None, 'CombatTask', 'TrainingTask', 'HotelTask']),
    (['--combat'], ['CombatTask', 'GachaTask', 'LauncherTask'], [], ['CombatTask']),
    (['--activities'], ['CoffeeTask', 'CoffeeIdleTask', 'VineTask', 'GachaTask', 'LauncherTask'], [],
     ['CoffeeTask', 'VineTask', None]),
    (['--child-session', '--combat'], ['CombatTask', 'GachaTask'], [], ['CombatTask']),
    (['--child-session', '--activities'], ['CoffeeTask', 'CoffeeIdleTask', 'VineTask', 'GachaTask'], [],
     ['CoffeeTask', 'VineTask', None]),
    (['--tools'], TOOLS, [], TOOLS),
]


def start(args, exe=''):
    """停在交给框架的那一步，不连接设备。"""
    windows = SimpleNamespace(game_config=lambda: build_config('test.exe'),
                              connect_child_session=lambda: build_config('test.exe'),
                              choose=lambda tools: build_config('test.exe', diagnostics=tools))
    with (patch.dict(sys.modules, {'src.windows': windows, 'pyappify': SimpleNamespace(is_package_install=lambda: False)}),
          patch.dict(os.environ, OK_SP_GAME_EXE=exe), patch.object(os, 'chdir'),
          patch.object(sys, 'argv', ['main.py', *args]), patch.object(main, 'ensure_task_admin'),
          patch.object(main, 'create_app') as create):
        main.main()
        return create.call_args.args[0], sys.argv[1:]


class EntryTests(unittest.TestCase):
    def test_registration_and_effective_numbers(self):
        for flags, once, live, numbers in ROUTES:
            for mode in ([], ['--headless']) if '--child-session' not in flags else ([],):
                with self.subTest(flags=flags, mode=mode):
                    config, rest = start(flags + mode)
                    self.assertEqual(rest, mode)
                    self.assertEqual([n for _, n in config['onetime_tasks']], once)
                    self.assertEqual([n for _, n in config['trigger_tasks']], ['FramePumpTask', *live])
                    for number, target in enumerate(numbers, 1):
                        args = [*flags, *mode, '-t', str(number)]
                        if target is None:
                            with self.assertRaisesRegex(RuntimeError, '已移除'):
                                start(args)
                            continue
                        config, rest = start(args)
                        value = rest[-1]
                        names = [n for _, n in config['onetime_tasks']]
                        self.assertEqual(names[int(value) - 1] if value.isdecimal() else value, target, args)
                        self.assertEqual(names.count(target), 1)

    def test_diagnostic_environment_keeps_its_own_numbers(self):
        cfg, rest = start(['--headless', '--activities', '-t', '3'], exe='test.exe')
        self.assertEqual(rest, ['--headless', '-t', '3'])
        self.assertEqual([name for _, name in cfg['onetime_tasks']], TOOLS)
        self.assertEqual([name for _, name in cfg['trigger_tasks']], ['FramePumpTask'])

    def test_new_task_and_plugin_have_fallbacks(self):
        import runpy
        from src import config

        class SampleTask:
            pass

        class Plugin:
            pass

        sample, plugin = SampleTask(), Plugin()
        item = registry.Task('SampleTask', registry.MANUAL)
        with patch.dict(registry.TASKS, registry.index([item])):
            build = runpy.run_path(config.__file__)['build_config']
            cfg = build('test.exe')
            self.assertEqual(cfg['onetime_tasks'].count(['src.tasks.SampleTask', 'SampleTask']), 1)
            self.assertNotIn(list(item.entry), build('test.exe', diagnostics=True)['onetime_tasks'])
            self.assertEqual(registry.grouped([sample, plugin], []),
                             [('其他任务', [(sample, False), (plugin, False)])])
            self.assertEqual(registry.definition(sample).icon, 'dots')

    def test_bad_entries_name_the_task(self):
        task = registry.Task('SampleTask', registry.MANUAL)
        with self.assertRaisesRegex(ValueError, 'SampleTask'):
            registry.index([task, task])
        for other in (task._replace(kind='错别字'), task._replace(module='坏.路径'),
                      task._replace(mode='错别字'), task._replace(kind=registry.PAGE, number=3),
                      task._replace(number=2), task._replace(number=5),
                      task._replace(mode='activities', activity_number=3)):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, 'SampleTask'):
                registry.index([other])
        for name in ('MissingTask', 'GachaTask'):
            with self.assertRaisesRegex(ValueError, name):
                registry.manual(name)
        for fields in (dict(number=3), dict(old_name='旧任务'), dict(mode='activities', activity_number=2)):
            first = task._replace(**fields)
            with self.assertRaisesRegex(ValueError, 'NextTask.*SampleTask'):
                registry.index([first, first._replace(name='NextTask')])

    def test_registry_points_to_real_classes_without_importing_them(self):
        import ast
        for task in registry.TASKS.values():
            path, name = task.entry
            source = Path(main.__file__).parent.joinpath(*path.split('.')).with_suffix('.py')
            with self.subTest(task=name):
                classes = [node.name for node in ast.parse(source.read_bytes()).body if isinstance(node, ast.ClassDef)]
                self.assertEqual(classes.count(name), 1, path)

    def test_offline_import(self):
        import subprocess
        code = """
import sys
def block(event, args):
    blocked = ('ok', 'PySide6', 'src.look', 'src.tasks', 'src.windows')
    if event.startswith('socket.') or event == 'import' and args[0].startswith(blocked):
        raise RuntimeError(event)
sys.addaudithook(block)
import main
from src import task_registry as registry
from src.config import build_config
from src.task_registry import TASKS
main.register_tasks(build_config('test.exe'), activities=True)
"""
        subprocess.run([sys.executable, '-B', '-S', '-c', code], cwd=Path(main.__file__).parent, check=True)


@unittest.skipUnless(all(importlib.util.find_spec(n) for n in ('ok', 'numpy', 'PySide6')), '需要 OK 和 Qt')
class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def executor(self, flags):
        config, _ = start(flags)
        executor = SimpleNamespace(scene=None, current_task=None)
        for kind in ('trigger_tasks', 'onetime_tasks'):
            tasks = [getattr(importlib.import_module(path), name)(executor=executor, app=None)
                     for path, name in config[kind]]
            setattr(executor, kind, tasks)
        for task in executor.trigger_tasks + executor.onetime_tasks:
            task.post_init()
        return executor

    def test_local_estate_replay_keeps_its_own_tasks(self):
        from src import estate_local
        # 本地工具的独立窗口只用回放任务。替掉回放目录和启动进程的步骤。
        with (patch.object(estate_local, 'PAGES', ()), patch.object(estate_local, '_title', ''),
              patch.object(estate_local, '_child', None), patch.object(estate_local, 'atexit'),
              patch.object(estate_local, 'subprocess'), patch.object(estate_local, 'sys', executable='test.exe')):
            config = estate_local.launch()
        self.assertEqual([n for _, n in config['onetime_tasks']], ['AutoEstateTask', 'EstateTask'])
        self.assertEqual([n for _, n in config['trigger_tasks']], ['FramePumpTask', *ASSIST])

    def test_headless_class_names_select_the_original_instances(self):
        from ok import OK
        app = object.__new__(OK)
        for flags, _, _, _ in ROUTES:
            if '--child-session' in flags:
                continue
            app.task_executor = executor = self.executor(flags)
            for live, tasks in ((False, executor.onetime_tasks), (True, executor.trigger_tasks)):
                for task in tasks:
                    path, name = registry.definition(task).entry
                    with self.subTest(flags=flags, name=name):
                        for value in (name, f'{path}.{name}'):
                            self.assertEqual(app.get_task(value), (task, live))

    def test_original_and_new_lists(self):
        from ok.ui.qt.tasks.tasks_page import visible_tasks
        from src.look.tasklist import TaskList
        view = TaskList(None)
        self.addCleanup(view.deleteLater)
        for flags, once, live, _ in ROUTES:
            with self.subTest(flags=flags):
                manual, triggers = visible_tasks(self.executor(flags))
                visible = [n for n in once if n not in ('GachaTask', 'LauncherTask')]
                if 'CombatAssist' in live:
                    visible.remove('CombatTask')
                self.assertEqual([type(t).__name__ for t in manual], visible)
                self.assertEqual([type(t).__name__ for t in triggers], live)
                view.rebuild(manual, triggers)
                groups = [('其他任务', TOOLS)] if flags == ['--tools'] else GROUPS
                expected = [(title, [n for n in names if n in visible + live]) for title, names in groups]
                self.assertEqual([(title, [type(r.task).__name__ for r in rows]) for title, rows in view.parts],
                                 [(title, names) for title, names in expected if names])
                self.assertEqual([r.task for r in view.rows if r.live], triggers)

    def combat_page(self, original=False, flags=(), saved=False):
        from ok import og
        from ok.ui.qt.tasks.tasks_page import TasksPage
        from ok.util.config import Config
        from src import task_settings
        from src.look import motion, style

        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Config, 'config_folder', folder))
        path = Path(folder, 'CombatTask.json')
        path.write_text('{"总超时（秒）": 123}', encoding='utf-8')
        executor = self.executor(flags)
        live = next((t for t in executor.trigger_tasks if type(t).__name__ == 'CombatAssist'), None)
        once = next(t for t in executor.onetime_tasks if type(t).__name__ == 'CombatTask')
        if live:
            executor.trigger_tasks, executor.onetime_tasks = [live], [once]
        executor.onetime_task_queue = []
        executor.paused = True
        executor.start = Mock()
        executor.connected = Mock(return_value=True)
        executor.exclusive_owner = None
        if saved:
            Path(folder, 'CombatAssist.json').write_text('{"_enabled": true}', encoding='utf-8')
        for task in (once, *executor.trigger_tasks):
            task.load_config()
            task._enabled = False
        if live:
            live.on_create()
        self.enterContext(patch.object(og, 'executor', executor, create=True))
        app = SimpleNamespace(tr=lambda s: s, start_controller=SimpleNamespace(start=Mock(), starting=False))
        self.enterContext(patch.object(og, 'app', app, create=True))
        self.enterContext(patch.object(og, 'task_manager', None, create=True))
        self.enterContext(patch.object(motion, 'animations', lambda: False))
        if original:
            self.enterContext(patch.object(TasksPage, '_build_filters', TasksPage._build_filters))
            task_settings.install_advanced()
        page = TasksPage()
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.dispose)
        if not original:
            from src.look import desk
            style.fill()
            self.addCleanup(style.restore)
            self.assertTrue(desk.attach(page))
            self.addCleanup(desk.detach, page)
        page.resize(1080, 760)
        page.show()
        self.addCleanup(page.hide)
        self.app.processEvents()
        return page, live, once, path

    def assist_page(self, original, saved=False):
        from ok.core.events import communicate, EventSignal
        from ok.ui.qt.tasks import tasks_page
        from src import task_settings
        for name in ('task', 'executor_paused'):
            self.enterContext(patch.object(communicate, name, EventSignal(name)))
        self.enterContext(patch.object(start_queue, 'begun', False))
        task_settings.install()
        communicate.executor_paused.connect(start_queue.note_begin)
        page, live, once, _ = self.combat_page(original, saved=saved)
        # 在界面线程里同步完成开关动作，只替换这两个入口用的线程。
        threads = SimpleNamespace(Thread=lambda target, **kw: SimpleNamespace(start=target))
        for module in (tasks_page, task_settings):
            self.enterContext(patch.object(module, 'threading', threads, create=True))
        ex = live.executor

        def pause(value):
            ex.paused = value
            communicate.executor_paused.emit(value)

        ex.start.side_effect = lambda: pause(False)
        ex.pause = Mock(side_effect=lambda: pause(True))
        ex.interaction = Mock()
        ex.enqueue_onetime_task, ex.remove_onetime_task, ex._wake_executor = Mock(), Mock(), Mock()
        return page, live, once

    def check_hint(self, page, live, hint='', click=''):
        """hint 是任务说明处的提示；click 是能点的那个键的名字，新界面写在组名右边和开关左边。"""
        from ok.ui.qt.shell import run_bar
        from src.task_settings import assist_hint
        if hasattr(page, 'desk'):
            view = page.desk
            self.assertEqual(view.sub.now if hint else assist_hint(live), hint)
            self.assertEqual(bool(view.list.idle.to), bool(hint))
            self.assertEqual((view.go.isVisible(), bool(hint and view.list.note[1])), (bool(click),)*2)
            if click:
                self.assertEqual((view.go.say.text, view.list.note[0]), (click, '已停 · '+click))
        else:
            self.assertEqual(page.detail.status_label.isVisible(), bool(hint))
            if hint:
                self.assertEqual(page.detail.status_label.text(), hint)
                self.assertEqual(page.rows[live].description_label.toolTip(), hint)
        device = SimpleNamespace(get_preferred_device=lambda: {'connected': live.executor.connected()})
        live.executor.can_capture, live.executor.active_trigger_task_count = lambda: True, lambda: 1
        button = run_bar.compute_run_state(live.executor, device, False, '游戏', 'ok-sp助手').button_text
        if click or not live.executor.paused and live.enabled:
            self.assertEqual(button, click or '暂停辅助')

    def test_gather_route_choices_refresh_on_both_pages(self):
        from src import task_settings
        from src.daily_flow.modules import gather, gather_routes
        from src.look.motion import clock
        from src.tasks.GatherTask import GatherTask
        from tests.test_gather import road, STAMP
        task_settings.install()
        for original in (True, False):
            with self.subTest(original=original), patch.dict(gather_routes.BUILTIN, {'桥边': road()}):
                page, _, once, path = self.combat_page(original)
                task = GatherTask(executor=once.executor, app=None)
                task.load_config()
                task._enabled = False
                self.assertEqual(len(task.config_type[gather.START]['options']), 16)
                self.assertEqual((task.config[gather.RECORD], task.config[gather.ROUNDS]), (False, 1))
                page.detail.show_task(task, False)
                clock.settle()
                routes = gather_routes.Routes(path.with_name(gather_routes.FILE))
                routes.saved['街口'] = road()
                routes.last['桥边'] = STAMP
                routes.save()
                task.show_routes()
                page.detail.refresh()
                clock.settle()
                self.assertIn(STAMP, task.instructions)
                if original:
                    row = page.detail.form.config_widget_by_key[gather.ROADS]
                    for box in row.check_boxes:
                        box.click()
                else:
                    row = next(f for f in page.desk.cards.body.fields if f.key == gather.ROADS)
                    for i in range(len(row.choices)):
                        row.control._flip(i)
                self.assertEqual(task.config[gather.ROADS], ['桥边', '街口'])
                task.load_config()
                self.assertEqual(task.config[gather.ROADS], ['桥边', '街口'])
                self.assertIn(STAMP, task.instructions)

    def test_assist_switch_and_f10(self):
        from ok import og
        from src.overlay_keys import Hotkeys
        for original in (True, False):
            with self.subTest(original=original):
                page, live, _ = self.assist_page(original)
                ex, start = live.executor, og.app.start_controller.start
                switch = page.detail.trigger_switch if original else page.desk.power
                if original:
                    page.rows[live].switch.click()
                else:
                    page.desk.list._switch(page.desk.list.rows[0])
                ex.start.assert_called_once_with()
                self.check_hint(page, live)
                switch.click()
                self.assertFalse(live.enabled)
                self.assertFalse(ex.paused)
                switch.click()
                ex.start.assert_called_once_with()
                keys = Hotkeys(None, None)
                keys.stopping = True
                keys.stop_assists()
                self.assertTrue(live.enabled)
                self.check_hint(page, live, '已暂停，点「继续辅助」', '继续辅助')
                switch.click()
                self.check_hint(page, live)
                ex.connected.return_value = False
                switch.click()
                ex.start.assert_called_once_with()
                self.check_hint(page, live, '已暂停，打开游戏后点「继续辅助」')
                ex.start()
                self.check_hint(page, live)
                start.assert_not_called()

    def test_resume_beside_the_switch_and_the_group_name(self):
        from ok import og
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        page, live, once = self.assist_page(False)
        view, start = page.desk, og.app.start_controller.start

        def click(at):
            for kind, down in (QEvent.MouseButtonPress, Qt.LeftButton), (QEvent.MouseButtonRelease, Qt.NoButton):
                self.app.sendEvent(view.list, QMouseEvent(kind, at, view.list.mapToGlobal(at), Qt.LeftButton, down,
                                                          Qt.NoModifier))

        page.select_task(live)
        view.power.click()
        live.executor.pause()
        self.app.processEvents()
        self.check_hint(page, live, '已暂停，点「继续辅助」', '继续辅助')
        self.assertLessEqual(view.go.geometry().right(), view.power.geometry().left())
        view.go.click()
        start.assert_called_once_with()
        view.list.grab()  # 位置在画的时候记下
        click(view.list.more.center())
        self.assertEqual(start.call_count, 2)
        click(QPointF(40, view.list.more.center().y()))
        with patch.object(live.executor, 'exclusive_owner', '其他程序'):
            click(view.list.more.center())
        self.assertEqual(start.call_count, 2)
        view.play(once)
        self.assertEqual(start.call_args.args, (once,))

    def test_saved_assist_begins_once_the_game_is_connected(self):
        """上次开着的开关，游戏连上后自己接着看。玩家停过以后不再替他开。"""
        from ok import og
        from src import windows
        for original in (True, False):
            with self.subTest(original=original):
                page, live, _ = self.assist_page(original, saved=True)
                ex = live.executor
                ex.current_task, ex.onetime_task_queue = None, []
                ex.connected.return_value = False
                page._on_task_event()
                self.assertTrue(live.enabled)
                self.check_hint(page, live, '等游戏打开，连上就开始')
                self.enterContext(patch.object(og, 'device_manager', SimpleNamespace(
                    hwnd_window=SimpleNamespace(exists=True), capture_method=None), create=True))
                self.enterContext(patch.object(og, 'exit_event', threading.Event(), create=True))
                self.enterContext(patch.object(og, 'ok', SimpleNamespace(args={'task': 0}), create=True))
                notice = self.enterContext(patch('src.overlay_keys._emit_notice'))
                self.enterContext(patch.object(windows, '_use_child_backend', return_value=False))
                with patch.object(windows, '_capture_ready', return_value=True):
                    with patch.object(sys, 'argv', ['main.py', '-t', 'DailyUnifiedTask']):
                        windows._watch_when_ready()
                    # 设了启动后自动跑一键日常：先让它跑，不抢着开始
                    ex.connected.return_value = True
                    with patch.object(sys, 'argv', ['main.py']), patch.dict(og.ok.args, task='DailyUnifiedTask'):
                        windows._watch_when_ready()
                    ex.connected.return_value = False
                    ex.start.assert_not_called()
                    ex.connected.return_value = True
                    with patch.object(sys, 'argv', ['main.py']):
                        windows._watch_when_ready()
                        ex.start.assert_called_once_with()
                        self.check_hint(page, live)
                        self.assertIn('按 F10 停止', notice.call_args.args[0])
                        ex.pause()
                        windows._watch_when_ready()
                ex.start.assert_called_once_with()
                self.check_hint(page, live, '已暂停，点「继续辅助」', '继续辅助')
                switch = page.detail.trigger_switch if original else page.desk.power
                switch.click()
                switch.click()
                self.assertEqual(ex.start.call_count, 2)
                self.check_hint(page, live)

    def test_title_bar_names_the_task_that_opens_the_game(self):
        """任务正在打开游戏时照常显示任务名，不报游戏断开。没有任务时才提示断开。"""
        from ok.ui.qt.shell import run_bar
        _, live, once = self.assist_page(False)
        ex = live.executor
        ex.connected.return_value, ex.paused, live._enabled = False, False, True
        for task, enabled in ((None, False), (once, False), (once, True)):
            ex.current_task, once._enabled = task, enabled
            state = run_bar.compute_run_state(ex, None, False, '游戏', 'ok-sp助手')
            with self.subTest(enabled=enabled):
                self.assertIs(state.task, once if enabled else None)
                self.assertEqual(bool(state.message), not enabled)

    def test_nothing_begins_without_a_switch(self):
        from ok import og
        from src import windows
        page, live, _ = self.assist_page(False)
        with patch.object(og, 'device_manager', SimpleNamespace(hwnd_window=SimpleNamespace(exists=True)), create=True), \
                patch.object(og, 'exit_event', threading.Event(), create=True), \
                patch.object(og, 'ok', SimpleNamespace(args={'task': 0}), create=True), \
                patch.object(windows, '_use_child_backend', return_value=False), patch.object(sys, 'argv', ['main.py']):
            windows._watch_when_ready()
        live.executor.start.assert_not_called()

    def test_assist_does_not_resume_other_work(self):
        from ok import og
        page, live, once = self.assist_page(False)
        ex = live.executor
        for owner, key, value in ((og.app.start_controller, 'starting', True),
                                  (ex, 'onetime_task_queue', [SimpleNamespace(enabled=True)]),
                                  (once, '_enabled', True), (ex, 'current_task', once),
                                  (ex, 'exclusive_owner', '其他程序'), (ex, 'current_job', object())):
            with self.subTest(key=key), patch.object(owner, key, value, create=True):
                page.desk.power.click()
                self.assertTrue(live.enabled)
                ex.start.assert_not_called()
                self.check_hint(page, live, '还没开始，点「开始辅助」', '开始辅助')
                page.desk.power.click()

    def test_original_combat_window_starts_single_fight(self):
        from ok import og
        for flags in (['--combat'], ['--child-session', '--combat']):
            with self.subTest(flags=flags):
                page, _, once, _ = self.combat_page(original=True, flags=flags)
                self.assertEqual(page.onetime_tasks, [once])
                row, = page.onetime_section.rows
                self.assertEqual(row.name_label.text(), '自动战斗')
                self.assertTrue(row.action_button.isVisible())
                row.action_button.click()
                og.app.start_controller.start.assert_called_once_with(once)

    def test_new_combat_window_starts_single_fight(self):
        from ok import og
        for flags in (['--combat'], ['--child-session', '--combat']):
            with self.subTest(flags=flags):
                page, _, once, _ = self.combat_page(flags=flags)
                view = page.desk
                row, = view.list.rows
                self.assertEqual((row.task, row.name, row.live), (once, '自动战斗', False))
                self.assertTrue(view.list.isVisible())
                self.assertTrue(view.go.isVisible())
                view.go.click()
                og.app.start_controller.start.assert_called_once_with(once)

    def test_original_advanced_section(self):
        from ok import og
        page, live, once, _ = self.combat_page(original=True)
        section = page.advanced_section
        self.assertFalse(section.is_expanded())
        self.assertIs(page.selected_task, live)
        section.header.click()
        row, = section.rows
        self.assertEqual(row.name_label.text(), '只打一场')
        row.picked.emit(once)
        self.assertIs(page.detail.form.task, once)
        self.assertEqual(once.config['总超时（秒）'], 123)
        row.action_button.click()
        og.app.start_controller.start.assert_called_once_with(once)
        page.refresh_tasks()
        self.assertEqual([r.task for r in section.rows], [once])
        self.assertIs(page.selected_task, once)

    def test_advanced_row_uses_saved_manual_task(self):
        from ok import og
        from src.look import desk
        from src.log_overlay import _task_name
        from src.overlay_keys import running_task
        page, live, once, path = self.combat_page()
        view = page.desk
        body = view.cards.body
        tile = next(t for t in body.tiles if t.key == '高级设置')
        self.assertIsNone(view.sheet)
        view.open_sheet(body, tile, 0)
        sheet = view.sheet
        self.addCleanup(view.close_sheet, True)
        row = sheet.action
        self.assertTrue(row.isVisible())
        self.assertTrue(row.settings.isVisible())
        self.assertGreaterEqual(row.y(), sheet.fields[-1].geometry().bottom())
        self.assertEqual((row.name, row.text), ('只打一场', '打完这一场就停，开打前会自己切成简化模式'))
        row.settings.click()
        self.assertTrue(all(f.task is once for f in sheet.fields))
        self.assertCountEqual([f.key for f in sheet.fields], [*desk.common(once), *once.advanced_keys])
        key = '总超时（秒）'
        timeout = next(f.control for f in sheet.fields if f.key == key)
        self.assertEqual(timeout.value, 123)
        timeout.turn(1)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))[key], 183)
        row.settings.click()
        self.assertEqual(next(f.control.value for f in sheet.fields if f.key == key), 300)
        row.go.click()
        og.app.start_controller.start.assert_called_once_with(once)
        self.assertFalse(live.enabled)
        once._enabled = True
        once.executor.current_task = once
        self.assertIs(running_task(), once)
        self.assertEqual(_task_name('CombatTask'), '自动战斗')
        view.refresh()
        self.assertTrue(view.timer.isActive())
        self.assertEqual(row.go.accessibleName(), '停止')
        with patch.object(desk.base, 'stop_task') as stop_task:
            row.go.click()
            stop_task.assert_called_once_with(once)

    def test_original_page_has_one_auto_combat(self):
        from ok.ui.qt.tasks.tasks_page import display_name, visible_tasks
        manual, live = visible_tasks(self.executor([]))
        names = [display_name(t) for t in manual + live]
        self.assertEqual([n for n in names if '自动战斗' in n], ['自动战斗（常驻）'])

    def test_hidden_assist_keeps_single_fight_in_list(self):
        from ok.ui.qt.tasks.tasks_page import visible_tasks
        executor = self.executor([])
        host = next(t for t in executor.trigger_tasks if type(t).__name__ == 'CombatAssist')
        once = registry.advanced_task(host)
        host.visible = False
        once.post_init()
        self.assertIn(once, visible_tasks(executor)[0])

    def test_new_page_has_one_auto_combat(self):
        from ok.ui.qt.tasks.tasks_page import visible_tasks
        from src.look.tasklist import TaskList
        view = TaskList(None)
        self.addCleanup(view.deleteLater)
        view.rebuild(*visible_tasks(self.executor([])))
        self.assertEqual([r.name for r in view.rows if '自动战斗' in r.name], ['自动战斗（常驻）'])

    def test_combat_still_starts_from_command_line(self):
        from ok import OK
        app = object.__new__(OK)
        for flags, once, triggers, _ in ROUTES:
            if 'CombatTask' not in once:
                continue
            for mode in ([], ['--headless']) if '--child-session' not in flags else ([],):
                app.task_executor = self.executor(flags + mode)
                number = '1' if '--combat' in flags else '6'
                for value in (number, '自动战斗（单场测试）', 'CombatTask'):
                    with self.subTest(flags=flags, mode=mode, value=value):
                        _, rest = start(flags + mode + ['-t', value])
                        target = rest[-1]
                        task, live = app.get_task(int(target) if target.isdecimal() else target)
                        self.assertEqual(type(task).__name__, 'CombatTask')
                        self.assertFalse(live)
                        self.assertEqual(task.visible, 'CombatAssist' not in triggers)

    def test_overlay_skips_last_hidden_combat(self):
        from src.overlay_keys import Hotkeys
        executor = self.executor([])
        keys = Hotkeys(None, None)
        keys.last = next(t for t in executor.onetime_tasks if type(t).__name__ == 'CombatTask')
        with patch('ok.og', SimpleNamespace(executor=executor)):
            self.assertEqual(keys.next_name(), '一键日常')

    def test_task_page_uses_registered_icon_and_summary(self):
        from src.look import desk, tasklist

        class SampleTask:
            name, description, enabled = '样例', '任务说明', False

        task = SampleTask()
        view = tasklist.TaskList(None)
        self.addCleanup(view.deleteLater)
        item = registry.Task('SampleTask', registry.MANUAL)
        for entry, title, icon, note in [(item, '其他任务', 'dots', '任务说明'),
                                         (item._replace(group='日常', icon='star', summary='简述'), '日常', 'star', '简述')]:
            with patch.dict(registry.TASKS, registry.index([entry])):
                view.rebuild([task], [])
                view.rebuild([task], [])
                self.assertEqual([r.task for r in view.rows], [task])
                self.assertEqual((view.parts[0][0], tasklist.symbol_of(task), desk.summary(task)), (title, icon, note))

    def test_bad_setting_reference_names_the_task_and_key(self):
        from src.look.desk import setting_keys

        class SampleTask:
            pass

        for names, keys in [(['次数'], []), (['次数'], ['次数（场）', '次数（轮）']), (['次数', '次数'], ['次数'])]:
            with self.assertRaisesRegex(ValueError, 'SampleTask.*次数'):
                setting_keys(SampleTask(), names, keys)

    def test_layout_references_and_daily_defaults(self):
        from src.daily_flow import daily_order, extras
        from src.look import desk, tasklist
        from src.look.icons import SYMBOLS
        executor = self.executor([])
        tasks = {type(t).__name__: t for t in executor.onetime_tasks + executor.trigger_tasks}
        for name in MANUAL + ASSIST:
            task = tasks[name]
            task.config = dict(task.default_config)
            with self.subTest(name=name):
                self.assertIn(tasklist.symbol_of(task), SYMBOLS)
                self.assertNotEqual(tasklist.symbol_of(task), 'dots')
                self.assertTrue(desk.summary(task))
                advanced = [k for _, _, keys, _ in desk.groups(task) for k in keys]
                self.assertCountEqual(advanced, getattr(task, 'advanced_keys', ()))
        daily = tasks['DailyUnifiedTask']
        self.assertEqual(daily_order.DEFAULT, ('城市地产', '地产协助', '邮件', '声望奖励', '成就奖励', '自动重案回顾', '自动历练', '每日送礼', '城中漫游/足迹',
                                               '侦探行令', '咖啡工坊', '速清空闲行程', '红藤秘弈', '自动刷狼人', '希尔伯特旅馆', '自动悬赏'))
        self.assertEqual([k for k in daily_order.DEFAULT if daily.default_config[k]], ['城市地产', '邮件', '声望奖励', '成就奖励', '城中漫游/足迹', '侦探行令'])
        after = desk.after_items(daily)
        self.assertEqual([row[0] for row in after], list(daily_order.EXTRAS.values()))
        for key, _, symbol, text, quick, full, other in after:
            self.assertIs(other, tasks[extras.TASKS[key]])
            self.assertEqual(symbol, tasklist.symbol_of(other))
            self.assertTrue(text(other, quick))
            self.assertEqual(full, desk.common(other))
            self.assertLessEqual(set(quick), other.default_config.keys())
        vine = tasks['VineTask']
        cards = next(keys for title, _, keys, _ in desk.groups(vine) if title == '出牌')
        quick = next(row[4] for row in after if row[0] == '红藤秘弈')
        for keys in (cards, quick):
            self.assertEqual(keys.index('自动更换商品'), keys.index('使用秘密线索升级牌型') + 1)
        keys = next(keys for title, _, keys, _ in desk.groups(vine) if title == '换关和换人')
        self.assertNotIn('末关额外次数', desk.shown(vine, keys))
        vine.config['当前关为末关'] = True
        self.assertEqual(desk.shown(vine, keys).count('末关额外次数'), 1)

    def test_quick_and_full_fields_share_saved_config(self):
        from ok.util.config import Config
        from src.look import desk
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Config, 'config_folder', folder))
        path = Path(folder, 'CoffeeTask.json')
        path.write_text('{"领取次数": 3}', encoding='utf-8')
        executor = self.executor([])
        daily = executor.onetime_tasks[1]
        for task in executor.onetime_tasks:
            task.config = dict(task.default_config)
        coffee = next(t for t in executor.onetime_tasks if type(t).__name__ == 'CoffeeTask')
        coffee.load_config()
        *_, quick, full, owner = next(row for row in desk.after_items(daily) if row[0] == '咖啡工坊')
        self.assertIs(owner, coffee)
        line = desk.Field(owner, quick[0], 'line')
        card = desk.Field(coffee, full[0], 'card')
        self.addCleanup(line.deleteLater)
        self.addCleanup(card.deleteLater)
        self.assertEqual((line.control.value, card.control.value), (3, 3))
        line.control.turn(1)
        card.refresh()
        self.assertEqual(card.control.value, 4)
        card.control.turn(1)
        line.refresh()
        self.assertEqual(line.control.value, 5)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['领取次数'], 5)
