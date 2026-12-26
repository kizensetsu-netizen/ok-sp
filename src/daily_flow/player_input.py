"""玩家最近一次键盘或鼠标输入。只读系统记录，不发送输入。"""
import ctypes
import threading
import time
from collections import deque


def f10_down():
    """读取实时辅助的急停键，只认当前按住的状态。"""
    import win32api
    return bool(win32api.GetAsyncKeyState(0x79) & 0x8000)


class _LastInput(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_uint), ('dwTime', ctypes.c_uint)]


def last_input_tick():
    """最后一次输入的系统时刻（毫秒）。只用来比较前后是否变化。"""
    info = _LastInput(ctypes.sizeof(_LastInput), 0)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
    return info.dwTime


def player_idle():
    """距最后一次键盘或鼠标输入的秒数。"""
    return ((ctypes.windll.kernel32.GetTickCount() - last_input_tick()) & 0xffffffff) / 1000


class _Device(ctypes.Structure):
    _fields_ = [('page', ctypes.c_ushort), ('usage', ctypes.c_ushort), ('flags', ctypes.c_uint), ('target', ctypes.c_void_p)]


class _Header(ctypes.Structure):
    _fields_ = [('type', ctypes.c_uint), ('size', ctypes.c_uint), ('device', ctypes.c_void_p), ('param', ctypes.c_void_p)]


class _Mouse(ctypes.Structure):
    _fields_ = [('flags', ctypes.c_ushort), ('buttons', ctypes.c_uint), ('raw', ctypes.c_uint),
                ('x', ctypes.c_long), ('y', ctypes.c_long), ('extra', ctypes.c_uint)]


class _Keyboard(ctypes.Structure):
    _fields_ = [('code', ctypes.c_ushort), ('flags', ctypes.c_ushort), ('reserved', ctypes.c_ushort),
                ('key', ctypes.c_ushort), ('message', ctypes.c_uint), ('extra', ctypes.c_uint)]


class _Data(ctypes.Union):
    _fields_ = [('mouse', _Mouse), ('keyboard', _Keyboard)]


class _Input(ctypes.Structure):
    _fields_ = [('header', _Header), ('data', _Data)]


class PlayerInput:
    """接手期间留意玩家亲手的键盘和鼠标操作，持续操作才算要接管，碰一两下不算。

    用系统的原始输入（Raw Input），不装钩子、不拦截、不改动输入。SendInput 等程序模拟的输入没有设备句柄，
    因此助手自己的按键不会被算作玩家操作。精确式触摸板和部分远程控制软件也没有设备句柄，认不出来。"""
    HOLD = .4         # 按键或鼠标键按住这么久算接管
    TAPS, SPAN = 3, 1.5  # 或 SPAN 秒内按下 TAPS 次
    TURN, STEP, GAP = .25, 200, .15  # 或鼠标连续移动 TURN 秒且累计 STEP；停顿超过 GAP 重新算
    IGNORED = (0x77, 0x79)  # F8、F10 另有用途
    BUTTONS = (1, 4, 0x10, 0x40, 0x100)  # 各鼠标键按下的标志，松开为其两倍

    def __init__(self):
        self._touched = False
        self.any_input = False  # 设置页连一次轻触也要让开，战斗仍按持续操作判断
        self.clicked = False
        self.held = {}
        self.taps = deque(maxlen=self.TAPS)
        self.moved = 0
        self.move_from = self.move_last = 0.
        self.window = None
        self.ready = threading.Event()

    def feed(self, item, now):
        """处理一条原始输入。"""
        if not item.header.device:
            return
        if item.header.type == 1:
            self.any_input = True
            key = item.data.keyboard
            if key.key not in self.IGNORED:
                self._press(('key', key.key), not key.flags & 1, now)
        elif item.header.type == 0:
            mouse = item.data.mouse
            self.any_input |= bool(mouse.buttons or mouse.x or mouse.y)
            for button in self.BUTTONS:
                if mouse.buttons & button:
                    self._press(('mouse', button), True, now)
                if mouse.buttons & button*2:
                    self._press(('mouse', button), False, now)
                    self.clicked |= button == 1
            distance = abs(mouse.x) + abs(mouse.y)
            if distance:
                if now - self.move_last > self.GAP:
                    self.move_from, self.moved = now, 0
                self.move_last = now
                self.moved += distance
                self._touched |= now - self.move_from >= self.TURN and self.moved >= self.STEP

    def _press(self, key, down, now):
        if not down:
            began = self.held.pop(key, now)
            self._touched |= now - began >= self.HOLD
        elif key not in self.held:  # 按住时系统会反复报告按下，只算一次
            self.held[key] = now
            self.taps.append(now)
            self._touched |= len(self.taps) == self.TAPS and now - self.taps[0] <= self.SPAN

    def acting(self, now=None):
        """玩家是否在持续操作。成立后一直为真，由外层让开后重新开始。"""
        now = time.monotonic() if now is None else now
        self._touched |= any(now - began >= self.HOLD for began in list(self.held.values()))
        return self._touched

    touched = property(lambda self: self.acting())

    def take_click(self):
        """玩家是否点过左键。游戏会把这次松开当成普攻松开，助手须重新按住。"""
        clicked, self.clicked = self.clicked, False
        return clicked

    def _receive(self, hwnd, message, wparam, lparam):
        item, size = _Input(), ctypes.c_uint(ctypes.sizeof(_Input))
        read = ctypes.windll.user32.GetRawInputData
        read.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
        if 0 < read(lparam, 0x10000003, ctypes.byref(item), ctypes.byref(size), ctypes.sizeof(_Header)) < 0xffffffff:
            self.feed(item, time.monotonic())
        import win32gui
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def _listen(self):
        import win32con
        import win32gui
        name = f'ok-sp-player-input-{id(self)}'
        kind = win32gui.WNDCLASS()
        kind.lpszClassName = name
        kind.lpfnWndProc = {0x00FF: self._receive, win32con.WM_DESTROY: lambda *_: win32gui.PostQuitMessage(0) or 0}
        try:
            win32gui.RegisterClass(kind)
            self.window = win32gui.CreateWindowEx(0, name, name, 0, 0, 0, 0, 0, win32con.HWND_MESSAGE, 0, 0, None)
            devices = (_Device*2)(_Device(1, 2, 0x100, self.window), _Device(1, 6, 0x100, self.window))
            if not ctypes.windll.user32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(_Device)):
                raise ctypes.WinError()
            self.working = True
        finally:
            self.ready.set()
        win32gui.PumpMessages()
        devices = (_Device*2)(_Device(1, 2, 1, None), _Device(1, 6, 1, None))
        ctypes.windll.user32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(_Device))
        win32gui.UnregisterClass(name, None)

    working = False

    def __enter__(self):
        threading.Thread(target=self._listen, name='PlayerInput', daemon=True).start()
        self.ready.wait(2)
        if not self.working:  # 听不到玩家操作就不能保证让开，宁可不接手
            raise RuntimeError('无法监听玩家的键盘鼠标，未接手')
        return self

    def __exit__(self, *_):
        import win32con
        import win32gui
        win32gui.PostMessage(self.window, win32con.WM_CLOSE, 0, 0)
