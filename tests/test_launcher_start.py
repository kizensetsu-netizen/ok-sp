"""#211 TapTap 或独立版启动器到游戏窗口的交接：用窗口、进程和 UI Automation 替身驱动真实的启动流程。

_start_game_device、src.game_start 和 src.launcher_check 都是真实代码，只替换 Win32、UIA、进程、签名子进程、
时钟与截图。不接触真实桌面，不启动任何程序。
"""
import contextlib
import gc
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from src import game_start
from src.config import GAME_CLASS, GAME_EXE
from src.daily_flow.failure import Kind, known_cause
from tests.test_startup_resize import FULL_HD, StartHarness, np

MAIN, GAME, TAPTAP, HELPER = 500, 42, 700, 800
QT = 'Qt693QWindowOwnDCIcon'
TITLE = '白银之城'
PLAY = '开始游戏'

API = SimpleNamespace(
    UIA_NamePropertyId='CurrentName', UIA_ControlTypePropertyId='CurrentControlType',
    UIA_ClassNamePropertyId='CurrentClassName', UIA_WindowIsModalPropertyId='modal',
    UIA_ButtonControlTypeId=50000, UIA_InvokePatternId='invoke', IUIAutomationInvokePattern='pattern',
    TreeScope_Descendants='descendants', TreeScope_Children='children', CUIAutomation8='c', IUIAutomation2='i')


class Element:
    """UIA 元素。on_read 在每次读取名称时触发，用来模拟匹配与调用之间的变化。"""

    def __init__(self, name='', kind=50033, cls='', *children, enabled=True, offscreen=False, modal=False,
                 pid=None, invokable=True):
        self.name, self.CurrentControlType, self.CurrentClassName = name, kind, cls
        self.children, self.parent = list(children), None
        self.CurrentIsEnabled, self.CurrentIsOffscreen, self.modal = enabled, offscreen, modal
        self.pid, self.invokable = pid, invokable
        self.CurrentBoundingRectangle = SimpleNamespace(left=100, top=100, right=300, bottom=150)
        self.invoked, self.on_invoke, self.on_read = 0, None, None
        for child in children:
            child.parent = self

    @property
    def CurrentName(self):
        if self.on_read:
            self.on_read()
        return self.name

    @property
    def CurrentProcessId(self):
        return self.pid or (self.parent.CurrentProcessId if self.parent else 0)

    def walk(self):
        for child in self.children:
            yield child
            yield from child.walk()

    def FindAll(self, scope, condition):
        rows = [e for e in (self.walk() if scope == 'descendants' else self.children) if condition(e)]
        return SimpleNamespace(Length=len(rows), GetElement=rows.__getitem__)

    def FindFirst(self, scope, condition):
        return next((e for e in self.walk() if condition(e)), None)

    def GetCurrentPattern(self, _pattern):
        return SimpleNamespace(QueryInterface=lambda _: SimpleNamespace(Invoke=self.invoke)) if self.invokable else None

    def invoke(self):
        self.invoked += 1
        if self.on_invoke:
            self.on_invoke()


def own_label(name=PLAY, **options):
    return Element(name, 50000, 'QPushButton', **options)


def child_label(name=PLAY, **options):
    return Element('', 50000, 'GameStatusButton', Element(name, 50020, 'QLabel'), **options)


class Automation:
    def __init__(self, world):
        self.world = world
        self.RawViewWalker = SimpleNamespace(GetParentElement=lambda e: e.parent)

    def ElementFromHandle(self, hwnd):
        return self.world.windows[hwnd].tree

    def CreatePropertyCondition(self, prop, value):
        return lambda e: getattr(e, prop) == value

    def CreateAndCondition(self, a, b):
        return lambda e: a(e) and b(e)

    def CreateOrCondition(self, a, b):
        return lambda e: a(e) or b(e)

    def CreateTrueCondition(self):
        return lambda e: True


class World:
    """启动器、TapTap 和其他程序的窗口与进程。"""

    def __init__(self, folder):
        self.folder, self.windows, self.processes = folder, {}, {}
        self.front, self.cover = HELPER, None
        self.unsigned, self.signature_checks = set(), []
        self.signature_error = None     # 核验没有完成：超时，或 PowerShell 自身出错时的退出码
        self.game_process = self.game_window = False

    def exe(self, relative):
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def add(self, hwnd, relative, tree=None, *, title=TITLE, cls=QT, pid=None, owner=0, front=False, **state):
        pid = pid or hwnd + 1000
        self.processes.setdefault(pid, SimpleNamespace(exe=self.exe(relative), started=5.0))
        if tree is not None:
            tree.pid = pid
        self.windows[hwnd] = SimpleNamespace(
            title=title, cls=cls, pid=pid, owner=owner, tree=tree, visible=True, iconic=False, enabled=True)
        self.windows[hwnd].__dict__.update(state)
        if front:
            self.front = hwnd
        return hwnd

    def process(self, pid):
        if pid not in self.processes or self.processes[pid].exe is None:
            raise sys.modules['psutil'].Error(pid)
        entry = self.processes[pid]
        return SimpleNamespace(exe=lambda: str(entry.exe), create_time=lambda: entry.started)

    def process_iter(self, _fields):
        rows = [SimpleNamespace(info={'name': Path(e.exe).name if e.exe else None}, exe=lambda e=e: str(e.exe))
                for e in self.processes.values()]
        if self.game_process:
            rows.append(SimpleNamespace(info={'name': GAME_EXE}, exe=lambda: 'x'))
        return rows

    def run_signature(self, _command, *, env, **_options):
        path = env['OKSP_LAUNCHER_TO_VERIFY']
        self.signature_checks.append(path)
        if isinstance(self.signature_error, Exception):
            raise self.signature_error
        if self.signature_error:
            return SimpleNamespace(returncode=self.signature_error)
        return SimpleNamespace(returncode=int(Path(path) in self.unsigned))


TAPTAP_EXE = 'TapTap/PC Games/754910/taptap/Launcher.exe'
NATIVE_EXE = 'SilverPalaceLauncherCN/Launcher.exe'
GLOBAL_EXE = 'SilverPalaceLauncherGlobal/Launcher.exe'


def versioned_launcher(entry):
    """模拟独立版启动器将窗口交给版本子目录中的进程。"""
    root = Path(entry).parent
    return f'{root.name}/1.2.8.0/{root.name}.exe'


