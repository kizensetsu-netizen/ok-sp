"""将窗口元数据查询限制在程序路径，不查询命令行。"""
import os
import threading
import time
import psutil
import win32process
import win32gui
import pywintypes
from src.wgc_compat import install as install_wgc_compat

install_wgc_compat()

from ok import DoNothingInteraction
from ok.util import win32_window


def image_path(hwnd):
    try:
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        path = psutil.Process(pid).exe()
        return os.path.basename(path), path, ''
    except (psutil.Error, OSError, ValueError, pywintypes.error):
        return '', '', ''


class 只读(DoNothingInteraction):
    def __init__(self, capture, hwnd_window):
        # Windows 设备管理器额外传入窗口，原生空交互只需要截图对象。
        super().__init__(capture)


class 地产前台键鼠(只读):
    _fresh_task = False

    def __init__(self, capture, hwnd_window=None):
        super().__init__(capture, hwnd_window)
        self.hwnd_window = hwnd_window

    def on_run(self):
        # OK 在入队与执行前均调用。只允许执行线程为新任务打开一次重连机会。
        from ok import og
        if og.executor.is_executor_thread():
            self._fresh_task = True

    def _new_input(self, driver):
        from ok import og
        initial, self._fresh_task = self._fresh_task, False
        from src.config import host_input_ready
        if not host_input_ready(getattr(og, 'device_manager', None)):
            from src.daily_flow.actions import refused
            raise refused('当前使用子会话，或切换截图方式尚未完成，未发送宿主输入。')
        capture = self.capture
        if (initial and not _capture_ready(capture, self.hwnd_window)
                and (capture is None or getattr(og, 'device_manager', None) is not None)):
            capture = ensure_capture()
            self.capture = capture
            self.hwnd_window = getattr(capture, 'hwnd_window', self.hwnd_window)
        return driver(capture, refresh=initial)

    def foreground_input(self, *, no_steal_focus=False):
        from src.estate_live import LiveInput
        if no_steal_focus:
            return self._new_input(lambda capture, refresh: LiveInput(capture, refresh=refresh, no_steal_focus=True))
        return self._new_input(LiveInput)

    def background_input(self):
        from src.estate_live import LiveInput
        return self._new_input(lambda capture, refresh=False: LiveInput(capture, refresh=refresh, background=True))

    def estate_input(self):
        from src.estate_input import EstateInput
        return self._new_input(EstateInput)


def configure(config):
    if config.get('child_session'):
        from src.child_session_runtime import install as install_child_session
        install_child_session()
    win32_window.get_exe_by_hwnd = image_path
    config['windows'].setdefault('interaction', [只读])
    if config.get('oksp_start_from_ui') and not config.get('child_session'):
        # 只用于宿主窗口。子会话有自己的尺寸核对，不能沿用这里的限制。
        from src.resolution import NATIVE_SUPPORTED_RESOLUTION
        config['supported_resolution'] = dict(NATIVE_SUPPORTED_RESOLUTION)


def connect_child_session():
    """--child-session：与普通入口相同的配置，另加子会话。OK 会把 ChildSession 列在 WGC 之后供切换。"""
    from src.config import child_session_config
    config = game_config()
    config['child_session'] = child_session_config()
    config['windows']['start_exe'] = True
    return config


def connect_game(*, diagnostics=False):
    from src.config import build_config, game_window, GAME_CLASS
    from src.estate_live import AspectMismatch, bind
    from src.resolution import size_problem
    hwnd, title, exe, path = game_window(win32_window.find_all_visible_windows(), win32gui.GetClassName)
    if diagnostics:
        return build_config(exe, GAME_CLASS, title, diagnostics=True)
    try:
        bind(hwnd, title, path, win32process.GetWindowThreadProcessId(hwnd)[1])
    except AspectMismatch as exc:  # 命令行启动（-t）不调窗，只说清楚怎么办
        raise RuntimeError(f'{size_problem(exc.window.size)}。请在游戏里改成 16:9（如 1920×1080）再启动。'
                           '「高级」里开着「分辨率不对时自动改」时，也可以正常打开助手点一次开始，助手会帮你改。') from exc
    config = build_config(exe, GAME_CLASS, title)
    config['windows'].update(capture_method=['WGC'], interaction=[地产前台键鼠])
    return config


def game_config(*, diagnostics=False):
    from src.config import build_config, GAME_CLASS, GAME_EXE, GAME_TITLE_RE
    config = build_config(GAME_EXE, GAME_CLASS, GAME_TITLE_RE, diagnostics=diagnostics)
    if not diagnostics:
        config['windows'].update(capture_method=['WGC'], interaction=[地产前台键鼠])
        config.update(game_name='白银之城', start_timeout=120, oksp_start_from_ui=True)
    return config


def _capture_ready(capture, hwnd_window=None):
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
    if not isinstance(capture, WindowsGraphicsCaptureMethod):
        return False
    try:
        if not capture.connected():
            return False
        window = getattr(capture, 'hwnd_window', None)
        if window is None or not getattr(window, 'exists', False) or not getattr(window, 'hwnd', 0):
            return False
        if hwnd_window is not None and window is not hwnd_window:
            return False
        hwnd = window.hwnd
        return getattr(capture, 'capture_hwnd', 0) in (0, hwnd)
    except Exception:
        return False


