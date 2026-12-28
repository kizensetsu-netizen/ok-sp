"""向已确认的 Windows 游戏客户区派发前台输入。"""
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import threading
import time

import psutil
import pywintypes
import win32api
import win32con
import win32gui
import win32process
import win32security
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.device.interaction_methods.post_message import PostMessageInteraction
from ok.device.interaction_methods.pynput import PynputInteraction

from src.config import GAME_CLASS, GAME_EXE, host_input_ready
from src.daily_flow import click_policy
from src.daily_flow.camera_turn import check_run, check_view_turn, training_units, turn
from src.daily_flow.key_runtime import one_action
from src.daily_flow.player_input import take_f10
from src.daily_flow.window_retry import INTERRUPTIONS, blocked, hard_stop
from src.daily_flow.journal import LEGACY_ESTATE_PENDING_PATH as LOCK
from src.resolution import client_point, supported_size, unsupported_reason


# 失焦时仍按着这些键或鼠标，视为用户主动操作（如 Alt+Tab、点别处），不自动继续。
# 不含任务自身可能按住的 W/A/D/Shift/空格。
MANUAL_KEYS = (1, 2, 4, 17, 18, 27, 91, 92)
INPUT_NAMES = {1: '鼠标左键', 2: '鼠标右键', 4: '鼠标中键', 16: 'Shift', 17: 'Ctrl', 18: 'Alt',
               27: 'Esc', 91: '左 Win 键', 92: '右 Win 键'}

# 周本战后白光扫描：一次按住右键连续走完整圈。旧实机 helper 已证明 1 单位
# 的小步、按时钟配速 1166.67 单位/秒能让识别线程并行取帧而画面仍连续平滑；
# 不能拆成“转一段、停下等识别、再转下一段”。鼠标到右边界前微松回中，是同一
# 连续转动里的回中动作，不等待识别。
WEEKLY_SCAN_SPEED = 1166.67
WEEKLY_SCAN_MAX_UNITS = 18000
WEEKLY_SCAN_START_X = 40
WEEKLY_SCAN_RECENTER_X = 1880