class LauncherCase(StartHarness):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        # 按钮读不到时也不截取真实桌面。读图点击由 test_game_start 单独验证。
        self.enterContext(patch.object(game_start, '_capture_launcher_rect', return_value=None))
        self.start_world()

    def start_world(self, timeout=120.0, shortcut=True):
        """游戏未运行、TapTap 快捷方式存在。时间由 advance 推进，at() 安排之后的变化。"""
        self.build(FULL_HD, timeout=timeout)
        self.world = world = World(self.folder)
        self.com, self.pressed = [], False
        self.window.exists = False       # 截图须在游戏出现后由 OK 刷新才可用
        self.game_path = 'D:/TapTap/PC Games/754910/taptap/game/' + GAME_EXE
        self.desktop.path = self.game_path

        def refresh(_now):
            """DeviceManager.update_pc_device：找到窗口后连接并保存路径。"""
            if world.game_window:
                self.window.exists = True
                self.manager.config['pc_full_path'] = self.game_path
        self.manager.do_refresh = Mock(side_effect=refresh)

        desktop, windows = self.desktop, world.windows
        gui, process = sys.modules['win32gui'], sys.modules['win32process']
        error = sys.modules['pywintypes'].error

        def window(hwnd):
            if hwnd not in windows:
                raise error(hwnd)
            return windows[hwnd]

        def enum(callback, extra):
            for hwnd in list(windows):
                callback(hwnd, extra)
        gui.__dict__.update(
            EnumWindows=enum, IsWindow=lambda h: h in windows or (h == GAME and world.game_window),
            IsWindowVisible=lambda h: h == GAME and world.game_window or h in windows and windows[h].visible,
            IsIconic=lambda h: desktop.iconic if h == GAME else window(h).iconic,
            IsWindowEnabled=lambda h: window(h).enabled,
            GetAncestor=lambda h, flag: h, GetWindow=lambda h, flag: window(h).owner,
            GetClassName=lambda h: GAME_CLASS if h == GAME else window(h).cls,
            GetWindowText=lambda h: 'SilverPalace' if h == GAME else window(h).title,
            GetForegroundWindow=lambda: world.front,
            WindowFromPoint=lambda point: world.cover or world.front)
        process.GetWindowThreadProcessId = lambda h: (1, desktop.pid if h == GAME else window(h).pid)
        game_process = sys.modules['psutil'].Process
        sys.modules['psutil'].Process = lambda pid: game_process(pid) if pid == desktop.pid else world.process(pid)
        sys.modules['psutil'].process_iter = world.process_iter
        sys.modules['ok.util.win32_window'].find_all_visible_windows = lambda: (
            [(desktop.hwnd, 'SilverPalace', GAME_EXE, desktop.path)] if world.game_window else [])

        client = ModuleType('comtypes.client')
        client.GetModule = lambda path: API
        client.CreateObject = lambda *a, **k: Automation(world)
        comtypes = ModuleType('comtypes')
        comtypes.client, comtypes.COINIT_MULTITHREADED = client, 0
        comtypes.CoInitializeEx = lambda flag: self.com.append('init')
        comtypes.CoUninitialize = lambda: self.com.append('uninit')
        self.enterContext(patch.dict(sys.modules, {'comtypes': comtypes, 'comtypes.client': client}))
        self.enterContext(patch.object(subprocess, 'run', world.run_signature))

        if shortcut:
            (self.folder / '白银之城.url').write_text(
                '[InternetShortcut]\nURL=' + game_start.TAPTAP_URL, encoding='utf-8')
        qt = sys.modules['PySide6.QtCore']
        qt.QStandardPaths.writableLocation.return_value = str(self.folder)
        self.lock = qt.QLockFile.return_value
        self.opened = []
        self.on_open = None

        def startfile(path, **options):
            self.opened.append(path)
            if self.on_open:
                self.on_open()
        self.enterContext(patch.object(self.windows.os, 'startfile', startfile, create=True))
        self.f10.side_effect = lambda: self.pressed
        return world

    def show(self, button, exe=TAPTAP_EXE, *extra, front=True, hwnd=MAIN, **options):
        """打开启动器窗口。点击后 20 秒出现游戏进程，25 秒出现窗口。"""
        def clicked():
            self.clicked_at = self.desktop.now
            self.at(self.desktop.now + 20, lambda: setattr(self.world, 'game_process', True))
            self.at(self.desktop.now + 25, lambda: setattr(self.world, 'game_window', True))
        button.on_invoke = clicked
        self.button = button
        return self.world.add(hwnd, exe, Element('', 50032, 'MainWindow', button, *extra), front=front, **options)

    def assert_started(self, clicks=1):
        self.assertTrue(self.start(), self.error())
        self.assertEqual(self.button.invoked, clicks)
        self.assertEqual([target.hwnd for target in self.approved], [GAME])

    def assert_no_click(self, pattern, button=None):
        """整个等待期间都没有点击，结束时说明原因。"""
        self.assertFalse(self.start())
        self.assertEqual((button or self.button).invoked, 0)
        self.assertRegex(self.error(), pattern)
        self.assertEqual(self.approved, [])


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class RegisteredLauncherTest(LauncherCase):
    def setUp(self):
        super().setUp()
        self.entries = {}

        def open_key(hive, key, reserved, access):
            prefix = 'Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\'
            self.assertTrue(key.startswith(prefix))
            root = self.entries.get((hive, key[len(prefix):], access))
            if root is None:
                raise FileNotFoundError
            return contextlib.nullcontext({'InstallLocation': str(root)})

        registry = SimpleNamespace(HKEY_LOCAL_MACHINE='机器', HKEY_CURRENT_USER='用户',
                                   KEY_WOW64_64KEY=64, KEY_WOW64_32KEY=32, KEY_READ=1,
                                   OpenKey=Mock(side_effect=open_key), QueryValueEx=lambda key, name: (key[name], 1))
        self.enterContext(patch.dict(sys.modules, {'winreg': registry}))
        self.lookup = registry.OpenKey
        self.save_game('自选目录')

    def save_game(self, folder):
        path = self.world.exe(folder + '/Silver Palace/SilverPalace/Binaries/Win64/' + GAME_EXE)
        self.manager.config['pc_full_path'] = self.desktop.path = self.game_path = str(path)
        self.game_folder = path.parents[3]

    def register(self, entry, hive='机器', view=64):
        launcher = self.world.exe(entry)
        self.entries[hive, launcher.parent.name, view | 1] = launcher.parent
        return launcher

    def monitor(self, entry, folder, version='1.2.8.2416'):
        file = self.world.exe(Path(entry).parent / version / 'hesdk_monitor_meta.json')
        file.write_text(json.dumps({'scan_dir': (folder / 'SilverPalace/Saved/Crashes').as_posix()}), encoding='utf8')
        return file

    def test_only_registered_launcher_and_same_client_ignoring_case(self):
        launcher = self.register(NATIVE_EXE, '用户', 32)
        self.desktop.path = self.game_path.upper()
        self.on_open = lambda: self.show(own_label(), versioned_launcher(NATIVE_EXE))
        self.assert_started()
        self.assertEqual(self.opened, [str(launcher)])

    def test_cn_monitor_selects_one_install_across_registry_views(self):
        launcher = self.register(NATIVE_EXE)
        self.register(NATIVE_EXE, '机器', 32)
        self.register(GLOBAL_EXE)
        self.monitor(NATIVE_EXE, self.game_folder)
        self.on_open = lambda: self.show(own_label(), NATIVE_EXE)
        self.assert_started()
        self.assertEqual(self.opened, [str(launcher)])

    def test_other_launcher_window_cannot_take_over(self):
        self.register(NATIVE_EXE)
        button = own_label()
        self.on_open = lambda: self.show(button, '别处/Launcher.exe')
        self.assert_no_click('安装目录不符', button)

    def test_latest_monitor_selects_global_and_ignores_stale_cn_match(self):
        self.register(NATIVE_EXE)
        launcher = self.register(GLOBAL_EXE, '用户')
        old = self.monitor(NATIVE_EXE, self.game_folder, '1.2.9.0')
        os.utime(old, (1, 1))
        self.monitor(NATIVE_EXE, self.game_folder.with_name('Silver Palace 2'))
        self.monitor(GLOBAL_EXE, self.game_folder)
        self.on_open = lambda: self.show(own_label(), versioned_launcher(GLOBAL_EXE), title='白银之城Global')
        self.assert_started()
        self.assertEqual(self.opened, [str(launcher)])

    def test_two_entries_without_unique_match_stop_and_log_once(self):
        self.register(NATIVE_EXE)
        self.register(GLOBAL_EXE)
        with patch.object(self.windows, '_log') as log:
            self.assertFalse(self.start())
        self.assertIn('未找到可核验的官方启动入口', self.error())
        log.assert_called_once_with(self.error())
        self.assertEqual(self.opened, [])

    def test_unusable_or_conflicting_metadata_cannot_choose(self):
        self.register(NATIVE_EXE)
        self.register(GLOBAL_EXE)
        file = self.monitor(NATIVE_EXE, self.game_folder)
        valid = file.read_bytes()
        for data in (b'{', b'[]', b' ' * 65536 + valid, b'{"scan_dir": "other"}', valid):
            with self.subTest(size=len(data)):
                file.write_bytes(data)
                if data == valid:
                    self.monitor(GLOBAL_EXE, self.game_folder)
                with self.assertRaisesRegex(RuntimeError, '未找到可核验'):
                    game_start.request_start(self.folder, (), self.opened.append, game_path=self.game_path,
                                             open_launcher=self.opened.append)
        self.assertEqual(self.opened, [])

    def test_refuses_wrong_folder_missing_file_and_redirected_launcher(self):
        launcher = self.register(NATIVE_EXE)
        other = self.world.exe('别处/Launcher.exe')
        key = next(iter(self.entries))
        self.entries[key] = other.parent
        self.assertIsNone(game_start._registered_launcher(self.game_path))
        self.entries[key] = launcher.parent
        resolve = Path.resolve
        with patch.object(Path, 'resolve', lambda path, **kw: other if path == launcher else resolve(path, **kw)):
            self.assertIsNone(game_start._registered_launcher(self.game_path))
        launcher.unlink()
        self.assertIsNone(game_start._registered_launcher(self.game_path))

    def test_missing_or_nonstandard_client_skips_registry(self):
        self.register(NATIVE_EXE)
        Path(self.game_path).unlink()
        for path in (self.game_path, self.world.exe(GAME_EXE)):
            self.assertIsNone(game_start._registered_launcher(path))
        self.lookup.assert_not_called()

    def test_client_under_one_server_cannot_use_the_other(self):
        for entry, other in ((NATIVE_EXE, GLOBAL_EXE), (GLOBAL_EXE, NATIVE_EXE)):
            self.entries.clear()
            self.register(other)
            self.save_game(str(Path(entry).parent / '自选目录'))
            self.assertIsNone(game_start._registered_launcher(self.game_path))

    def test_refused_signature_opens_nothing(self):
        launcher = self.register(NATIVE_EXE)
        self.world.unsigned.add(launcher)
        self.assertFalse(self.start())
        self.assertIn('签名', self.error())
        self.assertEqual(self.world.signature_checks, [str(launcher)])
        self.assertEqual(self.opened, [])

    def test_another_local_client_cannot_take_over(self):
        launcher = self.register(NATIVE_EXE)
        self.desktop.path = str(self.world.exe('另一份/' + GAME_EXE))
        self.on_open = lambda: setattr(self.world, 'game_window', True)
        self.assertFalse(self.start())
        self.assertIn('安装目录不符', self.error())
        self.assertEqual(self.opened, [str(launcher)])
        self.assertEqual(self.approved, [])

    def test_taptap_layout_still_uses_shortcut(self):
        self.register(NATIVE_EXE)
        self.save_game('754910/taptap')
        self.on_open = lambda: self.show(own_label())
        self.assert_started()
        self.lookup.assert_not_called()
        self.assertEqual(self.opened, [game_start.TAPTAP_URL])

    def test_standard_install_never_queries_registry(self):
        self.save_game('SilverPalaceLauncherCN')
        launcher = self.world.exe(NATIVE_EXE)
        self.on_open = lambda: self.show(own_label(), NATIVE_EXE)
        self.assert_started()
        self.lookup.assert_not_called()
        self.assertEqual(self.opened, [str(launcher)])

    def test_log_omits_user_path_in_start_error(self):
        launcher = self.register(NATIVE_EXE)
        self.on_open = Mock(side_effect=PermissionError(r'无法打开 C:\Users\玩家甲\Launcher.exe'))
        with patch.object(self.windows, '_log') as log:
            self.assertFalse(self.start())
        self.assert_stopped('Windows 未接受启动器请求，请从官方入口打开游戏后重试')
        self.assertEqual(known_cause(self.error()).kind, Kind.NOT_SUBMITTED)
        self.assertEqual(self.opened, [str(launcher)])
        self.assertNotIn('玩家甲', self.error())
        log.assert_called_once_with('无法打开 〈本地路径〉')


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class HandoverTest(LauncherCase):
    """卡面第一条：从各种起点走到游戏窗口，不重复拉起。"""

    def test_ocr_timeout_explains_how_to_retry_before_launch(self):
        self.ctrl.ocr_loading = lambda: True
        self.assertFalse(self.start())
        self.assert_stopped('等待文字识别超时.*重启助手')
        self.assertEqual(known_cause(self.error()).kind, Kind.TIMEOUT)
        self.assertEqual(self.opened, [])

    def test_taptap_protocol_unavailable_gives_manual_start_step(self):
        self.on_open = Mock(side_effect=OSError('没有关联的应用'))
        self.assertFalse(self.start())
        self.assert_stopped('TapTap 未接受启动请求，请从官方入口打开游戏后重试')
        self.assertEqual(known_cause(self.error()).kind, Kind.NOT_SUBMITTED)
        self.assertEqual(self.opened, [game_start.TAPTAP_URL])
        self.lock.unlock.assert_called_once_with()

    def test_minimized_game_explains_how_to_reconnect(self):
        self.world.game_process = self.world.game_window = self.desktop.iconic = True
        self.assertFalse(self.start())
        self.assert_stopped('最小化。\n请还原游戏窗口')
        self.assertEqual(known_cause(self.error()).kind, Kind.TIMEOUT)
        self.assertEqual(self.opened, [])

    def test_global_custom_button_needs_unique_enabled_uia_status(self):
        for button in (Element(PLAY, 50020, 'QLabel'),
                       Element('', 50025, 'GameStatusButton', Element(PLAY), enabled=False),
                       Element('', 50025, 'GameStatusButton', Element(PLAY), Element(PLAY))):
            with self.subTest(button=button):
                self.show(button, GLOBAL_EXE, title='白银之城Global')
                play = game_start.LauncherPlay()
                with patch('src.child_session_agent._click_launcher_button') as click:
                    play.poll(lambda: False)
                    click.assert_not_called()
                self.assertIn(play.state, ('disabled', 'no_button'))

    def test_refuses_simultaneous_cn_and_global_launchers(self):
        self.show(own_label(), GLOBAL_EXE, title='白银之城Global')
        self.world.add(501, NATIVE_EXE)
        play = game_start.LauncherPlay()
        self.assertIsNone(play.find())
        self.assertEqual(play.state, 'several')

    def test_saved_taptap_client_rejects_global_launcher(self):
        self.manager.config['pc_full_path'] = self.game_path
        self.show(own_label(), GLOBAL_EXE, title='白银之城Global')
        self.assert_no_click('安装目录不符')
        self.assertEqual(self.opened, [])

    def test_other_client_during_global_cold_start_does_not_bind(self):
        self.world.exe(GLOBAL_EXE)
        self.manager.config['pc_full_path'] = str(self.world.exe(
            'SilverPalaceLauncherGlobal/Silver Palace/SilverPalace/Binaries/Win64/' + GAME_EXE))
        self.on_open = lambda: setattr(self.world, 'game_window', True)
        self.assertFalse(self.start())
        self.assertIn('安装目录不符', self.error())
        self.assertEqual(self.approved, [])

    def test_no_saved_path_taptap_opens_the_launcher_late(self):
        for make in (own_label, child_label):
            with self.subTest(make.__name__):
                self.start_world()
                self.on_open = lambda: self.at(self.desktop.now + 12, lambda: self.show(make()))
                self.assert_started()
                self.assertEqual(self.opened, [game_start.TAPTAP_URL])
                self.assertEqual(self.manager.config['pc_full_path'], self.game_path)  # 由 OK 刷新保存

    def test_saved_taptap_path(self):
        saved = self.world.exe('TapTap/PC Games/754910/taptap/game/' + GAME_EXE)
        self.manager.config['pc_full_path'] = str(saved)
        self.on_open = lambda: self.at(self.desktop.now + 3, lambda: self.show(child_label()))
        self.assert_started()
        self.assertEqual(self.opened, [game_start.TAPTAP_URL])

    def test_open_launcher_is_used_without_launching_anything(self):
        for exe in (TAPTAP_EXE, NATIVE_EXE, 'Elsewhere/Launcher.exe', versioned_launcher(NATIVE_EXE)):
            with self.subTest(exe):
                self.start_world(shortcut=False)
                self.show(child_label(), exe)
                self.assert_started()
                self.assertEqual(self.opened, [])

    def test_standalone_path_opens_its_signed_launcher_once(self):
        for entry, exe, title, make in (
                (NATIVE_EXE, NATIVE_EXE, TITLE, own_label),
                (NATIVE_EXE, NATIVE_EXE, TITLE, child_label),
                (GLOBAL_EXE, GLOBAL_EXE, '白银之城Global', child_label),
                (GLOBAL_EXE, versioned_launcher(GLOBAL_EXE), '白银之城Global', child_label)):
            with self.subTest(exe=exe, label=make.__name__):
                self.start_world()
                launcher = self.world.exe(entry)
                self.game_path = str(self.world.exe(
                    f'{Path(entry).parent.name}/Silver Palace/SilverPalace/Binaries/Win64/' + GAME_EXE))
                self.manager.config['pc_full_path'] = self.desktop.path = self.game_path
                self.on_open = lambda: self.at(self.desktop.now + 4, lambda: self.show(make(), exe, title=title))
                self.assert_started()
                self.assertEqual(self.opened, [str(launcher)])

    def test_running_game_connects_directly(self):
        self.world.game_process = self.world.game_window = True
        self.show(own_label())
        self.assert_started(clicks=0)
        self.assertEqual((self.opened, self.world.signature_checks), ([], []))
        self.lock.tryLock.assert_not_called()

    def test_game_process_without_window_is_waited_for(self):
        self.world.game_process = True
        self.show(own_label())
        self.at(40, lambda: setattr(self.world, 'game_window', True))
        self.assert_started(clicks=0)
        self.assertEqual((self.opened, self.world.signature_checks), ([], []))
        self.assertTrue(any('游戏进程已启动' in text for text in self.notices()))

    def test_blocked_launcher_is_not_opened_a_second_time(self):
        """启动器已打开但暂不能操作，且进程名不足以判断时，也不再拉起。"""
        for name in ('popup', 'unreadable'):
            with self.subTest(name):
                self.start_world(timeout=20)
                self.show(own_label(), 'Elsewhere/Launcher.exe')
                if name == 'popup':
                    self.world.add(501, 'Elsewhere/Launcher.exe', pid=MAIN + 1000, title='登录')
                else:
                    self.world.processes[MAIN + 1000].exe = None
                self.assertFalse(self.start())
                self.assertEqual((self.opened, self.button.invoked), ([], 0))

    def test_game_process_alone_is_reported_at_the_end(self):
        self.world.game_process = True
        self.assertFalse(self.start())
        self.assertRegex(self.error(), '超时.*游戏进程已启动')
        self.assertIn('连接自检', self.error())
        self.assertEqual(known_cause(self.error()).kind, Kind.TIMEOUT)

    def test_late_button_is_checked_again(self):
        button = child_label('设备校验中')
        self.show(button)
        self.at(30, lambda: setattr(button.children[0], 'name', PLAY))
        self.assert_started()
        self.assertGreaterEqual(self.clicked_at, 30)

    def test_wrapped_button_counts_once(self):
        inner = own_label()
        self.show(inner)
        root = self.world.windows[MAIN].tree
        wrapper = Element('', 50026, 'GameStatusButton', inner)
        root.children[:] = [wrapper]
        wrapper.parent = root
        self.assert_started()

    def test_second_start_does_not_reopen_or_click_again_soon(self):
        self.show(own_label())
        self.button.on_invoke = None
        self.cancel_at(5)
        self.assertFalse(self.start())
        self.assertEqual(self.button.invoked, 1)
        self.cancelled = False
        self.cancel_at(15)
        self.assertFalse(self.start())
        self.assertEqual((self.button.invoked, self.opened), (1, []))

    def test_second_start_right_after_opening_does_not_open_again(self):
        self.cancel_at(5)
        self.assertFalse(self.start())
        self.cancelled = False
        self.cancel_at(15)
        self.assertFalse(self.start())
        self.assertEqual(self.opened, [game_start.TAPTAP_URL])

    def cancel_at(self, when):
        self.at(when, lambda: setattr(self, 'cancelled', True))

    def test_other_helper_holding_the_lock_stops_this_one(self):
        self.show(own_label())
        self.lock.tryLock.return_value = False
        self.assert_no_click('另一个助手')
        self.assertEqual(self.opened, [])
        self.lock.unlock.assert_not_called()

    def test_handover_needs_two_fresh_frames(self):
        self.show(own_label())
        self.assert_started()
        self.assertEqual([event[0] for event in self.desktop.events], ['frame', 'frame', 'approve'])

    def test_repeated_or_missing_frames_never_hand_over(self):
        for frame in (np.zeros((1080, 1920, 3), np.uint8), None):
            with self.subTest(frame=type(frame).__name__):
                self.start_world()
                self.show(own_label())
                self.desktop.frame = lambda: frame
                self.assertFalse(self.start())
                self.assertEqual((self.approved, self.button.invoked), ([], 1))


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class RefusalTest(LauncherCase):
    """身份、前台、遮挡、弹窗和按钮状态有任何一项不符都不点击，并说明原因。"""

    def test_other_labels_are_never_clicked(self):
        for text in ('登录', '更新', '修复', '下载中 35%', '游戏运行中', '开始游戏…', '验证码'):
            for make in (own_label, child_label):
                with self.subTest(text, make=make.__name__):
                    self.start_world(timeout=20)
                    self.show(make(text))
                    self.assert_no_click(f'当前显示「{text}」' if make is child_label else '没有读到唯一')

    def test_conflicting_labels_are_not_ready(self):
        self.start_world(timeout=20)
        button = child_label('更新中')
        button.name = PLAY
        self.show(button)
        self.assert_no_click('当前显示「更新中」')

    def test_label_beside_a_named_button_blocks_it(self):
        self.start_world(timeout=20)
        self.show(own_label(), TAPTAP_EXE, child_label('更新中'))
        self.assert_no_click('当前显示「更新中」')

    def test_button_state(self):
        cases = {
            '暂时不可用': dict(enabled=False), '被遮挡': dict(offscreen=True),
            '不支持自动点击': dict(invokable=False), '没有读到唯一': dict(pid=9),
        }
        for pattern, options in cases.items():
            for make in (own_label, child_label):
                with self.subTest(pattern, make=make.__name__):
                    self.start_world(timeout=20)
                    self.show(make(**options))
                    self.assert_no_click(pattern)

    def test_offscreen_button_suggests_moving_the_launcher(self):
        self.show(own_label(offscreen=True))
        self.assert_no_click('移回屏幕内')
        self.assertEqual(known_cause(self.error()).kind, Kind.TIMEOUT)

    def test_window_element_of_another_process(self):
        self.start_world(timeout=20)
        self.show(own_label(pid=MAIN + 1000))
        self.world.windows[MAIN].tree.pid = 9
        self.assert_no_click('暂时读不到')

    def test_not_a_button_two_buttons_or_modal(self):
        cases = {
            'text only': (Element(PLAY, 50020, 'QLabel'), (), '没有读到唯一'),
            'custom': (Element('', 50025, 'GameStatusButton', Element(PLAY, 50020)), (), '没有读到唯一'),
            'two': (own_label(), (child_label(),), '没有读到唯一'),
            'no text': (child_label(''), (), '没有读到唯一'),
            'modal': (own_label(), (Element('登录', 50032, 'Login', modal=True),), '有弹窗'),
        }
        for name, (button, extra, pattern) in cases.items():
            with self.subTest(name):
                self.start_world(timeout=20)
                self.show(button, TAPTAP_EXE, *extra)
                self.assert_no_click(pattern)
                self.assertEqual([e.invoked for e in extra], [0] * len(extra))

    def test_window_state(self):
        def cover():
            self.world.cover = TAPTAP
        cases = {
            '不在前台': lambda: setattr(self.world, 'front', TAPTAP),
            '最小化': lambda: setattr(self.world.windows[MAIN], 'iconic', True),
            '有弹窗': lambda: setattr(self.world.windows[MAIN], 'enabled', False),
            '被遮挡': cover,
        }
        for pattern, change in cases.items():
            with self.subTest(pattern):
                self.start_world(timeout=20)
                self.world.add(TAPTAP, 'TapTap/TapTap.exe', title='TapTap', cls='Chrome_WidgetWin_1')
                self.show(own_label())
                change()
                self.assert_no_click(pattern)

    def test_untrusted_or_unrelated_windows(self):
        cases = {
            '签名': dict(unsigned=True), '没有发现': dict(exe='Other/Notepad.exe'),
            '没有发现.*启动器': dict(cls='Chrome_WidgetWin_1'), '没有发现白银之城': dict(cls='Qt693QWindowPopupSaveBits'),
            '没有发现白银之城官方': dict(visible=False), '无法核对来源': dict(unreadable=True),
        }
        for pattern, options in cases.items():
            with self.subTest(options):
                self.start_world(timeout=20)
                unsigned, unreadable = options.pop('unsigned', 0), options.pop('unreadable', 0)
                self.show(own_label(), options.pop('exe', TAPTAP_EXE), **options)
                entry = self.world.processes[MAIN + 1000]
                if unsigned:
                    self.world.unsigned.add(entry.exe)
                if unreadable:
                    entry.exe = None
                self.assert_no_click(pattern)

    def test_failed_signature_is_checked_once(self):
        self.show(own_label())
        self.world.unsigned.add(self.world.processes[MAIN + 1000].exe)
        self.assert_no_click('签名')
        self.assertEqual(len(self.world.signature_checks), 1)

    UNFINISHED = (subprocess.TimeoutExpired('powershell', 8), OSError('no shell'), 2)

    def test_unfinished_signature_check_is_retried_later(self):
        for error in self.UNFINISHED:
            with self.subTest(repr(error)):
                self.start_world(shortcut=False)
                self.show(own_label(), 'Elsewhere/Launcher.exe')
                self.world.signature_error = error
                self.at(25, lambda: setattr(self.world, 'signature_error', None))
                self.assert_started()
                self.assertGreaterEqual(self.clicked_at, 25)
                self.assertEqual(self.opened, [])

    def test_unfinished_signature_checks_are_bounded_and_never_click(self):
        for error in self.UNFINISHED:
            with self.subTest(repr(error)):
                self.start_world()
                self.show(own_label())
                self.world.signature_error = error
                times = []
                check = self.world.signature_checks
                self.world.signature_checks = SimpleNamespace(
                    append=lambda path: (check.append(path), times.append(self.desktop.now)))
                self.assert_no_click('没能完成启动器的签名核验')
                self.assertNotIn('未通过', self.error())
                self.assertEqual(len(times), 4)
                self.assertTrue(all(b - a >= 10 for a, b in zip(times, times[1:])), times)

    def test_unchecked_second_launcher_blocks_the_verified_one(self):
        self.start_world(timeout=20)
        self.show(own_label())
        self.world.add(501, NATIVE_EXE)
        run = self.world.run_signature

        def partly(command, *, env, **options):
            if 'SilverPalaceLauncherCN' in env['OKSP_LAUNCHER_TO_VERIFY']:
                raise subprocess.TimeoutExpired(command, 8)
            return run(command, env=env, **options)
        with patch.object(subprocess, 'run', partly):
            self.assert_no_click('没能完成')

    def test_unfinished_check_of_the_saved_launcher_opens_nothing(self):
        self.world.exe(NATIVE_EXE)
        saved = self.world.exe('SilverPalaceLauncherCN/Silver Palace/SilverPalace/Binaries/Win64/' + GAME_EXE)
        self.manager.config['pc_full_path'] = str(saved)
        self.world.signature_error = 2
        self.assertFalse(self.start())
        self.assertRegex(self.error(), '没能完成.*签名核验')
        self.assertEqual(self.opened, [])

    def test_another_game_of_the_same_publisher_is_never_clicked(self):
        """签名和进程文件名都相同，只有标题不同。"""
        for exe in ('Other/Launcher.exe', 'Other/SilverPalaceLauncherCN.exe'):
            with self.subTest(exe):
                self.start_world(timeout=20)
                self.show(own_label(), exe, title='别的游戏')
                self.assert_no_click('没有发现')

    def test_another_game_does_not_stop_ours(self):
        for already_open in (True, False):
            with self.subTest(already_open=already_open):
                self.start_world()
                other = own_label()
                self.world.add(501, 'Other/Launcher.exe', Element('', 50032, '', other), title='别的游戏', front=True)
                if already_open:
                    self.show(own_label())
                else:
                    self.on_open = lambda: self.at(self.desktop.now + 5, lambda: self.show(own_label()))
                self.assert_started()
                self.assertEqual(other.invoked, 0)
                self.assertEqual(len(self.opened), 0 if already_open else 1)

    def test_title_may_have_spaces_or_a_suffix(self):
        for title in ('白银之城  ', ' 白银之城 启动器'):
            with self.subTest(title):
                self.start_world()
                self.show(own_label(), title=title)
                self.assert_started()

    def test_replaced_file_is_verified_again(self):
        """同一路径换成未签名的文件后，不沿用原来的核验结果。"""
        self.start_world(timeout=30)
        self.show(child_label('更新中'))
        exe = self.world.processes[MAIN + 1000].exe

        def replace():
            exe.write_bytes(b'other')
            self.world.unsigned.add(exe)
            self.button.children[0].name = PLAY
        self.at(10, replace)
        self.assert_no_click('签名')

    def test_several_launchers_or_extra_windows(self):
        cases = {
            '多个官方启动器': dict(pid=None),
            '有弹窗': dict(pid=MAIN + 1000, title='登录'),
            '有弹窗.*没有操作': dict(pid=MAIN + 1000, title='更新', owner=MAIN),
        }
        for pattern, options in cases.items():
            with self.subTest(pattern):
                self.start_world(timeout=20)
                self.show(own_label())
                other = own_label()
                self.world.add(501, NATIVE_EXE, Element('', 50032, '', other), **options)
                self.assert_no_click(pattern)
                self.assertEqual((other.invoked, self.opened), (0, []))

    def test_owned_popup_alone_is_not_a_main_window(self):
        self.start_world(timeout=20)
        self.show(own_label(), owner=TAPTAP)
        self.assert_no_click('有弹窗')

    def test_helper_windows_do_not_block(self):
        self.show(own_label())
        self.world.add(501, TAPTAP_EXE, pid=MAIN + 1000, title='')
        self.world.add(502, TAPTAP_EXE, pid=MAIN + 1000, visible=False)
        self.world.add(503, 'Other/Launcher.exe', title='别的游戏')
        self.world.unsigned.add(self.folder / 'Other/Launcher.exe')
        self.assert_started()


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class LastMomentTest(LauncherCase):
    """匹配之后、调用之前发生的变化。change 在第 n 次读取按钮文字时执行，覆盖每一个读取时刻。"""

    def interleave(self, change, pattern=None):
        clicks = []
        for moment in range(1, 5):
            self.start_world(timeout=20)
            self.show(own_label())
            reads = []

            def on_read():
                reads.append(1)
                if len(reads) == moment:
                    change()
            self.button.on_read = on_read
            self.assertFalse(self.start())
            self.assertGreaterEqual(len(reads), moment)
            clicks.append(self.button.invoked)
            self.assertEqual(self.approved, [])
            if pattern:
                self.assertRegex(self.error(), pattern)
        self.assertEqual(clicks, [0] * 4)

    def test_f10(self):
        self.interleave(lambda: setattr(self, 'pressed', True))

    def test_short_f10_tap(self):
        def tap():
            watch = self.listener.call_args.kwargs['win32_event_filter']
            for message in (0x100, 0x101):
                watch(message, SimpleNamespace(vkCode=0x79))
        self.interleave(tap)

    def test_cancel(self):
        self.interleave(lambda: setattr(self, 'cancelled', True))

    def test_focus_loss(self):
        self.interleave(lambda: setattr(self.world, 'front', HELPER), '不在前台|被遮挡')

    def test_launcher_closing(self):
        self.interleave(self.close, '没有发现|暂时读不到')

    def close(self):
        self.world.windows.clear()
        self.world.processes.clear()

    def test_window_handed_to_another_process(self):
        def swap():
            other = self.world.exe('Other/Launcher.exe')
            self.world.unsigned.add(other)
            self.world.processes[MAIN + 1000] = SimpleNamespace(exe=other, started=9.0)
        self.interleave(swap, '签名')

    def test_label_changes(self):
        self.interleave(lambda: setattr(self.button, 'name', '更新'), '没有读到唯一|当前显示')

    def test_covered(self):
        self.interleave(lambda: setattr(self.world, 'cover', TAPTAP), '被遮挡')

    def test_modal_opens(self):
        self.interleave(lambda: self.world.windows[MAIN].tree.children.append(Element(modal=True)), '有弹窗')

    def test_popup_window_opens(self):
        self.interleave(lambda: self.world.add(501, TAPTAP_EXE, pid=MAIN + 1000, title='登录'), '有弹窗')

    def test_second_launcher_opens(self):
        self.interleave(lambda: self.world.add(501, NATIVE_EXE), '多个')

    def test_game_starts_by_itself(self):
        self.interleave(lambda: setattr(self.world, 'game_process', True), '游戏进程已启动')

    def test_checks_after_the_last_read(self):
        """最后一次命中测试之后才发生的变化，由调用前最后的检查挡住。"""
        changes = {
            'f10': lambda: setattr(self, 'pressed', True),
            'cancel': lambda: setattr(self, 'cancelled', True),
            'focus': lambda: setattr(self.world, 'front', HELPER),
            'game': lambda: setattr(self.world, 'game_process', True),
        }
        real = game_start._exposed
        for name, change in changes.items():
            with self.subTest(name):
                self.start_world(timeout=20)
                self.show(own_label())
                calls = []

                def exposed(*args):
                    result = real(*args)
                    calls.append(1)
                    if len(calls) == 2:
                        change()
                    return result
                with patch.object(game_start, '_exposed', exposed):
                    self.assertFalse(self.start())
                self.assertGreaterEqual(len(calls), 2)
                self.assertEqual(self.button.invoked, 0)

    def test_f10_right_after_opening_taptap(self):
        self.on_open = lambda: (self.show(own_label()), setattr(self, 'pressed', True))
        self.assertFalse(self.start())
        self.assertEqual((self.button.invoked, len(self.opened)), (0, 1))
        self.ctrl.cancel_start.assert_called()

    def test_f10_during_the_first_signature_check_opens_nothing(self):
        self.show(own_label())
        self.world.unsigned.add(self.world.processes[MAIN + 1000].exe)
        self.world.processes[MAIN + 1000].exe = self.world.exe('Elsewhere/Launcher.exe')
        self.world.unsigned.add(self.world.processes[MAIN + 1000].exe)
        run = self.world.run_signature

        def press(command, **options):
            self.pressed = True
            return run(command, **options)
        with patch.object(subprocess, 'run', press):
            self.assertFalse(self.start())
        self.assertEqual(self.opened, [])

    def test_f10_during_a_later_signature_check_reads_nothing(self):
        run = self.world.run_signature

        def press(command, **options):
            self.pressed = True
            return run(command, **options)
        self.on_open = lambda: self.at(self.desktop.now + 5, lambda: self.show(own_label()))
        with patch.object(subprocess, 'run', press):
            self.assertFalse(self.start())
        self.assertEqual((len(self.world.signature_checks), self.com, self.button.invoked), (1, [], 0))

    def test_closing_launcher_during_a_read_recovers(self):
        """读取时出错不会让本次启动放弃，启动器重新出现后继续。"""
        self.show(own_label())
        first = self.button

        def fail():
            raise OSError('element not available')
        first.on_read = fail
        self.at(10, lambda: (self.close(), self.show(own_label(), hwnd=510)))
        self.assert_started()
        self.assertEqual(first.invoked, 0)


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class OutcomeTest(LauncherCase):
    """总时限、一次调用和各阶段的说明。"""

    def test_unclear_result_is_never_retried(self):
        self.show(own_label())

        def fail():
            raise OSError('no response')
        self.button.on_invoke = fail
        self.assertFalse(self.start())
        self.assertEqual(self.button.invoked, 1)
        self.assertRegex(self.error(), '超时.*无法确认结果')
        self.assertEqual(sum('无法确认' in text for text in self.notices()), 1)

    def test_process_query_failing_after_the_click_keeps_waiting(self):
        self.show(own_label())
        listing = sys.modules['psutil'].process_iter

        def broken(_fields):
            if self.button.invoked and self.desktop.now < 10:
                raise sys.modules['psutil'].Error('busy')
            return listing(_fields)
        sys.modules['psutil'].process_iter = broken
        self.assert_started()
        self.assertFalse(any('无法确认' in text for text in self.notices()))

    def test_attempt_is_recorded_before_the_call(self):
        self.show(own_label())
        seen = []
        real = game_start.LauncherPlay.poll

        def poll(play, stop):
            self.button.on_invoke = lambda: seen.append(play.attempted)
            return real(play, stop)
        with patch.object(game_start.LauncherPlay, 'poll', poll):
            self.assertFalse(self.start())
        self.assertEqual(seen, [True])

    def test_clicked_but_no_window_is_bounded(self):
        self.show(own_label())
        self.button.on_invoke = None
        self.assertFalse(self.start())
        self.assertEqual(self.button.invoked, 1)
        self.assertRegex(self.error(), '超时.*已点击「开始游戏」，但没有出现游戏窗口')
        self.assertLess(self.desktop.now, 121)

    def test_game_closing_after_the_click_is_reported(self):
        self.show(own_label())

        def crash():
            self.at(10, lambda: setattr(self.world, 'game_process', True))
            self.at(20, lambda: setattr(self.world, 'game_process', False))
        self.button.on_invoke = crash
        self.assertFalse(self.start())
        self.assertEqual(self.button.invoked, 1)
        self.assertRegex(self.error(), '超时.*游戏启动后又关闭了')
        self.assertEqual(sum('又关闭了' in text for text in self.notices()), 1)

    def test_game_window_closing_is_reported(self):
        self.show(own_label())
        self.button.on_invoke = lambda: (
            self.at(10, lambda: setattr(self.world, 'game_window', True)),
            self.at(12, lambda: setattr(self.world, 'game_window', False)))
        self.assertFalse(self.start())
        self.assertEqual((self.button.invoked, self.approved), (1, []))
        self.assertRegex(self.error(), '超时.*游戏窗口出现后又消失')

    def test_late_click_still_gets_time_for_the_game(self):
        button = child_label('设备校验中')
        self.show(button)
        self.at(115, lambda: setattr(button.children[0], 'name', PLAY))
        self.assert_started()

    def test_late_click_extends_the_wait_only_once(self):
        button = child_label('设备校验中')
        self.show(button)
        button.on_invoke = None
        self.at(115, lambda: setattr(button.children[0], 'name', PLAY))
        self.assertFalse(self.start())
        self.assertEqual(button.invoked, 1)
        self.assertLess(self.desktop.now, 180)

    def test_missing_launcher_is_explained_while_waiting_and_at_the_end(self):
        self.assertFalse(self.start())
        hints = [text for text in self.notices() if '没有发现' in text]
        self.assertEqual(len(hints), 1)
        self.assertRegex(self.error(), '超时.*没有发现白银之城官方启动器')
        self.assertLess(self.desktop.now, 121)

    def test_current_label_is_shown_once_after_a_few_seconds(self):
        button = child_label('下载中 1%')
        self.show(button)
        progress = iter(range(2, 1000))
        button.children[0].on_read = lambda: setattr(button.children[0], 'name', f'下载中 {next(progress)}%')
        shown_at = []
        notify = self.communicate.notification.emit
        notify.side_effect = lambda text, *a: '下载中' in text and shown_at.append(self.desktop.now)
        self.assertFalse(self.start())
        self.assertEqual(len(shown_at), 1)
        self.assertTrue(5 <= shown_at[0] < 8, shown_at)

    def test_short_states_are_not_announced(self):
        button = child_label('设备校验中')
        self.show(button)
        self.at(3, lambda: setattr(button.children[0], 'name', PLAY))
        self.assert_started()
        self.assertFalse(any('设备校验中' in text for text in self.notices()))


