"""日志小窗的快捷键：长按 F10 开始，按 F10 停止，F8 关闭或重新打开小窗。

只在游戏或助手窗口位于前台时响应；小窗关着时 F10 只用来停止，不开启任务。没有任务在跑时，开启的是最近用过的那项：某个任务，或实时辅助。
记住本轮按下的 F10，交给任务自己检查，同时停掉实时辅助，避免任务刚停又被接手。"""
import threading
import time

from src.daily_flow.player_input import remember_f10

F8, F10 = 0x77, 0x79
HOLD = .6          # 长按秒数
SETTLE = 1.5       # 任务刚结束这段时间内开始的按下不算开启，避免本想结束却又启动一轮
DEFAULT_TASK = 'DailyUnifiedTask'
ASSIST = '实时辅助'
TOGGLE_SWITCH = 'F10 快捷开关常驻战斗'
DEBOUNCE_SECONDS = 0.45

_toggle_lock = threading.Lock()


def _find_combat_assist(executor):
    for task in getattr(executor, 'trigger_tasks', ()) or ():
        if type(task).__name__ == 'CombatAssist':
            return task
    return None


def _emit_notice(message, title='F10 快捷键', error=False):
    try:
        from ok.core.events import communicate
        communicate.notification.emit(message, title, error, False, None, None, None)
    except Exception:
        pass


def _update_task_ui(task):
    try:
        from ok.core.events import communicate
        if hasattr(communicate, 'task'):
            communicate.task.emit(task)
    except Exception:
        pass


def quick_toggle_enabled():
    try:
        from ok import og
        return og.global_config.get_config('高级').get(TOGGLE_SWITCH) is True
    except Exception:
        return False


class QuickToggleLogic:
    """F10 快捷开关常驻战斗状态机：按下边沿立即急停，空闲完整按下并松开后才开启。"""

    def __init__(self, *, settle=SETTLE, debounce=DEBOUNCE_SECONDS):
        self.settle = settle
        self.debounce = debounce
        self.mode = None          # None | 'stop' | 'disable' | 'arm_enable' | 'ignore'
        self.busy_until = 0.0
        self.last_action = -1e9

    def cancel(self):
        self.mode = None

    def step(self, now, f10, busy, assist_enabled):
        if busy:
            self.busy_until = max(self.busy_until, now + self.settle)
        if f10:
            if self.mode is None:
                if busy:
                    self.mode = 'stop'
                    self.busy_until = max(self.busy_until, now + self.settle)
                    return 'stop_onetime'
                if assist_enabled:
                    self.mode = 'disable'
                    self.busy_until = max(self.busy_until, now + self.settle)
                    return 'disable'
                if now >= self.busy_until and now - self.last_action >= self.debounce:
                    self.mode = 'arm_enable'
                else:
                    self.mode = 'ignore'
                return None
            # 按住期间若出现新任务、排队或启动等待，急停永远优先，取消开启意图。
            if busy and self.mode != 'stop':
                self.mode = 'stop'
                self.busy_until = max(self.busy_until, now + self.settle)
                return 'stop_onetime'
            if self.mode in ('stop', 'disable'):
                self.busy_until = max(self.busy_until, now + self.settle)
            return None
        # F10 松开边沿：只有本次按下全程空闲且未曾停止任务，才在松开后开启，避免刚开启即被 F10 停掉。
        action = None
        if (self.mode == 'arm_enable' and not busy and not assist_enabled
                and now >= self.busy_until and now - self.last_action >= self.debounce):
            self.last_action = now
            action = 'enable'
        self.mode = None
        return action


def _resolve_runtime(executor=None, start_controller=None):
    if executor is None:
        try:
            from ok import og
            executor = getattr(og, 'executor', None)
            if start_controller is None:
                start_controller = getattr(getattr(og, 'app', None), 'start_controller', None)
        except Exception:
            executor = None
    elif start_controller is None:
        start_controller = getattr(executor, 'start_controller', None)
    return executor, start_controller


def _quick_state(executor, start_controller):
    trigger = _find_combat_assist(executor)
    current = getattr(executor, 'current_task', None)
    queued = [t for t in (getattr(executor, 'onetime_task_queue', ()) or ())
              if t is not trigger and getattr(t, 'enabled', False)]
    starting = bool(getattr(start_controller, 'starting', False))
    other_running = (current is not None and current is not trigger and getattr(current, 'enabled', True))
    busy = bool(other_running or queued or starting)
    combat_enabled = bool(trigger is not None and getattr(trigger, 'enabled', False))
    return busy, trigger, combat_enabled, current, queued, starting