def _find_game():
    from src.config import game_window
    try:
        return game_window(win32_window.find_all_visible_windows(), win32gui.GetClassName)
    except RuntimeError as exc:
        raise RuntimeError('未找到白银之城。请先打开游戏并保持窗口可见，然后重新运行任务。') from exc


def ensure_capture(timeout=6.0):
    """新任务开始前同步确认 WGC 已连上当前游戏窗口。"""
    from ok import og
    dm = getattr(og, 'device_manager', None)
    if dm is None:
        raise RuntimeError('设备管理器尚未就绪，请稍后重新运行任务。')
    hwnd_window = getattr(dm, 'hwnd_window', None)
    capture = getattr(dm, 'capture_method', None)
    if _capture_ready(capture, hwnd_window):
        return capture
    hwnd = _find_game()[0]
    _clear_stale_selected(dm)
    try:
        dm.refresh()
    except Exception:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        hwnd_window = getattr(dm, 'hwnd_window', None)
        capture = getattr(dm, 'capture_method', None)
        if (_capture_ready(capture, hwnd_window)
                and getattr(hwnd_window, 'hwnd', 0) == hwnd):
            return capture
        time.sleep(0.05)
    _find_game()
    raise RuntimeError('已找到游戏窗口，但 WGC 截图尚未连接成功。请确认游戏窗口可见且未最小化，然后重新运行任务。')


_auto_lock = threading.Lock()
_auto_timer = None
_auto_last_request = 0.0
_hook_installed = False


def _task_running():
    from ok import og
    executor = getattr(og, 'executor', None)
    controller = getattr(getattr(og, 'app', None), 'start_controller', None)
    if getattr(controller, 'starting', False):
        return True
    from src.start_queue import busy
    return executor is not None and busy(executor)


def _clear_stale_selected(dm):
    config = getattr(dm, 'config', None)
    if not (hasattr(config, 'get') and hasattr(config, '__setitem__')):
        return
    hwnd = config.get('selected_hwnd')
    valid_int = isinstance(hwnd, int) and not isinstance(hwnd, bool)
    if hwnd is None or not valid_int or (hwnd and not win32gui.IsWindow(hwnd)):
        config['selected_hwnd'] = 0


def _refresh_monitors(window):
    """OK 只在创建窗口对象时读一次屏幕范围。之后调高桌面分辨率或接上新屏幕，游戏会一直被当成在屏幕外。"""
    if not hasattr(window, 'monitors_bounds'):
        return
    from ok.device.capture_methods.hwnd_window import get_monitors_bounds
    try:
        window.monitors_bounds = get_monitors_bounds()
    except pywintypes.error:
        pass  # 屏幕正在切换，下一轮再读


def _use_child_backend(dm):
    from src.config import child_selected
    if getattr(dm, '_ok_switch_failed', False) is True:
        raise RuntimeError('切换截图方式失败。请在连接面板点刷新重试，或换一种截图方式。')
    return child_selected(dm)


def _maybe_auto_connect():
    from ok import og
    exit_event = getattr(og, 'exit_event', None)
    if exit_event is not None and exit_event.is_set():
        return
    dm = getattr(og, 'device_manager', None)
    if dm is None or _use_child_backend(dm):
        return
    hwnd_window = getattr(dm, 'hwnd_window', None)
    if (hwnd_window is None or not getattr(hwnd_window, 'exists', False)
            or not getattr(hwnd_window, 'hwnd', 0)):
        return
    if _capture_ready(getattr(dm, 'capture_method', None), hwnd_window):
        return
    if _task_running():
        return
    global _auto_last_request
    with _auto_lock:
        now = time.monotonic()
        if now - _auto_last_request < 2.0:
            return
        _auto_last_request = now
    _clear_stale_selected(dm)
    try:
        dm.refresh()
    except Exception:
        pass


def _auto_worker():
    global _auto_timer
    try:
        _maybe_auto_connect()
    except Exception:
        pass
    finally:
        with _auto_lock:
            _auto_timer = None


def _schedule_auto_connect(*_args):
    global _auto_timer
    try:
        from ok import og
        exit_event = getattr(og, 'exit_event', None)
        if exit_event is not None and exit_event.is_set():
            return
        with _auto_lock:
            if _auto_timer is not None:
                return
            timer = threading.Timer(0.25, _auto_worker)
            timer.daemon = True
            _auto_timer = timer
            timer.start()
    except Exception:
        pass


def install_auto_connect():
    """主窗口显示后监听窗口变化，游戏启动时自动刷新并建立 WGC。"""
    global _hook_installed
    if _hook_installed:
        return
    try:
        from ok.core.events import communicate
        communicate.window.connect(_schedule_auto_connect)
        _hook_installed = True
    except Exception:
        return
    try:
        from ok import og
        dm = getattr(og, 'device_manager', None)
        if dm is not None:
            _clear_stale_selected(dm)
    except Exception:
        pass
    _schedule_auto_connect()


def _visible_game():
    from src.config import game_window
    return game_window(win32_window.find_all_visible_windows(), win32gui.GetClassName, allow_missing=True)