class ReleaseOrderTest(unittest.TestCase):
    """读取失败时，UIA 对象须在 CoUninitialize 之前释放。"""

    def run_uia(self, inspect, init_error=None):
        log = []

        class Pointer:
            def __del__(self):
                log.append('release')

        def init(_flag):
            log.append('init')
            if init_error:
                raise init_error
        client = ModuleType('comtypes.client')
        client.GetModule = lambda path: API
        client.CreateObject = lambda *a, **k: Pointer()
        comtypes = ModuleType('comtypes')
        comtypes.client, comtypes.COINIT_MULTITHREADED = client, 0
        comtypes.CoInitializeEx = init
        comtypes.CoUninitialize = lambda: log.append('uninit')

        def body(automation, api):
            element = Pointer()
            return inspect(element)
        failure = None
        with patch.dict(sys.modules, {'comtypes': comtypes, 'comtypes.client': client}):
            try:
                game_start._run_uia(body)
            except Exception as exc:
                failure = exc
                log.append('raised')
        gc.collect()
        return log, failure

    def test_released_before_uninitialize(self):
        log, failure = self.run_uia(lambda element: None)
        self.assertEqual((log, failure), (['init', 'release', 'release', 'uninit'], None))

        def fail(element):
            raise OSError('D:/secret')
        log, failure = self.run_uia(fail)
        self.assertEqual(log, ['init', 'release', 'release', 'uninit', 'raised'])
        self.assertEqual((type(failure).__name__, str(failure)), ('UiaError', 'OSError'))
        self.assertIsNone(failure.__context__)

    def test_existing_apartment_is_left_alone(self):
        error = OSError('changed mode')
        error.winerror = -2147417850
        log, failure = self.run_uia(lambda element: None, error)
        self.assertEqual((log, failure), (['init', 'release', 'release'], None))


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class DiagnosticTest(LauncherCase):
    def report(self):
        from src import launcher_check
        output = io.StringIO()
        with contextlib.redirect_stdout(output), \
             patch.object(launcher_check, 'os', SimpleNamespace(name='test')):
            launcher_check.main(wait=lambda seconds: None)
        text = output.getvalue()
        self.assertNotIn(str(self.folder), text)
        self.assertNotIn('TapTap/', text)
        self.assertEqual(self.opened, [])
        return text

    def test_reports_both_structures_without_clicking(self):
        for make, own, child in ((own_label, '是', '否'), (child_label, '否', '是')):
            with self.subTest(make.__name__):
                self.start_world()
                self.show(make(), TAPTAP_EXE, title='白银之城 - 某玩家')
                text = self.report()
                self.assertIn('助手会使用这个窗口：是', text)
                self.assertIn('签名：通过；进程文件名：Launcher.exe；窗口类：相符', text)
                self.assertIn('前台：是；独立主窗口：是', text)
                self.assertIn('按钮(50000)', text)
                self.assertIn(f'自身名称是「开始游戏」：{own}；子元素文字是「开始游戏」：{child}', text)
                self.assertIn('可用：是；支持调用：是；完整可见且未被遮挡：是', text)
                self.assertNotIn('某玩家', text)
                self.assertEqual(self.button.invoked, 0)

    def test_unreadable_interface_lists_control_types_only(self):
        self.show(Element('玩家昵称', 50025, 'QQuickItem'))
        text = self.report()
        self.assertIn('没有与「开始游戏」有关的控件', text)
        self.assertIn('自定义(50025)，类名 QQuickItem × 1', text)
        self.assertNotIn('玩家昵称', text)

    def test_untrusted_window_is_not_inspected(self):
        self.show(own_label(), front=False)
        self.world.unsigned.add(self.world.processes[MAIN + 1000].exe)
        text = self.report()
        self.assertIn('签名：未通过', text)
        self.assertIn('前台：否', text)
        self.assertNotIn('UI Automation', text)

    def test_another_game_is_marked_as_not_ours(self):
        self.show(own_label(), 'Other/Launcher.exe', title='别的游戏')
        text = self.report()
        self.assertIn('助手会使用这个窗口：否', text)
        self.assertIn('标题：其他', text)
        self.assertNotIn('别的游戏', text)

    def test_unfinished_signature_check_is_shown(self):
        self.show(own_label())
        self.world.signature_error = 2
        text = self.report()
        self.assertIn('签名：未完成核验', text)
        self.assertNotIn('UI Automation', text)

    def test_read_error_and_no_window(self):
        self.show(own_label())

        def fail():
            raise OSError(str(self.folder))
        self.button.on_read = fail
        self.assertIn('读取失败：OSError', self.report())
        self.start_world()
        self.assertIn('没有找到启动器窗口', self.report())


HAS_OK = all(importlib.util.find_spec(name) for name in ('ok', 'PySide6'))


@unittest.skipUnless(HAS_OK, '需要 ok-script 与 PySide6')
class SavedPathContractTest(unittest.TestCase):
    def test_ok_refresh_saves_the_path_of_the_found_window(self):
        """首次使用后路径由 OK 的 DeviceManager 保存，项目不另写设置。"""
        from ok.device import DeviceManager as module
        manager = object.__new__(module.DeviceManager)
        manager.__dict__.update(
            config={'pc_full_path': '', 'selected_hwnd': 0}, device_dict={},
            windows_capture_config={'exe': [GAME_EXE], 'title': 'SilverPalace', 'hwnd_class': GAME_CLASS})
        path = 'D:/Game/' + GAME_EXE
        with patch.object(module, 'find_hwnd', create=True,
                          return_value=('SilverPalace', GAME, path, 0, 0, 1920, 1080, [])), \
             patch.object(module.DeviceManager, '_report_child_session_window', create=True), \
             patch.object(module.DeviceManager, '_replace_pc_devices', create=True):
            manager.update_pc_device()
        self.assertEqual(manager.config['pc_full_path'], path)


if __name__ == '__main__':
    unittest.main()
