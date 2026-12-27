"""只调整战斗设置的操作模式。验证后交还原任务，不触碰其他开关。"""
from time import monotonic
from pathlib import Path
from src.resolution import supported_size

from src.daily_flow.menu import first_page_mark
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.frame_gate import FrameGate
from src.daily_flow.template_match import Feature, unique_hit
from src.daily_flow.modules import fight_icon
from src.daily_flow.key_vision import hud_key

MOVED = 6       # 光标停上去以后，要点的地方差不到这么多像素就算没动


def available():
    return any(Path('assets/templates').glob('sp_auto_settings_gear_1920x1080_*.png'))


def classify(hit, bright_key=None, simple=None, tab_key=None, hover=False):
    """bright_key、tab_key、simple：左上角 H 键、右下角 Tab 键和「简化模式」的模板没过线时，各自的补充核对。

    hover：光标正停在「简化模式」那一行上。整行会变亮，右边的空圈认不出，只看其余几处。"""
    def s(name, *box, threshold=.82):
        return hit('settings_'+name, *box, threshold)

    if s('title', 88, 19, 180, 70):
        close = s('close', 1793, 15, 1896, 111, threshold=.83)
        if not close:
            return None
        if not s('battle_title', 90, 52, 209, 118):
            tab = s('battle_tab', 1194, 31, 1256, 96, threshold=.71)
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
            if (classic and s('checked_upper', 1800, 612, 1858, 659, threshold=.85)
                    and (hover or s('empty_lower', 1800, 685, 1858, 734, threshold=.85))):
                return 'pick_simple', lower
            if (simple and s('checked', 1800, 685, 1858, 734, threshold=.85)
                    and s('empty', 1800, 612, 1858, 659, threshold=.85)):
                return 'fold', simple
            return None
        return ('simple', close) if simple else ('classic', classic)

    if hit('menu_anchor',250,255,475,355,.84) and first_page_mark(hit):
        gear = s('gear', 1519, 281, 1600, 359)
        return ('menu', gear) if gear else None
    if ((s('simple_hud', 1730,483,1906,536,threshold=.70) or simple and simple())
            and hit('combat_e_key',1740,870,1855,928,.71)
            and hit('combat_shift',1740,601,1920,667,.67)):
        return 'in_combat', None
    if ((hit('hud_h',310,25,365,88,.80) or bright_key and bright_key())
            and (hit('hud_tab',1780,1008,1895,1069,.80) or hit('hud_j',38,134,108,220,.81)
                 or tab_key and tab_key())
            and (hit('hud_esc',1780,77,1895,135,.81) or hit('hud_alt',1780,77,1895,135,.81))):
        return 'world', None
    return None


def wait_page(read, sleep, *pages):
    end = monotonic() + 6
    previous = None
    while monotonic() < end:
        current = read()
        if current and current[0] in pages and previous == current:
            return current
        previous = current
        sleep(.10)
    raise RuntimeError('未确认简化模式或返回页面，停止操作。请从大世界、主菜单或已开启简化模式的战斗中启动')


def switch_mode(read, send, sleep, *, return_world=False, allow_combat=False, finish=None):
    def go(view, *destinations):
        if read() != view:
            raise RuntimeError('设置页面或按钮已变化，未继续点击')
        send(*view)
        return wait_page(read, sleep, *destinations)

    current = wait_page(read, sleep, 'world', 'menu', 'settings', 'classic', 'pick_simple', 'simple', 'fold', 'in_combat')
    if current[0] == 'in_combat':
        if not allow_combat:
            raise RuntimeError('正在战斗中，请回到大世界或主菜单后执行日常')
        return '战斗中已显示简化模式'
    if current[0] == 'world':
        current = go(current,'menu')
    if current[0] == 'menu':
        current = go(current,'settings','classic','simple')
    if current[0] == 'settings':
        current = go(current,'classic','simple')
    if current[0] == 'classic':
        current = go(current,'pick_simple')
    changed = current[0] == 'pick_simple'
    if current[0] in ('pick_simple','fold'):
        current = go(current,'simple')
    if current[0] != 'simple':
        raise RuntimeError('操作模式未确认，不继续执行')
    if finish:
        finish(read, current)
    else:
        current = go(current, 'menu', 'world')
        if current[0] == 'menu' and return_world:
            go(current, 'world')
    return '已切换并复核简化模式' if changed else '已是简化模式'


class WorldChanged(Exception):
    """还没按 Esc，大世界画面已经变了。"""


def ensure_simple(task, native, lease, journal, *, combat=False, from_world=None, check=None, before_close=None):
    """from_world 复核首次按 Esc 前的每帧。check 检查接管，进菜单后还会收到新画面。
    before_close 在确认简化模式后接手设置页，负责核对其他设置并返回大世界。"""
    gate = FrameGate()
    features = task.executor.feature_set
    previous = None
    # 只从大世界接手时，取帧不能顺带点击「模式切换」弹窗。
    capture = task.executor.next_frame if from_world else task.next_frame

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
        frame = gate.accept(capture(), task.executor, client_size=native.size)
        if (frame.shape[:2] != (1080,1920) or not supported_size(native.size)
                or task.executor.method.hwnd_window is not native.hwnd_window
                or native.hwnd_window.hwnd != native.target):
            raise RuntimeError('战斗设置检查中窗口绑定发生变化')
        def hit(key,x,y,r,b,threshold):
            return unique_hit(frame,features,Feature('sp_auto_'+key,(x/1920,y/1080,r/1920,b/1080)),threshold)
        view = recognize(frame, hit) if recognize else classify(
            hit, lambda: hud_key(frame, features), lambda: fight_icon.simple_mode(frame),
            tab_key=lambda: hud_key(frame, features, 'hud_tab'), hover=hover)
        changed = from_world and previous is None and (view != ('world', None) or not from_world(frame))
        guard(frame if previous else None)
        if changed:
            raise WorldChanged
        return view

    def send(key, point):
        nonlocal previous

        def recheck():
            page, at = read(hover=point is not None) or (None, None)
            if page != key or point is not None and (at is None or max(abs(a-b) for a, b in zip(at, point)) > MOVED):
                raise RuntimeError('设置页面或按钮已变化，未继续点击')

        before_input = recheck if from_world else guard
        if key == 'world' or (from_world and previous == 'simple' and key == 'menu'):
            native.send_reward_esc(before_input)
        else:
            native.send_reward_point('settings_'+key, point, before_input)
        previous = key
        task.info_set('操作模式检查', key)

    result = switch_mode(read, send, task.sleep, return_world=combat or from_world is not None,
                         allow_combat=combat, finish=before_close)
    if not from_world:
        task.info_set('操作模式', result)
    return result