def apply_quick_toggle(action, executor=None, start_controller=None):
    """执行一次 F10 状态机动作（'stop_onetime' / 'disable' / 'enable'）。"""
    executor, start_controller = _resolve_runtime(executor, start_controller)
    if executor is None or action not in ('stop_onetime', 'disable', 'enable'):
        return 'noop'
    with _toggle_lock:
        busy, trigger, combat_enabled, current, queued, starting = _quick_state(executor, start_controller)
        if action == 'stop_onetime':
            name = getattr(current, 'name', None) if (current is not None and current is not trigger) else None
            if current is not None and current is not trigger:
                try:
                    current.disable()
                except Exception:
                    pass
            for queued_task in queued:
                if name is None:
                    name = getattr(queued_task, 'name', None)
                try:
                    queued_task.disable()
                except Exception:
                    pass
            if starting and callable(getattr(start_controller, 'cancel_start', None)):
                try:
                    start_controller.cancel_start()
                except Exception:
                    pass
                if name is None:
                    name = '启动等待'
            if assists() and not getattr(executor, 'paused', False) and callable(getattr(executor, 'pause', None)):
                try:
                    executor.pause()
                except Exception:
                    pass
            _emit_notice(f'已按 F10 停止「{name or "当前任务"}」；松开后再按 F10 可开关常驻自动战斗。')
            return 'stopped_onetime'

        if trigger is None:
            return 'noop'

        if action == 'disable':
            if not combat_enabled:
                return 'noop'
            trigger.disable()
            if hasattr(trigger, 'info_set'):
                trigger.info_set('状态', '已关闭（按 F10 开启）')
            _emit_notice('已关闭常驻自动战斗（再按 F10 开启）')
            _update_task_ui(trigger)
            return 'disabled'

        # action == 'enable'：复核仍为空闲且未开启，防止按键松开与任务入队竞态。
        if busy or combat_enabled:
            return 'skipped_busy'
        trigger.enable()
        if getattr(executor, 'paused', False) and callable(getattr(executor, 'start', None)):
            try:
                executor.start()
            except Exception:
                pass
        if hasattr(trigger, 'info_set'):
            trigger.info_set('状态', '待机监听中（按 F10 关闭）')
        _emit_notice('已开启常驻自动战斗（按 F10 关闭）')
        _update_task_ui(trigger)
        return 'enabled'


def _dispatch_quick_toggle(action, executor, start_controller):
    threading.Thread(target=apply_quick_toggle, args=(action, executor, start_controller), daemon=True).start()


class KeyLogic:
    """纯判断：输入按键状态，返回 'start' / 'stop' / 'toggle' / None。"""

    def __init__(self):
        self.since = None       # 本次 F10 按下的时刻；按下时不能开启则为 False
        self.stopped = False    # 这次按下已经发过停止
        self.f8 = False
        self.busy_until = 0.

    def step(self, now, f10, f8, running, active):
        action = None
        if running:
            self.busy_until = now + SETTLE
        if f10:
            if self.since is None:
                self.since = now if active and now >= self.busy_until else False
            if running:
                self.since = False
                if not self.stopped:
                    self.stopped, action = True, 'stop'
        else:
            # 松开后才开启：任务一启动就会检查 F10，按着启动会立刻被停掉。
            if self.since and active and not running and now-self.since >= HOLD:
                action = 'start'
            self.since, self.stopped = None, False
        if f8 and not self.f8 and active:
            action = action or 'toggle'
        self.f8 = f8
        return action


def running_task():
    from ok import og
    executor = getattr(og, 'executor', None)
    task = getattr(executor, 'current_task', None)
    return task if task is not None and task in executor.onetime_tasks and task.enabled else None


def cancel_queue():
    """按 F10 是要全停：排在后面的任务一起取消，不能刚停下又接着跑下一项。"""
    from ok import og
    for task in list(og.executor.onetime_task_queue):
        task.disable()


def assists():
    """已开启的实时辅助。"""
    from ok import og
    from src.start_queue import live_on
    return live_on(getattr(og, 'executor', None))


def assisting():
    """实时辅助正在等待或接手。"""
    from ok import og
    executor = getattr(og, 'executor', None)
    return executor is not None and not executor.paused and bool(assists())