def _start_lock():
    from pathlib import Path
    from PySide6.QtCore import QLockFile, QStandardPaths
    path = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.TempLocation))
    lock = QLockFile(str(path / 'ok-sp-taptap-754910.lock'))
    lock.setStaleLockTime(0)
    return lock


def _f10_pressed():
    """F10 是独立于 OK 可配置 Start/Stop 热键的紧急停止。"""
    import win32api
    return bool(win32api.GetAsyncKeyState(0x79) & 0x8000)


def _identify(match):
    """核实窗口身份。客户区不是 16:9 时身份同样已经核实，可以调窗。"""
    from src.estate_live import AspectMismatch, Window
    try:
        return Window.identify(match[0])
    except AspectMismatch as exc:
        return exc.window


def _window_room(hwnd):
    """窗口的边框、所在屏幕和去掉任务栏后的区域，都是物理像素。"""
    import win32api
    import win32con
    from src.startup_resize import Room
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    x, y = win32gui.ClientToScreen(hwnd, (0, 0))
    _, _, width, height = win32gui.GetClientRect(hwnd)
    info = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST))
    return Room((x-left, y-top, right-x-width, bottom-y-height), info['Monitor'], info['Work'])


RESIZE_SECONDS = 2.0  # 调窗后最多等这么久让客户区变成目标尺寸