def _weekly_scan_rotate(*, guard, max_units, start_pos, recenter_x, stop_event,
                        state, emit, cursor_pos, move_cursor, clock=time.perf_counter,
                        yield_thread=time.sleep):
    """连续右键扫描的纯输入循环；由 LiveInput 的鼠标线程调用，便于单测。"""
    down = False
    try:
        emit(win32con.MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
        down = True
        last_emit = clock()
        while state['moved'] < max_units and not stop_event.is_set():
            now = clock()
            due = int((now - last_emit) * WEEKLY_SCAN_SPEED)
            if due < 1:
                # 不固定 sleep；让识别线程取得 GIL，下一轮按真实流逝时间补齐。
                yield_thread(0)
                continue
            guard()
            step = min(due, 20, max_units - state['moved'])
            emit(win32con.MOUSEEVENTF_MOVE, step, 0, 0, 0)
            state['moved'] += step
            last_emit += step / WEEKLY_SCAN_SPEED
            if cursor_pos()[0] >= recenter_x:
                # 与旧实机 helper 相同：回中不等待，识别线程仍在并行取帧。
                emit(win32con.MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
                down = False
                move_cursor(start_pos)
                if tuple(cursor_pos()) != tuple(start_pos):
                    raise RuntimeError('周本连续扫描鼠标回中失败，已停止转动')
                guard()
                if stop_event.is_set():
                    break
                emit(win32con.MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
                down = True
    finally:
        if down:
            emit(win32con.MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
# 能按住的鼠标键、功能键、字母和数字，程序会按的都在里面。不含日文键盘上松开后仍显示按着的切换键。
HOLDABLE = (1, 2, 4, 5, 6, 8, 9, 13, 16, 17, 18, 27, *range(32, 93))
RECLAIM_FOCUS_SWITCH = '失焦自动抢回焦点'


def _advanced_enabled(option):
    try:
        from ok import og
        return og.global_config.get_config('高级').get(option) is True
    except Exception:
        return False


@contextmanager
def _post_button(post, button=None, *, release=False, hovered=False, align_button=None, strict_click=False):
    """在后台输入锁内，按下时记住框架实际选中的窗口和鼠标客户区坐标。"""
    held = vars(post).setdefault('_held_buttons', {})
    target = held.pop(button, None) if release else None
    send = post.post
    down = False

    def route(message, wParam=0, lParam=0, hwnd=None):
        nonlocal target, down
        if message in (win32con.WM_ACTIVATE, win32con.WM_MOUSEMOVE):
            return send(message, wParam, lParam, hwnd)
        if target is None:
            hwnd = post.hwnd if hwnd is None else hwnd
            target = hwnd, lParam
            if button is not None and not release:
                held[button] = target
        else:
            hwnd, position = target
            if message != win32con.WM_KEYUP:
                lParam = position
        if align_button and message in (win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP):
            align_button(message)
        if strict_click and message in (win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP):
            # ok-script 3.0.26 的 post 会吞掉投递异常，前台实验点击必须向调用方报告。
            win32gui.PostMessage(hwnd, message, wParam, lParam)
            down = message == win32con.WM_LBUTTONDOWN
            return
        return send(message, wParam, lParam, hwnd)

    # 短按和点击在一次调用里发完，分开按下和松开时才需要跨调用保存。
    try:
        if target is None:
            # click_client 悬停时已通知目标，交给框架判断窗口是否改变。
            post.try_activate(force=not hovered)
        else:
            post.activate(target[0])
    except Exception:
        pass
    post.post = route
    try:
        yield
    finally:
        post.post = send
        if down:
            # DOWN 已投递但中途异常，仅向原目标补一次 UP，原异常仍向上传递。
            win32gui.PostMessage(target[0], win32con.WM_LBUTTONUP, 0, target[1])


def _reclaim_enabled():
    return _advanced_enabled(RECLAIM_FOCUS_SWITCH)


class _BusyBeforeMove(Exception):
    """仅在尚未移动且未发送按下消息时允许等待。"""


@contextmanager
def _mouse_guard(foreground, *, follow=False):
    """只保护单次点击。每个事件独立检查截止时间，即使任务线程阻塞也放行。"""
    from pynput import mouse

    deadline = 0.
    suppressed = set()
    pending = (0, 0)
    mutex = threading.Lock()
    events = frames = 0
    closing = False
    if follow:
        import ctypes
        from ctypes.wintypes import POINT
        physical = POINT()
        read_pos = ctypes.windll.user32.GetPhysicalCursorPos

    def active():
        nonlocal deadline
        if time.monotonic() >= deadline:
            return False
        if (win32gui.GetForegroundWindow() != foreground or not listener.running
                or win32api.GetAsyncKeyState(win32con.VK_F10) & 0x8000):
            deadline = 0.
            return False
        return True

    def replay():
        nonlocal closing, frames
        with mutex:
            closing = True
            dx, dy = pending
        if not (dx or dy) or not active():
            return
        # 仅在退出点击保护时合并重放一次，不持锁调用会触发鼠标钩子的系统接口。
        origin = win32gui.GetCursorPos()
        if active() and win32gui.GetCursorPos() == origin:
            win32api.SetCursorPos((origin[0] + dx, origin[1] + dy))
            frames = 1

    def filter_mouse(msg, data):
        nonlocal pending, deadline, events
        if data.flags & 1 or not active():  # 放行系统注入的光标定位
            return False
        if follow:
            # 只接管移动。真实按键、滚轮及拖动优先，已暂存的位移不追补到新操作。
            if msg != win32con.WM_MOUSEMOVE or not read_pos(ctypes.byref(physical)):
                deadline = 0.
                return False
            dx, dy = data.pt.x - physical.x, data.pt.y - physical.y
            with mutex:
                if closing or time.monotonic() >= deadline:
                    return False
                pending = pending[0] + dx, pending[1] + dy
                events += 1
            listener.suppress_event()
            return False
        button = data.mouseData >> 16 if msg in (0x20B, 0x20C) else 0
        if msg in (win32con.WM_LBUTTONDOWN, win32con.WM_RBUTTONDOWN, win32con.WM_MBUTTONDOWN, 0x20B):
            suppressed.add((msg + 1, button))
        elif (msg, button) in suppressed:
            suppressed.remove((msg, button))
        elif msg not in (win32con.WM_MOUSEMOVE, win32con.WM_MOUSEWHEEL, 0x20E):
            return False  # 不吞掉保护开始前按下的键的释放
        listener.suppress_event()
        return False

    with mouse.Listener(win32_event_filter=filter_mouse) as listener:
        # pynput 在安装钩子前通知 ready，给消息线程留出启动时间。
        time.sleep(.01)
        if not listener.running or not foreground or win32gui.GetForegroundWindow() != foreground:
            raise hard_stop('鼠标保护未就绪，未移动光标。')
        if not follow or not LiveInput._mouse_held():
            deadline = time.monotonic() + .2
        try:
            yield active
        finally:
            try:
                if follow:
                    replay()
            finally:
                deadline = 0.
                if follow:
                    logging.getLogger('ok').info('WindowPos 增量跟随 移动事件=%d 重放帧=%d 累计位移=%s',
                                                  events, frames, pending)


class _PassivePostMessage(PostMessageInteraction):
    """3.0.26 的 move 和 click 都会自动激活窗口，同步光标时仅通知应用状态，避免自动激活。"""

    def try_activate(self, force=False):
        pass


class _PostDevice:
    """将 ok-script PostMessageInteraction 包装成 pynput 风格的 press/release 设备（后台战斗不移动物理光标）。"""

    def __init__(self, post, is_mouse=False, get_pos=None, lock=None):
        self._post = post
        self._is_mouse = is_mouse
        self._get_pos = get_pos
        self._lock = lock

    def press(self, code):
        with (self._lock if self._lock is not None else nullcontext(),
              _post_button(self._post, (self._is_mouse, code))):
            if self._is_mouse:
                x, y = self._get_pos() if self._get_pos is not None else (-1, -1)
                self._post.mouse_down(x, y, key=code)
            else:
                self._post.send_key_down(code, activate=False)

    def release(self, code):
        with (self._lock if self._lock is not None else nullcontext(),
              _post_button(self._post, (self._is_mouse, code), release=True)):
            if self._is_mouse:
                self._post.mouse_up(key=code)
            else:
                self._post.send_key_up(code)


class AspectMismatch(RuntimeError):
    """身份已核实，但客户区不是 16:9。window 只供启动阶段调窗，不能用于输入。"""

    def __init__(self, window):
        super().__init__('地产自动操作需要完整的 16:9 客户区。')
        self.window = window


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    started: float
    path: str
    title: str
    cls: str
    size: tuple

    @classmethod
    def identify(cls, hwnd):
        if not hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            raise RuntimeError('所选窗口已关闭、隐藏或最小化。')
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        title = win32gui.GetWindowText(hwnd)
        if pid == os.getpid() or not title or title.startswith('ok-sp 独立地产验收 '):
            raise RuntimeError('目标不是可绑定的游戏窗口。')
        process = psutil.Process(pid)
        size = win32gui.GetClientRect(hwnd)[2:]
        if not size[1]:
            raise RuntimeError('地产自动操作需要完整的 16:9 客户区。')
        window = cls(hwnd, pid, process.create_time(), process.exe(), title, win32gui.GetClassName(hwnd), size)
        if abs(size[0] / size[1] - 16/9) > .015:
            raise AspectMismatch(window)
        return window


_selected = None
_startup_target = None
_CANCELLED = object()


def approve_start(target):
    # 只由普通 GUI 的一次成功启动授权，独立诊断和 CLI 不走这里。
    global _selected, _startup_target
    _selected = None
    _startup_target = target


def _check_startup_target(target):
    global _startup_target
    approved = _startup_target
    if approved is None:
        return
    message = '启动后游戏客户端已变化，已停止任务。请重新点击开始。'
    if approved is _CANCELLED:
        raise hard_stop(message)
    if (target.hwnd, target.pid, target.started, os.path.normcase(target.path)) != (
            approved.hwnd, approved.pid, approved.started, os.path.normcase(approved.path)):
        # OK 此时已把待启动任务移入执行队列，拒绝后续任务复用这次授权。
        from ok import og
        _startup_target = _CANCELLED
        for task in tuple(getattr(og.executor, 'onetime_task_queue', ())):
            task.disable()
        raise hard_stop(message)


def integrity(pid):
    """只查 Windows 令牌完整性级别。PROCESS_QUERY_LIMITED_INFORMATION 和 TOKEN_QUERY。"""
    proc = win32api.OpenProcess(0x1000, False, pid)
    try:
        token = win32security.OpenProcessToken(proc, 8)
        try:
            sid = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)[0]
            return sid.GetSubAuthority(sid.GetSubAuthorityCount() - 1)
        finally:
            token.Close()
    finally:
        proc.Close()


def bind(hwnd, title, path, pid):
    global _selected
    _selected = None
    target = Window.identify(hwnd)
    if ((target.title, target.path, target.pid) != (title, path, pid)
            or target.cls != GAME_CLASS or target.title.strip() != 'SilverPalace'
            or Path(target.path).name.casefold() != GAME_EXE.casefold()):
        raise RuntimeError('游戏窗口身份不匹配，请重试连接。')
    _selected = target


def refresh_binding(capture):
    """只在新任务开始时跟随 OK 已重连的窗口；首次可在 WGC 就绪后懒绑定。"""
    global _selected, _startup_target
    from ok.util import win32_window
    from src.config import game_window
    hwnd, title, _, path = game_window(win32_window.find_all_visible_windows(), win32gui.GetClassName)
    if _selected is not None and os.path.normcase(path) != os.path.normcase(_selected.path):
        raise RuntimeError('游戏安装路径已改变，请重新打开助手确认绑定')
    if capture.hwnd_window.hwnd != hwnd or getattr(capture, 'capture_hwnd', 0) not in (0, hwnd):
        raise RuntimeError('WGC 正在重连游戏窗口，请等画面稳定后重新运行任务')
    target = Window.identify(hwnd)
    _check_startup_target(target)
    if _selected is None:
        if (target.title != title or target.title.strip() != 'SilverPalace'
                or target.cls != GAME_CLASS or target.pid <= 0
                or os.path.normcase(target.path) != os.path.normcase(path)
                or Path(target.path).name.casefold() != GAME_EXE.casefold()
                or target.pid != win32process.GetWindowThreadProcessId(hwnd)[1]):
            raise RuntimeError('窗口身份不匹配，未绑定游戏，未发送输入。')
        _selected = target
        _startup_target = None
        return
    if (target.title != title or target.cls != GAME_CLASS or target.pid <= 0
            or os.path.normcase(target.path) != os.path.normcase(path)
            or target.pid != win32process.GetWindowThreadProcessId(hwnd)[1]):
        raise RuntimeError('窗口身份已变化，未发送输入')
    _selected = target


def _check_relative_input(driver):
    # 旧前台驱动不提供后台标志。后台战斗仅在游戏处于前台时可转向。
    if (getattr(driver, 'window_pos', False) is True or getattr(driver, 'sync_cursor', False) is True
            or (getattr(driver, 'is_background', False) is True
                and win32gui.GetForegroundWindow() != driver.target)):
        raise hard_stop('转视角需要前台操作，请在左上角窗口菜单选择「前台键鼠」后重试。')


def _check_f10():
    from ok import og
    tapped = take_f10(getattr(getattr(og, 'executor', None), 'current_task', None))     # 按着时也取走，只停一次
    if tapped or win32api.GetAsyncKeyState(0x79) & 0x8000:  # F10
        raise hard_stop('按下 F10，停止本次前台操作')


def window_ready():
    """只读检查绑定窗口能否继续输入；不切前台、不发送输入。返回未就绪原因或 None。"""
    if _selected is None:
        raise RuntimeError('游戏未绑定，未发送输入')
    _check_f10()
    try:
        target = Window.identify(_selected.hwnd)
    except RuntimeError as error:
        return str(error)  # 最小化或暂时不可见
    if target != _selected:
        raise RuntimeError('窗口、进程或客户区发生变化，已停止输入。')
    if win32gui.GetForegroundWindow() != _selected.hwnd:
        return '游戏窗口不在前台'
    point = INTERRUPTIONS.blocked_point
    if point is not None:
        pos = win32gui.ClientToScreen(_selected.hwnd, point)
        if win32gui.WindowFromPoint(pos) != _selected.hwnd:
            return '目标位置仍被其他窗口遮挡'
    return None


def _position_lock(window):
    # 3.0.26 每 200ms 读一次位置。只串行化同一 WGC 窗口的刷新和临时移窗，
    # 防止框架把中间位置当成移出屏幕。归位后仍执行框架原有的完整检查。
    lock = vars(window).get('_oksp_position_lock')
    if lock is None:
        lock = threading.RLock()
        update = window.do_update_window_size

        def refresh(*args, **kwargs):
            with lock:
                # 只允许本次移窗留下的确切位置，不影响外部拖动、最小化或重建检查。
                entry = getattr(window, '_oksp_placed', None)
                if not entry or window.hwnd != entry[0] or not win32gui.IsWindow(entry[0]):
                    return update(*args, **kwargs)
                hwnd, rect = entry
                if win32gui.IsIconic(hwnd) or win32gui.GetWindowRect(hwnd) != rect:
                    return update(*args, **kwargs)
                bounds = window.monitors_bounds
                window.monitors_bounds = [*bounds, rect]
                try:
                    return update(*args, **kwargs)
                finally:
                    window.monitors_bounds = bounds

        window.do_update_window_size = refresh
        window._oksp_position_lock = lock
    return lock


class LiveInput(PynputInteraction):
    sync_cursor = False
    window_pos = False
    track_motion = False
    protect_mouse = False
    acting = False      # 正在做一次输入，由 one_action 记
    keys_cleared = False  # 这次接手期间见过松手，再按住时要重新提示
    is_background = False
    _walking = False
    _no_steal_focus = False
    _post = None
    _post_lock = None

    def __init__(self, capture, *, refresh=False, no_steal_focus=False, background=False, sync_cursor=False, window_pos=False):
        if _selected is None and not refresh:
            raise RuntimeError('游戏尚未绑定，未发送输入。请打开游戏窗口后重新运行任务，助手会自动识别并绑定。')
        if LOCK.exists():
            raise RuntimeError('上次领取结果未核实，已阻止重复操作。请先人工核账，见 README。')
        if not isinstance(capture, WindowsGraphicsCaptureMethod):
            raise RuntimeError('实机任务要求 WGC 截图，游戏窗口可能尚未连接成功，未发送输入。请确认游戏窗口可见且未最小化，然后重新运行任务。')
        if refresh:
            refresh_binding(capture)
        self.identity = _selected
        self.target = _selected.hwnd
        self.size = _selected.size
        self.is_background = bool(background)
        self.window_pos = self.is_background and window_pos
        self.sync_cursor = self.is_background and sync_cursor and not self.window_pos
        self._no_steal_focus = bool(no_steal_focus)
        self._post = None
        self._post_lock = threading.RLock()
        reason = unsupported_reason(self.size)
        if reason:
            raise RuntimeError(f'{reason}。未发送输入，也未改变分辨率。')
        self._training_scrolled = False
        self.pending = None
        self.check_window(capture.hwnd_window)
        try:
            if integrity(self.identity.pid) > integrity(os.getpid()):
                raise RuntimeError('游戏权限高于助手，未发送输入。请退出助手后以管理员身份运行。')
        except pywintypes.error as error:
            if error.winerror == 87:
                raise RuntimeError('游戏已重启，请等窗口重新连接后再启动任务') from error
            raise
        window = capture.hwnd_window
        try:
            super().__init__(capture, window, keep_on_top=False)
            self.point = None
            self._click_tol = 0
            if self.is_background or _advanced_enabled('前台点击使用 PostMessage（实验）'):
                if self.window_pos:
                    self._position_lock = _position_lock(window)
                sender = _PassivePostMessage if self.sync_cursor or self.window_pos else PostMessageInteraction
                self._post = sender(capture, window)
                self._post.mouse_pos = (self.size[0] // 2, self.size[1] // 2)
                self._post.bg_mouse_pos = (self.size[0] // 2, self.size[1] // 2)
            if not self.is_background and refresh and not self._no_steal_focus:
                self._wait_initial_foreground()
            self.check()
        except BaseException:
            # 构造未成功时，调用方拿不到实例来撤销注册。
            monitors = getattr(window, 'visible_monitors', ())
            if self._post is not None and self._post in monitors:
                monitors.remove(self._post)
            if self in monitors:
                monitors.remove(self)
            raise

    def begin_window_pos(self):
        self.track_motion = _advanced_enabled('WindowPos 鼠标增量跟随')
        from src.daily_flow.window_lease import default_lease_manager
        try:
            if not getattr(self.hwnd_window, '_oksp_placed', None):
                self._center_window()
            # 启动登录不持任务租约，沿用它原有的 on_destroy 收尾。
            self._center_on_destroy = not default_lease_manager().before_release(self._finish_window_pos)
        except BaseException:
            self.on_destroy()
            raise

    def _center_window(self):
        with self._position_lock:
            self.hwnd_window._oksp_placed = None
            if vars(self.hwnd_window).get('_oksp_pending') == self.target:
                self._settle_move()
                self.hwnd_window._oksp_pending = None
            from ok import og
            if (not host_input_ready(getattr(og, 'device_manager', None))
                    or self.capture.hwnd_window is not self.hwnd_window
                    or getattr(self.capture, 'capture_hwnd', 0) not in (0, self.target)):
                return
            self.check_window(self.hwnd_window)
            hwnd = self.target
            if win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED:
                return
            monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
            l, t, r, b = win32api.GetMonitorInfo(monitor)['Monitor']
            x, y, right, bottom = win32gui.GetWindowRect(hwnd)
            center = ((l+r-(right-x))//2, (t+b-(bottom-y))//2)
            if (x, y) != center:
                win32gui.SetWindowPos(hwnd, 0, *center, 0, 0, self._position_flags)
                self.hwnd_window.x, self.hwnd_window.y = win32gui.ClientToScreen(hwnd, (0, 0))
                self.hwnd_window.do_update_window_size()
                self.check_window(self.hwnd_window)
                if win32gui.GetWindowRect(hwnd)[:2] != center:
                    raise hard_stop('WindowPos 无法居中，请检查游戏是否为普通窗口模式。')

    def _settle_move(self):
        """取消点击不能撤回异步移窗。它排在窗口自己的队列里，窗口连着应答两次，才说明已经执行过。

        看位置判断不了：请求可能晚到，玩家也可能先拖过窗口。只应答一次也不够，
        真的 Windows 上试 852 次，有 115 次请求还排在后面；应答两次以后都已执行。"""
        deadline = time.perf_counter() + .15
        try:
            for _ in range(2):
                left = round((deadline-time.perf_counter())*1000)
                if left <= 0:
                    raise TimeoutError
                win32gui.SendMessageTimeout(self.target, win32con.WM_NULL, 0, 0, win32con.SMTO_ABORTIFHUNG, left)
        except (pywintypes.error, TimeoutError) as error:
            raise hard_stop('WindowPos 移窗请求尚未完成，请检查游戏窗口后重试。') from error

    def _finish_window_pos(self):
        try:
            self._center_window()
        except Exception as error:
            if vars(self.hwnd_window).get('_oksp_pending'):
                raise
            logging.getLogger('ok').warning('WindowPos 结束时未能居中：%s', error)
        finally:
            self._remove_monitors()

    def on_destroy(self):
        if getattr(self, '_center_on_destroy', False) is True:
            self._center_on_destroy = False
            return self._finish_window_pos()
        self._remove_monitors()

    def _remove_monitors(self):
        monitors = getattr(self.hwnd_window, 'visible_monitors', ())
        if self._post is not None and self._post in monitors:
            monitors.remove(self._post)
        if self in monitors:
            monitors.remove(self)

    def _bg_lock(self):
        return self._post_lock if self._post_lock is not None else nullcontext()

    def _bg_pos(self):
        if self.point is not None:
            return tuple(self.point)
        return (self.size[0] // 2, self.size[1] // 2)

    def _key_controller(self, key):
        if self.is_background and self._post is not None:
            from ok.device.interaction_methods.keys import is_mouse_button
            k = str(key).lower()
            is_mouse = k in ('left', 'right', 'middle') or is_mouse_button(key)
            if is_mouse and not is_mouse_button(key):
                return _PostDevice(self._post, is_mouse=True, get_pos=self._bg_pos, lock=self._post_lock), k
            return _PostDevice(self._post, is_mouse=False, lock=self._post_lock), str(key)
        return super()._key_controller(key)

    def send_key(self, key, down_time=0.01):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock(), _post_button(self._post):
                self._post.send_key(key, down_time=down_time)
            return
        super().send_key(key, down_time=down_time)

    def send_key_down(self, key):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock(), _post_button(self._post, (False, key)):
                self._post.send_key_down(key, activate=False)
            return
        super().send_key_down(key)

    def send_key_up(self, key):
        if self.is_background and self._post is not None:
            with self._bg_lock(), _post_button(self._post, (False, key), release=True):
                self._post.send_key_up(key)
            return
        super().send_key_up(key)

    def move(self, x, y):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock():
                self._post.move(int(x), int(y))
                self.point = (int(x), int(y))
            return
        super().move(x, y)

    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=0.01, move=False, key="left"):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock(), _post_button(self._post):
                if x == -1 or y == -1:
                    x, y = self._bg_pos()
                # 后台模式绝不移动真实光标（SetCursorPos），避免干扰用户在其他窗口的操作。
                self._post.click(int(x), int(y), move_back=False, name=name, down_time=down_time, move=True, key=key)
            return
        super().click(x=x, y=y, move_back=move_back, name=name, down_time=down_time, move=move, key=key)

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock(), _post_button(self._post, (True, key)):
                if x == -1 or y == -1:
                    x, y = self._bg_pos()
                self._post.mouse_down(int(x), int(y), name=name, key=key)
            return
        super().mouse_down(x=x, y=y, name=name, key=key)

    def mouse_up(self, key="left"):
        if self.is_background and self._post is not None:
            with self._bg_lock(), _post_button(self._post, (True, key), release=True):
                self._post.mouse_up(key=key)
            return
        super().mouse_up(key=key)

    def scroll(self, x, y, scroll_amount):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock():
                self._post.scroll(int(x), int(y), scroll_amount)
            return
        super().scroll(x, y, scroll_amount)

    def _wait_initial_foreground(self):
        # 只有新任务的首次绑定允许请求一次前台。后续模块与执行中失焦默认直接停止。
        self._check_binding()
        deadline = time.monotonic() + 1.5
        if win32gui.GetForegroundWindow() != self.target:
            try:
                win32gui.SetForegroundWindow(self.target)
            except pywintypes.error as exc:
                from src.game_start import focus_window
                if not focus_window(self.target):
                    raise RuntimeError('Windows 未允许切到前台。请从助手窗口手动启动任务。') from exc
        since = None
        while True:
            self._check_binding()
            now = time.monotonic()
            if now >= deadline:
                raise RuntimeError('等待游戏窗口切换到前台超时，未发送输入。')
            if win32gui.GetForegroundWindow() != self.target:
                since = None
            elif since is None:
                since = now
            elif now - since >= .1:
                return
            time.sleep(min(.025, deadline-now))

    def _reclaim_foreground(self, *, timeout=0.8, force_top=False):
        """在启用「失焦自动抢回焦点」且无手动按键/F10 时，尝试把绑定游戏窗口拉回前台。"""
        self._check_binding()
        if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in MANUAL_KEYS):
            return False
        if win32gui.GetForegroundWindow() == self.target and not force_top:
            return True
        from src.game_start import focus_window
        focus_window(self.target)
        deadline = time.monotonic() + timeout
        while True:
            self._check_binding()
            if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in MANUAL_KEYS):
                return False
            if win32gui.GetForegroundWindow() == self.target:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(.025, max(0.0, deadline - time.monotonic())))

    def check_window(self, window):
        if (window.hwnd != self.target or (window.top_hwnd or window.hwnd) != self.target
                or window.top_offset_x or window.top_offset_y or Window.identify(self.target) != self.identity):
            raise RuntimeError('窗口、进程或客户区发生变化，已停止输入。')

    def _check_binding(self):
        _check_f10()
        self.check_window(self.hwnd_window)
        from ok import og
        if not host_input_ready(getattr(og, 'device_manager', None)):
            from src.daily_flow.actions import refused
            raise refused('WGC 截图目标已切换，停止本次前台操作')
        if getattr(self.capture, 'capture_hwnd', 0) not in (0, self.target):
            raise RuntimeError('WGC 截图目标已切换，停止本次前台操作')

    def check(self):
        self._check_binding()
        if self.is_background:
            return
        if win32gui.GetForegroundWindow() != self.target:
            if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in MANUAL_KEYS):
                raise hard_stop('窗口失焦时检测到手动按键或鼠标，停止输入。')
            # 不在持键路径内同步等待拉回焦点：先立即抛出 blocked 让外层松键，再由恢复阶段尝试拉回并走 2 秒新帧核对。
            reclaim = self._reclaim_foreground if _reclaim_enabled() else None
            raise blocked('所选窗口不在前台，已停止输入。', reclaim=reclaim)

    def clickable(self):
        self.check()
        if self.is_background:
            return True
        if held := self._any_input_held():
            raise hard_stop(f'检测到按键或鼠标按下（{held}），停止输入。')
        if self.point is not None:
            target_screen = win32gui.ClientToScreen(self.target, self.point)
            get_abs = getattr(self.capture, 'get_abs_cords', None)
            if get_abs is not None and tuple(get_abs(*self.point)) != target_screen:
                raise RuntimeError('坐标不一致')
            pos = win32gui.GetCursorPos()
            tol = getattr(self, '_click_tol', 0)
            if max(abs(pos[0] - target_screen[0]), abs(pos[1] - target_screen[1])) > tol:
                # 真实光标偏移可能是用户松键后的手动接管，不自动移回，立即停止。
                raise hard_stop('光标偏移，停止点击。')
            if (win32gui.WindowFromPoint(pos) != self.target
                    or win32gui.WindowFromPoint(target_screen) != self.target):
                reclaim = ((lambda: self._reclaim_foreground(force_top=True))
                           if _reclaim_enabled() and not any(win32api.GetAsyncKeyState(k) & 0x8000 for k in MANUAL_KEYS)
                           else None)
                # 先立即抛出 blocked 让外层松键，再由恢复阶段尝试置顶并重新识别新帧。
                raise blocked('目标被遮挡，停止点击。', self.point, reclaim=reclaim)
        return True

    def _any_input_held(self, ours=None):
        """返回按住的键名，排除程序自己正按着的那一个。"""
        held = '、'.join(name for key, name in INPUT_NAMES.items()
                        if key != ours and win32api.GetAsyncKeyState(key) & 0x8000)
        if not held:
            self.keys_cleared = True
        return held

    @staticmethod
    def _mouse_held():
        return any(win32api.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 4, 5, 6))

    @property
    def busy(self):
        """正在做一次输入，或有键、鼠标键按着（自己按的、玩家按的都算）。这时不插进别的输入，画面先交还正在做的事。"""
        return (self.acting or bool(self._post is not None and vars(self._post).get('_held_buttons'))
                or any(win32api.GetAsyncKeyState(k) & 0x8000 for k in HOLDABLE))

    def _wait_keys_clear(self, guard=None, *, retries=15, interval=.08, ours=None):
        if self.is_background and win32gui.GetForegroundWindow() != self.target:
            self.check()
            return False
        waited = False
        for attempt in range(retries + 1):
            self.check()
            if waited and guard is not None:
                guard()
            held = self._any_input_held() if ours is None else self._any_input_held(ours)
            if not held:
                return waited
            if attempt < retries:
                waited = True
                time.sleep(interval)
        raise hard_stop(f'检测到按键或鼠标持续按下（{held}），停止输入。')

    def _cursor_tol(self) -> int:
        return max(4, round(4 * self.size[0] / 1920))

    def _target_screen(self, client):
        target_screen = win32gui.ClientToScreen(self.target, client)
        if tuple(self.capture.get_abs_cords(*client)) != target_screen:
            raise RuntimeError('坐标不一致')
        if win32gui.WindowFromPoint(target_screen) != self.target:
            raise blocked('点击位置被遮挡，未点击。', client)
        return target_screen

    def _cursor_near(self, target_screen, tol):
        pos = win32gui.GetCursorPos()
        return (max(abs(pos[0] - target_screen[0]), abs(pos[1] - target_screen[1])) <= tol
                and win32gui.WindowFromPoint(pos) == self.target)

    def _settle_cursor(self, client, hover_wait, guard=None, *, max_attempts=6, retry_wait=.35):
        tol = self._cursor_tol()
        for attempt in range(max_attempts):
            self.point = None
            if attempt and guard is not None:
                guard()  # 光标被移开后先检查接管，再决定能不能挪回去
            self._wait_keys_clear(guard)
            self._target_screen(client)
            self.move(*client)
            self.point = client
            time.sleep(hover_wait)
            self.check()
            target_screen = self._target_screen(client)
            if self._cursor_near(target_screen, tol) and not self._any_input_held():
                if guard is not None:
                    guard()
                self.check()
                target_screen = self._target_screen(client)
                if not self._any_input_held() and self._cursor_near(target_screen, tol):
                    return True
            self.point = None
            if attempt == max_attempts - 1 and (held := self._any_input_held()):
                raise hard_stop(f'检测到按键或鼠标按下（{held}），停止输入。')
            if attempt < max_attempts - 1:
                # 给用户手部晃动留出缓冲时间，期间持续响应 F10 与切窗。
                for _ in range(max(1, round(retry_wait / .05))):
                    time.sleep(.05)
                    self.check()
        raise hard_stop('连续多次尝试归位光标仍发生偏移，停止点击。')

    @one_action
    def send_reward_esc(self, guard):
        # New modules only; old send()/confirmed() behavior unchanged.
        self.point = None
        guard()
        self._wait_keys_clear(guard)
        self.send_key('esc', down_time=.06)

    def send_reward_point(self, action, point, guard):
        # Caller has validated a same-frame target and reserved its journal entry.
        self.click_client(action, click_policy.check_reward(action, point), guard)

    def _idle_cursor(self, foreground, guard):
        # 只在移动前等待。期间保留任务取消、窗口租约和 F10 检查。
        for _ in range(10):
            before = win32gui.GetCursorPos()
            time.sleep(.1)
            guard()
            self.check()
            if not foreground or win32gui.GetForegroundWindow() != foreground:
                raise hard_stop('等待光标期间切窗，停止后台点击。')
            if not self._any_input_held() and win32gui.GetCursorPos() == before:
                return before
        raise hard_stop('鼠标或按键持续使用中，未移动光标。')

    @contextmanager
    def _sync_cursor(self, client, foreground, origin, active=None):
        goal = win32gui.ClientToScreen(self.target, client)
        if tuple(self.capture.get_abs_cords(*client)) != goal:
            raise hard_stop('后台点击坐标不一致，停止输入。')

        def idle_at(point):
            return (win32gui.GetForegroundWindow() == foreground and not self._any_input_held()
                    and win32gui.GetCursorPos() == point)

        other_window = foreground != self.target
        if other_window:
            # 桌面光标只用于同步和条件归位，消息始终使用已复核的客户区坐标。
            if (active and not active()) or win32gui.GetForegroundWindow() != foreground:
                raise hard_stop('鼠标保护已失效或前台窗口变化，未移动光标。')
            if self._mouse_held():
                raise _BusyBeforeMove
            origin = win32gui.GetCursorPos()
        elif active:
            # 保护刚开始时可能还有在途移动事件。只在移动前更新归位点，绝不重发点击。
            for _ in range(5):
                if not active() or win32gui.GetForegroundWindow() != foreground:
                    raise hard_stop('鼠标保护已失效或前台窗口变化，未移动光标。')
                origin = win32gui.GetCursorPos()
                if idle_at(origin):
                    break
                time.sleep(.005)
            else:
                raise hard_stop('光标或按键状态不稳定，未移动光标。')
            if not active():
                raise hard_stop('鼠标保护已失效，未移动光标。')
        elif not idle_at(origin):
            raise hard_stop('检测到手动接管，未移动光标。')
        try:
            # 仅同步位置，按下与松开始终由 PostMessage 发给游戏。
            super().move(*client)
            self._post.move(*client)
            time.sleep(.025)
            self.check()
            if win32gui.ClientToScreen(self.target, client) != goal:
                raise hard_stop('游戏窗口位置变化，停止后台点击。')
            if win32gui.GetForegroundWindow() != foreground:
                raise hard_stop('前台窗口变化，停止后台点击。')
            if active and not active():
                raise hard_stop('鼠标保护已失效，停止后台点击。')
            if not other_window and not idle_at(goal):
                raise hard_stop('游戏前台检测到手动输入，停止点击。')
            if other_window and win32gui.GetCursorPos() != goal:
                raise hard_stop('后台光标偏离目标，停止点击。')
            yield goal
            time.sleep(.04)
            if not other_window and not active and not idle_at(goal):
                raise hard_stop('点击后检测到手动接管，停止后续操作。')
        finally:
            if (goal != origin and win32gui.GetForegroundWindow() == foreground
                    and not self._mouse_held() and win32gui.GetCursorPos() == goal):
                win32api.SetCursorPos(origin)

    _position_flags = (win32con.SWP_NOSIZE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
                       | win32con.SWP_NOSENDCHANGING)

    @contextmanager
    def _sync_window(self, client, foreground, action=None, *, hover_only=False):
        """默认移窗跟随，增量模式在松开后再重放用户移动。任务结束统一居中。"""
        hwnd, window = self.target, self.hwnd_window
        motion = _mouse_guard(foreground, follow=True) if self.track_motion and not hover_only else nullcontext()
        with self._position_lock, motion:
            self.check()
            if win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED:
                raise hard_stop('WindowPos 需要非最大化的窗口模式。')
            placed = win32gui.GetWindowRect(hwnd)
            left, top, right, bottom = placed
            x, y = win32gui.ClientToScreen(hwnd, client)
            monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONULL)

            def align(*, checked=False, hover=False):
                nonlocal placed
                if not checked:
                    self.check_window(window)
                if not foreground or win32gui.GetForegroundWindow() != foreground:
                    raise hard_stop('WindowPos 前台窗口变化，停止移窗。')
                px, py = win32gui.GetCursorPos()
                dx, dy = px - x, py - y
                dest = (left + dx, top + dy, right + dx, bottom + dy)
                if (not monitor or win32api.MonitorFromPoint((px, py), 0) != monitor
                        or win32api.MonitorFromRect(dest, 0) != monitor):
                    raise hard_stop('WindowPos 需要鼠标和游戏位于同一显示器，停止移窗。')
                if win32gui.GetWindowRect(hwnd) != placed:
                    raise hard_stop('WindowPos 窗口已被移动，停止移窗。')
                if dest != placed:
                    win32gui.SetWindowPos(hwnd, 0, dest[0], dest[1], 0, 0,
                                          self._position_flags | win32con.SWP_ASYNCWINDOWPOS)
                    window._oksp_pending = hwnd
                if hover:
                    # 异步请求与框架悬停重叠，按下前仍须确认实际落位。
                    self._post.activate(hwnd)
                    self._post.move(*client)
                    time.sleep(.010)
                if dest != placed:
                    deadline = time.perf_counter() + .030
                    actual = win32gui.GetWindowRect(hwnd)
                    while actual == placed and time.perf_counter() < deadline:
                        _check_f10()
                        time.sleep(.001)
                        actual = win32gui.GetWindowRect(hwnd)
                    placed = actual
                    if placed != dest or win32gui.ClientToScreen(hwnd, client) != (px, py):
                        raise hard_stop('WindowPos 窗口未对齐，请使用普通窗口模式。')
                    window._oksp_pending = None
                    window._oksp_placed = (hwnd, placed)
                    # 失焦且负坐标时框架不会更新原点，下一次点击仍须核对客户区。
                    window.x, window.y = win32gui.ClientToScreen(hwnd, (0, 0))

            align(checked=True, hover=True)
            self.check()
            if any(item[0] != hwnd for item in window.hwnds):
                raise hard_stop('WindowPos 点击目标变化，取消点击。')
            if hover_only:
                yield
                return
            stop = threading.Event()
            errors = []

            moving = threading.Lock()
            samples = []

            def align_button(message):
                with moving:
                    try:
                        if errors:
                            raise errors[0]
                        self.check()
                        # 身份检查可能耗时，在检查之后才读鼠标。移窗期间偏移则最多再追一次。
                        started = time.perf_counter()
                        for attempt in range(2):
                            align(checked=attempt == 0)
                            px, py = win32gui.GetCursorPos()
                            drift = max(abs(px-x-placed[0]+left), abs(py-y-placed[1]+top))
                            if drift <= 3:
                                break
                        samples.append(('按下' if message == win32con.WM_LBUTTONDOWN else '松开',
                                        round((time.perf_counter()-started)*1000, 1), drift))
                        if drift > 3:
                            raise hard_stop('WindowPos 鼠标与目标偏差过大，停止点击。')
                    except Exception as error:
                        if message == win32con.WM_LBUTTONDOWN:
                            raise
                        # 已按下时必须先向原窗口发送松开，再报告跟随失败。
                        if not errors:
                            errors.append(error)
                        stop.set()

            def follow():
                try:
                    until = time.monotonic() + .18
                    while not stop.wait(.002) and time.monotonic() < until:
                        if win32api.GetAsyncKeyState(win32con.VK_F10) & 0x8000:
                            return
                        with moving:
                            if stop.is_set():
                                return
                            align()
                except Exception as error:
                    errors.append(error)

            tracker = None
            if not self.track_motion:
                tracker = threading.Thread(target=follow, name='WindowPos')
                tracker.start()
            try:
                yield align_button
                # 框架已经投递松开消息，给游戏留出一帧再恢复用户移动。
                time.sleep(.020 if self.track_motion else .015)
            finally:
                if tracker:
                    stop.set()
                    tracker.join()
                logging.getLogger('ok').info('WindowPos %s %s 校准(阶段,毫秒,偏差像素) %s', action, client, samples)
            if errors:
                raise errors[0]
            self.check()

    @one_action
    def click_client(self, action, point, guard):
        target = click_policy.check_point(point)
        # guard 通过 point 判断是否已悬停。不得把上次的光标位置当作本次落位。
        self.point = None
        guard()
        self._wait_keys_clear(guard)
        client = click_policy.to_client(target, self.size)
        background = getattr(self, 'is_background', False)
        sync_cursor = background and self.sync_cursor
        window_pos = background and self.window_pos
        protect = background and self.protect_mouse
        timing = click_policy.timing(action, target[1], fast_ui=True, background=background,
                                     sync_cursor=sync_cursor, protect_mouse=protect, window_pos=window_pos)
        app_thread = None
        origin = None
        protect_sync = protect and sync_cursor
        physical_hover = sync_cursor or window_pos

        def verify_hover(expected):
            guard()
            if self.point != expected:
                raise hard_stop('后台悬停目标已改变，停止输入。')
            if win32gui.GetForegroundWindow() != foreground:
                raise hard_stop('前台窗口变化，停止后台点击。')
            if foreground == self.target and self._any_input_held():
                raise hard_stop('检测到手动输入，停止后台点击。')

        self._click_tol = 0
        try:
            if not background:
                self._settle_cursor(client, timing.hover, guard, retry_wait=timing.retry)
                self._click_tol = self._cursor_tol()
                if getattr(self, '_post', None) is None:
                    self.click(name=action, down_time=timing.hold)
                    return
            else:
                self.check()
                if self._post is None or any(item[0] != self.target for item in self.hwnd_window.hwnds):
                    raise hard_stop('后台点击目标不唯一，停止输入。')
                if tuple(self.capture.get_abs_cords(*client)) != win32gui.ClientToScreen(self.target, client):
                    raise hard_stop('后台点击坐标不一致，停止输入。')
                foreground = win32gui.GetForegroundWindow()
                if sync_cursor and not protect_sync and foreground == self.target:
                    origin = self._idle_cursor(foreground, guard)
                if timing.app_settle and foreground != self.target:
                    # 框架 try_activate 只通知窗口；另向已绑定游戏通知应用状态，不改变桌面焦点。
                    if not foreground:
                        raise hard_stop('切窗中，停止后台点击。')
                    thread = win32process.GetWindowThreadProcessId(foreground)[0]
                    if not thread or win32gui.GetForegroundWindow() != foreground:
                        raise hard_stop('前台窗口变化，停止后台点击。')
                    self._post.post(win32con.WM_ACTIVATEAPP, 1, thread, hwnd=self.target)
                    app_thread = thread
                    time.sleep(timing.app_settle)
                    self.check()
                with self._bg_lock():
                    self._post.try_activate(force=True)
                    if physical_hover:
                        # 只预发消息，等光标或窗口落位后再用 point 触发复读或登记提交。
                        self._post.move(*client)
                    else:
                        self.move(*client)
                time.sleep(timing.hover)
            # 复核画面和启动鼠标钩子期间也可能开始拖动。等待时必须先解除保护。
            for attempt in range(4):
                if sync_cursor and foreground != self.target:
                    for _ in range(80):
                        if not self._mouse_held():
                            break
                        self.check()
                        if win32gui.GetForegroundWindow() != foreground:
                            raise hard_stop('等待鼠标释放时前台窗口变化，未移动光标。')
                        time.sleep(.025)
                    else:
                        raise hard_stop('鼠标拖动或按住超过两秒，未移动光标。')
                if background:
                    verify_hover(None if physical_hover else client)
                self.clickable()
                if any(item[0] != self.target for item in self.hwnd_window.hwnds):
                    raise hard_stop('存在其他候选窗口，停止 PostMessage 点击。')
                try:
                    with self._bg_lock(), (_mouse_guard(foreground) if protect_sync else nullcontext()) as active:
                        if window_pos:
                            sync = self._sync_window(client, foreground, action)
                        elif sync_cursor:
                            sync = self._sync_cursor(client, foreground, origin, active)
                        else:
                            sync = nullcontext()
                        with sync as placement:
                            if physical_hover:
                                self.point = client
                                verify_hover(client)
                                self.clickable()
                                if any(item[0] != self.target for item in self.hwnd_window.hwnds):
                                    raise hard_stop('存在其他候选窗口，停止 PostMessage 点击。')
                                if active and not active():
                                    raise hard_stop('鼠标保护已失效，停止后台点击。')
                                if sync_cursor and (win32gui.GetCursorPos() != placement
                                                    or win32gui.ClientToScreen(self.target, client) != placement):
                                    raise hard_stop('后台光标偏离目标，停止点击。')
                            with _post_button(self._post, hovered=background, strict_click=not background,
                                              align_button=placement if window_pos else None):
                                self._post.click(*client, name=action, down_time=timing.hold, move=False)
                    break
                except _BusyBeforeMove:
                    if attempt == 3:
                        raise hard_stop('鼠标键反复占用，未移动光标。') from None
                    time.sleep(.05)
            if app_thread:
                time.sleep(timing.hover)
        finally:
            self._click_tol = 0
            if app_thread and win32gui.GetForegroundWindow() != self.target:
                self.check_window(self.hwnd_window)
                self._post.post(win32con.WM_ACTIVATEAPP, 0, app_thread, hwnd=self.target)

    @one_action
    def training_turn(self, direction, guard, *, divisor=1):
        step = training_units(direction)
        if step is None or divisor not in (1, 2, 4, 8, 16) or not supported_size(self.size):
            raise RuntimeError('历练视角方向、步长或尺寸不明')
        turn(self, round(step/divisor), guard)
        return 'turned'

    @one_action
    def center_cursor(self, units, guard):
        """转视角前把光标放到窗口正中，确认停稳、没有按着键，正中和落点都没有被别的窗口盖住；不成立就不转。

        等 .07 秒：玩家动过鼠标以后，隔得太近的几次横移只有头一次被放大，前后转得不一样，见 view_turn。"""
        x, y = self.size[0]//2, self.size[1]//2
        if units == 0 and getattr(self, 'is_background', False) is True and self._post is not None:
            # 红藤读牌、复核结算仅需移开悬停，不转向，不接管桌面光标。
            guard()
            try:
                if self.window_pos:
                    with self._bg_lock(), self._sync_window((x, y), win32gui.GetForegroundWindow(), hover_only=True):
                        time.sleep(.07)
                else:
                    self.move(x, y)
                    time.sleep(.07)
            finally:
                self.point = None
            guard()
            self.check()
            return
        _check_relative_input(self)
        self._settle_cursor((x, y), .07, guard)
        self.point = None
        if win32gui.WindowFromPoint(win32gui.ClientToScreen(self.target, (x+units, y))) != self.target:
            raise RuntimeError('转向落点被其他窗口遮挡，未调整视角')

    @one_action
    def weekly_scan_turn(self, guard, units=600):
        """周本战后转动视角：真正连续按住右键，每 6ms 发 20 单位。

        用户手动验证过的连续转动手感来自旧调试脚本：RightDown 后持续发相对
        位移，而不是 ``hotel_turn_step`` 那样拆成分片。这里复用同样的输入，
        但每次发事件前都调用 guard，并在 finally 中确保右键松开。默认 600
        单位是扫视一段；找光球偏轴时也按实测偏差传入更短的同向连续位移，
        让镜头一次平滑滑到位，而非按固定档位分段跳转。
        """
        _check_relative_input(self)
        if not supported_size(self.size):
            raise RuntimeError('周本平滑转向尺寸不明')
        if not isinstance(units, int) or not units or abs(units) > 900 or units % 20:
            raise RuntimeError('周本平滑转向步长无效')
        w, h = self.size
        center = (w // 2, h // 2)
        self.point = None
        guard()
        self._wait_keys_clear(guard)
        self.move(*center)
        time.sleep(.05)
        dest = win32gui.ClientToScreen(self.target, center)
        if (self.capture.hwnd_window is not self.hwnd_window
                or win32gui.WindowFromPoint(dest) != self.target):
            raise RuntimeError('周本平滑转向起点被遮挡，未调整视角')
        if win32gui.GetCursorPos() != dest:
            raise RuntimeError('周本平滑转向鼠标未回中，未调整视角')
        guard()
        win32api.mouse_event(win32con.MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
        try:
            for _ in range(abs(units) // 20):
                guard()
                win32api.mouse_event(win32con.MOUSEEVENTF_MOVE,
                                     20 if units > 0 else -20, 0, 0, 0)
                time.sleep(.006)
        finally:
            win32api.mouse_event(win32con.MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
        guard()
        time.sleep(.12)
        return 'turned'

    @one_action
    def weekly_scan_for_glow(self, guard, observe, *, max_units=WEEKLY_SCAN_MAX_UNITS, progress=None):
        """原地连续转一整圈找白光；取帧/识别在调用线程，鼠标在独立线程同步连续走。

        旧实机 helper 的做法：一次 RIGHTDOWN 后按时钟配速连续发相对位移，直到
        ``observe`` 返回非 None 或走满 ``max_units``；不能每转 600 单位就松手、
        等待识别再转下一段。每个事件前仍执行生产 guard，异常或完成都在 finally
        释放右键，鼠标线程的错误原样抛给调用方。回中只发生在鼠标抵达右边界时。
        """
        _check_relative_input(self)
        if not supported_size(self.size):
            raise RuntimeError('周本连续扫描尺寸不明')
        if (not callable(observe) or not isinstance(max_units, int)
                or not 0 < max_units <= WEEKLY_SCAN_MAX_UNITS):
            raise RuntimeError('周本连续扫描参数无效')
        w, h = self.size
        row = h // 2
        start = (round(WEEKLY_SCAN_START_X * w / 1920), row)
        right = round(WEEKLY_SCAN_RECENTER_X * w / 1920)
        start_screen = win32gui.ClientToScreen(self.target, start)
        recenter_screen_x = win32gui.ClientToScreen(self.target, (right, row))[0]
        self.point = None
        guard()
        self._wait_keys_clear(guard)
        self.move(*start)
        time.sleep(.05)
        if (self.capture.hwnd_window is not self.hwnd_window
                or win32gui.WindowFromPoint(start_screen) != self.target):
            raise RuntimeError('周本连续扫描起点被遮挡，未调整视角')
        if win32gui.GetCursorPos() != start_screen:
            raise RuntimeError('周本连续扫描鼠标未到起点，未调整视角')
        guard()
        stop_event = threading.Event()
        # 重连中断取帧时，调用方也能在松开右键后读到实际转过的距离。
        state = {} if progress is None else progress
        state['moved'] = 0
        worker_error = [None]

        def rotate():
            try:
                _weekly_scan_rotate(
                    guard=guard, max_units=max_units, start_pos=start_screen,
                    recenter_x=recenter_screen_x, stop_event=stop_event, state=state,
                    emit=win32api.mouse_event, cursor_pos=win32gui.GetCursorPos,
                    move_cursor=win32api.SetCursorPos)
            except BaseException as exc:  # 原样交回调用线程，含 F10/失焦/输入错误
                worker_error[0] = exc
                stop_event.set()

        rotator = threading.Thread(target=copy_context().run, args=(rotate,), name='ok-sp-weekly-smooth-scan', daemon=True)
        rotator.start()
        point = None
        observer_error = None
        try:
            while rotator.is_alive() and not stop_event.is_set():
                point = observe()
                if point is not None:
                    stop_event.set()
                    break
        except BaseException as exc:
            observer_error = exc
        finally:
            stop_event.set()
            rotator.join(timeout=1.0)
        if rotator.is_alive():
            # stop_event 已置位，再等待一个短窗口；仍不退出则强制松开并报告错误。
            rotator.join(timeout=.5)
            win32api.mouse_event(win32con.MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
            raise RuntimeError('周本连续扫描线程未按时停止，已松开右键')
        if worker_error[0] is not None:
            raise worker_error[0]
        if observer_error is not None:
            raise observer_error
        return point

    @one_action
    def weekly_look_up(self, guard):
        """周本战后稍抬视角：两次共约 1400 像素；仍能看见地板和屋顶缺口，不把镜头抬到只见天花板。"""
        _check_relative_input(self)
        if not supported_size(self.size):
            raise RuntimeError('周本抬头尺寸不明')
        w, h = self.size
        step = round(700 * h / 1080)
        tol = max(5, round(10 * w / 1920))
        self.point = None
        for _ in range(2):
            guard()
            self._wait_keys_clear(guard)
            launch = (w // 2, round(h * .68))
            dest = win32gui.ClientToScreen(self.target, launch)
            if (self.capture.hwnd_window is not self.hwnd_window
                    or tuple(self.capture.get_abs_cords(*launch)) != dest
                    or win32gui.WindowFromPoint(dest) != self.target):
                raise RuntimeError('周本抬头回中坐标核对失败或被遮挡，未调整视角')
            self.move(*launch)
            time.sleep(.05)
            actual = win32gui.GetCursorPos()
            if any(abs(a - b) > tol for a, b in zip(actual, dest)):
                raise RuntimeError('周本抬头鼠标回中未确认，未调整视角')
            win32api.mouse_event(win32con.MOUSEEVENTF_MOVE, 0, -step, 0, 0)
            guard()
            time.sleep(.1)
        return 'looked_up'

    @one_action
    def hotel_turn_step(self, step, guard):
        """按相对步长分片平滑转动旅馆视角；每片<=60且间隔20ms落入引擎线性区，撞边先安全回位再续发。"""
        _check_relative_input(self)
        if type(step) is not int or step == 0 or abs(step) > 1600 or not supported_size(self.size):
            raise RuntimeError('旅馆视角步长或尺寸不明')
        import win32con
        w, h = self.size
        scaled, max_chunk = step*2, 120  # 一步两个鼠标单位；转多少度和窗口多大无关，不按宽度缩放
        sign = 1 if scaled > 0 else -1
        remaining = abs(scaled)
        chunks = []
        while remaining > 0:
            part = min(remaining, max_chunk)
            chunks.append(sign * part)
            remaining -= part
        self.point = None

        def near(first, second):
            return all(abs(x-y) <= 5 for x, y in zip(first, second))

        def inspect_cursor():
            guard()
            self.clickable()
            pos = win32gui.GetCursorPos()
            x, y = win32gui.ScreenToClient(self.target, pos)
            if not (0 <= x < w and 0 <= y < h):
                raise RuntimeError('鼠标已离开游戏客户区，未调整视角')
            if win32gui.WindowFromPoint(pos) != self.target:
                raise RuntimeError('鼠标所在位置被其他窗口遮挡，未调整视角')
            return pos, x

        for i, chunk in enumerate(chunks):
            pos, x = inspect_cursor()
            if not 0 <= x + chunk < w:
                launch = (w // 4 if chunk > 0 else (w * 3) // 4, h // 2)
                dest = win32gui.ClientToScreen(self.target, launch)
                if (self.capture.hwnd_window is not self.hwnd_window
                        or tuple(self.capture.get_abs_cords(*launch)) != dest):
                    raise RuntimeError('鼠标回中坐标核对失败，未调整视角')
                if not near(inspect_cursor()[0], pos) or win32gui.WindowFromPoint(dest) != self.target:
                    raise RuntimeError('鼠标位置变化或回中点被遮挡，未调整视角')
                self.move(*launch)
                pos, x = inspect_cursor()
                if not near(pos, dest):
                    raise RuntimeError('鼠标回中未确认，未继续调整视角')

            actual, actual_x = inspect_cursor()
            if not near(actual, pos):
                raise RuntimeError('校验期间鼠标位置变化超过 5 像素，未调整视角')
            if not 0 <= actual_x + chunk < w:
                return 'edge_retry'
            if win32gui.WindowFromPoint((actual[0] + chunk, actual[1])) != self.target:
                raise RuntimeError('转向落点被其他窗口遮挡，未调整视角')
            win32api.mouse_event(win32con.MOUSEEVENTF_MOVE, chunk, 0, 0, 0)
            guard()
            if i + 1 < len(chunks):
                time.sleep(.016)
        return 'turned'

    @one_action
    def view_turn(self, units, guard, *, observing=False, down=0):
        """发一次移动转视角：units 横着，右正左负；down 竖着，下正上负。按着方向键跑动时也能用。observing 表示程序正按住右键观察。

        转多少度跟移动量、镜头灵敏度成正比；玩家动过鼠标以后还会被游戏放大约 4.2 倍，见 turn_rate。
        连着转时两次之间至少隔 .05 秒，否则后面几次按没放大算，前后不一样。
        """
        _check_relative_input(self)
        check_view_turn(units, self.size, down)
        import win32con
        self.point = None
        guard()
        self.check()
        if held := self._any_input_held(win32con.VK_RBUTTON if observing else None):
            raise hard_stop(f'检测到按键或鼠标按下（{held}），停止输入。')
        middle = self.size[0]//2, self.size[1]//2
        home = win32gui.ClientToScreen(self.target, middle)
        if tuple(self.capture.get_abs_cords(*middle)) != home:
            raise RuntimeError('坐标不一致')
        if win32gui.WindowFromPoint(home) != self.target:
            raise blocked('游戏画面中央被遮挡，未转动视角。', middle)
        win32api.mouse_event(win32con.MOUSEEVENTF_MOVE, units, down, 0, 0)
        win32api.SetCursorPos(home)  # 游戏只认移动量；光标放回游戏中央，不留在别的窗口上

    def hotel_steer(self, step, guard):
        """按住 W 走门期间的轻量单次水平纠偏（<=60），无 sleep 阻塞。"""
        _check_relative_input(self)
        if type(step) is not int or step == 0 or abs(step) > 60 or not supported_size(self.size):
            raise RuntimeError('旅馆行进微调步长或尺寸不明')
        return self.hotel_turn_step(step, guard)

    def training_scroll(self, point, guard):
        """仅下翻一次潜质探索列表。调用方重新识别卡片，本操作不点选。"""
        if self._training_scrolled:
            raise RuntimeError('本次已下翻历练列表，不重复滚动')
        if (not supported_size(self.size) or not isinstance(point, tuple) or len(point) != 2
                or not all(type(n) is int for n in point)
                or not (1120 <= point[0] < 1190 and 650 <= point[1] < 690)):
            raise RuntimeError('历练滚动位置超出已确认区域')
        self._scroll_once(point, guard, training=True)

    def hotel_scroll(self, guard, ticks, still_list):
        """城中大事左栏。每格检查标题和光标，整组后由任务重读目录。"""
        if type(ticks) is not int or not 1 <= ticks <= 3 or not callable(still_list):
            raise RuntimeError('旅馆滚动范围或目录复核无效')
        return self._scroll_once((190,740), guard, ticks=ticks, still_list=still_list)

    def option_scroll(self, guard):
        """大世界里的互动列表下移一项。"""
        return self._scroll_once((960, 540), guard)

    def goal_scroll(self, guard, ticks, still_list):
        """历练页「培养目标」列表。每格检查页面和光标，调用方重读列表，本操作不点选。"""
        if type(ticks) is not int or not 1 <= ticks <= 3 or not callable(still_list):
            raise RuntimeError('培养目标滚动范围或列表复核无效')
        return self._scroll_once((900,650), guard, ticks=ticks, still_list=still_list)

    @one_action
    def _scroll_once(self, point, guard, *, training=False, ticks=1, still_list=None, upward=False):
        point = client_point(point, self.size)
        if self.is_background:
            for i in range(ticks):
                guard()
                self._wait_keys_clear(guard)
                if still_list and not still_list():
                    return i
                guard()
                self.check()
                if training:
                    self._training_scrolled = True
                self.scroll(*point, 1 if upward else -1)
                time.sleep(.045)
            return ticks
        tol = self._cursor_tol()

        def check_binding():
            target_screen = win32gui.ClientToScreen(self.target, point)
            if (self.capture.hwnd_window is not self.hwnd_window
                    or tuple(self.capture.get_abs_cords(*point)) != target_screen
                    or win32gui.WindowFromPoint(target_screen) != self.target):
                raise RuntimeError('滚动窗口、坐标或遮挡状态变化')
            return target_screen

        self.point = None
        guard()
        check_binding()
        try:
            for i in range(ticks):
                if i == 0:
                    self._settle_cursor(point, .09)
                else:
                    time.sleep(.045)
                for _ in range(6):
                    if still_list and not still_list():
                        return i
                    guard()
                    waited = self._wait_keys_clear(guard)
                    target_screen = check_binding()
                    rehomed = False
                    if not self._cursor_near(target_screen, tol):
                        self._settle_cursor(point, .045)
                        rehomed = True
                    if waited or rehomed:
                        continue
                    break
                else:
                    raise hard_stop('滚动前状态持续变动，停止滚动。')
                if training:
                    self._training_scrolled = True
                self.point = point
                self._click_tol = tol
                try:
                    self.scroll(*point, 1 if upward else -1)
                finally:
                    self._click_tol = 0
            return ticks
        finally:
            self._click_tol = 0
            self.point = None

    def activity_keys(self, keys, seconds, guard, release_when=None):
        if keys == ('space',):
            allowed = seconds in (.07, .95) or (seconds == 1.1 and release_when is not None)
        elif keys in (('f',), ('1',), ('2',), ('3',)):
            allowed = (seconds == .06 and release_when is None
                       or keys == ('f',) and seconds == 2.2 and callable(release_when))  # QTE 按住
        elif keys == ('esc',):
            allowed = seconds == .06 and release_when is None
        elif keys in (('a',), ('d',)):
            allowed = seconds == .12 and release_when is None
        elif keys == ('s',):
            allowed = 0 < seconds <= 1.2 and (release_when is None or callable(release_when))
        elif keys in (('w',), ('w', 'a'), ('w', 'd')) and release_when is not None:
            allowed = callable(release_when) and 0 < seconds <= 6.
        elif keys == ('w', 'shift') and release_when is not None:
            # 周本领奖需要一次持续按住 Shift+W 走到光球（上限 12 秒）；
            # 其余方向长按仍保持原有 6 秒上限，不扩大奔跑授权。
            allowed = callable(release_when) and 0 < seconds <= 12.
        else:
            allowed = keys in (('w',), ('w', 'a'), ('w', 'd'), ('w', 'shift')) and 0 < seconds <= .12
        if not allowed:
            raise RuntimeError('不支持的操作')
        LiveInput._guarded_activity_keys(self, keys, seconds, guard, release_when)

    @one_action
    def activity_tap_during_hold(self, key, guard, *, down_time=.06):
        """在本模块自己用 activity_keys 长按期间点按一个独立键。

        普通 activity_keys(('f',)) 会先走 _wait_keys_clear；它会把本模块仍按着的
        W/Shift 当成人为输入拒绝。实机手动操作（2026-12-22 21:39:43）确认：
        持续按住 W+Shift 时连续点 F 可以先出现领奖面板。这里使用同一套带回收的
        hold_keys，仍逐次执行 guard；但按下前仍核对物理按键与前台窗口，玩家
        自己按住 F、1/2/3、鼠标键中的任意一个（包括与本次点按键不同的交叉
        组合）或窗口变化时必须在发送输入前拒绝。
        """
        from src.daily_flow.key_runtime import (ACTIVITY_TAP_VKS, activity_tap_during_hold,
                                               check_activity_tap)
        check_activity_tap(key, down_time)

        def before_press():
            if self.is_background and self._post is not None:
                return
            # 只在首次按下前查：自己按下后 GetAsyncKeyState 也会报告本次自动
            # 点按的键，持键期间再查会自触发。W/Shift 不在自动点按集合内。
            if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in ACTIVITY_TAP_VKS):
                raise RuntimeError('检测到手动按键，停止活动输入')
            self.check()

        activity_tap_during_hold(self._key_controller, key, guard, down_time=down_time,
                                 before_press=before_press)

    @one_action
    def run(self, keys, seconds, guard, release_when):
        """按住方向键跑到 release_when 成立或时间到；横着、斜着跑都不带动镜头。"""
        check_run(keys, seconds, release_when)
        self.point = None
        guard()
        self._wait_keys_clear(guard)
        if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in (32, 65, 68, 70, 83, 87)):
            raise RuntimeError('检测到手动按键，停止活动输入')
        from src.daily_flow.key_runtime import hold_keys
        hold_keys(self._key_controller, keys, seconds, guard, release_when)

    @one_action
    def _guarded_activity_keys(self, keys, seconds, guard, release_when):
        self.point = None
        guard()
        if keys == ('space',) and seconds == .07 and self._walking:
            # 只在自己按着 W 的回调里跳。玩家有操作就停，不等松键后再跳。
            manual = MANUAL_KEYS + (16, 32, 65, 68, 70, 83, 0x79)
        else:
            self._wait_keys_clear(guard)
            manual = (32, 65, 68, 70, 87, 83) if keys == ('s',) else (32, 65, 68, 70, 87)
        if keys in (('1',), ('2',), ('3',), ('f',)):
            manual += (49, 50, 51, 16, 17, 18)
        if ((not self.is_background or win32gui.GetForegroundWindow() == self.target)
                and any(win32api.GetAsyncKeyState(k) & 0x8000 for k in manual)):
            raise RuntimeError('检测到手动按键，停止活动输入')
        from src.daily_flow.key_runtime import hold_keys
        if keys in (('w','a'), ('w','d')) and release_when is not None:
            # W 先按后松。侧向只参与起步，异常路径两键独立释放。
            from contextlib import ExitStack
            with ExitStack() as held:
                keyboard,code = self._key_controller('w')
                guard()
                held.callback(keyboard.release,code)
                keyboard.press(code)
                end = time.monotonic()+seconds
                side = held.enter_context(ExitStack())
                keyboard,code = self._key_controller(keys[1])
                guard()
                side.callback(keyboard.release,code)
                keyboard.press(code)
                until = time.monotonic()+.065
                while time.monotonic()<end:
                    guard()
                    if time.monotonic()>=until:
                        side.close()
                    if release_when():
                        break
                    time.sleep(.005)
            return
        if keys == ('w',) and release_when is not None:
            def look():
                self._walking = True
                try:
                    return release_when()
                finally:
                    self._walking = False
            hold_keys(self._key_controller, keys, seconds, guard, look)
        else:
            hold_keys(self._key_controller, keys, seconds, guard, release_when)
