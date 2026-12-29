"""只调整战斗设置的操作模式。验证后交还原任务，不触碰其他开关。"""
from contextlib import ExitStack, suppress
from pathlib import Path

import cv2
import numpy as np

from src.daily_flow.reconnect import monotonic, recoveries
from src.resolution import supported_size

from src.daily_flow.menu import first_page_mark
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.frame_gate import FrameGate, read_frame
from src.daily_flow.template_match import Feature, unique_hit
from src.daily_flow.modules import fight_icon
from src.daily_flow.key_vision import hud_key, key_inside

MOVED = 6       # 光标停上去以后，要点的地方差不到这么多像素就算没动


def simple_seen(task, native, *, seen=None):
    window = getattr(native, 'identity', None)  # 同时核对游戏进程和窗口，只记在本次运行的执行器上
    if seen is None:
        seen = window is not None and window == getattr(task.executor, '_simple_window', None)
    task.executor._simple_window = window if seen else None
    return seen


def available():
    return any(Path('assets/templates').glob('sp_auto_settings_gear_1920x1080_*.png'))


def classify(hit, bright_key=None, simple=None, tab_key=None, hover=False, *, e_key=None, restore=False):
    """bright_key、tab_key、simple、e_key：H 键、Tab 键、「简化模式」和 E 键的模板没过线时，各自的补充核对。

    hover：光标正停在「简化模式」那一行上。整行会变亮，右边的空圈认不出，只看其余几处。"""
    def s(name, *box, threshold=.82):
        return hit('settings_'+name, *box, threshold)

    if s('title', 88, 19, 180, 70):
        close = s('close', 1793, 15, 1896, 111, threshold=.83)
        if not close:
            return None
        if not s('battle_title', 90, 52, 209, 118):
            tab = s('battle_tab', 524, 31, 1256, 96, threshold=.71)
            return ('settings', tab) if tab else None
        # 滚动后不再以原行的坐标操作。
        if not s('mode_row', 37, 510, 222, 587):
            return None
        classic = s('classic_current', 1544, 510, 1715, 587)
        simple = s('simple', 1544, 510, 1715, 587)
        if bool(simple) == bool(classic):
            return None
        upper = s('classic_selected', 1550, 607, 1715, 662)
        lower = s('simple_option', 1550, 680, 1715, 737)
        if upper or lower:
            if not (upper and lower):
                return None
            if restore:
                if (simple and s('checked', 1800, 685, 1858, 734, threshold=.85)
                        and (hover or s('empty', 1800, 612, 1858, 659, threshold=.85))):
                    return 'pick_classic', upper
                return None
            if (classic and s('checked_upper', 1800, 612, 1858, 659, threshold=.85)
                    and (hover or s('empty_lower', 1800, 685, 1858, 734, threshold=.85))):
                return 'pick_simple', lower
            if (simple and s('checked', 1800, 685, 1858, 734, threshold=.85)
                    and s('empty', 1800, 612, 1858, 659, threshold=.85)):
                return 'fold', simple
            return None
        if restore:
            return ('open_simple', simple) if simple else ('close_classic', close)
        return ('simple', close) if simple else ('classic', classic)

    if hit('menu_anchor',250,255,475,355,.84) and first_page_mark(hit):
        gear = s('gear', 1519, 281, 1600, 359)
        return ('menu', gear) if gear else None
    if ((s('simple_hud', 1730,483,1906,536,threshold=.70) or simple and simple())
            and (hit('combat_e_key',1740,870,1855,928,.71) or e_key and e_key())
            and hit('combat_shift',1740,601,1920,667,.67)):
        return 'in_combat', None
    if ((hit('hud_h',310,25,365,88,.80) or bright_key and bright_key())
            and (hit('hud_tab',1780,1008,1895,1069,.80) or hit('hud_tab',1780,966,1895,1027,.80)    # 骑着马时高一格
                 or hit('hud_j',38,134,108,220,.81)
                 or tab_key and tab_key())
            and (hit('hud_esc',1780,77,1895,135,.81) or hit('hud_alt',1780,77,1895,135,.81))):
        return 'world', None
    return None