def _fit_window(target, fit, room, cancelled):
    """把刚核实过的游戏窗口改成 fit 给出的尺寸和位置。游戏拒绝时不报错，由调用方重新核实客户区。"""
    import win32con
    goal, rect = fit
    _log(f'客户区 {target.size} 不受支持，改成 {goal}：{room}，外框 {rect}')
    try:
        if win32gui.GetWindowPlacement(target.hwnd)[1] == win32con.SW_SHOWMAXIMIZED:
            win32gui.ShowWindow(target.hwnd, win32con.SW_RESTORE)  # 最大化的窗口不还原就改尺寸，状态会错乱
        win32gui.SetWindowPos(target.hwnd, 0, *rect, win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        until = time.monotonic() + RESIZE_SECONDS
        while win32gui.GetClientRect(target.hwnd)[2:] != goal and time.monotonic() < until and not cancelled():
            time.sleep(.05)
        _log(f'调窗后客户区 {win32gui.GetClientRect(target.hwnd)[2:]}')
    except pywintypes.error as exc:
        _log(f'调窗失败：{exc}')


def _log(text):
    import logging
    logging.getLogger('ok').info(f'windows:{text}')


class LiveSize:
    """实时辅助等待时，玩家在游戏里把分辨率改得不对：先提醒，稳定后改一次。

    沿用这次开始用掉的调窗次数，合计最多 MAX_RESIZES 次，之后只提醒，不和玩家来回争；游戏重启后重新计数。"""

    def __init__(self, target, sizing, settle):
        self.target, self.sizing, self.settle = target, sizing, settle
        self.size, self.since, self.next = None, 0., 0.

    def check(self):
        """看到尺寸不受支持的画面时由任务执行线程调用。"""
        from ok import og
        from src.daily_flow.actions import LeaseBusy, acquire_window_lease
        from src.log_overlay import alert
        from src.resolution import supported_size, unsupported_reason
        from src.startup_resize import RESIZE, STARTUP_SECONDS, StartupResize, fixed, fixing, waiting, wrong
        now = time.monotonic()
        if now < self.next or og.app.start_controller.starting:
            return
        self.next = now + .25
        try:
            match = _visible_game()
            target = _identify(match) if match else None
            if (target is None or (target.title, target.path) != (match[1], match[3])
                    or target.path != self.target.path or supported_size(target.size)):
                self.size = None
                return
            if (target.pid, target.started) != (self.target.pid, self.target.started):
                self.sizing = StartupResize(allowed=self.sizing.allowed)
            self.target = target
            if target.size != self.size:
                self.size, self.since = target.size, now
            if 0 <= time.time() - target.started < STARTUP_SECONDS:
                return  # 可能还是启动初期的临时窗口
            room = _window_room(target.hwnd)
            before = self.sizing.reason
            if self.sizing.correct(target.size, room) != RESIZE:
                if self.sizing.reason != before:
                    _log(f'{unsupported_reason(target.size)}：{room}，已调 {self.sizing.resizes} 次。{self.sizing.reason}')
                alert(self.sizing.stuck(target.size, room))
            elif now - self.since < self.settle:
                alert(wrong(target.size))
            else:
                with acquire_window_lease():  # 和开始时一样，改的时候别人不能接手
                    alert(fixing(target.size, self.sizing.fit[0]), 4.)
                    _fit_window(target, self.sizing.fit, room, _f10_pressed)
                    size = win32gui.GetClientRect(target.hwnd)[2:]
                    self.sizing.resized(size, time.monotonic(), 0.)  # 不再核实身份：核实失败就漏记这一次了
                if supported_size(size):
                    alert(fixed(size), 5.)
        except LeaseBusy:  # 有任务正在操作游戏，也可能就是这个辅助自己正在点：这次不改，也不算一次
            alert(waiting(target.size))
        except (RuntimeError, OSError, psutil.Error, pywintypes.error):
            self.size = None  # 窗口正在切换或刚关闭，下次再看


_live = None  # 最近一次允许开始的窗口


def fix_live_size():
    if _live is not None:
        _live.check()


AFTER_PLAY_SECONDS = 60.0  # 点击「开始游戏」后至少再等这么久，只会延长一次
HINT_SECONDS = {'missing': 15.0, 'running': 30.0}  # 持续多久才提示，默认 5 秒；打开启动器和加载游戏本身较慢


def _start_game_device(controller, *, task=None, initial_refresh_done=False):
    """OK 开始按钮的 Windows 启动步骤。任何交互任务仍由原控制器排队。"""
    from PySide6.QtCore import QStandardPaths
    from ok import og
    from ok.core.events import communicate
    from src.daily_flow.actions import LeaseBusy, acquire_window_lease
    from src.estate_live import approve_start
    from src.daily_flow.failure import redact
    from src.start_queue import paused_holder
    from pynput import keyboard
    from src.game_start import CHECK_WINDOW, LauncherPlay, check_launch_install, request_start
    from src.log_overlay import alert
    from src.resolution import supported_size, unsupported_reason
    from src.startup_resize import (AGAIN, BLOCKED, READY, RESIZE, STARTUP_SECONDS, StartupResize, fixed, fixing,
                                    release_enforced_size, requested_size, switched_on, waiting, wrong)

    global _live
    manager = og.device_manager
    locked = False
    lock = None
    play = None
    game_path = None
    dispatch_error = ''
    sizing = None
    room = None  # 尺寸不受支持时窗口能放多大
    told = False  # 已在画面上方提醒过尺寸不对
    blocked = ()  # 调不了、正在等玩家改时，等到最后仍要显示的提醒
    confirmed = None
    previous = None
    stable_since = 0.0
    next_refresh = 0.0
    reason = '未找到游戏窗口。若未自动开始或遇到登录、更新，请在官方启动器继续。'
    deadline = time.monotonic() + controller.start_timeout
    hint, hint_since, hinted = None, 0.0, set()

    emergency_stop = threading.Event()
    listener = None
    stop_requested = False

    def watch_f10(message, key):
        # 仅记录 F10 按下，松开不清除。跳过 pynput 的键名转换，不拦截系统按键。
        if message in (0x100, 0x104) and key.vkCode == 0x79:
            emergency_stop.set()
        return False

    def cancelled():
        nonlocal stop_requested
        if stop_requested:
            return True
        if task is not None and (not task.enabled or task.paused or task.executor.paused):
            return True
        if controller.exit_event.is_set() or controller._cancelled():
            return True
        if emergency_stop.is_set() or _f10_pressed():
            stop_requested = True
            # 取消整次等待并丢弃排队任务；_cancelled() 负责发出结束启动状态的通知。
            controller.cancel_start()
            controller._cancelled()
            return True
        return False

    def verify_client(match):
        nonlocal confirmed, reason, room
        if not match:
            return None
        if game_path:
            check_launch_install(game_path, match[3], exact=play.registered_launcher is not None)
        changed = '游戏客户端已变化，已取消本次启动。请确认窗口后重新点击开始。'
        if confirmed and (match[0], match[3]) != (confirmed.hwnd, confirmed.path):
            raise RuntimeError(changed)
        try:
            target = _identify(match)
            room = None if sizing.requested or supported_size(target.size) else _window_room(match[0])
        except (RuntimeError, OSError, psutil.Error, pywintypes.error) as exc:
            reason = f'{exc}\n请还原游戏窗口后重试。{CHECK_WINDOW}'
            return None
        if confirmed and (target.pid, target.started, target.path) != (
                confirmed.pid, confirmed.started, confirmed.path):
            raise RuntimeError(changed)
        if (target.title, target.path) != (match[1], match[3]):
            return None
        # 短暂失联和尺寸变化只重置稳定计时，不解除本次启动的绑定。尺寸不受支持的可能是启动初期的
        # 临时窗口，调窗前不绑定；被正式窗口替换后重新核实。
        if confirmed is None and supported_size(target.size):
            confirmed = target
        return target

    def resize_client(target, window):
        """只调整刚核实过的窗口。开始调整后换窗一律停止。"""
        nonlocal confirmed, reason
        if cancelled():
            return
        if verify_client(_visible_game()) != target or window.hwnd != target.hwnd:
            reason = '窗口身份已变化，等待再次核验。'
            return
        confirmed = target
        if sizing.requested is not None:
            controller.resize_to_requested_size()
            release_enforced_size(window)  # 保持线程不核实身份，等允许开始时再开启
        else:
            tell(fixing(target.size, sizing.fit[0]), 4.)
            _fit_window(target, sizing.fit, room, cancelled)
        current = verify_client(_visible_game())
        if current is None:
            raise RuntimeError('调窗后无法确认游戏窗口，请重新点击开始。')
        sizing.resized(current.size, time.monotonic(), stable_for)

    def tell(lines, seconds=2.):
        nonlocal told
        told = True
        alert(lines, seconds)

    def notify(message):
        communicate.notification.emit(message, '白银之城启动', False, True, 'start', None, None)

    def follow_launcher(now):
        """游戏窗口出现前检查启动器，最多调用一次「开始游戏」；同一原因持续几秒时提示一次。"""
        nonlocal reason, deadline, hint, hint_since
        result = play.poll(lambda: cancelled() or time.monotonic() >= deadline)
        if result:
            controller._oksp_last_play = time.monotonic()
            deadline = max(deadline, time.monotonic() + AFTER_PLAY_SECONDS)
            notify({'invoked': '已点击官方启动器「开始游戏」，等待游戏窗口。',
                    'uncertain': '无法确认「开始游戏」的回执，未重复点击。请检查官方启动器。'}[result])
        reason = play.reason
        if play.hint != hint:
            hint, hint_since = play.hint, now
        elif hint and hint not in hinted and now - hint_since >= HINT_SECONDS.get(hint[0], 5.0):
            hinted.add(hint)
            notify(reason)

    def dispatch(path, **options):
        nonlocal dispatch_error
        if cancelled():
            return False
        try:
            os.startfile(str(path), **options)
        except OSError as exc:
            dispatch_error = str(exc)
            return False  # 由 request_start 按启动入口提示，系统错误只记入脱敏日志
        controller._oksp_last_launch = time.monotonic()
        return True

    try:
        if cancelled():
            return False
        listener = keyboard.Listener(win32_event_filter=watch_f10)
        listener.start()
        listener.wait()
        loading = getattr(controller, 'ocr_loading', None)
        if loading and loading():
            notify('正在准备文字识别，准备好就继续。')
            while True:
                if cancelled():
                    return False
                if not loading():
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError('等待文字识别超时，未运行任务。请重启助手后再试。')
                controller.exit_event.wait(.1)
            deadline = time.monotonic() + controller.start_timeout
        release_enforced_size(getattr(manager, 'hwnd_window', None))  # 上次开始留下的尺寸保持
        original = _visible_game()
        if task is not None:
            task.already_running = original is not None
        sizing = StartupResize(requested_size(og), launched=original is None, allowed=lambda: switched_on(og))
        match = original
        if original is None:
            lock = _start_lock()
            locked = lock.tryLock(0)
            if not locked:
                raise RuntimeError('另一个助手正在等待白银之城，未重复启动。')
            match = _visible_game()
            if match is None and not cancelled():
                game_path = manager.config.get('pc_full_path')
                play = LauncherPlay(not_before=getattr(controller, '_oksp_last_play', -999.0) + 20,
                                    game_path=game_path)
                if time.monotonic() - getattr(controller, '_oksp_last_launch', -999.0) < 20:
                    message = '已发送启动请求，正在等待，未重复启动。'
                elif play.already_open():
                    message = '官方启动器已打开。'
                else:
                    desktop = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DesktopLocation)
                    message = request_start(
                        desktop, psutil.process_iter(['name']), dispatch,
                        game_path=game_path, play=play,
                        open_launcher=lambda path: dispatch(path, cwd=str(path.parent)),
                    )
                notify(message + '会尝试唤起官方启动器并点击「开始游戏」，不处理登录或更新。')

        if match:
            verify_client(match)
        stable_for = .4 if original else controller.window_stable_seconds
        while not cancelled():
            now = time.monotonic()
            if now >= deadline:
                if not blocked:
                    raise RuntimeError(f'等待白银之城超时，未运行任务。{reason}')
                if not alert(blocked, 20.):
                    raise RuntimeError(reason)
                controller.cancel_start()  # 画面上方已写明怎么改，不再弹错误提示
                communicate.starting_emulator.emit(True, None, 0)
                return False
            blocked = ()
            sizing.check_deadline(now)
            match = _visible_game()
            if not match and play and confirmed is None:
                follow_launcher(now)
            elif not match and confirmed is not None:
                reason = '游戏窗口出现后又消失了。请确认游戏没有关闭或最小化。'
            target = verify_client(match)
            if target is None:
                previous = None  # 再次出现时按变化处理，重新稳定并重新计帧
            elif target != previous:
                previous, stable_since = target, now
                sizing.interrupted()
                reason = unsupported_reason(target.size) or reason
            elif now - stable_since < stable_for:
                pass
            elif (step := sizing.plan(target.size, now, stable_for, room)) != READY and sizing.unsettled(
                    target.size, now - stable_since, controller.window_stable_seconds,
                    age := time.time() - target.started):
                reason = '等待游戏启动完成、窗口稳定后再处理尺寸。'
                if sizing.requested is None and not 0 <= age < STARTUP_SECONDS:
                    tell(wrong(target.size))
            elif step == BLOCKED:
                if reason != sizing.reason:
                    reason = sizing.reason
                    _log(f'{unsupported_reason(target.size)}：{room}，已调 {sizing.resizes} 次。{reason}')
                if sizing.requested is None:
                    tell(sizing.stuck(target.size, room))
                    blocked = sizing.stuck(target.size, room, AGAIN)
            else:
                window = getattr(manager, 'hwnd_window', None)
                capture = getattr(manager, 'capture_method', None)
                own = step == RESIZE and sizing.requested is None  # 不靠截图；窗口太大、伸出屏幕时也要能改回来
                if (getattr(window, 'hwnd', 0) == target.hwnd
                        and (own or getattr(window, 'pos_valid', False) and _capture_ready(capture, window))):
                    if step == RESIZE:
                        try:
                            with acquire_window_lease():  # 调整期间占住窗口，实时辅助不能中途接手
                                if own or sizing.window_agrees(window, target):
                                    resize_client(target, window)
                                    previous = None
                                else:
                                    reason = sizing.reason
                        except LeaseBusy:
                            if sizing.accepts(target.size):
                                # 尺寸已经正确：不动窗口，不必等它让开。取帧确认后开启尺寸保持。
                                sizing.resized(target.size, now, stable_for)
                            elif paused_holder(getattr(og, 'executor', None)):
                                # 刚按下暂停时，任务可能还在完成一次输入，这时不能改窗口。
                                raise RuntimeError('需要调整游戏窗口，但已暂停的任务还没有放开游戏。'
                                                   '请先取消已暂停的任务，或关掉实时辅助，再点击开始。')
                            else:
                                reason = '有任务正在操作游戏，等它让开后再调整窗口。'
                                if own:
                                    tell(waiting(target.size))
                    elif not sizing.confirm(
                            window, target, lambda: capture.get_frame(busy_wait=1)):
                        reason = sizing.reason
                    else:
                        error = controller.check_device_error()
                        if not error and not cancelled() and time.monotonic() < deadline:
                            current_window = getattr(manager, 'hwnd_window', None)
                            if (getattr(current_window, 'hwnd', 0) == target.hwnd
                                    and _capture_ready(getattr(manager, 'capture_method', None), current_window)
                                    and verify_client(_visible_game()) == target):
                                if time.monotonic() >= deadline:
                                    raise RuntimeError('等待白银之城超时，未运行任务。')
                                if cancelled():
                                    return False
                                if sizing.requested is not None:
                                    current_window.enforce_size(sizing.requested)
                                _live = None if sizing.requested else LiveSize(
                                    target, sizing, controller.window_stable_seconds)
                                if told:
                                    alert(fixed(target.size), 5.)
                                approve_start(target)
                                communicate.starting_emulator.emit(True, None, 0)
                                return True
                        reason = error or '窗口身份已变化，等待再次核验。'
                        sizing.interrupted(reason)
                else:
                    reason = '已找到游戏窗口，等待 WGC。请保持窗口可见且未最小化。'
                    sizing.interrupted(reason)
                    if now >= next_refresh:
                        _clear_stale_selected(manager)
                        _refresh_monitors(window)
                        manager.do_refresh(True)
                        next_refresh = now + 1.0
            communicate.starting_emulator.emit(False, None, max(0, int(deadline - now)))
            controller.exit_event.wait(min(.25, max(0, deadline - time.monotonic())))
        return False
    except (RuntimeError, ValueError, OSError, psutil.Error, pywintypes.error) as exc:
        if not cancelled():
            controller.cancel_start()
            _log(redact(dispatch_error or str(exc)))
            communicate.starting_emulator.emit(True, str(exc), 0)
        return False
    finally:
        if listener is not None:
            listener.stop()
        if locked:
            lock.unlock()


