"""向已确认的 Windows 游戏客户区派发前台输入。"""
from contextlib import nullcontext
from dataclasses import dataclass
import os
from pathlib import Path
import threading
import time

import psutil
import pywintypes
import win32api
import win32gui
import win32process
import win32security
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.device.interaction_methods.pynput import PynputInteraction

from src.config import GAME_CLASS, GAME_EXE, host_input_ready
from src.daily_flow import click_policy
from src.daily_flow.camera_turn import check_run, check_view_turn, training_units, turn
from src.daily_flow.key_runtime import one_action
from src.daily_flow.window_retry import INTERRUPTIONS, blocked, hard_stop
from src.daily_flow.journal import LEGACY_ESTATE_PENDING_PATH as LOCK
from src.resolution import client_point, supported_size, unsupported_reason


# 失焦时仍按着这些键或鼠标，视为用户主动操作（如 Alt+Tab、点别处），不自动继续。
# 不含任务自身可能按住的 W/A/D/Shift/空格。
MANUAL_KEYS = (1, 2, 4, 17, 18, 27, 91, 92)
INPUT_NAMES = {1: '鼠标左键', 2: '鼠标右键', 4: '鼠标中键', 16: 'Shift', 17: 'Ctrl', 18: 'Alt',
               27: 'Esc', 91: '左 Win 键', 92: '右 Win 键'}
# 能按住的鼠标键、功能键、字母和数字，程序会按的都在里面。不含日文键盘上松开后仍显示按着的切换键。
HOLDABLE = (1, 2, 4, 5, 6, 8, 9, 13, 16, 17, 18, 27, *range(32, 93))
RECLAIM_FOCUS_SWITCH = '失焦自动抢回焦点'


def _reclaim_enabled():
    try:
        from ok import og
        return og.global_config.get_config('高级').get(RECLAIM_FOCUS_SWITCH) is True
    except Exception:
        return False


class _PostDevice:
    """将 ok-script PostMessageInteraction 包装成 pynput 风格的 press/release 设备（后台战斗不移动物理光标）。"""

    def __init__(self, post, is_mouse=False, get_pos=None, lock=None):
        self._post = post
        self._is_mouse = is_mouse
        self._get_pos = get_pos
        self._lock = lock

    def _activate(self):
        # SilverPalace (UnrealWindow) 在失焦后台需先收到 WM_ACTIVATE(WA_ACTIVE) 才会处理后续输入。
        try:
            self._post.try_activate(force=True)
        except Exception:
            pass

    def press(self, code):
        with (self._lock if self._lock is not None else nullcontext()):
            self._activate()
            if self._is_mouse:
                x, y = self._get_pos() if self._get_pos is not None else (-1, -1)
                self._post.mouse_down(x, y, key=code)
            else:
                self._post.send_key_down(code, activate=False)

    def release(self, code):
        with (self._lock if self._lock is not None else nullcontext()):
            self._activate()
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


def window_ready():
    """只读检查绑定窗口能否继续输入；不切前台、不发送输入。返回未就绪原因或 None。"""
    if _selected is None:
        raise RuntimeError('游戏未绑定，未发送输入')
    if win32api.GetAsyncKeyState(0x79) & 0x8000:  # F10
        raise hard_stop('按下 F10，停止本次前台操作')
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