def _tab_key(frame):
    """找不到双剑时核对两侧键帽和唯一的选中圈。末页往左，前面的页往右。"""
    q = np.zeros((31, 31), np.uint8)
    cv2.rectangle(q, (3, 3), (27, 27), 140, 1, cv2.LINE_AA)
    e = q.copy()
    cv2.ellipse(q, (15, 14), (6, 7), 0, 0, 360, 180, 2, cv2.LINE_AA)
    cv2.line(q, (14, 18), (21, 24), 180, 2, cv2.LINE_AA)
    cv2.line(e, (12, 8), (12, 22), 180, 2, cv2.LINE_AA)
    for y in (8, 15, 22):
        cv2.line(e, (11, y), (17 if y == 15 else 19, y), 180, 1, cv2.LINE_AA)
    for x, key in ((501, q), (1275, e)):
        if cv2.matchTemplate(frame[43:86, x-20:x+20, 1], key, cv2.TM_CCOEFF_NORMED).max() < .74:
            return None
    top = frame[26:36, 524:1256, 1].max(0)
    bottom = frame[91:101, 524:1256, 1].max(0)
    arc = np.flatnonzero((top > 150) & (bottom > 150))
    if len(arc) >= 18 and arc[-1]-arc[0] < 52:
        x = 524 + round((arc[0]+arc[-1])/2)
        return ('q' if x > 1140 else 'e'), x


def _missing(frame, seen, hit):
    if 'settings_title' not in seen:
        return '未认出设置页标题'
    if 'settings_close' not in seen:
        return '未认出设置页关闭按钮'
    if 'settings_battle_title' not in seen:
        return _tab_key(frame) or '未认出战斗页签'
    if 'settings_mode_row' not in seen:
        # 行可能已滚出画面。右边的滚动条亮段约 420 像素，上方留空才往回滚。
        bar = np.flatnonzero(frame[120:990, 1883:1888, 1].max(1) > 80)
        if hit('settings_mode_row', 37, 120, 222, 551, .82) or (
                len(bar) >= 350 and bar[0] > 10 and bar[-1]-bar[0] < 460):
            return 'scroll', None
        return '未认出操作模式行'
    return '未认出操作模式选项'


def wait_page(read, sleep, *pages, after=None):
    start = monotonic()
    end = start + (10 if after and after[0] in ('world', 'menu') else 6)
    previous = None
    while monotonic() < end:
        before = recoveries()
        current = read()
        if before != recoveries():
            previous = None
        if current and current != after and current[0] in pages and previous == current:
            return current
        if current != previous:
            end = min(start+16, max(end, monotonic()+3))
        previous = current
        sleep(.10)
    if previous and previous[0].startswith('未认出'):
        raise RuntimeError(previous[0])
    if previous and previous[0] in ('q', 'e', 'settings'):
        raise RuntimeError('未认出战斗页签')
    if previous and previous[0] == 'scroll':
        raise RuntimeError('未认出操作模式行')
    if 'settings' in pages:
        raise RuntimeError('未认出设置页标题')
    raise RuntimeError('未确认简化模式或返回页面，停止操作。请从大世界或主菜单启动')


class _RestoreSkipped(RuntimeError):
    """只放弃改回，不作为任务停止原因。"""


def switch_mode(read, send, sleep, *, return_world=False, allow_combat=False, finish=None,
                restore=False, changed_to_simple=None, confirmed_classic=None):
    def go(view, *destinations):
        if read() != view:
            raise RuntimeError('设置页面或按钮已变化，未继续点击')
        send(*view)
        return wait_page(read, sleep, *destinations, after=view)

    source, option, target = (('open_simple', 'pick_classic', 'close_classic') if restore else
                              ('classic', 'pick_simple', 'simple'))
    modes = (source, option, target) if restore else (source, option, target, 'fold')
    tabs = ('settings', 'q', 'e', 'scroll', *modes)
    current = wait_page(read, sleep, 'world', 'menu', 'in_combat', *tabs)
    if restore:
        if current[0] not in ('world', 'menu'):
            raise _RestoreSkipped('未确认大世界或主菜单')
        return_world = current[0] == 'world'
    if current[0] == 'in_combat':
        if not allow_combat:
            raise RuntimeError('正在战斗中，请回到大世界或主菜单后执行日常')
        return '战斗中已显示简化模式'
    if current[0] == 'world':
        current = go(current,'menu')
    if current[0] == 'menu':
        current = go(current, *tabs)
    visited = set()
    while current[0] in ('q', 'e'):
        if len(visited) >= 8 or any(abs(current[1]-x) < 45 for x in visited):
            raise RuntimeError('未认出战斗页签')
        visited.add(current[1])
        current = go(current, *tabs)
    if current[0] == 'settings':
        current = go(current, 'scroll', *modes)
    if current[0] == 'scroll':
        current = go(current, *modes)
    if current[0] == source:
        current = go(current, option)
    changed = current[0] == option
    if changed or current[0] == 'fold':
        current = go(current, target)
    if current[0] != target:
        raise RuntimeError('操作模式未确认，不继续执行')
    if restore and confirmed_classic:
        confirmed_classic()
    if changed and not restore and changed_to_simple:
        changed_to_simple()
    if finish:
        finish(read, current)
    else:
        current = go(current, 'menu', 'world')
        if current[0] == 'menu' and return_world:
            go(current, 'world')
    if restore:
        return '已确认经典模式'
    return '已切换并复核简化模式' if changed else '已是简化模式'