def _capture_bound_game_info():
    """读取当前绑定游戏窗口的进程、创建时间、会话和安装根目录；子会话或归属不明返回 None。"""
    from ok import og
    from src.config import child_selected
    from src.game_start import _default_session_of, _launcher_root_from_game, _valid_session_id

    dm = getattr(og, 'device_manager', None)
    if dm is None:
        return None
    if child_selected(dm):
        return None
    hwnd_window = getattr(dm, 'hwnd_window', None)
    hwnd = getattr(hwnd_window, 'hwnd', 0) if hwnd_window is not None else 0
    if not hwnd or not win32gui.IsWindow(hwnd):
        return None
    try:
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        proc = psutil.Process(pid)
        exe_path = proc.exe() or ''
        create_time = proc.create_time()
    except (psutil.Error, OSError, ValueError, pywintypes.error):
        return None
    launcher_root = _launcher_root_from_game(exe_path)
    session_id = _default_session_of(pid)
    host_session = _default_session_of(os.getpid())
    if not launcher_root or not _valid_session_id(session_id) or session_id != host_session:
        return None
    return {
        'pid': pid,
        'create_time': create_time,
        'session_id': session_id,
        'game_path': exe_path,
        'launcher_root': launcher_root,
    }


def install_launcher_closer(app):
    """在检测到游戏关闭后，按「高级 → 游戏关闭后关闭启动器」强制关闭对应官方启动器。"""
    if not app or getattr(app, '_oksp_launcher_closer', False):
        return
    from ok import og
    from ok.core.events import communicate
    from src.game_start import close_launcher_enabled, kill_official_launchers, wait_and_kill_launchers

    state = {
        'generation': 0,
        'game_exit_pending': False,
        'pending_gen': None,
        'pending_bound': None,
        'bound': None,
        'cancel_event': threading.Event(),
        'worker': None,
    }
    lock = threading.Lock()

    def enabled():
        return close_launcher_enabled(og)

    def in_child_session():
        try:
            from src.config import child_selected
            return child_selected(getattr(og, 'device_manager', None))
        except Exception:
            return True

    def cancel_pending(reason=''):
        with lock:
            had_pending = state['game_exit_pending'] or (
                state['worker'] is not None and state['worker'].is_alive()
            )
            state['generation'] += 1
            state['game_exit_pending'] = False
            state['pending_gen'] = None
            state['pending_bound'] = None
            old_event = state['cancel_event']
            state['cancel_event'] = threading.Event()
            old_event.set()
        if had_pending and reason and enabled():
            _log(f'关闭官方启动器：已取消待执行的关闭动作（{reason}）')

    def refresh_bound():
        if in_child_session():
            state['bound'] = None
            cancel_pending('已切换到子会话')
            return None
        info = _capture_bound_game_info()
        if info is None:
            return state['bound']
        with lock:
            prev = state['bound']
            state['bound'] = info
            if prev is None or (prev['pid'], prev['create_time']) != (info['pid'], info['create_time']):
                is_new_game = state['game_exit_pending'] or (
                    state['worker'] is not None and state['worker'].is_alive()
                )
            else:
                is_new_game = False
        if is_new_game:
            cancel_pending('检测到新游戏窗口')
        return info

    def kill_now(source, bound, gen):
        if not bound:
            _log(f'关闭官方启动器({source})：跳过（未绑定当前游戏安装路径或会话归属）')
            return
        try:
            killed = kill_official_launchers(
                game_path=bound['game_path'],
                launcher_root=bound['launcher_root'],
                target_session=bound['session_id'],
                bound_game=bound,
                cancelled=lambda: gen != state['generation'] or in_child_session(),
            )
            _log(f'关闭官方启动器({source})：' + (f'已结束 {killed}' if killed else '未结束（无匹配进程、归属不明或存在新局）'))
        except Exception as exc:
            _log(f'关闭官方启动器失败({source})：{exc}')

    def run_wait_kill(source, bound, gen, cancel_event, timeout=30.0):
        try:
            def is_cancelled():
                return cancel_event.is_set() or gen != state['generation'] or in_child_session()

            def do_kill():
                killed = kill_official_launchers(
                    game_path=bound['game_path'],
                    launcher_root=bound['launcher_root'],
                    target_session=bound['session_id'],
                    bound_game=bound,
                    cancelled=is_cancelled,
                )
                _log(f'关闭官方启动器({source})：' + (f'已结束 {killed}' if killed else '未结束（无匹配进程、归属不明或存在新局）'))

            ok = wait_and_kill_launchers(
                timeout=timeout,
                game_path=bound['game_path'],
                launcher_root=bound['launcher_root'],
                target_session=bound['session_id'],
                bound_game=bound,
                should_run=enabled,
                cancelled=is_cancelled,
                sleep=lambda s: cancel_event.wait(s),
                killer=do_kill,
            )
            if not ok and not is_cancelled():
                _log(f'关闭官方启动器({source})：跳过（开关已关闭、检测到新局或等待 {timeout:.0f}s 游戏进程仍未退出）')
        except Exception as exc:
            _log(f'关闭官方启动器失败({source})：{exc}')

    def spawn_kill(source, bound, timeout=30.0):
        if not bound:
            _log(f'关闭官方启动器({source})：跳过（未绑定当前游戏安装路径或会话归属）')
            return
        with lock:
            state['generation'] += 1
            state['game_exit_pending'] = False
            state['pending_gen'] = None
            state['pending_bound'] = None
            old_event = state['cancel_event']
            cancel_event = threading.Event()
            state['cancel_event'] = cancel_event
            old_event.set()
            gen = state['generation']
            worker = threading.Thread(
                target=run_wait_kill,
                args=(source, bound, gen, cancel_event, timeout),
                name='oksp-close-launcher',
                daemon=True,
            )
            state['worker'] = worker
            worker.start()

    def on_window(*_args, **_kwargs):
        refresh_bound()

    def on_start_success(*_args, **_kwargs):
        cancel_pending('启动新游戏')
        refresh_bound()

    def on_starting_emulator(done=True, *_args, **_kwargs):
        if done is False:
            cancel_pending('开始新一轮启动')

    def on_notification(message, *_args, **_kwargs):
        if message in ('Auto exit because game exited', 'Successfully Executed Task, Exiting Game and App!'):
            if not enabled() or in_child_session():
                return
            bound = state['bound'] or refresh_bound()
            if not bound:
                _log(f'关闭官方启动器：跳过退出事件 {message}（未绑定游戏安装路径或会话归属）')
                return
            with lock:
                state['generation'] += 1
                old_event = state['cancel_event']
                state['cancel_event'] = threading.Event()
                old_event.set()
                state['game_exit_pending'] = True
                state['pending_gen'] = state['generation']
                state['pending_bound'] = dict(bound)
            _log(f'关闭官方启动器：收到退出事件 {message}')
        elif message == 'Game Exited':
            if not enabled() or in_child_session():
                return
            bound = state['bound'] or refresh_bound()
            spawn_kill('Game Exited', bound, timeout=30.0)

    def on_quit(*_args, **_kwargs):
        with lock:
            pending = state['game_exit_pending']
            gen = state['pending_gen']
            bound = state['pending_bound']
            state['game_exit_pending'] = False
            state['pending_gen'] = None
            state['pending_bound'] = None
        if pending and gen == state['generation'] and enabled() and not in_child_session():
            # 游戏窗口已经关闭（或 stop_hwnd 已结束进程），退出时只排除当前正在退出的 game 实例，
            # 立即强杀对应安装路径和会话的启动器，避免同步等待后台收尾超时跳过。
            kill_now('on_quit', bound, gen)

    communicate.window.connect(on_window)
    communicate.start_success.connect(on_start_success)
    communicate.starting_emulator.connect(on_starting_emulator)
    communicate.notification.connect(on_notification)
    communicate.quit.connect(on_quit)
    refresh_bound()
    app._oksp_launcher_closer = True


