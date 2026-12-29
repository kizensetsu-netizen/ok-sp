"""Host-side adapter that lets ok-sp tasks drive the game in a Windows child session.

Every frame and input is forwarded to the project agent inside the child session.
This module never sends input from the host desktop. Before every action it asks
the agent for fresh window, foreground, pointer and manual-key state; unknown or
conflicting state raises RuntimeError before input is dispatched. The agent also
re-checks foreground/occlusion/manual keys under the same host call and refuses
with a not-sent error rather than reactivating a window.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
import os
import threading
import time

from src.child_session_transport import (
    AgentChanged, InputNotSent, InputUnclear, _CLIENT_MEMBERS, _ready_connection, _send_once, _send_release,
)
from src.child_start import F10_VK, _f10_pressed
from src.child_title import TITLE_ENTRY_TASKS, _task_needs_title_entry
from src.daily_flow import click_policy
from src.config import GAME_CLASS, GAME_EXE, child_selected
from src.daily_flow.actions import default_lease_manager, refused
from src.daily_flow.camera_turn import check_run, check_view_turn, training_units, turn
from src.daily_flow.journal import LEGACY_ESTATE_PENDING_PATH as LOCK
from src.daily_flow.key_runtime import one_action
from src.daily_flow.window_retry import INTERRUPTIONS, UNCLEAR_INPUT, hard_stop
from src.estate_run import BONUS, ESC, INCOME, TARGETS, button
from src.launcher_readonly import LAUNCHER_EXES, LAUNCHER_NAMES, launcher_edition, launcher_edition_conflict
from src.resolution import client_point, supported_size, unsupported_reason
from src.start_queue import onetime_tasks as _onetime_tasks
# 保留子会话和旧回放入口使用的名称。
from src.title_readonly import (
    TITLE_BUTTON_TEXT, TITLE_ENTRY_CENTER, TITLE_LOAD_TIMEOUT, TITLE_OCR_THRESHOLD,
    task_start_page as _task_start_page,
    title_entry_snapshot as _title_entry_snapshot,
    title_screen as _title_screen,
)

# 标题的唤醒和确认点击每个游戏进程各一次，用法见 src/child_title.py。这里列出阻止重复点击的字段：先后各个适配器读写同一份字典，不做复制，
# 所以点击还在等应答时断开或切换，旧任务稍后写入的结果也不会丢。读写都在执行器线程，下一个任务总在写入之后。
# 会放行任务的 _ok_title_entered_pid 和 _ok_title_entered_by 不能放进来：关闭后的适配器才写入的「已进入」不可信。
TITLE_RECORD = ("_ok_title_started_pid", "_ok_title_started_at", "_ok_title_seen_pid", "_ok_title_prompt_pid",
                "_ok_title_wake_pid", "_ok_title_clicked_pid")
CHILD_SESSION = "ChildSession"  # OK 中截图方式和输入方式共用的名字
AUTO_START_GAME = "auto_start_game"  # configs/child_session.json 里的开关，OK 自己没有这一项

_KEY_VK = {"space": 32, "w": 87, "a": 65, "d": 68, "s": 83, "q": 81, "e": 69, "f": 70, "v": 86, "m": 77,
           "1": 49, "2": 50, "3": 51, "4": 52,
           "shift": 16, "lshift": 160, "rshift": 161, "ctrl": 17, "alt": 18, "esc": 27, "f2": 113}
_WATCH_FIRST = ("f2", "1", "v", "m")  # 旧 agent 不查这些键有没有被玩家按着；它没有报告会查时不发送
_BUTTON_VK = {"left": 1, "right": 2, "middle": 4, "mouse4": 5, "mouse5": 6, "xbutton1": 5, "xbutton2": 6}
_MOUSE_NAMES = ("left", "right", "middle", "mouse4", "mouse5", "xbutton1", "xbutton2")

# 周本战后白光扫描：与 LiveInput 同参数、同语义。子会话里每次相对位移都是一次
# 受控的 agent 调用，仍按同一时钟配速走连续行程，观察线程在位移之间取帧。
WEEKLY_SCAN_SPEED = 1166.67
WEEKLY_SCAN_MAX_UNITS = 18000
WEEKLY_SCAN_START_X = 40
WEEKLY_SCAN_RECENTER_X = 1880


def _norm_key(key):
    if not isinstance(key, str):
        raise RuntimeError("不支持的按键")
    value = key.strip().lower()
    if value not in _KEY_VK and value not in _MOUSE_NAMES:
        raise RuntimeError(f"不支持的按键: {key}")
    return value


def _vk(key):
    key = _norm_key(key)
    return _KEY_VK.get(key, _BUTTON_VK.get(key, 0))


def _key_vks(key):
    if key == "shift":
        return {16, 160}
    if key == "ctrl":
        return {17, 162}
    if key == "alt":
        return {18, 164}
    return {_KEY_VK[key]}


def _latched_f10():
    """小窗已经记下这一轮按过 F10。松手以后子会话仍要停，不能只看此刻还按着没有。"""
    try:
        from ok import og
    except Exception:
        return False
    from src.daily_flow.player_input import stopped_by_f10
    task = getattr(getattr(og, 'executor', None), 'current_task', None)
    return bool(stopped_by_f10(getattr(task, 'within', None) or task))


class DriverRetired(InputNotSent):
    """截图方式已切换或断开，这个驱动不再有效。"""


MANUAL_INPUT = "检测到手动按键或鼠标操作，停止子会话输入"


def _timed_out(exc):
    while exc is not None:
        if isinstance(exc, TimeoutError):
            return True
        exc = exc.__cause__
    return False


@dataclass(frozen=True)
class WindowIdentity:
    hwnd: int
    pid: int
    agent_pid: int
    session: int
    exe: str
    title: str
    cls: str
    elevated: bool


class ChildInputBase:
    """Shared guarded primitives; mixin is used by plain and estate drivers."""
    is_child_session = True
    acting = False  # 正在做一次输入，由 one_action 记

    def __init__(self, adapter, *, estate=False):
        self._switch_seq = _switch_seq()  # 之后只要切换过，即使切回来，这个驱动也不再发送
        self.adapter = adapter
        self.capture = adapter.capture
        self.hwnd_window = adapter.capture.hwnd_window
        if LOCK.exists():
            raise RuntimeError("上次领取结果未核实，已阻止重复操作。请先人工核账，见 README。")
        self._estate = estate
        self._lock = threading.RLock()
        self._held_keys = set()
        self._held_buttons = set()
        self._stalled = set()  # 松开时 agent 超时未应答的键，恢复应答前不反复等待
        self._replaced = None  # 松开时发现 agent 已更换的 AgentChanged；记录保留给适配器处理
        self._unclear = None  # 结果不明的命令名；之后本驱动不再发送输入
        self._closed = False
        self._training_scrolled = False
        self.point = None
        self.pending = None
        probe = self._probe()
        self._validate_basic(probe)
        size = (int(probe["width"]), int(probe["height"]))
        reason = unsupported_reason(size)
        if reason:
            raise RuntimeError(f"子会话{reason}。")
        self.size = size
        self.identity = WindowIdentity(int(probe["hwnd"]), int(probe["game_pid"]),
                                      int(probe["agent_pid"]), int(probe["session"]),
                                      str(probe["game_exe"]), str(probe["title"]).strip(),
                                      str(probe["game_class"]), bool(probe["elevated"]))
        if (self.identity.exe.casefold() != GAME_EXE.casefold() or self.identity.cls != GAME_CLASS
                or self.identity.title != "SilverPalace" or self.identity.pid <= 0):
            raise RuntimeError("子会话窗口身份与白银之城不匹配，未发送输入。")
        self._validate_probe(probe)
        self._watched = frozenset(probe.get("watched") or ())  # 换了 agent 会停止，记一次即可
        self.target = self.hwnd_window.hwnd
        self.hwnd_window.visible_monitors.append(self)
        try:
            # A fresh task checks foreground without activating or moving the cursor.
            self.check()
            from ok import og
            handover = getattr(getattr(og, "executor", None), "_ok_run_handover", None)
            if handover is not None and handover.stopped():  # 任务取得驱动之前按过 F10
                raise hard_stop("按下 F10，停止本次前台操作")
        except BaseException:
            if self in self.hwnd_window.visible_monitors:
                self.hwnd_window.visible_monitors.remove(self)
            self.release_all(suppress=True)
            raise

    @contextmanager
    def _guarded(self):
        """持锁执行一次输入或核验；异常退出时先松开本驱动按住的键和按钮。

        嵌套时外层不会重复等待：已松开的不再登记，超时未应答的记在 _stalled。
        """
        with self._lock:
            try:
                yield
            except BaseException as exc:
                if self._held_keys or self._held_buttons:
                    self.release_all(suppress=True)
                if isinstance(exc, DriverRetired):
                    raise refused(str(exc), DriverRetired) from exc
                raise

    # ---- agent access ----
    def _call(self, cmd, **kwargs):
        # 关闭或切换后只允许释放：销毁可能发生在另一线程的核验与按下之间。
        if cmd not in ("key_up", "mouse_up"):
            if self._closed:
                raise DriverRetired("子会话输入驱动已关闭。")
            if self._switch_seq != _switch_seq() or not _ok_active_child_adapter(self.adapter):
                raise DriverRetired("截图方式已切换或尚未就绪，这个子会话驱动不再发送输入。")
        if cmd in ("ok_probe", "key_up", "mouse_up"):  # 只读核验和松开可以安全重复
            try:
                if cmd == "ok_probe":
                    reply = self.adapter.client.call(cmd, **kwargs)
                else:
                    reply = _send_release(self.adapter.client, self.identity, cmd, kwargs)
            except AgentChanged:
                raise
            except Exception as exc:
                raise RuntimeError(f"子会话命令 {cmd} 失败: {exc}") from exc
            if not isinstance(reply, dict) or reply.get("error"):
                raise RuntimeError(f"子会话命令 {cmd} 被拒绝: {reply}")
        else:
            if self._unclear:
                raise InputNotSent("上一次子会话输入结果不明，本驱动不再发送输入。")
            kwargs["expected_window"] = dict(hwnd=self.identity.hwnd, game_pid=self.identity.pid,
                                             width=self.size[0], height=self.size[1])
            try:
                reply = _send_once(self.adapter.client, self.identity, cmd, kwargs)
                if not isinstance(reply, dict):
                    raise InputUnclear(f"子会话命令 {cmd} 结果不明: {reply}")
                error = reply.get("error")
                if error and str(error).startswith("not sent:"):
                    raise InputNotSent(f"子会话命令 {cmd} 被拒绝: {error}")
                if error:
                    raise InputUnclear(f"子会话命令 {cmd} 执行出错，结果不明: {error}")
                if reply.get("ok") is not True or reply.get("window_checked") is not True:
                    raise InputUnclear(f"子会话命令 {cmd} 结果不明，未确认窗口核对结果。")
            except InputUnclear:
                self._unclear = cmd
                hard_stop(UNCLEAR_INPUT)  # 迟到的操作可能落在后面的画面上，整轮不再继续
                raise
        self._stalled.clear()
        return reply

    def _need_watched(self, name):
        if _KEY_VK[name] not in self._watched:
            raise RuntimeError("子会话 agent 还是旧版本，未按键")  # 处理办法在 failure.KNOWN

    def _own_call(self, held, name, cmd, **kwargs):
        """按下前先登记。确定未按下时撤销登记，不去松开用户正按着的同一个键。"""
        if name in _WATCH_FIRST:
            self._need_watched(name)
        held.add(name)
        try:
            self._call(cmd, **kwargs)
        except InputNotSent:
            held.discard(name)
            raise

    def _press_call(self, cmd, button, **kwargs):
        """agent 在一次命令内按下并松开；失败或回执丢失时视为仍按住，由 _guarded 释放。"""
        if button in self._held_buttons:
            raise RuntimeError(f"鼠标按钮 {button} 已按住，拒绝重复按下")
        self._own_call(self._held_buttons, button, cmd, **kwargs)
        self._held_buttons.discard(button)

    def _probe(self, x=None, y=None):
        kwargs = {}
        if x is None and y is None and self.point is not None:
            # clickable()/check() re-probe after move() while self.point holds the
            # destination. The agent only returns point_clear/cursor_at_point when
            # given a target, so without this the destination is never checked.
            x, y = self.point
        if x is not None and y is not None:
            kwargs = {"x": int(x), "y": int(y)}
        return self._call("ok_probe", **kwargs)

    def _validate_basic(self, probe):
        if not isinstance(probe, dict):
            raise RuntimeError("子会话状态未知，停止输入。")
        if probe.get("error") or probe.get("match_count") != 1 or not probe.get("exists"):
            raise RuntimeError("子会话游戏窗口不存在、隐藏、最小化或匹配不唯一，停止输入。")
        hwnd = int(probe.get("hwnd") or 0)
        if (not hwnd or probe.get("target_matches_spec") is not True
                or hwnd not in (probe.get("match_hwnds") or [])):
            raise RuntimeError("子会话游戏窗口身份不明，停止输入。")
        if not probe.get("visible") or probe.get("iconic"):
            raise RuntimeError("子会话游戏窗口不可见，停止输入。")
        if int(probe.get("session") or -1) <= 0 or int(probe.get("agent_pid") or 0) <= 0:
            raise RuntimeError("子会话状态不明，停止输入。")
        if not probe.get("elevated"):
            raise RuntimeError("子会话 agent 未以管理员权限运行，无法可靠操作游戏。")

    def _validate_probe(self, probe):
        self._validate_basic(probe)
        if probe.get("window_binding") is not True:
            raise InputNotSent("窗口身份不匹配，未绑定游戏，未发送输入")
        if int(probe.get("session") or -1) != self.identity.session or int(probe.get("agent_pid") or 0) != self.identity.agent_pid:
            raise RuntimeError("子会话或 agent 已切换，请重启任务。")
        if (int(probe.get("hwnd") or 0) != self.identity.hwnd
                or int(probe.get("game_pid") or 0) != self.identity.pid
                or str(probe.get("game_exe") or "").casefold() != self.identity.exe.casefold()
                or str(probe.get("game_class") or "") != self.identity.cls
                or str(probe.get("title") or "").strip() != self.identity.title
                or (int(probe.get("width") or 0), int(probe.get("height") or 0)) != self.size):
            raise RuntimeError("子会话窗口身份或客户区已变化，停止输入。")

    def _forbid_manual(self, probe, allowed_vk=()):
        if F10_VK in (probe.get("down") or []):
            raise RuntimeError("按下 F10，停止本次子会话操作")
        allowed = set(allowed_vk)
        for vk in probe.get("down") or []:
            if vk not in allowed:
                raise RuntimeError(MANUAL_INPUT)

    def _require_front(self, probe, *, check_blocked=True, held=None):
        self._validate_probe(probe)
        if probe.get("safety_stop"):
            raise RuntimeError("子会话 agent 已触发安全停止（F10、失焦或人工输入），请重新启动任务")
        if _f10_pressed() or _latched_f10():
            raise RuntimeError("按下 F10，停止本次子会话操作")
        if not probe.get("foreground"):
            raise RuntimeError("子会话游戏窗口不在前台，已停止输入。")
        allowed = set()
        for key in (self._held_keys if held is None else held):
            allowed |= _key_vks(key)
        for button in self._held_buttons:
            allowed.add(_BUTTON_VK[button])
        # F10 is always an independent stop.
        if F10_VK in (probe.get("down") or []):
            raise RuntimeError("按下 F10，停止本次子会话操作")
        if check_blocked:
            self._forbid_manual(probe, allowed)

    def _needs_pointer(self):
        # Before an absolute move the pointer may legitimately be outside the game.
        return self.point is not None or bool(self._held_buttons)

    def _require_pointer(self, probe):
        if not probe.get("cursor_inside") or not probe.get("cursor_on_game"):
            raise RuntimeError("子会话鼠标不在游戏客户区或位置被遮挡，停止输入。")
        if self.point is not None and not probe.get("cursor_at_point"):
            raise RuntimeError("子会话光标偏移或目标被遮挡，停止点击。")
        if self._held_buttons and self.point is not None and not probe.get("point_clear"):
            raise RuntimeError("子会话拖拽目标被遮挡，停止输入。")

    def check(self):
        with self._guarded():
            if self._closed:
                raise DriverRetired("子会话输入驱动已关闭。")
            probe = self._probe()
            self._require_front(probe)
            if self._needs_pointer():
                self._require_pointer(probe)
            return True

    def clickable(self):
        return self.check()

    def _release_one(self, held, name, cmd):
        try:
            self._call(cmd, key=name)
        except Exception as exc:
            if _timed_out(exc):
                self._stalled.add(name)
            self._replaced = exc if isinstance(exc, AgentChanged) else None
            raise
        held.discard(name)

    def held_names(self):
        return sorted(self._held_keys | self._held_buttons)

    @property
    def busy(self):
        """约定见 LiveInput.busy。有人在子会话里按着键时，动手前的核对本来就会停下。"""
        return self.acting or bool(self.held_names())

    def release_all(self, suppress=False, *, retry_stalled=False):
        errors = []
        with self._lock:
            for held, cmd in ((self._held_keys, "key_up"), (self._held_buttons, "mouse_up")):
                for name in sorted(held):
                    if name in self._stalled and not retry_stalled:
                        errors.append(RuntimeError(f"agent 未应答，{name} 可能仍按住"))
                        continue
                    try:
                        self._release_one(held, name, cmd)
                    except Exception as exc:
                        errors.append(exc)
            if not self._held_buttons:
                self.point = None
        if errors and not suppress:
            raise RuntimeError(f"子会话按键释放失败: {errors[0]}")
        return not errors

    def on_destroy(self):
        self._closed = True
        try:
            # 之后没有任务再持有这个驱动，失败时再试一次；agent 超时未应答的键不再等第二遍。
            if not self.release_all(suppress=True, retry_stalled=True):
                self.release_all(suppress=True)
        finally:
            self.point = None

    def _send_key_hold(self, key, done):
        key = _norm_key(key)
        if key in _BUTTON_VK:
            raise RuntimeError("鼠标按钮必须通过 mouse_down/mouse_up 发送")
        with self._guarded():
            self.check()
            if key in self._held_keys:
                raise RuntimeError(f"按键 {key} 已按住，拒绝重复按下")
            self._own_call(self._held_keys, key, "key_down", key=key)
            done()
            self._release_key_locked(key)

    def _release_key_locked(self, key):
        self._release_locked(self._held_keys, key, "key_up")

    def _release_button_locked(self, button):
        self._release_locked(self._held_buttons, button, "mouse_up")

    def _release_locked(self, held, name, cmd):
        with self._guarded():
            if name in held:
                if name in self._stalled:
                    raise RuntimeError(f"子会话按键释放失败: agent 未应答，{name} 可能仍按住")
                self._release_one(held, name, cmd)
            if not self._held_buttons:
                self.point = None

    def send_key_down(self, key):
        key = _norm_key(key)
        if key in _BUTTON_VK:
            raise RuntimeError("鼠标按钮必须通过 mouse_down/mouse_up 发送")
        with self._guarded():
            self.check()
            if key in self._held_keys:
                raise RuntimeError(f"按键 {key} 已按住，拒绝重复按下")
            self._own_call(self._held_keys, key, "key_down", key=key)

    def send_key_up(self, key):
        key = _norm_key(key)
        if key in self._held_keys:
            self._release_key_locked(key)

    def back(self):
        self._press_key("esc", .06)

    def _press_key(self, key, down_time=.06):
        def hold():
            time.sleep(max(0, float(down_time)))
        self._send_key_hold(key, hold)

    def send_key(self, key, down_time=.06):
        self._press_key(key, down_time)

    def _button(self, key):
        if key not in _MOUSE_NAMES:
            raise RuntimeError(f"不支持的鼠标按钮: {key}")
        return {"xbutton1": "mouse4", "xbutton2": "mouse5"}.get(key, key)

    def _click_at(self, x, y, name=None, down_time=.06, key="left"):
        key = self._button(key)
        with self._guarded():
            if self._held_buttons:
                raise RuntimeError("鼠标按钮已按住，拒绝同时点击")
            self.point = None
            try:
                self.check()
                self._call("move", x=int(x), y=int(y))
                self.point = (int(x), int(y))
                time.sleep(.09)
                probe = self._probe(x, y)
                self._require_front(probe)
                if not probe.get("cursor_at_point") or not probe.get("point_clear") or not probe.get("cursor_on_game"):
                    raise RuntimeError("子会话点击目标未确认或已被遮挡，停止点击。")
                self._press_call("click", key, x=int(x), y=int(y), key=key, down_time=float(down_time))
            finally:
                if not self._held_buttons:
                    self.point = None
        return True

    def move(self, x, y):
        with self._guarded():
            if not self._held_buttons:
                # A new absolute move replaces a completed old target without
                # validating that stale coordinate. During a held drag the anchor
                # stays validated.
                self.point = None
            self.check()
            self._call("move", x=int(x), y=int(y))
            self.point = (int(x), int(y))
            if self._held_buttons:
                # 拖拽中移动被忽略或落点被遮挡时，在这里就停止并松开。
                self.check()

    def _move_for_action(self, x, y):
        w, h = self.size
        if not (0 <= x < w and 0 <= y < h):
            raise RuntimeError("鼠标目标超出子会话客户区")
        self._call("move", x=x, y=y)
        time.sleep(.09)
        probe = self._probe(x, y)
        self._require_front(probe)
        return probe

    def scroll(self, x, y, scroll_amount):
        with self._guarded():
            if not self._held_buttons:
                self.point = None
            try:
                self.check()
                x, y = int(x), int(y)
                probe = self._move_for_action(x, y)
                self.point = (x, y)
                if not probe.get("cursor_at_point") or not probe.get("point_clear") or not probe.get("cursor_on_game"):
                    raise RuntimeError("子会话滚动目标未确认或已被遮挡，停止滚动。")
                self._call("scroll", x=x, y=y, amount=int(scroll_amount))
            finally:
                if not self._held_buttons:
                    self.point = None

    def swipe(self, from_x, from_y, to_x, to_y, duration, settle_time=0):
        with self._guarded():
            if self._held_buttons:
                raise RuntimeError("鼠标按钮已按住，拒绝重复拖拽")
            self.point = None
            self.check()
            w, h = self.size
            src = (int(from_x), int(from_y))
            dst = (int(to_x), int(to_y))
            if not (0 <= src[0] < w and 0 <= src[1] < h and 0 <= dst[0] < w and 0 <= dst[1] < h):
                raise RuntimeError("拖拽目标超出子会话客户区")
            probe = self._move_for_action(*src)
            if not probe.get("cursor_at_point") or not probe.get("point_clear") or not probe.get("cursor_on_game"):
                raise RuntimeError("子会话拖拽起点未确认或已被遮挡")
            self.point = src
            try:
                self._press_call("swipe", "left", from_x=src[0], from_y=src[1], to_x=dst[0], to_y=dst[1],
                                 duration=float(duration) / 1000, settle_time=float(settle_time or 0))
            finally:
                self.point = None

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        key = self._button(key)
        with self._guarded():
            try:
                if key in self._held_buttons:
                    raise RuntimeError(f"鼠标按钮 {key} 已按住，拒绝重复按下")
                ix, iy = int(x), int(y)
                if (ix, iy) != (-1, -1):
                    if not self._held_buttons:
                        self.point = None
                    self.check()
                    probe = self._move_for_action(ix, iy)
                    if not probe.get("cursor_at_point") or not probe.get("point_clear") or not probe.get("cursor_on_game"):
                        raise RuntimeError("子会话鼠标按下目标未确认或已被遮挡")
                    self.point = (ix, iy)
                else:
                    # 在当前位置按下：光标必须在游戏内且未被遮挡。
                    self.check()
                    probe = self._probe()
                    self._require_front(probe)
                    self._require_pointer(probe)
                self._own_call(self._held_buttons, key, "mouse_down", key=key, x=ix, y=iy)
            finally:
                if not self._held_buttons:
                    self.point = None

    def mouse_up(self, key="left"):
        self._release_button_locked(self._button(key))

    def input_text(self, text):
        with self._guarded():
            self.check()
            self._call("input_text", text=str(text))

    # ---- controls used by ok-sp tasks ----
    @one_action
    def send_reward_esc(self, guard):
        self.point = None
        guard()
        self.clickable()
        self._press_key("esc", .06)

    def send_reward_point(self, action, point, guard):
        target = click_policy.check_reward(action, point, full_frame_as_area=True)
        self.click_client(action, target, guard)

    @one_action
    def click_client(self, action, point, guard, *, once=None):
        """once 是包住最后一次按下的上下文管理器：全部核验通过后才进入，用来在发送前登记只能点一次的操作。"""
        x, y = click_policy.check_point(point)
        if self._held_buttons:
            raise RuntimeError("鼠标按钮已按住，拒绝同时点击")
        self.point = None
        try:
            return self._click_client_locked(action, x, y, guard, once or nullcontext())
        finally:
            if not self._held_buttons:
                # Completed/aborted absolute click no longer owns a pending target;
                # idle guards/screenshots may see the cursor drift during animations.
                self.point = None

    def _click_client_locked(self, action, x, y, guard, once):
        guard()
        self.clickable()
        client = click_policy.to_client((x, y), self.size)
        timing = click_policy.timing(action, y)
        with self._guarded():
            self.check()
            self._call("move", x=client[0], y=client[1])
            self.point = client
            time.sleep(timing.hover)
            guard()
            self.clickable()
            probe = self._probe(client[0], client[1])
            self._require_front(probe)
            if not (probe.get("cursor_at_point") and probe.get("point_clear") and probe.get("cursor_on_game")):
                raise RuntimeError("子会话点击目标未确认或被遮挡，停止点击。")
            with once:
                self._press_call("click", "left", x=client[0], y=client[1], key="left", down_time=timing.hold)
        return True

    @one_action
    def training_turn(self, direction, guard, *, divisor=1):
        step = training_units(direction)
        if step is None or divisor not in (1, 2, 4, 8, 16) or not supported_size(self.size):
            raise RuntimeError("历练视角方向、步长或尺寸不明")
        turn(self, round(step / divisor), guard)
        return "turned"

    @one_action
    def center_cursor(self, units, guard):
        """约定见 LiveInput.center_cursor。"""
        x, y = self.size[0] // 2, self.size[1] // 2
        with self._guarded():
            guard()
            self.move(x, y)
            time.sleep(.07)
            self.check()
            self.point = None
            if not self._probe(x + units, y).get("point_clear"):
                raise RuntimeError("子会话转向落点被遮挡，未调整视角")

    def _weekly_cursor_client(self, probe=None):
        """子会话游戏客户区内的光标位置；读不到就停手。"""
        probe = self._probe() if probe is None else probe
        self._require_front(probe)
        point = probe.get("cursor_client")
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise RuntimeError("周本无法读取子会话游戏客户区内的光标位置，未调整视角")
        return int(point[0]), int(point[1])

    @one_action
    def weekly_scan_turn(self, guard, units=600):
        """周本战后转动视角：约定见 LiveInput.weekly_scan_turn（单位、释放兜底一致）。"""
        if not supported_size(self.size):
            raise RuntimeError("周本平滑转向尺寸不明")
        if not isinstance(units, int) or not units or abs(units) > 900 or units % 20:
            raise RuntimeError("周本平滑转向步长无效")
        x, y = self.size[0] // 2, self.size[1] // 2
        with self._guarded():
            self.point = None
            guard()
            self.check()
            if self._held_buttons or self._held_keys:
                raise RuntimeError("子会话已有按键或按钮按住，拒绝周本转向")
            self.move(x, y)
            time.sleep(.05)
            self.point = None
            cursor = self._weekly_cursor_client()
            if any(abs(a - b) > 1 for a, b in zip(cursor, (x, y))):
                raise RuntimeError("周本平滑转向鼠标未回中，未调整视角")
            guard()
            self._own_call(self._held_buttons, "right", "mouse_down", key="right", x=-1, y=-1)
            try:
                for _ in range(abs(units) // 20):
                    guard()
                    self._call("move_relative", dx=20 if units > 0 else -20, dy=0)
                    time.sleep(.006)
            finally:
                self._release_button_locked("right")
            guard()
            time.sleep(.12)
        return "turned"

    @one_action
    def weekly_scan_for_glow(self, guard, observe, *, max_units=WEEKLY_SCAN_MAX_UNITS, progress=None):
        """原地连续转一整圈找白光；约定见 LiveInput.weekly_scan_for_glow。

        子会话的输入线程按同一时钟配速连续发相对位移，每小步前后都核对前台与
        手动输入；观察线程并行取帧。到达右边界前松开右键、把子会话光标移回
        起点再按下继续，异常或找到目标时都在 finally 里释放右键。
        """
        if not supported_size(self.size):
            raise RuntimeError("周本连续扫描尺寸不明")
        if (not callable(observe) or not isinstance(max_units, int)
                or not 0 < max_units <= WEEKLY_SCAN_MAX_UNITS):
            raise RuntimeError("周本连续扫描参数无效")
        w, h = self.size
        row = h // 2
        start = (round(WEEKLY_SCAN_START_X * w / 1920), row)
        recenter_x = round(WEEKLY_SCAN_RECENTER_X * w / 1920)
        stop_event = threading.Event()
        state = {} if progress is None else progress
        state["moved"] = 0
        worker_error = [None]

        def near(pos, target):
            return (isinstance(pos, (list, tuple)) and len(pos) == 2
                    and all(abs(a - b) <= 1 for a, b in zip(pos, target)))

        def rotate():
            try:
                with self._guarded():
                    self.point = None
                    guard()
                    self.check()
                    if self._held_buttons or self._held_keys:
                        raise RuntimeError("子会话已有按键或按钮按住，拒绝周本连续扫描")
                    self.move(*start)
                    time.sleep(.05)
                    self.point = None
                    if not near(self._weekly_cursor_client(), start):
                        raise RuntimeError("周本连续扫描鼠标未到起点，未调整视角")
                    guard()
                    self._own_call(self._held_buttons, "right", "mouse_down", key="right", x=-1, y=-1)
                    last_emit = time.perf_counter()
                    while state["moved"] < max_units and not stop_event.is_set():
                        now = time.perf_counter()
                        due = int((now - last_emit) * WEEKLY_SCAN_SPEED)
                        if due < 1:
                            time.sleep(0)
                            continue
                        guard()
                        if stop_event.is_set():
                            break
                        step = min(due, 20, max_units - state["moved"])
                        self._call("move_relative", dx=step, dy=0)
                        state["moved"] += step
                        last_emit += step / WEEKLY_SCAN_SPEED
                        self.point = None
                        probe = self._probe()
                        self._require_front(probe)
                        cursor = probe.get("cursor_client")
                        if not isinstance(cursor, (list, tuple)) or len(cursor) != 2:
                            raise RuntimeError("周本连续扫描无法读取子会话光标，已停止转动")
                        if cursor[0] >= recenter_x:
                            # 与 LiveInput 相同：到右边界才松开、归位、再按下继续。
                            self._release_button_locked("right")
                            self._call("move", x=start[0], y=start[1])
                            self.point = None
                            probe = self._probe()
                            self._require_front(probe)
                            if not near(probe.get("cursor_client"), start):
                                raise RuntimeError("周本连续扫描鼠标回中失败，已停止转动")
                            guard()
                            if stop_event.is_set():
                                break
                            self._own_call(self._held_buttons, "right", "mouse_down",
                                           key="right", x=-1, y=-1)
                    self._release_button_locked("right")
            except BaseException as exc:  # 原样交回调用线程，含 F10/失焦/输入错误
                worker_error[0] = exc
                stop_event.set()

        rotator = threading.Thread(target=copy_context().run, args=(rotate,), name="ok-sp-weekly-child-scan", daemon=True)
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
            rotator.join(timeout=.5)
            # 与 LiveInput 的超时兜底一致：先补发一次右键松开，再报告错误。
            try:
                self._call("mouse_up", key="right")
            except Exception:
                pass
            self._held_buttons.discard("right")
            raise RuntimeError("周本连续扫描线程未按时停止，已松开右键")
        if worker_error[0] is not None:
            raise worker_error[0]
        if observer_error is not None:
            raise observer_error
        return point

    @one_action
    def weekly_look_up(self, guard):
        """周本战后稍抬视角：约定见 LiveInput.weekly_look_up（两次共约 1400 像素）。"""
        if not supported_size(self.size):
            raise RuntimeError("周本抬头尺寸不明")
        w, h = self.size
        step = round(700 * h / 1080)
        tol = max(5, round(10 * w / 1920))
        launch = (w // 2, round(h * .68))
        with self._guarded():
            self.point = None
            for _ in range(2):
                guard()
                self.check()
                self.move(*launch)
                time.sleep(.05)
                self.point = None
                cursor = self._weekly_cursor_client()
                if any(abs(a - b) > tol for a, b in zip(cursor, launch)):
                    raise RuntimeError("周本抬头鼠标回中未确认，未调整视角")
                guard()
                self._call("move_relative", dx=0, dy=-step)
                guard()
                time.sleep(.1)
        return "looked_up"

    @one_action
    def _scroll_once(self, point, guard, *, training=False, ticks=1, still_list=None, upward=False):
        point = client_point(point, self.size)
        with self._guarded():
            def check():
                guard()
                self.clickable()
                probe = self._probe(int(point[0]), int(point[1]))
                self._require_front(probe)
                if not probe.get("point_clear") or not probe.get("cursor_on_game"):
                    raise RuntimeError("子会话滚动目标被遮挡或状态变化")
                return probe
            self.point = None
            check()
            self._call("move", x=int(point[0]), y=int(point[1]))
            self.point = point
            try:
                for i in range(ticks):
                    time.sleep(.045 if i else .09)
                    if still_list and not still_list():
                        return i
                    check()
                    if training:
                        self._training_scrolled = True
                    self._call("scroll", x=int(point[0]), y=int(point[1]), amount=1 if upward else -1)
                return ticks
            finally:
                self.point = None

    def training_scroll(self, point, guard):
        if self._training_scrolled:
            raise RuntimeError("本次已下翻历练列表，不重复滚动")
        if (not supported_size(self.size) or not isinstance(point, tuple) or len(point) != 2
                or not all(type(n) is int for n in point)
                or not (1120 <= point[0] < 1190 and 650 <= point[1] < 690)):
            raise RuntimeError("历练滚动位置超出已确认区域")
        self._scroll_once(point, guard, training=True)

    def hotel_scroll(self, guard, ticks, still_list):
        if type(ticks) is not int or not 1 <= ticks <= 3 or not callable(still_list):
            raise RuntimeError("旅馆滚动范围或目录复核无效")
        return self._scroll_once((190, 740), guard, ticks=ticks, still_list=still_list)

    def option_scroll(self, guard):
        return self._scroll_once((960, 540), guard)

    def goal_scroll(self, guard, ticks, still_list):
        if type(ticks) is not int or not 1 <= ticks <= 16 or not callable(still_list):
            raise RuntimeError("培养目标滚动范围或列表复核无效")
        return self._scroll_once((900, 650), guard, ticks=ticks, still_list=still_list)

    def _controller(self, key):
        """Return (device, code) with pynput-like press/release used by combat."""
        key = _norm_key(key)
        driver = self
        mouse = key in _BUTTON_VK
        button = {"xbutton1": "mouse4", "xbutton2": "mouse5"}.get(key, key)

        class _Device:
            def press(self, code):
                with driver._guarded():
                    driver.clickable()
                    if mouse:
                        probe = driver._probe()
                        driver._require_front(probe)
                        driver._require_pointer(probe)
                        if button in driver._held_buttons:
                            raise RuntimeError(f"鼠标按钮 {button} 已按住，拒绝重复按下")
                        # 普攻等按住不依赖具体坐标，不设锚点；按住期间仍要求光标在游戏内。
                        driver._own_call(driver._held_buttons, button, "mouse_down", key=button, x=-1, y=-1)
                    else:
                        if key in driver._held_keys:
                            raise RuntimeError(f"按键 {key} 已按住，拒绝重复按下")
                        driver._own_call(driver._held_keys, key, "key_down", key=key)

            def release(self, code):
                if mouse:
                    driver._release_button_locked(button)
                else:
                    driver._release_key_locked(key)

        return _Device(), key

    def _key_controller(self, key):
        return self._controller(key)

    def get_mouse_button(self, key):
        return self._button(key)

    def manual_keys_pressed(self):
        with self._guarded():
            probe = self._probe()
            self._require_front(probe, check_blocked=True)
            return set(probe.get("down") or [])

    @one_action
    def view_turn(self, units, guard):
        """发一次横移转视角，约定见 LiveInput.view_turn。"""
        check_view_turn(units, self.size)
        x, y = self.size[0] // 2, self.size[1] // 2
        self.point = None
        with self._guarded():
            guard()
            probe = self._probe(x, y)
            self._require_front(probe)
            if not probe.get("point_clear"):
                raise RuntimeError("子会话游戏画面中央被遮挡，未转动视角")
            self._call("move_relative", dx=units, dy=0)
            self._call("move", x=x, y=y)

    @one_action
    def hotel_turn_step(self, step, guard):
        """步长上限、单位和分片与 LiveInput.hotel_turn_step 相同；每片都经 view_turn 核对，按着 W 时也能用。

        view_turn 每次都把光标放回中央，所以不会到边，也没有 edge_retry。"""
        if type(step) is not int or step == 0 or abs(step) > 1600 or not supported_size(self.size):
            raise RuntimeError("旅馆视角步长或尺寸不明")
        units = step * 2
        while units:
            part = max(-120, min(120, units))
            self.view_turn(part, guard)
            units -= part
            if units:
                time.sleep(.016)
        guard()
        return "turned"

    def hotel_steer(self, step, guard):
        """按住 W 时的小幅纠偏，约定见 LiveInput.hotel_steer。"""
        if type(step) is not int or step == 0 or abs(step) > 60 or not supported_size(self.size):
            raise RuntimeError("旅馆行进微调步长或尺寸不明")
        return self.hotel_turn_step(step, guard)

    @one_action
    def run(self, keys, seconds, guard, release_when):
        """按住方向键跑，约定见 LiveInput.run。"""
        check_run(keys, seconds, release_when)
        self.point = None
        guard()
        self.clickable()
        self._hold_keys(keys, seconds, guard, release_when)

    def activity_keys(self, keys, seconds, guard, release_when=None):
        if keys == ("space",):
            allowed = seconds in (.07, .95) or (seconds == 1.1 and release_when is not None)
        elif keys in (("f",), ("esc",), ("1",), ("2",), ("3",), ("v",), ("m",)):
            allowed = (seconds == .06 and release_when is None
                       or keys == ("f",) and seconds == 2.2 and callable(release_when))  # QTE 按住
        elif keys in (("a",), ("d",)):
            allowed = seconds == .12 and release_when is None
        elif keys == ("s",):
            allowed = 0 < seconds <= 1.2 and (release_when is None or callable(release_when))
        elif keys in (("w",), ("w", "a"), ("w", "d"), ("w", "shift")) and release_when is not None:
            # 与 LiveInput 相同：周本领奖需要一次持续按住 Shift+W 走到光球（上限 12 秒）。
            allowed = callable(release_when) and 0 < seconds <= 12.
        else:
            allowed = keys in (("w",), ("w", "a"), ("w", "d"), ("w", "shift")) and 0 < seconds <= .12
        if not allowed:
            raise RuntimeError("不支持的操作")
        if keys[0] in ("1", "2", "3"):
            with self._guarded():
                self._need_watched("1")     # 旅馆选卡：旧 agent 会查 2、3 却不查 1，三个键都不发。支援键的 2、3 不走这里，照旧
        self._guarded_activity_keys(keys, seconds, guard, release_when)

    @one_action
    def activity_tap_during_hold(self, key, guard, *, down_time=.06):
        """在本模块自己长按期间点按一个独立键；约定见 LiveInput.activity_tap_during_hold。

        普通 activity_keys(('f',)) 会先核对没有手动按键，把本模块仍按着的 W/Shift
        当成人为输入拒绝。这里只核对前台、手动输入与光标仍在游戏客户区内，
        并与实机驱动共用同一套按键许可/按下及回收路径，仍逐次执行 guard。
        """
        from src.daily_flow.key_runtime import activity_tap_during_hold, check_activity_tap
        check_activity_tap(key, down_time)
        key = _norm_key(key)
        self.point = None
        guard()
        self.clickable()
        activity_tap_during_hold(self._activity_tap_controller, key, guard, down_time=down_time)

    def _activity_tap_controller(self, key):
        """并发点按的按键许可：与普通 activity_keys 相同的前台/光标检查，交由共用 hold_keys 回收。"""
        driver = self

        class _Device:
            def press(self, code):
                with driver._guarded():
                    probe = driver._probe()
                    driver._require_front(probe)
                    if not probe.get("cursor_inside") or not probe.get("cursor_on_game"):
                        raise RuntimeError("子会话鼠标不在游戏客户区或位置被遮挡，停止输入。")
                    if key in driver._held_keys:
                        raise RuntimeError(f"按键 {key} 已按住，拒绝重复按下")
                    driver._own_call(driver._held_keys, key, "key_down", key=key)

            def release(self, code):
                driver._release_key_locked(key)

        return _Device(), key

    @one_action
    def _guarded_activity_keys(self, keys, seconds, guard, release_when):
        self.point = None
        guard()
        self.clickable()
        self._hold_keys(tuple(_norm_key(k) for k in keys), seconds, guard, release_when)

    def _hold_keys(self, keys, seconds, guard, release_when=None):
        from time import monotonic
        with ExitStack() as held:
            for key in keys:
                guard()
                with self._guarded():
                    probe = self._probe()
                    self._require_front(probe)
                    if key in self._held_keys:
                        raise RuntimeError(f"按键 {key} 已按住")
                    held.callback(self._release_key_locked, key)
                    self._own_call(self._held_keys, key, "key_down", key=key)
            end = monotonic() + float(seconds)
            while monotonic() < end:
                guard()
                with self._guarded():
                    probe = self._probe()
                    self._require_front(probe)
                    if not probe.get("cursor_inside") or not probe.get("cursor_on_game"):
                        raise RuntimeError("子会话鼠标不在游戏客户区或位置被遮挡，停止输入。")
                if release_when and release_when():
                    break
                time.sleep(min(.005 if release_when else .025, max(0, end - monotonic())))


class ChildInput(ChildInputBase):
    pass


class ChildEstateInput(ChildInputBase):
    """Estate-only driver: same journal/lock contract as src.estate_input.EstateInput."""
    journal = None

    def send(self, action, boxes):
        with self._guarded():
            if self._held_buttons:
                raise RuntimeError("鼠标按钮已按住，拒绝同时点击")
            self.point = None
            try:
                self.check()
                if action == ESC:
                    self._press_key("esc", .06)
                    return
                point = button(action, boxes)
                if point is None:
                    raise RuntimeError("缺少唯一的目标按钮，未点击。")
                x, y = point
                w, h = self.size
                client = round(x * w / 1920), round(y * h / 1080)
                self.check()
                self._call("move", x=client[0], y=client[1])
                self.point = client
                time.sleep(.09)
                self.clickable()
                probe = self._probe(client[0], client[1])
                self._require_front(probe)
                if not (probe.get("cursor_at_point") and probe.get("point_clear") and probe.get("cursor_on_game")):
                    raise RuntimeError("子会话地产目标被遮挡或位置变化，未点击。")
                if action in (BONUS, INCOME) and self.journal:
                    self.token = self.journal.begin_estate(action)
                    self.pending = action
                elif action in (BONUS, INCOME):
                    if self.pending is not None:
                        raise RuntimeError('上一笔提交尚未核验，未点击。')
                    # Must be on disk before the press. Any failure leaves the pending marker.
                    LOCK.parent.mkdir(exist_ok=True)
                    with LOCK.open("x", encoding="utf8") as f:
                        self.pending = action
                        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + action)
                        f.flush()
                        os.fsync(f.fileno())
                self._press_call("click", "left", x=client[0], y=client[1], key="left", down_time=.06)
                return True
            finally:
                if not self._held_buttons:
                    self.point = None

    def confirmed(self, action):
        if self.pending != action:
            raise RuntimeError("提交与回执不匹配。")
        if self.journal:
            self.journal.confirm(self.token, action)
        else:
            LOCK.unlink()
        self.pending = None


def _switch_seq():
    from ok import og
    return getattr(getattr(og, "device_manager", None), "_ok_switch_seq", 0)


def _ok_active_child_adapter(adapter):
    """只有已经生效的 ChildSession 截图所配的适配器可以发送输入；切换排队、进行中或失败时都不行。"""
    from ok import og
    dm = getattr(og, "device_manager", None)
    if dm is None:  # 没有设备管理器也就没有可切换的对象
        return True
    # 切换失败时 dm.interaction 是 _Disconnected，同样不成立。
    return (dm.interaction is adapter and adapter.capture is dm.capture_method is not None
            and child_selected(dm) and dm._ok_switch_seq == dm._ok_switch_applied_seq)


def _child_applied(dm):
    """选中的是子会话，而且切换已经生效：没有失败，也没有切换在排队。"""
    return (child_selected(dm) and getattr(dm, "_ok_switch_failed", False) is not True
            and getattr(dm, "_ok_switch_seq", 0) == getattr(dm, "_ok_switch_applied_seq", 0))


def _child_probe_frame(capture, timeout):
    """沿用 OK get_frame 的退出、占用、尺寸和 BGRA 处理；读不到时返回 None。"""
    try:
        return capture.get_frame(busy_wait=timeout)
    except Exception:
        return None


class ChildSessionAdapter:
    """The object installed as the win interaction for ChildSession."""

    def __init__(self, capture, hwnd_window=None, client=None):
        self._client = client
        self.hwnd_window = hwnd_window if hwnd_window is not None else getattr(capture, "hwnd_window", None)
        self.capture = capture
        self._fresh_task = False
        self._drivers = []
        self._lock = threading.RLock()
        # A title click is one-shot per game process: record it when sent, not
        # only when the following transition has been observed. Otherwise a
        # timeout would allow a second click on the same PID.
        self._title_record = {}
        self._ok_title_entered_pid = self._ok_title_entered_by = None

    @property
    def capture(self):
        return self._capture

    @capture.setter
    def capture(self, value):
        self._capture = value
        window = getattr(value, "hwnd_window", None)
        if window is not None and not hasattr(window, "visible_monitors"):
            window.visible_monitors = []
        if callable(getattr(value, "get_frame", None)) and not hasattr(value, "get_frame_for_probe"):
            from types import MethodType
            value.get_frame_for_probe = MethodType(_child_probe_frame, value)
        if window is not None:
            self.hwnd_window = window

    @property
    def client(self):
        if self._client is None:
            self._client = getattr(self.capture, "client", None)
        if self._client is None:
            from ok.child_session.client import AgentClient
            from ok.child_session.host import project_dir
            self._client = AgentClient(project_dir())
        return self._client

    def on_run(self):
        # Only the executor thread may mark a fresh target for the next task.
        from ok import og
        try:
            if og.executor is not None and og.executor.is_executor_thread():
                self._fresh_task = True
                if INTERRUPTIONS.hard_stop == UNCLEAR_INPUT:
                    INTERRUPTIONS.clear()  # 用户重新启动了任务，上一轮的停止到此为止
                # Clear the previous task's F10/lost-focus latch; if F10 is still
                # down, the fresh driver check rejects it immediately.
                try:
                    self.client.call("ok_clear_stop")
                except Exception:
                    pass
        except Exception:
            pass

    def _new(self, estate=False):
        if not _ok_active_child_adapter(self):
            raise refused("当前未使用子会话截图，或切换尚未完成，未发送子会话输入。")
        self._fresh_task = False
        self.hwnd_window = getattr(self.capture, "hwnd_window", self.hwnd_window)
        monitors = getattr(self.hwnd_window, "visible_monitors", ())
        # 上一任务若有松键失败，先补松再新建驱动，否则会被当成人工按键一直拒绝。
        # 释放要拿驱动锁，不在适配器锁内进行。
        with self._lock:
            finished = [item for item in self._drivers if item not in monitors]
        settled, replaced = [], []
        for item in finished:
            if item.release_all(suppress=True, retry_stalled=True):
                settled.append(item)
            elif item._replaced is not None:
                # 现在按着的键可能是用户的，不发送松开。原子会话已不在：按键随它消失，直接放弃。
                # 只换了 agent：键可能仍按着，保留到新驱动确认没有按键为止。
                (settled if item._replaced.session_changed else replaced).append(item)
                from ok.util.logger import Logger
                Logger.get_logger(__name__).warning(
                    f'{item._replaced} 未松开上次记录的 {"、".join(item.held_names())}')
        with self._lock:
            self._drivers = [item for item in self._drivers if item not in settled]
        try:
            driver = ChildEstateInput(self, estate=True) if estate else ChildInput(self)
        except RuntimeError as exc:
            if isinstance(exc, DriverRetired):
                raise refused(str(exc), DriverRetired) from exc
            if replaced and str(exc) == MANUAL_INPUT:
                names = "、".join(sorted({name for item in replaced for name in item.held_names()}))
                raise RuntimeError(f"{MANUAL_INPUT}。子会话 agent 已更换，上次按住的 {names} 可能没有松开；"
                                   "请在子会话内按一下再松开，然后重新启动任务。") from exc
            raise
        with self._lock:
            self._drivers = [item for item in self._drivers if item not in replaced]
            self._drivers.append(driver)
        return driver

    def foreground_input(self, *, no_steal_focus=False):
        return self._new(False)

    def estate_input(self):
        return self._new(True)

    def should_capture(self):
        return _ok_active_child_adapter(self)

    def on_destroy(self):
        with self._lock:
            drivers = list(self._drivers)
        for driver in drivers:
            try:
                driver.on_destroy()
            except Exception:
                pass
            monitors = getattr(driver.hwnd_window, "visible_monitors", ())
            if driver in monitors:
                try:
                    monitors.remove(driver)
                except Exception:
                    pass
        with self._lock:
            # 没能松开的保留记录：切换后由下一个适配器接着处理。
            self._drivers = [item for item in self._drivers if item.held_names()]
        if hasattr(self, "_client") and self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass

    def bring_to_front(self):
        # Never silently reactivate. The upstream tab/start controller may call this on its own.
        return bool(self.hwnd_window and self.hwnd_window.is_foreground())


def _shared_title_field(name):
    return property(lambda self: self._title_record.get(name),
                    lambda self, value: self._title_record.__setitem__(name, value))


for _name in TITLE_RECORD:
    setattr(ChildSessionAdapter, _name, _shared_title_field(_name))


_INSTALLED = False
_LAUNCHER_BY_ROOT = {name.removesuffix(".exe").casefold(): name for name in LAUNCHER_NAMES[1:]}
LAUNCHER_ENV = "OK_SP_CHILD_LAUNCHER_PATH"
CHILD_START_TIMEOUT = 180


def find_launcher(game_path, env=None):
    """Locate the official launcher near the configured game executable.

    The client binary requires the launcher's short-lived -Key token; launching
    it directly is not equivalent. An explicit path can be supplied through
    OK_SP_CHILD_LAUNCHER_PATH; otherwise only a bounded ancestor scan runs.
    """
    source = os.environ if env is None else env
    override = (source.get(LAUNCHER_ENV) or "").strip()
    root = None
    if game_path:
        folder = os.path.dirname(os.path.abspath(game_path))
        root = next((part.casefold() for part in reversed(folder.split(os.sep))
                     if part.casefold() in _LAUNCHER_BY_ROOT), None)
    if override:
        if not os.path.isfile(override) or os.path.basename(override).casefold() not in LAUNCHER_EXES:
            raise RuntimeError(
                f"{LAUNCHER_ENV} 必须是存在的官方启动器完整路径（" + " / ".join(LAUNCHER_NAMES) + "）")
        if launcher_edition_conflict(override):
            raise RuntimeError(f"{LAUNCHER_ENV} 路径与可执行文件名包含冲突的国服/国际服标识")
        expected = launcher_edition(game_path) if root else None
        actual = launcher_edition(os.path.basename(override)) or launcher_edition(override)
        if expected and actual and actual != expected:
            raise RuntimeError(f"{LAUNCHER_ENV} 指向与当前游戏目录不符的启动器版本（预期 {expected}，实际 {actual}）")
        if not expected and not actual and len(_editions_near_launcher(override)) > 1:
            raise RuntimeError(f"{LAUNCHER_ENV} 所在目录同时存在国服与国际服启动器，无法判断归属")
        return os.path.abspath(override)
    if not game_path:
        return None
    names = (_LAUNCHER_BY_ROOT[root],) if root else LAUNCHER_NAMES[1:]
    for _ in range(6):
        matches = {}
        for name in names:
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                matches[name] = path
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_dir():
                        for name in names:
                            candidate = os.path.join(entry.path, name)
                            if name not in matches and os.path.isfile(candidate):
                                matches[name] = candidate
        except OSError:
            pass
        if not root and len(matches) > 1:
            # 自定义目录里两服并存，即使存在通用 Launcher.exe 也无法判断归属，拒绝猜测。
            return None
        entrypoint = os.path.join(folder, "Launcher.exe")
        if os.path.isfile(entrypoint):
            return entrypoint
        if matches:
            return next(iter(matches.values())) if len(matches) == 1 else None
        if os.path.basename(folder).casefold() == root:
            break
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return None


_WTS_API = None


def _get_wts_api():
    """缓存 wtsapi32 句柄与结构体/函数签名，确保 64 位 Windows 上指针不截断且不增长 ctypes 缓存。"""
    global _WTS_API
    if _WTS_API is not None:
        return _WTS_API
    import ctypes
    from ctypes import wintypes
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None

    class _WTSProcessInfoW(ctypes.Structure):
        _fields_ = [
            ("SessionId", wintypes.DWORD),
            ("ProcessId", wintypes.DWORD),
            ("pProcessName", wintypes.LPWSTR),
            ("pUserSid", ctypes.c_void_p),
        ]

    wts = win_dll("wtsapi32", use_last_error=True)
    wts.WTSEnumerateProcessesW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_WTSProcessInfoW)),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wts.WTSEnumerateProcessesW.restype = wintypes.BOOL
    wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    wts.WTSFreeMemory.restype = None
    _WTS_API = (wts, _WTSProcessInfoW)
    return _WTS_API


def _wts_session_map():
    """用 WTSEnumerateProcessesW 读取全会话 PID→SessionId，避开 ProcessIdToSessionId 跨会话提权拒绝。"""
    import ctypes
    from ctypes import wintypes
    try:
        api = _get_wts_api()
        if api is None:
            return None
        wts, info_cls = api
        info = ctypes.POINTER(info_cls)()
        count = wintypes.DWORD()
        if not wts.WTSEnumerateProcessesW(None, 0, 1, ctypes.byref(info), ctypes.byref(count)):
            return None
        try:
            return {int(info[i].ProcessId): int(info[i].SessionId) for i in range(int(count.value))}
        finally:
            wts.WTSFreeMemory(info)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _launcher_conflict(identity, launcher):
    """只读检查跨会话单实例冲突。无法核实的进程不作为冲突证据。"""
    from ok.child_session import win_api
    session = identity.session
    wts_sessions = False

    def session_of(pid):
        nonlocal wts_sessions
        sid = win_api.process_session_id(pid)
        if isinstance(sid, int) and not isinstance(sid, bool):
            return sid
        if wts_sessions is False:
            wts_sessions = _wts_session_map()
        return wts_sessions.get(pid) if isinstance(wts_sessions, dict) else None

    try:
        if (not isinstance(session, int) or isinstance(session, bool) or session <= 0
                or win_api.child_session_id() != session
                or session_of(identity.agent_pid) != session):
            return None
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None

    import psutil
    try:
        for proc in psutil.process_iter(["name"]):
            name = proc.info.get("name") or ""
            if name.casefold() not in LAUNCHER_EXES:
                continue
            try:
                other = session_of(proc.pid)
                if not isinstance(other, int) or isinstance(other, bool) or other <= 0 or other == session:
                    continue
                if name.casefold() == "launcher.exe":
                    # 通用文件名也被其他应用使用，只认本次入口或白银之城安装根目录。
                    exe = os.path.normcase(proc.exe())
                    if (exe != os.path.normcase(launcher)
                            and os.path.basename(os.path.dirname(exe)).casefold() not in _LAUNCHER_BY_ROOT):
                        continue
                return other, name
            except (psutil.Error, OSError, RuntimeError, TypeError, ValueError):
                continue  # 进程在枚举期间退出或不可读
    except (psutil.Error, OSError):
        pass
    return None


def _emit_start_error(controller, message):
    if getattr(controller, "_ok_silent_start", False):
        return
    try:
        from ok.core.events import communicate
        translate = getattr(controller, "tr", None)
        communicate.starting_emulator.emit(True, translate(message) if callable(translate) else message, 0)
    except Exception:
        pass


def _finite_float(value, default):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number and number not in (float("inf"), float("-inf")) else default


def _editions_near_launcher(launcher):
    """扫描启动器所在目录及其一级子目录中存在的国服/国际服主程序集合。"""
    if not launcher:
        return set()
    folder = os.path.dirname(os.path.abspath(launcher))
    editions = set()
    for name in LAUNCHER_NAMES[1:]:
        if os.path.isfile(os.path.join(folder, name)):
            ed = launcher_edition(name)
            if ed:
                editions.add(ed)
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_dir():
                    for name in LAUNCHER_NAMES[1:]:
                        if os.path.isfile(os.path.join(entry.path, name)):
                            ed = launcher_edition(name)
                            if ed:
                                editions.add(ed)
    except OSError:
        pass
    return editions


def _edition_near_launcher(launcher):
    """通用 Launcher.exe 所在目录及其一级子目录中若唯一存在单服主程序，返回其版本。"""
    editions = _editions_near_launcher(launcher)
    return next(iter(editions)) if len(editions) == 1 else None


def _wrong_launcher_edition(info, expected_edition):
    """宿主侧双保险校验，防止旧 agent 或已打开的另一服启动器跨服误点。"""
    if not isinstance(info, dict) or not info.get("launcher_found"):
        return None
    if info.get("wrong_edition"):
        return info.get("reason") or f"launcher edition mismatch: expected {expected_edition}"
    launcher_path = str(info.get("launcher_path") or "").strip()
    exe = str(info.get("launcher_exe") or "").strip()
    title = str(info.get("launcher_title") or "")
    if launcher_path and exe:
        path_base = launcher_path.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if path_base != exe.casefold():
            return f"启动器进程路径与可执行文件名不一致（{launcher_path} vs {exe}）"
    target = launcher_path or exe
    if launcher_edition_conflict(target, title) or launcher_edition_conflict(exe, title):
        return f"检测到包含冲突国服/国际服标识的启动器（{target or title}）"
    if not expected_edition:
        return None
    actual = launcher_edition(target, title)
    if actual != expected_edition:
        return f"检测到与当前配置不符或身份不明的启动器（预期 {expected_edition}，实际 {actual or target or title or 'unknown'}）"
    return None


def _wait_for_launcher(client, deadline, exit_event, cancelled, expected_edition=None):
    """Return the latest launcher info once its Start button is usable."""
    last = None
    info_kwargs = {"expected_edition": expected_edition} if expected_edition else {}
    while time.monotonic() < deadline:
        if exit_event.is_set() or cancelled():
            return None
        try:
            info = client.call("launcher_info", **info_kwargs) or {}
        except Exception as exc:
            last = {"ok": False, "launcher_found": False, "reason": str(exc)}
            info = last
        else:
            last = info
        if info.get("ambiguous") or _wrong_launcher_edition(info, expected_edition):
            # Ambiguity or wrong edition is not a transient "not ready" state:
            # stop immediately rather than waiting the full startup timeout.
            return info
        if info.get("launcher_found") and info.get("startable"):
            return info
        time.sleep(0.5)
    return last


def start_game_via_launcher(controller, client, device):
    """Start the game through the official launcher's guarded Start button.

    The launcher supplies the per-launch token and manages the client process.
    This only runs after the agent confirms the exact Chinese launcher window,
    its Start control and foreground/pointer/key state. The user's launcher is
    reused when already open instead of spawning duplicates.
    """
    from ok import og
    from src.child_start import GameStart
    exit_event = getattr(controller, "exit_event", None) or threading.Event()
    f10 = getattr(controller, "_ok_f10", None)

    def stopped():
        # 启动器命令不经过输入驱动。读取启动器期间可能断开或切换失败，每次发送前都要核对。
        if _f10_pressed() or f10 is not None and f10.pressed:
            _emit_start_error(controller, '按下 F10，已停止启动游戏。')
            return True
        if exit_event.is_set() or controller._cancelled():
            return True
        if _child_applied(og.device_manager):
            return False
        _emit_start_error(controller, '截图和输入没有连接，已停止启动游戏。' + RECONNECT)
        return True
    record = GameStart.of(og.device_manager)
    while not record.lock.acquire(timeout=.5):  # 连接后的自动启动还在进行：等它结束，不同时操作启动器
        if stopped():
            return False
    try:
        if stopped():
            return False
        return _start_game_locked(controller, client, device, exit_event, stopped)
    finally:
        record.lock.release()


def _start_game_locked(controller, client, device, exit_event, stopped):
    from ok import og
    from ok.core.events import communicate
    from ok.util.logger import Logger
    from src.child_start import (REOPEN_AFTER, RESEND_AFTER, WINDOW_TIMEOUT, GameStart, StartRequest, StartStopped,
                                 wait_for_window)
    logger = Logger.get_logger(__name__)

    def wait(timeout=None):
        ready, reason = wait_for_window(client, stopped, *([timeout] if timeout else []))
        # 游戏早已在运行、只是一次刷新没看到窗口时，不能当成刚启动。
        if ready and ("launcher_start" in request.sent or record.remaining(session, "launcher_start", WINDOW_TIMEOUT)):
            record.launched = session, time.monotonic()
        if reason and not timeout:
            _emit_start_error(controller, f"{reason}。请查看子会话中的启动器，处理后再重新开始。")
        return ready
    record = GameStart.of(og.device_manager)
    request = StartRequest(record, client, stopped)
    session = request.identity.session
    client.try_call("ok_clear_stop")  # 用户刚点了开始；之后再出现的安全停止都是新的
    remaining = record.remaining(session, "launcher_start", RESEND_AFTER)
    if remaining:  # 上一次刚发出：先等它生效
        if wait(remaining):
            return True
        if stopped():
            return False
    if (client.try_call("window_info") or {}).get("exists"):
        return wait()  # 游戏已经在启动，启动器的按钮可能还没变
    timeout = _finite_float(getattr(controller, "start_timeout", CHILD_START_TIMEOUT),
                            CHILD_START_TIMEOUT)
    deadline = time.monotonic() + max(timeout, CHILD_START_TIMEOUT)
    game_path = og.device_manager.get_exe_path(device)
    launcher = find_launcher(game_path)
    if not launcher:
        _emit_start_error(controller, f"未找到白银之城官方启动器，请先打开启动器（或设置 {LAUNCHER_ENV}）")
        return False
    expected_edition = launcher_edition(game_path) or launcher_edition(launcher)
    if not expected_edition:
        near_editions = _editions_near_launcher(launcher)
        if len(near_editions) > 1:
            message = "检测到启动器目录同时存在国服与国际服主程序，无法确认归属，已停止自动启动。"
            if getattr(controller, "_ok_silent_start", False):
                _switch_user_message(message)
            else:
                logger.warning(message)
                _emit_start_error(controller, message)
            return False
        if len(near_editions) == 1:
            expected_edition = next(iter(near_editions))
    info_kwargs = {"expected_edition": expected_edition} if expected_edition else {}

    def report_mismatch(payload):
        reason = _wrong_launcher_edition(payload, expected_edition)
        if not reason:
            return False
        message = f"子会话中的启动器与当前游戏版本不符，未点击「开始游戏」：{reason}"
        if getattr(controller, "_ok_silent_start", False):
            _switch_user_message(message)
        else:
            logger.warning(message)
            _emit_start_error(controller, message)
        return True

    try:
        info = client.call("launcher_info", **info_kwargs) or {}
    except Exception as exc:
        logger.error(f"child session launcher_info failed: {exc}")
        _emit_start_error(controller, f"无法读取白银之城启动器：{exc}")
        return False
    if info.get("ambiguous"):
        _emit_start_error(controller, f"检测到多个白银之城启动器窗口，请先只保留一个：{info.get('reason') or '启动器目标不唯一'}")
        return False
    if report_mismatch(info):
        return False
    remaining = record.remaining(session, "launch", REOPEN_AFTER)
    if not info.get("launcher_found") and remaining:  # 上一次请求刚打开过，可能还没显示出来
        info = _wait_for_launcher(
            client, min(deadline, time.monotonic() + remaining), exit_event, stopped,
            *((expected_edition,) if expected_edition else ())) or {}
        if report_mismatch(info):
            return False
    if not info.get("launcher_found"):
        if stopped():
            return False
        conflict = _launcher_conflict(request.identity, launcher)
        if conflict:
            other, exe = conflict
            message = (f"会话 {other} 中的 {exe} 已在运行，子会话 {session} 无法重复启动。"
                       "请在宿主机的系统托盘中彻底退出白银之城启动器后重试。")
            if getattr(controller, "_ok_silent_start", False):
                _switch_user_message(message)
            else:
                logger.warning(message)
                _emit_start_error(controller, message)
            return False
        logger.info(f"starting official launcher in child session: {launcher}")
        try:
            reply = request.send("launch", path=launcher, args="", cwd=os.path.dirname(launcher))
            if reply and reply.get("error"):
                record.forget("launch")
                raise RuntimeError(reply["error"])
        except StartStopped:
            return False
        except Exception as exc:
            logger.error(f"child session launcher launch failed: {exc}")
            _emit_start_error(controller, f"启动白银之城启动器失败：{exc}")
            return False
        info = _wait_for_launcher(
            client, deadline, exit_event, stopped,
            *((expected_edition,) if expected_edition else ()))
        if info is None and stopped():
            return False  # 说明停止的原因，不说成启动器未就绪
        if info and info.get("ambiguous"):
            _emit_start_error(controller, f"检测到多个白银之城启动器窗口，请先只保留一个：{info.get('reason') or '启动器目标不唯一'}")
            return False
        if report_mismatch(info):
            return False
        if not info or not info.get("launcher_found") or not info.get("startable"):
            status = (info or {}).get("status") or (info or {}).get("reason") or "启动器未就绪"
            _emit_start_error(controller, f"白银之城启动器未就绪：{status}")
            return False
    if info.get("launcher_found") and not info.get("startable"):
        status = info.get("status") or ""
        if "运行中" not in status and "running" not in status.casefold():
            info = _wait_for_launcher(
            client, deadline, exit_event, stopped,
            *((expected_edition,) if expected_edition else ()))
            if info is None and stopped():
                return False
            if info and info.get("ambiguous"):
                _emit_start_error(controller, f"检测到多个白银之城启动器窗口，请先只保留一个：{info.get('reason') or '启动器目标不唯一'}")
                return False
            if report_mismatch(info):
                return False
            if not info or not info.get("startable"):
                status = (info or {}).get("status") or (info or {}).get("reason") or "启动按钮不可用"
                _emit_start_error(controller, f"白银之城启动器尚未就绪：{status}")
                return False
    if info.get("ambiguous"):
        _emit_start_error(controller, f"检测到多个白银之城启动器窗口，请先只保留一个：{info.get('reason') or '启动器目标不唯一'}")
        return False
    if report_mismatch(info):
        return False
    if info and info.get("startable"):
        if stopped():
            return False
        if expected_edition and info.get("edition_guard") is not True:
            message = ("子会话 agent 还是旧版本，不支持启动器版本与窗口绑定校验，未点击「开始游戏」。"
                       "请在「Child Session」页停止并重启子会话后重试。")
            if getattr(controller, "_ok_silent_start", False):
                _switch_user_message(message)
            else:
                logger.warning(message)
                _emit_start_error(controller, message)
            return False
        start_kwargs = {}
        if expected_edition:
            start_kwargs["expected_edition"] = expected_edition
        if info.get("hwnd"):
            start_kwargs["expected_hwnd"] = info["hwnd"]
        try:
            started = request.send("launcher_start", **start_kwargs)
        except StartStopped:
            return False
        except Exception as exc:
            logger.error(f"child session launcher_start failed: {exc}")
            _emit_start_error(controller, f"启动游戏失败：{exc}")
            return False
        if started and started.get("launcher_found") is False:  # agent 没找到启动器窗口，没有点击
            record.forget("launcher_start")
            _emit_start_error(controller, "启动器已关闭，没有点击「开始游戏」。请重新开始。")
            return False
        if started is None or "invoked" not in started:
            # 应答丢失，或 agent 等不到启动器的结果：可能已经点到，只等窗口。
            started = {"invoked": True}
        if started.get("ambiguous"):
            reason = started.get("reason") or "启动器目标不唯一"
            logger.warning(f"child session launcher_start ambiguous: {reason}")
            _emit_start_error(controller, f"检测到多个白银之城启动器窗口，请先只保留一个：{reason}")
            return False
        if report_mismatch(started):
            return False
        if not started.get("invoked"):
            reason = started.get("reason") or "启动器未接受启动操作"
            logger.warning(f"child session launcher_start not invoked: {reason}")
            _emit_start_error(controller, f"启动游戏失败：{reason}")
            return False
        logger.info(f"child session launcher_start invoked point={started.get('point')}")
    if not getattr(controller, "_ok_silent_start", False):
        communicate.starting_emulator.emit(False, None, int(WINDOW_TIMEOUT))
    return wait()


class _AutoLaunchController:
    """StartController-shaped facade for auto-starting the game after connect."""

    def __init__(self, tab, session_id, client):
        self.tab = tab
        self.session_id = session_id
        self.client = client
        self.start_timeout = CHILD_START_TIMEOUT
        self.exit_event = threading.Event()
        self._ok_silent_start = True

    def tr(self, message):
        return message

    def _cancelled(self):
        if getattr(self.tab, "_disposed", False):
            return True
        if not getattr(getattr(self.tab, "view", None), "is_connected", False):
            return True
        from ok.child_session import win_api
        return win_api.child_session_id() != self.session_id


def request_entry(dm, f10):
    """游戏由这里启动后，在 OK 的执行器线程上自动从标题画面进入游戏。不等结果；结束前一直占用 f10。"""
    from ok import og
    from src.child_start import ENTRY_JOB, _log
    executor, switch = getattr(og, 'executor', None), getattr(dm, '_ok_switch_seq', 0)
    f10.hold()
    try:
        job = executor.submit(lambda: enter_after_start(dm, executor, switch, f10), name=ENTRY_JOB)
    except Exception as error:  # 执行器被独占或不存在
        _log(f'没有自动进入游戏：{error}')
        f10.release()
        return None
    job.future.add_done_callback(lambda _: f10.release())
    return job


def enter_after_start(dm, executor, switch, f10):
    from src.child_title import TitleEntry
    adapter = dm.interaction

    def current():
        """排队期间用户可能切换了截图方式，而旧适配器要到刷新后才换掉。"""
        return getattr(dm, '_ok_switch_seq', 0) == switch and _ok_active_child_adapter(adapter)

    def proceed():
        if f10.pressed:
            raise RuntimeError('按下 F10，没有继续进入游戏。')
        return current()
    if not isinstance(adapter, ChildSessionAdapter):
        return False
    entry = TitleEntry(adapter, _entry_task(executor, f10), f10)
    try:
        # 每条命令之前都重新核对：上一条可能等了很久。
        if not proceed():
            return False
        # 先看玩家有没有在操作：切到前台可能模拟按键，清除锁存会抹掉刚按下的 F10。
        probe = adapter.client.try_call('ok_probe')
        if probe is None:
            raise RuntimeError('没有收到子会话的应答，没有操作游戏。确认子会话正常后，启动任务即可继续进入。')
        if probe.get('down') or probe.get('stopped_before'):
            raise RuntimeError('检测到按键、鼠标操作或安全停止，没有切换窗口。松开后启动任务即可继续进入。')
        window = adapter.hwnd_window
        front = window.is_foreground()
        if not proceed():
            return False
        if not front:
            window.bring_to_front()  # 启动器可能还在前面。与 OK 开始任务前的做法相同，只做一次
            if not proceed():
                return False
        adapter.on_run()
        return entry.run()
    except RuntimeError as error:
        if f10.pressed:
            f10.stop()
        view = getattr(getattr(dm, '_ok_child_tab', None), 'view', None)
        if getattr(view, 'is_connected', True):  # 用户自己断开子会话时不提示
            _switch_user_message(f'自动进入游戏已停止：{error}')
        return False


def _entry_task(executor, f10):
    """子会话独立登录时复用游戏页面识别，不注册到任务列表。"""
    from ok.task.exceptions import TaskDisabledException
    from src.tasks.BaseSPTask import BaseSPTask

    class EntryTask(BaseSPTask):
        was_paused = executor.paused  # 还没开始过任务时，执行器本来就是暂停状态

        def sleep(self, seconds):
            super().sleep(seconds)
            self.was_paused = self.was_paused and executor.paused
            if f10.pressed:
                return  # 不让给任务，由标题进入停止并取消等待的任务
            # 有任务在等时让给它：它会接着同一份记录进入，界面上也能停止和看到进度。
            if _onetime_tasks(executor) or executor.paused and not self.was_paused:
                raise TaskDisabledException()
    task = EntryTask(executor=executor, app=None)
    task.name = '自动进入游戏'
    return task


def _run_auto_launch_game(tab, session_id, client, device, game_path):
    from ok.util.logger import Logger
    logger = Logger.get_logger(__name__)
    from ok import og
    from src.child_start import join
    f10 = join(og.device_manager)
    try:
        controller = _AutoLaunchController(tab, session_id, client)
        controller._ok_f10 = f10
        ok = start_game_via_launcher(controller, client, device)
        logger.info(f"child session auto game start session={session_id} ok={ok} path={game_path}")
        if ok:
            request_entry(og.device_manager, f10)
    except Exception as exc:
        logger.warning(f"child session auto game start session={session_id} failed: {exc}")
    finally:
        f10.release()
        if getattr(tab, "_ok_autostart_thread", None) is threading.current_thread():
            tab._ok_autostart_running = False


def maybe_auto_start_child_game(tab, status):
    """Start the game once per ready child session after the user starts the child session or task.

    Merely opening ok-sp with --child-session must not sign in a child session.
    A user who explicitly connects the Child Session page (or explicitly starts
    a foreground task, which asks the Child Session page to connect) expects the
    game to run there too. Once the agent is ready and no game window exists,
    start the official launcher through the same guarded foreground-button flow.
    Never launches while an explicit StartController launch is in progress, nor
    twice for one session. Set auto_start_game=false to require the top bar
    Start button as well.
    """
    from ok import og
    from ok.util.logger import Logger
    logger = Logger.get_logger(__name__)
    if not isinstance(status, dict):
        return False
    if getattr(tab, "_disposed", False) or getattr(tab, "_starting", False):
        return False
    if getattr(tab, "_status", None) is not status:
        return False
    if not getattr(getattr(tab, "view", None), "is_connected", False):
        return False
    if not getattr(tab, "_agent_ready", False):
        return False
    settings = getattr(tab, "settings", None)
    auto_game = settings.get(AUTO_START_GAME, True) if settings is not None and hasattr(settings, "get") else True
    if auto_game is False:
        return False
    task_consent = bool(getattr(tab, "_ok_explicit_task_start", False))
    user_generation = getattr(tab, "_ok_consent_generation", None)
    manual_consent = bool(getattr(tab, "_ok_user_connect", False)
                          and user_generation == getattr(tab, "_launch_generation", None))
    if not manual_consent and not task_consent:
        return False
    device_manager = getattr(tab, "device_manager", None) or getattr(og, "device_manager", None)
    if device_manager is None or not _child_applied(device_manager):
        return False  # 正在使用宿主窗口、切换失败或排队时不向子会话发送启动操作；切换生效后下一次状态刷新再启动
    tab._ok_explicit_task_start = False
    session_id = status.get("session")
    info = status.get("agent")
    if session_id is None or not isinstance(info, dict) or info.get("exists"):
        return False
    if getattr(tab, "_ok_autostart_session", None) == session_id:
        return False
    if getattr(tab, "_ok_autostart_running", False):
        return False
    controller = getattr(getattr(og, "app", None), "start_controller", None)
    if controller is not None and getattr(controller, "starting", False):
        return False
    try:
        device = device_manager.get_preferred_device()
        game_path = device_manager.get_exe_path(device) if device is not None else None
    except Exception as exc:
        logger.warning(f"child session auto game start path lookup failed: {exc}")
        return False
    if not game_path:
        logger.warning(f"child session {session_id} ready but game exe path is not configured")
        return False
    client = device_manager.child_session_client()
    tab._ok_autostart_session = session_id
    tab._ok_autostart_running = True
    thread = threading.Thread(
        target=lambda: _run_auto_launch_game(tab, session_id, client, device, game_path),
        name=f"ChildSessionAutoGame-{session_id}",
        daemon=True,
    )
    tab._ok_autostart_thread = thread
    thread.start()
    return True


def maybe_enter_title_for_executor(executor, f10):
    """Runs before a one-time task requests its first frame, on the executor thread."""
    task = getattr(executor, 'current_task', None)
    interaction = getattr(executor, 'interaction', None)
    if task is None or not isinstance(interaction, ChildSessionAdapter):
        return False
    from src.child_title import ensure_title_entered
    return ensure_title_entered(interaction, task, f10)


def _wrap_prepare_task_for_run(original):
    def _prepare_task_for_run(self, is_trigger_task):
        task = getattr(self, 'current_task', None)
        if is_trigger_task or task is None or not isinstance(getattr(self, 'interaction', None), ChildSessionAdapter):
            return original(self, is_trigger_task)
        from ok import og
        from ok.task.exceptions import TaskDisabledException
        from src.child_start import RunHandover, join
        from src.child_title import refuse_f10
        f10 = join(getattr(og, 'device_manager', None))  # 接过「开始」时就在监听的那一份
        try:
            refuse_f10(task, f10)  # OK 接下来会清除子会话里的停止记录
            if not getattr(task, 'enabled', True):  # 取出后、准备前已经取消
                raise TaskDisabledException()
            result = original(self, is_trigger_task)
            maybe_enter_title_for_executor(self, f10)
            self._ok_run_handover = RunHandover(self, task, f10)  # OK 可能还要取一张画面才调用 run()
            return result
        finally:
            f10.release()
    _prepare_task_for_run.__wrapped__ = original
    return _prepare_task_for_run


def _connect_child_session(controller, client):
    """请界面连接子会话并等 agent 就绪，与 OK 的做法相同。先于 OK 执行，才能在它启动 EXE 之前改走启动器。"""
    from ok.core.events import communicate
    communicate.child_session_connect.emit()
    communicate.starting_emulator.emit(False, None, int(controller.start_timeout))
    if client.wait_until_reachable(controller.start_timeout, controller.exit_event, controller._cancelled):
        return True
    communicate.starting_emulator.emit(
        True, controller.tr('Child session is not ready. Open the Child Session tab and connect.'), 0)
    return False


def _refuse_native_launch(controller):
    """OK 只在直接启动 EXE 之前取启动参数。子会话里不允许这样启动：没有启动器的密钥，而且可能刚刚点过启动器。"""
    from ok import og
    original = controller._launch_arguments

    def launch_arguments(device):
        if og.device_manager.uses_child_session():
            raise RuntimeError('游戏窗口刚出现又消失了，没有再次启动。请查看子会话中的游戏，再重新开始。')
        return original(device)
    controller._launch_arguments = launch_arguments


def _wrap_start_child_session(original):
    """Wrap upstream child-session start with the launcher-aware path."""
    def start_child_session(self, device, initial_refresh_done=False):
        from ok import og
        previous_timeout = getattr(self, "start_timeout", None)
        if isinstance(previous_timeout, (int, float)) and previous_timeout < CHILD_START_TIMEOUT:
            self.start_timeout = CHILD_START_TIMEOUT
        from src.child_start import join
        # 通常接过点「开始」时的那一份；任务直接调用 start_device() 时从这里开始监听。
        dm, cancelled = og.device_manager, self._cancelled
        f10 = join(dm)

        def cancelled_or_f10():
            if f10.pressed and not self._cancel_requested.is_set():
                f10.stop()
            return cancelled() or f10.pressed
        wait_until_ready = self._wait_until_device_ready

        def ready_and_not_cancelled(**kwargs):
            return wait_until_ready(**kwargs) and not self._cancelled()  # OK 接着就把游戏切到前台
        self._ok_f10, self._cancelled, self._wait_until_device_ready = f10, cancelled_or_f10, ready_and_not_cancelled
        try:
            started = False
            if self._cancelled():
                return False
            client = dm.child_session_client()
            if client.try_call("ping") is None and not _connect_child_session(self, client):
                return False
            dm.do_refresh(True)
            if dm.hwnd_window is None or not dm.hwnd_window.exists:
                started = start_game_via_launcher(self, client, device)
                if not started:
                    if f10.pressed:
                        f10.stop()
                    return False
            if not original(self, device, initial_refresh_done) or self._cancelled():
                return False
            if started:
                request_entry(dm, f10)  # 排在任务前面执行
            return True
        finally:
            self._cancelled, self._wait_until_device_ready, self._ok_f10 = cancelled, wait_until_ready, None
            f10.release()
            if previous_timeout is not None:
                self.start_timeout = previous_timeout
    start_child_session.__wrapped__ = original
    return start_child_session


def _watch_f10_from_start(controller):
    """从点「开始」起监听 F10，直到 OK 启用任务为止；之后由自动进入和任务的准备步骤接着占用。"""
    from collections import deque
    from types import MethodType
    from src.child_start import begin
    from src.config import child_selected
    start, do_start, requests = controller.start.__func__, controller.do_start.__func__, deque()

    def listen():
        from ok import og
        dm = getattr(og, 'device_manager', None)
        return begin(dm) if dm is not None and child_selected(dm) else None  # 本机启动有自己的监听

    def start_with_f10(self, task=None, exit_after=False):
        f10 = listen()
        requests.append(f10)  # OK 按顺序在另一个线程执行 do_start()
        try:
            return start(self, task, exit_after)
        except Exception:
            requests.remove(f10)
            if f10 is not None:
                f10.release()
            raise

    def do_start_with_f10(self, task=None, exit_after=False, from_queue=False):
        f10 = requests.popleft() if from_queue and requests else listen()
        if f10 is None:
            return do_start(self, task, exit_after, from_queue)
        try:
            return do_start(self, task, exit_after, from_queue) and not f10.pressed
        finally:
            self.starting = False  # 任务已取消时 OK 直接返回，不清除这个标记
            f10.release()
    controller.start = MethodType(start_with_f10, controller)
    controller.do_start = MethodType(do_start_with_f10, controller)


def prepare_child_app(app):
    """Bind before OK.start(), after OK has created this app’s executor and controller."""
    from types import MethodType
    controller, executor = app.app.start_controller, app.task_executor
    start = _wrap_start_child_session(controller._start_child_session.__func__)
    controller._start_child_session = MethodType(start, controller)
    _refuse_native_launch(controller)
    _watch_f10_from_start(controller)
    # on_run also fires on enqueue and inside HotelTask.run. Only this seam
    # runs once on the executor before the first frame of a one-time task.
    prepare = _wrap_prepare_task_for_run(executor._prepare_task_for_run.__func__)
    executor._prepare_task_for_run = MethodType(prepare, executor)
    finish = executor._finish_task.__func__

    def _finish_task(self, task, is_trigger_task):
        """不论任务怎样结束、有没有调用过 run()，OK 都会执行这一步。"""
        handover = getattr(self, '_ok_run_handover', None)
        if handover is not None and handover.task is task:
            self._ok_run_handover = None
            handover.close()
        return finish(self, task, is_trigger_task)
    executor._finish_task = MethodType(_finish_task, executor)
    # OK 停用任务和退出时调用：没有任务在等了就关闭 F10 监听。
    for name in ('remove_onetime_task', 'destroy'):
        setattr(executor, name, MethodType(_settle_f10_after(getattr(executor, name).__func__), executor))


def _settle_f10_after(original):
    def run(self, *args):
        result = original(self, *args)
        from ok import og
        from src.child_start import settle
        settle(getattr(og, 'device_manager', None))
        return result
    return run


def agent_script():
    return os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "child_session_agent.py"))


def keep_auto_start_game(host):
    """让 configs/child_session.json 保留 auto_start_game。

    OK 读取配置时会删掉默认值里没有的键并立即写回文件，所以要赶在它第一次读取之前取出用户的值。
    不是 true/false 的值按默认的 true 处理，与 OK 的其他开关一致。
    """
    original = host.settings

    def settings():
        if host._settings is not None:
            return original()
        from ok.util.config import Config
        from ok.util.file import get_relative_path, read_json_file
        saved = read_json_file(get_relative_path(Config.config_folder, 'child_session.json'))
        value = saved.get(AUTO_START_GAME) if isinstance(saved, dict) else None
        current = original()
        current.default[AUTO_START_GAME] = True
        current[AUTO_START_GAME] = value if isinstance(value, bool) else True
        return current

    host.settings = settings


def install():
    """Install project child-session hooks in-process (no upstream files are changed)."""
    global _INSTALLED
    if _INSTALLED:
        return
    from ok.child_session import host
    from ok.device import DeviceManager as device_manager_module

    host.agent_script = agent_script
    keep_auto_start_game(host)
    from ok.child_session.host import project_dir as child_project_dir
    from src.child_session_paths import configure as configure_child_state
    configure_child_state(child_project_dir())

    # MainWindow imports this factory lazily. Keep the native QWidget, signals,
    # login and status handling; never overwrite methods on the framework class.
    from ok.ui.qt.child_session import child_session_tab
    NativeTab = child_session_tab.ChildSessionTab

    class ProjectChildSessionTab(NativeTab):
        def _maybe_auto_start(self):
            # Opening or refreshing the page must not log in to Windows.
            self._auto_start_checked = True

        def start_session(self, ask_password=False):
            self._ok_user_connect = True
            try:
                result = NativeTab.start_session(self, ask_password)
            except BaseException:
                self._ok_user_connect = False
                self._ok_consent_generation = None
                raise
            self._ok_consent_generation = self._launch_generation
            return result

        def _on_start_requested(self):
            self._ok_explicit_task_start = True
            try:
                return NativeTab._on_start_requested(self)
            except BaseException:
                self._ok_explicit_task_start = False
                raise

        def _apply_status(self, status):
            self.device_manager._ok_child_tab = self  # 连接或启动游戏期间拒绝切换
            result = NativeTab._apply_status(self, status)
            try:
                maybe_auto_start_child_game(self, status)
            except Exception as exc:
                from ok.util.logger import Logger
                Logger.get_logger(__name__).warning(f"child session auto game start hook failed: {exc}")
            return result

        def toggle_session(self):
            if self.view.is_connected or self._starting:
                clear_consent(self)
            return NativeTab.toggle_session(self)

        def _on_disconnected(self, reason):
            clear_consent(self)
            return NativeTab._on_disconnected(self, reason)

    def clear_consent(tab):
        tab._ok_user_connect = False
        tab._ok_explicit_task_start = False
        tab._ok_consent_generation = None

    child_session_tab.ChildSessionTab = ProjectChildSessionTab
    device_manager_module.ChildSessionInteraction = ChildSessionAdapter
    _INSTALLED = True


class _Disconnected:
    """切换失败后代替输入适配器。interaction 为 None 时 OK 的 sleep 会一直等待，正在操作的常驻任务无法结束。"""
    capture = None

    def should_capture(self):
        # OK 在取帧和 sleep 时调用。正在操作的任务就此结束，常驻任务的开关不变；只看画面的继续等待重连。
        if default_lease_manager().held:
            from ok.task.exceptions import TaskDisabledException
            raise TaskDisabledException()
        return True

    def foreground_input(self, *, no_steal_focus=False):
        raise refused('截图和输入没有连接，未发送输入。' + RECONNECT)

    estate_input = foreground_input

    def on_run(self):
        pass

    on_destroy = on_run


RECONNECT = '请在连接面板点刷新重试，或换一种截图方式。'


AUTO_ENTRY = '正在自动进入游戏'


def _ok_switch_busy(dm):
    """当前截图或输入可能仍在使用时返回原因，此时不能切换。"""
    from ok import og
    if getattr(getattr(getattr(og, 'app', None), 'start_controller', None), 'starting', False):
        return '任务正在启动'
    executor = getattr(og, 'executor', None)
    if _onetime_tasks(executor):
        return '任务运行中或正在排队'
    if default_lease_manager().held:
        return '正在操作游戏'  # 常驻任务只在真正接手时持有窗口租约，等待画面时没有
    if executor is not None:
        from src.child_start import ENTRY_JOB
        if getattr(getattr(executor, 'current_job', None), 'name', None) == ENTRY_JOB:
            return AUTO_ENTRY
        if (getattr(executor, 'current_job', None) is not None
                or getattr(executor, '_exclusive_owner', None) is not None):
            return '执行器正被占用'
    tab = getattr(dm, '_ok_child_tab', None)
    if getattr(tab, '_starting', False) or getattr(tab, '_ok_autostart_running', False):
        return '子会话正在连接或启动游戏'
    return None


def _title_owner(adapter):
    """(会话, agent PID)，读不到时为 None。只读 agent 的状态文件，不发送命令。"""
    info = adapter.client.agent_info() or {}
    owner = info.get('session'), info.get('pid')
    return owner if all(owner) else None


def _switch_user_message(message):
    """写日志并在 OK 界面提示；不向 Qt 槽函数抛出异常。"""
    from ok.util.logger import Logger
    Logger.get_logger(__name__).warning(message)
    try:
        from ok.core.notifications import alert_error
        alert_error(message)
    except Exception:
        pass


def _switch_rejected(message):
    """拒绝切换：提示用户，并让连接面板重新读取当前方式，恢复原来的选项。"""
    _switch_user_message(message)
    try:
        from ok.core.events import communicate
        communicate.adb_devices.emit(True)
    except Exception:
        pass


def _install_switch_guards(dm):
    """包装设备管理器的切换入口和 do_start。

    切换请求增加 _ok_switch_seq 并排队；do_start 逐个执行，成功后把开始时的序号记为 _ok_switch_applied_seq。
    两者不等，或切换失败（_ok_switch_failed）时，没有驱动可以发送输入（松开除外）。
    """
    # request 只保护请求，界面线程不会等待正在执行的 do_start；applying 让切换和刷新逐个执行。
    request, applying = threading.RLock(), threading.RLock()
    original_do_start = dm.do_start
    # 随适配器重建传递：共用的标题记录、「已进入」的（游戏 PID，确认时的会话、agent 和窗口），仍有键没松开的旧驱动。
    title, entered, unreleased = {}, (None, None), []
    nested = False
    dm._ok_switch_seq = dm._ok_switch_applied_seq = 0
    dm._ok_switch_failed = False

    def guard(setter, label):
        def guarded(target):
            nonlocal nested
            with request:
                if nested:  # 框架的 set_capture 会再调用 set_interaction，属于同一次请求
                    setter(target)
                    return
                reason = _ok_switch_busy(dm)
                if reason is None:
                    before = dm._active_capture(), dm._active_interaction()
                    nested = True
                    try:
                        setter(target)
                    finally:
                        nested = False
                        if before != (dm._active_capture(), dm._active_interaction()):
                            dm._ok_switch_seq += 1
                            # 框架自己的 start() 在 do_start 执行期间会丢弃请求，这里保证之后再执行一次。
                            dm.handler.post(dm.do_start, remove_existing=True)
                    return
            # 从 Qt 槽函数调用，槽里没有 try/except：只提示，不抛出。
            stop = '按 F10 停止' if reason == AUTO_ENTRY else '先停止'
            _switch_rejected(f'{reason}，不能切换{label}。请等它结束，或{stop}再切换。')
        return guarded

    def retire(adapter):
        """松开旧驱动按住的键并关闭它。on_destroy 会等正在发送的命令结束，此后旧驱动只能松开。"""
        nonlocal entered
        entered = adapter._ok_title_entered_pid, adapter._ok_title_entered_by
        close(adapter)

    def close(adapter):
        adapter.on_destroy()
        with adapter._lock:
            stuck, adapter._drivers = adapter._drivers, []
        # 子会话已更换时按键随它消失，不必提示；记录留给下一个适配器的 _new 按同样的规则清除。
        unreleased.extend(stuck)
        names = sorted({name for item in stuck for name in item.held_names()
                        if not (item._replaced and item._replaced.session_changed)})
        if names:
            _switch_user_message(f'切换截图方式时没能松开子会话中按住的 {"、".join(names)}。切回子会话后，'
                                 '下一个任务开始前会再次松开；也可以在子会话内按一下再松开。')

    def restore_entered(adapter):
        # 「已进入」会放行任务，只在同一会话的同一 agent 内有效：agent 重启后，新游戏进程可能恰好用了相同的 PID。
        pid, owner = entered
        if owner is not None and owner[:2] == _title_owner(adapter):
            adapter._ok_title_entered_pid, adapter._ok_title_entered_by = pid, owner

    def stop_tasks(message):
        """截图和输入连接失败：结束普通任务，后面排队的也没有截图可用。返回是否打断了操作。

        不停用常驻任务，它们的开关会被保存；正在操作的由 _Disconnected 和失效的驱动结束这一次。
        """
        from ok import og
        executor = getattr(og, 'executor', None)
        tasks = _onetime_tasks(executor)
        operating = default_lease_manager().held
        for task in tasks:
            if task is executor.current_task:
                task.info_set('错误', message)
            task.disable()
            if task.paused:
                task.unpause()  # 与 OK 停止当前任务的做法相同，否则暂停标记会留到下次
        return bool(tasks) or operating

    def fail(seq, leaving, cause):
        stopped = '截图和输入连接失败，已停止正在进行的操作，不会再发送任何输入。' + RECONNECT
        interrupted = stop_tasks(stopped)  # 先看谁在操作：断开后常驻任务会立刻结束并放开租约
        dm._ok_switch_failed = True
        current, capture, dm.capture_method, dm.interaction = (
            dm.interaction, dm.capture_method, None, _Disconnected())
        from ok.util.logger import Logger
        Logger.get_logger(__name__).error(f'capture switch failed, target={dm._active_capture()}: {cause!r}')
        if interrupted:
            _switch_user_message(stopped)
        elif dm._ok_switch_applied_seq != seq == dm._ok_switch_seq:  # 空闲时刷新失败或已有更新的请求时不弹提示
            _switch_user_message('切换截图方式失败，当前没有连接，不会发送任何输入。' + RECONNECT)
        if leaving is not None:
            retire(leaving)
        if current is not leaving and isinstance(current, ChildSessionAdapter):
            close(current)
        if capture is not None:
            try:
                capture.close()
            except Exception:
                pass

    def guarded_do_start(*args, **kwargs):
        with applying:
            with request:
                seq = dm._ok_switch_seq
            leaving = dm.interaction if isinstance(dm.interaction, ChildSessionAdapter) else None
            if leaving is not None and not child_selected(dm):
                retire(leaving)  # 先松开旧驱动，再连接宿主窗口
            ready = dm.get_preferred_device() is not None
            try:
                result = original_do_start(*args, **kwargs)
            except BaseException as exc:
                fail(seq, leaving, exc)
                raise
            current = dm.interaction
            if leaving is not None and current is not leaving:
                retire(leaving)
            if isinstance(current, ChildSessionAdapter):
                current._title_record = title
                if current is not leaving:
                    restore_entered(current)
                # 松键卡住时用户又选回子会话，框架会沿用刚关闭的适配器：同样要交还没松开的驱动。
                with current._lock:
                    current._drivers.extend(unreleased)
                unreleased.clear()
            if not ready:  # 设备尚未刷新，或游戏窗口刚变化：框架只选定了设备，没有连接
                if dm.get_preferred_device() is not None:
                    dm.handler.post(dm.do_start, remove_existing=True)
                return result
            if seq != dm._ok_switch_seq:
                return result  # 执行期间又有新请求，已经排在后面
            if child_selected(dm) and not (isinstance(current, ChildSessionAdapter)
                                            and current.capture is dm.capture_method is not None):
                fail(seq, leaving, 'no ChildSession capture')
                return result
            # 宿主截图为空只表示还没找到游戏窗口，与默认启动相同，由刷新或「开始」继续连接。
            dm._ok_switch_failed = False
            dm._ok_switch_applied_seq = seq
            return result

    dm.set_capture = guard(dm.set_capture, '截图方式')
    dm.set_interaction = guard(dm.set_interaction, '输入方式')
    dm.do_start = guarded_do_start


def activate_initial_capture(device_manager):
    """--child-session 启动时选中 ChildSession，与用户在界面上选择相同，之后可以切换。"""
    if device_manager.get_preferred_capture() != CHILD_SESSION:
        device_manager.set_capture(CHILD_SESSION)


def prepare_device_manager(device_manager):
    """Install the switch guards on this app's device manager and the game path fallback."""
    install()
    dm = device_manager
    _install_switch_guards(dm)
    configured = dm.child_session_config or {}
    game_path = configured.get("game_path") or os.getenv("OK_SP_CHILD_GAME_PATH", "").strip()
    if game_path:
        if not os.path.isfile(game_path) or os.path.basename(game_path).casefold() != GAME_EXE.casefold():
            raise RuntimeError("OK_SP_CHILD_GAME_PATH 必须是存在的 " + GAME_EXE + " 完整路径")
        original = dm.get_exe_path
        def with_fallback(device):
            return original(device) or game_path
        dm.get_exe_path = with_fallback