class WorldChanged(Exception):
    """还没按 Esc，大世界画面已经变了。"""


def ensure_simple(task, native, lease, journal, *, combat=False, from_world=None, check=None, before_close=None,
                  change_mode=True, restore=False):
    """from_world 复核首次按 Esc 前的每帧。check 检查接管，进菜单后还会收到新画面。
    before_close 在确认简化模式后接手设置页，负责核对其他设置并返回大世界。"""
    gate = FrameGate()
    features = task.executor.feature_set
    previous = None
    # 只从大世界接手时，取帧不能顺带点击「模式切换」弹窗。
    capture = task.executor.next_frame if from_world or restore else task.next_frame

    def guard(frame=None):
        lease.assert_valid()
        journal.assert_clear()
        check_key_runtime(task)
        if hasattr(task, 'check_exit_policy'):
            task.check_exit_policy()
        native.check()
        if check:
            check(frame)

    def read(hover=False, *, recognize=None):
        guard()
        frame = read_frame(gate, task, native, guard, capture=capture)
        if (frame.shape[:2] != (1080,1920) or not supported_size(native.size)
                or task.executor.method.hwnd_window is not native.hwnd_window
                or native.hwnd_window.hwnd != native.target):
            raise RuntimeError('战斗设置检查中窗口绑定发生变化')
        if restore:
            from src.daily_flow.mode_prompt import dialog_buttons
            if dialog_buttons(frame) or (previous is None and fight_icon.visible(frame)):
                raise _RestoreSkipped('弹窗或战斗中不改操作模式')
        seen = set()
        screen = frame

        def hit(key,x,y,r,b,threshold):
            nonlocal screen
            spec = Feature('sp_auto_'+key,(x/1920,y/1080,r/1920,b/1080))
            point = unique_hit(screen, features, spec, threshold)
            if not point and not recognize and key in ('settings_empty', 'settings_empty_lower'):
                # 900p 放大后空圈会错半个像素，和键帽一样放大对齐，仍要认到空圈。
                ring = features.feature_dict.get(spec.name)
                return ring and key_inside(screen, ring.mat, (x+10, y+7, r-10, b-7))
            if point:
                seen.add(key)
                if key == 'settings_title' and not recognize:
                    # 四张设置页上，页名白字的蓝绿红峰值约为 231、250、255。
                    white = frame[65:94, 108:158, :3].max((0, 1))
                    if white.min() >= 140:
                        screen = cv2.transform(frame[:, :, :3], np.diag([231, 250, 255]/white))
            if key == 'settings_battle_tab':
                # 红点和鼠标挡住右半，左半仍能看到剑和圆弧。找到完整的也再看一遍左半，另有一处被挡住的就停。残缺的图标不点。
                half = unique_hit(screen, features, spec, .82, trim_right=20)
                if point and half and max(abs(a-b) for a, b in zip(point, half)) > 4:
                    raise RuntimeError('视觉目标存在多个匹配')
                point = point or half
                if point:
                    cx, cy = point
                    if np.count_nonzero(screen[cy-20:cy+20, cx:cx+20, 2] > 120) < 40:
                        return None
            return point
        view = recognize(frame, hit) if recognize else classify(
            hit, lambda: hud_key(frame, features), lambda: fight_icon.simple_mode(frame),
            tab_key=lambda: hud_key(frame, features, 'hud_tab'), hover=hover, restore=restore)
        if restore and previous is None:
            from src.daily_flow.modules.pc_ui import read_pc
            from src.daily_flow.modules.reward_types import HOME, MENU
            if (not view or view[0] not in ('menu', 'world')
                    or hit('combat_clock', 870, 140, 999, 214, .74)
                    or read_pc(frame, task, features, 'roam').page != (HOME if view[0] == 'world' else MENU)):
                raise _RestoreSkipped('未确认大世界或主菜单')
        changed = from_world and previous is None and (view != ('world', None) or not from_world(frame))
        guard(frame if previous else None)
        if changed:
            raise WorldChanged
        if not recognize and isinstance(frame, np.ndarray):
            # 淡入时轮廓很早就能匹配，等「设置」亮起来再操作。
            light = int(frame[37:62, 108:151, 1].max())
            if 'settings_title' in seen and light < 100:
                return '未认出设置页标题', light
            if not view:
                missing = _missing(screen, seen, hit)
                return (missing, light//4) if isinstance(missing, str) else missing
        return view

    def send(key, point):
        nonlocal previous
        if not change_mode and key in ('classic', 'pick_simple'):
            raise RuntimeError('未确认简化战斗界面，未发送战斗按键。请先开启简化模式')

        def recheck():
            page, at = read(hover=point is not None) or (None, None)
            if page != key or point is not None and (at is None or max(abs(a-b) for a, b in zip(at, point)) > MOVED):
                raise RuntimeError('设置页面或按钮已变化，未继续点击')

        if key in ('q', 'e'):
            native.clickable()
            native.send_key(key, down_time=.06)
        elif key == 'scroll':
            native._scroll_once((960, 540), guard, ticks=16, upward=True,
                                still_list=lambda: read() == ('scroll', None))
        elif key == 'world' or (key == 'menu' and (
                from_world and previous == 'simple' or restore and previous == 'close_classic')):
            native.send_reward_esc(recheck)
        else:
            native.send_reward_point('settings_'+key, point, recheck)
        previous = key
        task.info_set('操作模式检查', {'q': '按 Q 换页', 'e': '按 E 换页', 'scroll': '向上滚动'}.get(key, key))

    def remember():
        owner = getattr(task, 'within', None) or task
        if getattr(owner, '_restore_mode', None) is False:
            owner._restore_mode = native.identity

    def confirmed_classic():
        task._classic_confirmed = True

    result = switch_mode(read, send, task.sleep, return_world=combat or from_world is not None,
                         allow_combat=combat, finish=before_close, restore=restore,
                         changed_to_simple=remember, confirmed_classic=confirmed_classic)
    if restore:
        return result
    simple_seen(task, native, seen=True)
    if not from_world:
        task.info_set('操作模式', result)
    return result


RESTORE = '任务结束后改回经典模式'
REMINDER = '操作模式还是简化模式，需要时自己改回'
CLOSE_REMINDER = '已确认经典模式，未确认设置页已关闭，请检查当前页面'


def restore_option(task):
    task.default_config[RESTORE] = False
    if hasattr(task, 'config_description'):
        task.config_description[RESTORE] = '仅本轮自动切到简化模式后，在大世界或主菜单改回。'
    return RESTORE


def begin(task):
    # 未启用、等待切换、已实际切换（记录窗口身份）。不沿用执行器的简化模式缓存。
    task._restore_mode = None
    if not getattr(task, 'within', None) and (getattr(task, 'config', None) or {}).get(RESTORE) is True:
        task._restore_mode = False


def put_back(task, native=None, lease=None, journal=None):
    """消费本轮记录一次，返回收尾是否被接管。没有 journal 时只提醒。"""
    window, task._restore_mode = getattr(task, '_restore_mode', None), None
    if window is None or window is False:
        return False
    from src.daily_flow.player_input import PlayerInput
    from src.daily_flow.window_retry import INTERRUPTIONS

    player = None
    saved = vars(INTERRUPTIONS).copy()
    if run := getattr(task, '_stop_run', None):
        task._stop_run = run.settled()
    task._classic_confirmed = False
    message = REMINDER
    try:
        # 上一步恢复后仍可能留有遮挡记录，只判断改回期间的新遮挡。
        INTERRUPTIONS.blocked = None
        task.executor._simple_window = None
        if journal is None or INTERRUPTIONS.hard_stop:
            raise _RestoreSkipped('本轮已停止或异常结束')
        with ExitStack() as stack:
            player = stack.enter_context(PlayerInput())

            def check(frame=None):
                if (player.any_input or not player.working or INTERRUPTIONS.hard_stop
                        or task.config.get(RESTORE) is not True):
                    raise _RestoreSkipped('玩家已接管或已关闭改回')

            check_key_runtime(task)
            check()
            if native is None:
                # 日常各轮各自释放窗口，追加和补领结束后再独占一次。
                from src.daily_flow.window_lease import acquire_window_lease
                lease = stack.enter_context(acquire_window_lease())
                native = task.executor.interaction.foreground_input(no_steal_focus=True)
                monitors = native.hwnd_window.visible_monitors
                stack.callback(lambda: monitors.remove(native) if native in monitors else None)
            if native.identity != window or getattr(native, 'is_child_session', False):
                raise _RestoreSkipped('游戏窗口已切换')
            ensure_simple(task, native, lease, journal, check=check, restore=True)
            message = '已确认经典模式'
    except Exception:
        if task._classic_confirmed and message == REMINDER:
            message = CLOSE_REMINDER
    finally:
        # 改回途中的失焦、遮挡不留给后面。途中按了 F10 或玩家接管要一直算数，之后不能再有输入。
        taken_over = bool(INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked
                          or (player is not None and player.any_input))
        if INTERRUPTIONS.hard_stop is None:
            vars(INTERRUPTIONS).update(saved)
        elif INTERRUPTIONS.blocked is None:
            INTERRUPTIONS.blocked = saved['blocked']
        with suppress(Exception):
            task.info_set('操作模式', message)
    return taken_over