def install_game_start(app):
    """为普通桌面任务替换此实例的启动步骤，不改 OK 包或诊断入口。"""
    if not app or not app.config.get('oksp_start_from_ui'):
        return
    install_launcher_closer(app)
    controller = app.start_controller
    if getattr(controller, '_oksp_ui_start', False):
        return
    if app.config.get('child_session'):
        native_start = controller.start_device

        def start_device(initial_refresh_done=False):
            from ok import og
            if _use_child_backend(og.device_manager):
                return native_start(initial_refresh_done=initial_refresh_done)
            return _start_game_device(controller, initial_refresh_done=initial_refresh_done)

        controller.start_device = start_device
    controller.start_exe = bool(app.config.get('child_session'))
    from src.start_queue import install_full_start
    install_full_start(controller)
    controller._oksp_ui_start = True


def choose(tools=False):
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout
    app = QApplication([])
    app.setWindowIcon(QIcon('assets/ok-sp.ico'))
    errors = (ValueError, RuntimeError, OSError, psutil.Error, pywintypes.error)
    message = '离线工具和独立测试窗口不会操作游戏。'
    if not tools:
        try:
            config = connect_game()
        except errors as exc:
            message = str(exc)
        else:
            app.shutdown()
            return config

    dialog = QDialog()
    dialog.setWindowTitle('ok-sp助手 · 本地工具' if tools else 'ok-sp助手 · 等待游戏窗口')
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(24, 20, 24, 20)
    status = QLabel(message)
    status.setMinimumWidth(440)
    status.setWordWrap(True)
    layout.addWidget(status)
    row = QHBoxLayout()
    layout.addLayout(row)
    result = None

    def run(factory):
        nonlocal result
        try:
            result = factory()
        except errors as exc:
            status.setText(str(exc))
            return
        dialog.accept()

    def show_offline():
        from src.offline import OfflineDialog
        viewer = OfflineDialog(dialog)
        viewer.exec()
        viewer.deleteLater()

    after_check = []

    def show_check():
        # 只读自检；模态期间等待窗口暂停轮询连接（见 poll），关闭后重新计算等待时限。
        from src.connection_check import show_dialog
        check = show_dialog(dialog)
        check.exec()
        check.deleteLater()
        for hook in after_check:
            hook()

    from src.estate_local import launch
    check = QPushButton('连接自检（只读）')
    check.setAutoDefault(False)
    check.clicked.connect(show_check)
    row.addWidget(check)
    if tools:
        diagnostics = QPushButton('窗口诊断（只读）')
        diagnostics.clicked.connect(lambda: run(lambda: connect_game(diagnostics=True)))
        row.addWidget(diagnostics)
    for label, action in [('离线截图…', show_offline), ('自动地产 · 独立窗口', lambda: run(launch))]:
        button = QPushButton(label)
        button.clicked.connect(action)
        row.addWidget(button)
    if not tools:
        from PySide6.QtCore import QElapsedTimer, QStandardPaths, QTimer, QUrl
        from PySide6.QtGui import QDesktopServices
        from src.game_start import request_start

        start = QPushButton('启动游戏（TapTap）')
        start.setAutoDefault(False)
        row.addWidget(start)
        timer = QTimer(dialog)
        elapsed = QElapsedTimer()
        lock = _start_lock()

        def poll():
            if app.activeModalWidget() not in (dialog, None):
                return
            if elapsed.elapsed() >= 120000:
                timer.stop()
                status.setText('等待游戏窗口超时，未重复启动。请先完成登录或更新，再点「重试连接」。')
                return
            try:
                config = connect_game()
            except errors:
                return
            timer.stop()
            run(lambda: config)

        def start_game():
            if not start.isEnabled():
                return
            start.setEnabled(False)
            try:
                if not lock.tryLock(0):
                    raise RuntimeError('已有助手正在等待游戏或无法取得启动锁，请手动连接。')
                message = request_start(
                    QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DesktopLocation),
                    psutil.process_iter(['name']),
                    lambda url: QDesktopServices.openUrl(QUrl(url)))
            except errors as exc:
                status.setText(str(exc))
                return
            status.setText(message + '正在等待窗口。登录、验证码和更新请手动完成。')
            elapsed.start()
            timer.start(1500)

        timer.timeout.connect(poll)
        after_check.append(lambda: elapsed.restart() if timer.isActive() else None)
        start.clicked.connect(start_game)

        def finish_wait():
            timer.stop()
            if lock.isLocked():
                lock.unlock()

        dialog.finished.connect(finish_wait)
        retry = QPushButton('重试连接')
        retry.clicked.connect(lambda: run(connect_game))
        retry.setDefault(True)
        row.addWidget(retry)
    dialog.exec()
    app.shutdown()
    return result