class LiveInput(PynputInteraction):
    acting = False      # 正在做一次输入，由 one_action 记
    keys_cleared = False  # 这次接手期间见过松手，再按住时要重新提示
    is_background = False
    _walking = False
    _no_steal_focus = False
    _post = None
    _post_lock = None

    def __init__(self, capture, *, refresh=False, no_steal_focus=False, background=False):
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
            if self.is_background:
                from ok.device.interaction_methods.post_message import PostMessageInteraction
                self._post = PostMessageInteraction(capture, window)
                self._post.mouse_pos = (self.size[0] // 2, self.size[1] // 2)
                self._post.bg_mouse_pos = (self.size[0] // 2, self.size[1] // 2)
            elif refresh and not self._no_steal_focus:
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

    def on_destroy(self):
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
            with self._bg_lock():
                try:
                    self._post.try_activate(force=True)
                except Exception:
                    pass
                self._post.send_key(key, down_time=down_time)
            return
        super().send_key(key, down_time=down_time)

    def send_key_down(self, key):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock():
                try:
                    self._post.try_activate(force=True)
                except Exception:
                    pass
                self._post.send_key_down(key, activate=False)
            return
        super().send_key_down(key)

    def send_key_up(self, key):
        if self.is_background and self._post is not None:
            with self._bg_lock():
                try:
                    self._post.try_activate(force=True)
                except Exception:
                    pass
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
            with self._bg_lock():
                if x == -1 or y == -1:
                    x, y = self._bg_pos()
                try:
                    self._post.try_activate(force=True)
                except Exception:
                    pass
                # 后台模式绝不移动真实光标（SetCursorPos），避免干扰用户在其他窗口的操作。
                self._post.click(int(x), int(y), move_back=False, name=name, down_time=down_time, move=True, key=key)
            return
        super().click(x=x, y=y, move_back=move_back, name=name, down_time=down_time, move=move, key=key)

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        if self.is_background and self._post is not None:
            self.check()
            with self._bg_lock():
                if x == -1 or y == -1:
                    x, y = self._bg_pos()
                try:
                    self._post.try_activate(force=True)
                except Exception:
                    pass
                self._post.mouse_down(int(x), int(y), name=name, key=key)
            return
        super().mouse_down(x=x, y=y, name=name, key=key)

    def mouse_up(self, key="left"):
        if self.is_background and self._post is not None:
            with self._bg_lock():
                try:
                    self._post.try_activate(force=True)
                except Exception:
                    pass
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
        if win32api.GetAsyncKeyState(0x79) & 0x8000:  # F10
            raise hard_stop('按下 F10，停止本次前台操作')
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

    @property
    def busy(self):
        """正在做一次输入，或有键、鼠标键按着（自己按的、玩家按的都算）。这时不插进别的输入，画面先交还正在做的事。"""
        return self.acting or any(win32api.GetAsyncKeyState(k) & 0x8000 for k in HOLDABLE)

    def _wait_keys_clear(self, guard=None, *, retries=15, interval=.08):
        if self.is_background and win32gui.GetForegroundWindow() != self.target:
            self.check()
            return False
        waited = False
        for attempt in range(retries + 1):
            self.check()
            if waited and guard is not None:
                guard()
            held = self._any_input_held()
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

    @one_action
    def click_client(self, action, point, guard):
        target = click_policy.check_point(point)
        # guard 通过 point 判断是否已悬停。不得把上次的光标位置当作本次落位。
        self.point = None
        guard()
        self._wait_keys_clear(guard)
        client = click_policy.to_client(target, self.size)
        timing = click_policy.timing(action, target[1], fast_ui=True)
        self._settle_cursor(client, timing.hover, guard, retry_wait=timing.retry)
        self._click_tol = self._cursor_tol()
        try:
            self.click(name=action, down_time=timing.hold)
        finally:
            self._click_tol = 0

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
        self._settle_cursor((x, y), .07, guard)
        self.point = None
        if win32gui.WindowFromPoint(win32gui.ClientToScreen(self.target, (x+units, y))) != self.target:
            raise RuntimeError('转向落点被其他窗口遮挡，未调整视角')

    @one_action
    def hotel_turn_step(self, step, guard):
        """按相对步长分片平滑转动旅馆视角；每片<=60且间隔20ms落入引擎线性区，撞边先安全回位再续发。"""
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
    def _scroll_once(self, point, guard, *, training=False, ticks=1, still_list=None):
        point = client_point(point, self.size)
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
                    self.scroll(*point, -1)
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
        else:
            allowed = keys in (('w',), ('w', 'a'), ('w', 'd'), ('w', 'shift')) and 0 < seconds <= .12
        if not allowed:
            raise RuntimeError('不支持的操作')
        LiveInput._guarded_activity_keys(self, keys, seconds, guard, release_when)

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
        if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in manual):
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