class Hotkeys:
    def __init__(self, toggle, enabled):
        self.toggle = toggle
        self.enabled = enabled  # 小窗是否打开
        self.last = None        # 最近用过的任务；None 表示实时辅助（没打开任何一项时用一键日常）
        self.stopping = False
        self.stop_feedback = None  # 仅供小窗显示，不参与按键判断
        self.f10_held = False
        self.asked = 0.         # 上次要求开启的时刻，供小窗立刻显示「正在开启」
        self.quick_logic = QuickToggleLogic()
        self.logic = KeyLogic()

    def next_task(self):
        """长按 F10 会开启的任务；None 表示开启实时辅助。

        开着实时辅助时，继续的是它们，或刚停下的单项任务，不会去开一键日常。"""
        from ok import og
        last, live = self.last, assists()
        if last is not None and getattr(last, 'visible', True) and not (live and type(last).__name__ == DEFAULT_TASK):
            return last
        if live:
            return None
        tasks = getattr(getattr(og, 'executor', None), 'onetime_tasks', None) or ()
        return next((t for t in tasks if type(t).__name__ == DEFAULT_TASK), None)

    def next_name(self):
        task = self.next_task()
        return ASSIST if task is None else task.name

    def start(self):
        from ok import og
        controller = og.app.start_controller
        if controller.starting or getattr(og.executor, 'exclusive_owner', None) is not None:
            return
        self.asked = time.monotonic()
        controller.start(self.next_task())

    def opening(self):
        """按过开启、但任务或实时辅助还没真正跑起来。"""
        if self.stop_feedback and self.asked <= self.stop_feedback[0]:
            return False
        return bool(self.asked) and time.monotonic()-self.asked < 10 and running_task() is None and not assisting()

    def stop_assists(self):
        from ok import og
        if self.stopping and running_task() is None:
            self.stopping = False
            if assists():
                og.executor.pause()

    def poll(self, active):
        import win32api
        import win32con
        quick = quick_toggle_enabled()
        task = None if quick else running_task()
        started = task.start_time if task is not None else None  # 先认准这一轮，读键时可能已换任务
        down = [bool(win32api.GetAsyncKeyState(k) & 0x8000) for k in (F10, F8)]
        pressed = down[0] and not self.f10_held
        self.f10_held = down[0]
        if pressed and task is not None and remember_f10(task, started):
            self.stop_feedback = (time.monotonic(), None)
            cancel_queue()
        if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in
               (win32con.VK_CONTROL, win32con.VK_MENU, win32con.VK_SHIFT, win32con.VK_LWIN)):
            down = [False, False]
            self.logic.since = None
            self.quick_logic.cancel()
        if quick:
            now = time.monotonic()
            executor, start_controller = _resolve_runtime()
            if executor is not None:
                busy, _, combat_enabled, _, _, _ = _quick_state(executor, start_controller)
                quick_action = self.quick_logic.step(now, down[0], busy, combat_enabled)
                if quick_action is not None:
                    _dispatch_quick_toggle(quick_action, executor, start_controller)
            else:
                self.quick_logic.cancel()
            action = self.logic.step(now, False, down[1], False, active())
            if action == 'toggle':
                self.toggle()
            return
        self.quick_logic.cancel()
        waiting = assisting()
        if task is not None and getattr(task, 'visible', True):     # 页面上点的导入不算，长按 F10 仍是原来那项
            self.last = task
        elif waiting and not self.stopping:
            self.last = None
        action = self.logic.step(time.monotonic(), *down, task is not None or waiting, active())
        if action == 'stop' and (task is not None or active()):  # 切到别的程序时按 F10 不影响实时辅助
            self.stop_feedback = (time.monotonic(), None)
            self.stopping = True
        elif self.stop_feedback and task is None and not waiting:
            requested, finished = self.stop_feedback
            if finished is None:
                self.stop_feedback = (requested, time.monotonic())
        self.stop_assists()
        if action == 'start':
            if self.enabled():
                self.start()
        elif action == 'toggle':
            self.toggle()

    def run(self, active):
        def loop():
            while True:
                try:
                    self.poll(active)
                except Exception:
                    time.sleep(1)  # 快捷键不能影响任务
                time.sleep(.04)
        threading.Thread(target=loop, name='OverlayKeys', daemon=True).start()
