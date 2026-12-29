"""#145、#298 七个战斗入口跑同一组画面。合成测试，不连接客户端，不跑进场导航。

用各任务的默认设置和实际调用参数跑 run_combat。模拟取帧、视觉证据、时钟和输入设备。
换版本对照时，把本文件和 combat_baseline.json 放到对方的 tests 目录，在仓库根目录运行
python -m unittest tests.test_combat_entries.BaselineTests
只有确认要换基线时才运行 python -m tests.test_combat_entries --write-baseline
"""
import ast
from collections import Counter
from contextlib import contextmanager
from functools import cache
import importlib.util
from itertools import product, zip_longest
import json
from pathlib import Path
from random import Random
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    import numpy as np
    from src.daily_flow.modules import combat, hotel_fight
    from src.daily_flow.window_retry import RetryExhausted, WindowTemporarilyBlocked
    from tests.test_combat_parry_timing import DT, Sim, frames
except ModuleNotFoundError as error:
    if error.name != 'numpy':
        raise
    combat = None

HAS_OK = combat is not None and importlib.util.find_spec('ok') is not None
ROOT = Path(__file__).resolve().parents[1]
# 入口 -> (提供设置的任务类, 实际调用 run_combat 的文件)
ENTRIES = {'独立战斗': ('CombatTask', 'src/tasks/CombatTask.py'),
           '独立历练': ('TrainingTask', 'src/daily_flow/modules/training_run.py'),
           '一键日常历练': ('DailyUnifiedTask', 'src/daily_flow/modules/training_run.py'),
           '旅馆': ('HotelTask', 'src/daily_flow/modules/hotel.py'),
           '实时辅助': ('CombatAssist', 'src/tasks/AssistTask.py'),
           '自动悬赏': ('BountyTask', 'src/daily_flow/modules/bounty.py'),
           '自动刷狼人': ('StreetHuntTask', 'src/daily_flow/modules/street_hunt.py')}
UNTIMED = ('实时辅助', '自动悬赏', '自动刷狼人')
DEFENCE = {'right': 'P', 'shift': 'D'}


# 各文件唯一一处 run_combat 调用的完整写法。参数有增减或改写都要先核对本文件的对照是否仍成立。
COMMON = ['native', 'lease', 'journal']
MEMBERS = ['task', 'self.native', 'self.lease', 'self.journal']
STREET = {'untimed': 'True', 'lost_after': 'FIGHT_LOST'}
CALLS = {'src/tasks/CombatTask.py': (['self', *COMMON], {}),
         'src/daily_flow/modules/training_run.py': (['task', *COMMON], {
             'wait_reason': 'wait_for_clock', 'resume_wait': '12', 'watch': 'training_combat_nav.recorder(task)'}),
         'src/daily_flow/modules/hotel.py': (['task', *COMMON], {
             'player': 'hotel_fight.RoomPlayer(boss, task, support)'}),
         'src/tasks/AssistTask.py': (['self', *COMMON], {**STREET, 'person': 'player', 'on_mode': 'self.on_combat_mode'}),
         'src/daily_flow/modules/bounty.py': (MEMBERS, STREET),
         'src/daily_flow/modules/herd.py': (['self.task', *MEMBERS[1:]], {**STREET, 'person': 'self.person', 'watch': 'drops.watch'}),
         'src/daily_flow/modules/street_hunt.py': (MEMBERS, {**STREET, 'person': 'self.person'})}


def read_call(source):
    """(位置参数, 关键字参数) 的源码写法；** 展开记在 None 键下，不会被漏掉。"""
    calls = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call)
             and getattr(n.func, 'attr', getattr(n.func, 'id', None)) == 'run_combat']
    assert len(calls) == 1, f'有 {len(calls)} 处 run_combat 调用'
    return [ast.unparse(a) for a in calls[0].args], {k.arg: ast.unparse(k.value) for k in calls[0].keywords}


@cache
def checked_call(path):
    found = read_call((ROOT / path).read_text(encoding='utf-8'))
    assert found == CALLS[path], f'{path} 的 run_combat 调用已变化：{found}'
    return found[1]


def call_options(path, task, person):
    options = checked_call(path)
    names = {'player': person, 'self.person': person, 'self.on_combat_mode': lambda simple, timed: None}
    if 'FIGHT_LOST' in options.values():
        names['FIGHT_LOST'] = importlib.import_module(path[:-3].replace('/', '.')).FIGHT_LOST
    if 'player' in options:
        from src.daily_flow.modules.hotel import BossObjective
        names[options['player']] = hotel_fight.RoomPlayer(BossObjective(task), task)
    if 'watch' in options:
        from src.daily_flow.modules import training_combat_nav, training_run
        names['wait_for_clock'] = training_run.wait_for_clock
        names[options['watch']] = training_combat_nav.recorder(task)
    return {k: names[v] if v in names else ast.literal_eval(v) for k, v in options.items()}


@cache
def defaults(name):
    from tests.test_task_settings import make
    if name == 'CombatAssist':
        from src.tasks.AssistTask import CombatAssist
        return CombatAssist(executor=SimpleNamespace(scene=None), app=None).default_config
    return make(name).default_config


def settings(entry, **switches):
    """该入口任务类的默认设置；只改用例明确给出的开关。"""
    config = dict(defaults(ENTRIES[entry][0]))
    keys = {'attack': combat.ATTACK, 'parry': combat.OPTIONAL['parry'],
            'dodge': hotel_fight.DODGE if entry == '旅馆' else combat.OPTIONAL['dodge']}
    assert all(config.get(key) is True for key in keys.values()), f'{entry} 的默认开关已变化'
    config.update({keys[name]: value for name, value in switches.items()})
    return config


class Info(dict):
    """信息栏。战斗识别提示另记时刻，核对何时开始等候和恢复。"""
    def __init__(self, sim):
        super().__init__()
        self.sim = sim
        self.history = []
        self.notices = []

    def show(self, key, value):
        self[key] = value
        self.history.append((key, value))
        if key == '战斗识别':
            self.notices.append([round(self.sim.now*1000), value])


HUD = {'combat_clock': (930, 177), 'combat_objective': (160, 270), 'combat_e_key': (1768, 897),
       'combat_shift_key': (1823, 634)}  # 右侧 Shift 说明常驻
PARRY = {'combat_parry_icon': (960, 705), 'combat_parry_text': (960, 737)}
DODGE = {'combat_dodge_key': (960, 705), 'combat_dodge_text': (960, 735)}
SCENES = {
    'A': HUD,                                                       # 战斗，无提示
    'L': {**HUD, 'combat_lock_hint': (1820, 550)},                  # 右侧有锁敌说明
    'P': {**HUD, **PARRY}, 'D': {**HUD, **DODGE}, 'B': {**HUD, **PARRY, **DODGE},
    # 像提示图标但不到 PROMPT_SOLID，又没有字样：不响应。录像里没有提示的画面最高 0.60。
    'K': {**HUD, 'combat_parry_icon': (960, 705, .85)},             # 普通右键图标，没有「化解」
    'S': {**HUD, 'combat_dodge_key': (960, 705, .85)},              # 中央常驻 Shift 键帽，没有「闪避」
    'N': {**PARRY, **DODGE},                                        # 非战斗页面上的同款图标
    'U': {}, 'C': {},                                               # 画面不明；战后选卡
    'R': {'combat_clock': HUD['combat_clock']},                     # 只剩倒计时
    'M': {'combat_clock': (*HUD['combat_clock'], .74)},
    'F': {'combat_clock': (*HUD['combat_clock'], .739)},
    'I': {'combat_cinematic': (960, 360), 'combat_clock': HUD['combat_clock']},
    'J': {'combat_cinematic': (960, 360)},                          # 演出中倒计时消失
    'W': {'combat_objective_done': (100, 270)},                     # 目标完成
    'X': {k: HUD[k] for k in ('combat_e_key', 'combat_shift_key')},  # 无倒计时，另贴交叉剑
}
SCENES['Y'] = {**SCENES['X'], **PARRY}
SCENES['Z'] = {**SCENES['X'], **DODGE}
# 倒计时已消失，其余战斗画面和目标行「击败所有敌人：…」还在。count 由 play 画出笔画并当作文字识别结果。
SCENES.update({kind: {**{k: v for k, v in HUD.items() if k != 'combat_clock'}, 'count': count}
               for kind, count in (('T', '10/10'), ('H', '9/10'), ('V', '5/5'))})
SCENES['G'] = {**HUD, 'count': '10/10'}  # 数字刚到齐，倒计时还在


def scene_score(found):
    """frame_hit 的 score：模板须整体落在搜索区内，这里按中心相差不超过 3.5 像素判断。"""
    def score(name, x, y, r, b):
        at = found.get(name, ())
        if isinstance(at, Exception):
            return 0.
        return at[2] if len(at) > 2 and abs(at[0]-(x+r)/2) <= 3.5 and abs(at[1]-(y+b)/2) <= 3.5 else 0.
    return score


@contextmanager
def combat_clock(monotonic, sleep):
    """只让 combat 内部的 from time import 取模拟时间，其他模块仍用系统时钟。"""
    clock = SimpleNamespace(monotonic=monotonic, sleep=sleep)
    original = __import__

    def load(name, globals=None, locals=None, fromlist=(), level=0):
        if name == 'time' and globals is vars(combat):
            return clock
        return original(name, globals, locals, fromlist, level)
    with (patch('builtins.__import__', new=load),
          patch('src.daily_flow.key_runtime.monotonic', new=monotonic),
          patch('src.daily_flow.key_runtime.sleep', new=sleep)):
        yield


@cache
def picture_buffers():
    """相邻帧不共用内存。交替使用两张底图，只擦掉上一轮画过的区域。"""
    return np.zeros((2, 1080, 1920, 3), np.uint8)


def play(entry, sequence, *, config=None, ocr_cost=.02, missing=(), local=(), at=None, event=None,
         covers=(), fail_release=0, **combat_options):
    """返回 (sim, 结束信息或异常, 信息栏)。

    event 自 at 秒起发生：focus/f10/takeover/manual/identity/pause/window/error。covers：[(起, 止)] 光标处被其他窗口遮挡。
    fail_release：前几次松键抛出异常。combat_options：替身玩法交给 run_combat 的参数。
    """
    sim = Sim()
    sim.pictures = sim.readings = 0
    pending = iter(sequence)
    scene = ['A']
    shown = Info(sim)
    window = SimpleNamespace(hwnd=7)
    config = config or settings(entry)
    happened = lambda name: event == name and sim.now >= at
    covered = lambda: any(start <= sim.now < end for start, end in covers)
    present = lambda key: key.removeprefix('sp_auto_') not in missing and (
        not key.endswith('_prompt') or key.removeprefix('sp_auto_') in local)
    features = SimpleNamespace(feature_exists=present, check_size=lambda frame: True, feature_dict={
        'sp_auto_'+name: SimpleNamespace(x=900, y=680, width=100, height=80) for name in local})
    executor = SimpleNamespace(feature_set=features, method=SimpleNamespace(hwnd_window=window),
                               check_enabled=lambda check_pause=True: None, _last_frame_time=1., paused=False)

    def check():
        if happened('focus') or happened('f10'):
            raise (WindowTemporarilyBlocked('失焦') if event == 'focus' else RuntimeError('按下 F10'))
        if happened('identity'):
            raise RuntimeError('窗口、进程或客户区发生变化')

    def clickable():
        check()
        assert not sim.down, f'{sim.down} 仍按住时又要按键'  # 与真实 clickable 相同：有键按下即拒绝
        if happened('takeover') or happened('manual'):
            raise RuntimeError('检测到按键或鼠标按下（Shift），停止输入。')

    def sleep(seconds):
        executor.paused = executor.paused or happened('pause_now')
        # 循环末尾的短等待已由帧时间表示；其余是遮挡复核的等待，需要让时钟前进。
        if seconds not in (.002, .065):
            if happened('error'):
                raise RuntimeError('等待异常')
            sim.advance(sim.now + seconds)

    failures = [fail_release]

    def release(button):
        if failures[0]:
            failures[0] -= 1
            raise OSError('松键失败')
        sim.release(button)

    device = SimpleNamespace(press=sim.press, release=release)
    native = SimpleNamespace(hwnd_window=window, target=7, size=(1920, 1080), point=None, check=check,
                             clickable=clickable, _wait_keys_clear=lambda guard, **_: clickable(),
                             _key_controller=lambda key: (device, key),
                             get_mouse_button=lambda key: key)

    def next_frame():
        try:
            moment, scene[0] = next(pending)
            if sim.now - moment > 1:  # 等待复核期间的画面已经过去
                while moment < sim.now:
                    moment, scene[0] = next(pending)
            sim.advance(moment)
        except StopIteration:
            end = 'C' if entry == '旅馆' else 'W'
            if scene[0] == end:
                sim.advance(sim.now + DT)  # 旅馆每 0.4 秒才复核一次选卡，末帧之后时钟也要前进
            scene[0] = end
        if happened('error'):
            raise RuntimeError('取帧异常')
        if happened('window'):
            window.hwnd = 8
        executor.paused = happened('pause')
        executor._last_frame_time += 1
        sim.pictures += 1
        frame = picture_buffers()[sim.pictures % 2]
        frame[258:308, 38:280] = frame[694:745, 940:980] = frame[29:87, 1345:1479] = 0
        if scene[0] in ('X', 'Y', 'Z'):
            import cv2
            icon = combat.fight_icon._image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR)
            frame[258:258+icon.shape[0], 38:38+icon.shape[1]] = icon
        if scene[0] == 'C':
            frame[29:87, 1345:1479] = 255  # 标记「查看催化剂」标题区域
        if 'combat_dodge_text' in SCENES[scene[0]] or 'combat_parry_text' in SCENES[scene[0]]:
            frame[694:716, 940:980:3] = frame[727:745, 944:976:3] = 220  # 供 OCR 前的笔画预检
        if 'count' in SCENES[scene[0]]:
            frame[258:282, 78:280:6] = 220  # 供读目标行前的笔画预检
        return frame

    def ocr(frame, threshold, **_):
        sim.readings += 1
        if threshold == .75:  # 旅馆交接读区，沿用原序列的即时回执
            return [SimpleNamespace(name='查看催化剂')] if scene[0] == 'C' and frame.all() else ()
        sim.advance(sim.now + ocr_cost)
        if 'count' in SCENES[scene[0]]:
            return [SimpleNamespace(name='击败所有敌人：'+SCENES[scene[0]]['count'], x=8)]
        if 'combat_dodge_text' not in SCENES[scene[0]]:
            return ()
        return [SimpleNamespace(name='Shift', x=110, y=62, width=100, height=40, center=lambda: (160, 82)),
                SimpleNamespace(name='闪避', x=120, y=124, width=80, height=40, center=lambda: (160, 144))]

    def frame_hit(frame, _):
        found = SCENES[scene[0]]

        def hit(name, x, y, r, b, threshold=.90, scale=1.0):
            point = found.get(name) if scale == 1.0 and present('sp_auto_'+name) else None
            if isinstance(point, Exception):  # 场景可指定读取出错，如多处匹配
                raise type(point)(*point.args)  # 每次新建，避免同一实例的回溯一直引用整帧画面
            if not point or not (x <= point[0] < r and y <= point[1] < b):
                return None
            # 场景可给第三项匹配分；不给则任何门槛都算命中。
            return point[:2] if len(point) < 3 or point[2] >= threshold else None
        hit.scaled = True
        hit.score = scene_score(found)
        return hit

    system = {'win32api': SimpleNamespace(GetAsyncKeyState=lambda _: 0),
              'win32gui': SimpleNamespace(GetCursorPos=lambda: (960, 540), ScreenToClient=lambda h, p: p,
                                          WindowFromPoint=lambda p: 99 if covered() else 7),
              'pynput': SimpleNamespace(mouse=SimpleNamespace(Controller=lambda: device))}
    task = SimpleNamespace(executor=executor, config=config, sleep=sleep, next_frame=next_frame,
                           ocr=ocr, info_set=shown.show)
    person = SimpleNamespace(acting=lambda: happened('manual'), take_click=lambda: False)
    options = combat_options or call_options(ENTRIES[entry][1], task, person)
    hold = combat.AttackHold(timer_factory=sim.timer)
    # 画面没有圆盘、亮起的技能或简化模式标志，省去逐帧搜索。只在贴了交叉剑的画面上跑图标匹配。
    visible = combat.fight_icon.visible
    with (patch.dict('sys.modules', system), combat_clock(lambda: sim.now, lambda s: sim.advance(sim.now+s)),
          patch.object(combat, 'AttackHold', new=lambda: hold),
          patch.object(combat, 'frame_hit', new=frame_hit),
          patch.object(combat.qte, 'find', new=lambda frame: None),
          patch.object(combat, 'any_ultimate', new=lambda *_: (False, True)),
          patch.object(combat, 'any_skill', new=lambda *_: (False, True)),
          patch.object(combat.fight_icon, 'simple_mode', new=lambda frame: False),
          patch.object(combat.fight_icon, 'visible', new=lambda frame: scene[0] in ('X', 'Y', 'Z') and visible(frame))):
        try:
            result = combat.run_combat(task, native, SimpleNamespace(assert_valid=lambda: None),
                                       SimpleNamespace(assert_clear=lambda: None), **options)
        except RuntimeError as error:
            result = error.with_traceback(None)
    sim.advance(sim.now + 1)  # 剩余计时器到点也不得再按下
    return sim, result, shown


def answers(sim):
    """防御键按下：[(时间, 键)]。"""
    return [(t, key) for t, kind, key in sim.events if kind == 'down' and key in DEFENCE]


def lefts(sim, kind='down'):
    return [t for t, k, key in sim.events if (k, key) == (kind, 'left')]


def measure(sim, prompts):
    """prompts：[(键, 起, 止)]，止为首个无提示帧。返回漏响应、误响应、重复次数和各段首次响应时间。"""
    left = answers(sim)
    first, repeats = [], 0
    for key, start, end in prompts:
        hits = [a for a in left if a[1] == key and start <= a[0] < end]
        left = [a for a in left if a not in hits]
        first.append(round(hits[0][0]-start, 3) if hits else None)
        repeats += max(0, len(hits)-1)
    return dict(missed=first.count(None), false=len(left), repeats=repeats, first=first)


def spans(spec):
    """按场景写法求提示段；同类提示中断不超过三帧算闪烁，仍属同一段。"""
    out = []
    for t, kind in frames(spec):
        key = {'P': 'right', 'D': 'shift'}.get(kind)
        if key and out and out[-1][0] == key and t - out[-1][2] < 4*DT-1e-6:
            out[-1][2] = round(t+DT, 3)
        elif key:
            out.append([key, t, round(t+DT, 3)])
    return [tuple(s) for s in out]


# 名称: (帧序列, OCR 单次耗时)。识别到的提示在七个入口完全相同。
SEQUENCES = {
    '持续化解': ('6A 8P 10A', .02),
    '持续闪避': ('6A 8D 10A', .02),
    '闪避（文字识别较慢）': ('6A 8D 10A', .2),
    '逐帧闪烁': ('4A P A P A P A P 10A', .02),
    '化解中断三帧': ('4A 3P 3A 3P 10A', .02),
    '闪避中断三帧': ('4A 3D 3A 3D 10A', .02),
    '先化解紧接闪避': ('4A 3P 3D 10A', .02),
    '先闪避隔两帧化解': ('4A 3D 2A 3P 10A', .02),
    '两种提示同帧': ('4A 5B 10A', .02),
    '常驻 Shift、右键图标、非战斗页': ('4A 6S 6K 4A 6N 10A', .02),
}


def table():
    """改动前后对比用：把本文件放到另一版源码上运行，即得同一组序列的统计。"""
    rows = []
    for name, (spec, cost) in SEQUENCES.items():
        for entry in ENTRIES:
            sim, _, _ = play(entry, frames(spec), ocr_cost=cost)
            rows.append(dict(sequence=name, entry=entry, **measure(sim, spans(spec))))
    return rows


BASELINE = Path(__file__).with_name('combat_baseline.json')


def sequences():
    for name, (spec, cost) in SEQUENCES.items():
        yield name, frames(spec), dict(ocr_cost=cost)
    yield '化解间隔两百毫秒', frames('4A 3P 4A 3P 6A'), {}
    yield '断帧后恢复', frames('6A') + frames('6A', start=2.2), {}
    yield '目标完成', frames('6A W'), {}
    # 最后一帧战斗在 0.20 秒。跳过空白区间，保留各入口等待上限和紧接的一帧。
    lost = [(t, 'U') for t in (6.2, 6.24, 8.2, 8.24, 12.2, 12.24, 25.24)]
    yield '倒计时消失且目标10/10', frames('6A 6T') + lost, {}
    yield '战斗画面消失', frames('6A U') + lost, {}
    yield '开战前只有倒计时', [(t, 'R') for t in (0, 8.04, 12.04, 25.04, 45, 45.04)], {}
    # 跨过各入口的等待上限。倒计时最后一次出现在第 13 秒，历练到第 25 秒仍应等待。
    clock = frames('6A R') + [(t, 'R') for t in (6.2, 6.24, 8.2, 8.24, 12.2, 12.24, 13)]
    yield '只剩倒计时后恢复', clock + frames('4A 4P 6A 4D 6A C W', start=13.04), {}
    yield '倒计时消失后未恢复', clock + [(t, 'U') for t in (13.04, 25, 25.04)], {}
    # 第 1 秒刚好达到 .74，第 7 秒略低。历练从第 1 秒起等满 12 秒，不能从第 7 秒重新算。
    borderline = frames('6A F') + [(1, 'M'), (6.2, 'U'), (6.24, 'U'), (7, 'F')]
    yield '倒计时匹配分刚好达标后降低', borderline + [
        (t, 'U') for t in (8.2, 8.24, 12.2, 12.24, 13, 13.04, 19, 19.04)], {}
    # 演出帧先于常规战斗识别返回，不能只看 Player.clock。
    yield '演出中倒计时消失', frames('6A I') + [(6.2, 'I'), (6.24, 'I'), (7, 'I'), (7.04, 'J'),
                                         (12.24, 'J'), (19, 'J'), (19.04, 'J')], {}
    yield '倒计时残留后交接', frames('6A 3P 4A 4R C W'), {}
    yield '无倒计时战斗', frames('6X 4Y 8X 4Z 6X U') + [(9.08, 'U'), (9.12, 'U'), (12.04, 'U'), (45.04, 'U')], {}
    yield '战后选卡', frames('6A 4C') + lost, {}
    yield '始终未知', [(t, 'U') for t in (0, 8, 8.04, 12.04, 45, 45.04)], {}
    yield '光标短暂遮挡', frames('65A'), dict(covers=[(.3, 1.3)])
    yield '光标持续遮挡', frames('180A'), dict(covers=[(.3, 10)])
    for name, event in (('失焦', 'focus'), ('F10', 'f10'), ('手动接管', 'manual'),
                        ('窗口变化', 'window'), ('按住普攻时取帧异常', 'error')):
        yield name, frames('6A 6P 6A'), dict(event=event, at=.22)
    # 每 20 秒给两帧，避免旅馆先因 25 秒没有连续画面而交回。各入口沿用自己的总超时。
    yield '总超时', frames('6A') + [(t-d, 'A') for t in range(20, 901, 20) for d in (.04, 0)], {}


def record(entry, sequence, options):
    sim, result, shown = play(entry, sequence, **options)
    events = [f"{round(t*1000)}{'+' if kind == 'down' else '-'}{key}" for t, kind, key in sim.events]
    counts = Counter(key for _, kind, key in sim.events if kind == 'down')
    outcome = f'{type(result).__name__} {result}' if isinstance(result, Exception) else f'返回 {result}'
    row = {'按键毫秒': events, '按下次数': dict(counts), '结果': outcome,
           '结束毫秒': round((sim.now-1)*1000), '取帧': sim.pictures, '读字': sim.readings}
    if shown.notices:
        row['战斗识别提示（毫秒，内容）'] = shown.notices
    return row


def write_baseline():
    """每个入口一组，每条序列一行。毫秒后的 + 表示按下，- 表示松开。"""
    groups = []
    for entry in ENTRIES:
        rows = []
        for name, sequence, options in sequences():
            row = record(entry, sequence, options)
            rows.append(f'    "{name}": ' + json.dumps(row, ensure_ascii=False))
        groups.append(f'  "{entry}": {{\n' + ',\n'.join(rows) + '\n  }')
    BASELINE.write_text('{\n' + ',\n'.join(groups) + '\n}\n', encoding='utf-8', newline='\r\n')


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class BaselineTests(unittest.TestCase):
    def test_baseline(self):
        baseline = json.loads(BASELINE.read_text(encoding='utf-8'))
        self.assertEqual(baseline.keys(), ENTRIES.keys())
        cases = list(sequences())
        for entry in ENTRIES:
            self.assertEqual(set(baseline[entry]), {name for name, *_ in cases}, entry)
            for name, sequence, options in cases:
                with self.subTest(entry=entry, sequence=name):
                    expected = baseline[entry][name]
                    found = record(entry, sequence, options)
                    self.assertEqual(expected.keys(), found.keys())
                    for i, (before, after) in enumerate(zip_longest(expected['按键毫秒'], found['按键毫秒']), 1):
                        if before != after:
                            self.fail(f'{entry} / {name} / 第 {i} 个动作 预期 {before}，实际 {after}')
                    for key, value in found.items():
                        if expected[key] != value:
                            self.fail(f'{entry} / {name} / {key} 预期 {expected[key]}，实际 {value}')

    def test_only_room_fights_can_add_a_support_tap(self):
        from src.daily_flow.modules import hotel_support
        from tests import test_combat_parry_timing as timing
        with (patch.object(hotel_support, 'read', new=lambda frame: (2, .95)),
              patch.object(timing, 'BUTTONS', timing.BUTTONS | {'4'})):
            for entry in (*ENTRIES, '打轴'):
                axis = entry == '打轴'
                name = '独立战斗' if axis else entry
                config = dict(settings(name), 自动放支援技=True, 支援技顺序='4 号优先')
                options = dict(choose_attack=lambda *_: None, allow_manual_skills=False) if axis else {}
                sim, result, shown = play(name, frames('6A C W'), config=config, **options)
                self.assertNotIsInstance(result, Exception)
                digits = [key for _, op, key in sim.events if op == 'down' and key.isdigit()]
                self.assertEqual(digits, ['4'] if entry == '旅馆' else [], entry)
                self.assertEqual(shown.get('支援技次数', 0), len(digits))

    def test_no_countdown_fights_only_with_street_entries(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, result, _ = play(entry, frames('6X 4Y 8X 4Z 6X U') + [(9.08, 'U'), (9.12, 'U')])
                self.assertFalse(sim.down)
                if entry in UNTIMED:
                    self.assertEqual(answers(sim), [(.28, 'right'), (.76, 'shift')])
                    self.assertTrue(result.startswith('战斗画面消失'))
                    self.assertAlmostEqual(sim.now-1, 9.12)
                else:
                    self.assertEqual(sim.events, [])

    def test_skills_stay_in_order_across_a_transition(self):
        step = combat.Player.step

        def ready(player, frame, task, hit, now):
            state = step(player, frame, task, hit, now)
            if state['page'] == 'combat':
                state.update(ultimate_ready=True, skill_ready=True, ultimate_dim=False, skill_dim=False)
            return state

        # 演出前按过 Q，恢复后仍亮，不能重按。只开启各入口已有的手动技能。
        for entry in ENTRIES:
            with self.subTest(entry=entry), patch.object(combat.Player, 'step', new=ready):
                config = settings(entry)
                for key in ('大招 Q', '技能 E'):
                    if key in config:
                        config[key] = True
                sim, result, shown = play(entry, frames('4A 5I 4R 14A 5P 6A 5D 6A C W'), config=config)
                self.assertNotIsInstance(result, Exception)
                manual = entry != '一键日常历练'
                first = [(.04, 'q'), (.56, 'e'), (.76, 'left')] if manual else [(.04, 'left'), (.56, 'left')]
                self.assertEqual([(t, key) for t, kind, key in sim.events if kind == 'down'],
                                 first + [(1.12, 'right'), (1.36, 'left'), (1.56, 'shift'), (1.8, 'left')])
                self.assertFalse(sim.down)
                self.assertEqual(shown.history.count(('战斗识别', '计时仍在，已松键等候战斗提示恢复')),
                                 int(entry in ('独立历练', '一键日常历练')))

    def test_training_recorder_and_hotel_handoff(self):
        from src.daily_flow.modules import training_combat_nav as nav
        for entry in ENTRIES:
            for enabled in (False, True):
                config = settings(entry)
                config[nav.OPTION] = enabled
                checks = []
                handoff = hotel_fight.RoomPlayer.handoff

                def check(*args):
                    checks.append(True)
                    return handoff(*args)

                with (self.subTest(entry=entry, enabled=enabled),
                      patch.object(nav, 'ShadowRecorder', wraps=nav.ShadowRecorder) as recorder,
                      patch.object(hotel_fight.RoomPlayer, 'handoff', new=check)):
                    _, result, _ = play(entry, frames('6A C W'), config=config)
                    self.assertNotIsInstance(result, Exception)
                    self.assertEqual(recorder.call_count, int(enabled and entry in ('独立历练', '一键日常历练')))
                    self.assertEqual(bool(checks), entry == '旅馆')


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class FightEndTests(unittest.TestCase):
    """打完后倒计时先消失，目标行还写着「10/10」约 2 秒：连续两帧读到就结束，不等满 12 秒。"""
    def ended(self, entry, spec):
        """(结束信息, 结束时刻)。序列放完仍没结束时，由末尾的目标完成画面结束。"""
        sim, result, _ = play(entry, frames(spec))
        self.assertNotIsInstance(result, Exception, (entry, spec, result))
        self.assertEqual(sim.down, set(), entry)
        return result, sim.now-1

    def test_full_count_without_countdown_ends_within_a_moment(self):
        for entry in ('独立战斗', '独立历练', '一键日常历练'):
            with self.subTest(entry=entry):
                result, at = self.ended(entry, '6A 60T')
                self.assertEqual(result, '已识别目标完成，已停止单场任务')
                self.assertLess(at, 6*DT + .2)

    def test_anything_less_than_two_equal_looks_keeps_waiting(self):
        for spec in ('6A 60H', '6A '+'T H '*30, '6A '+'T V '*30, '6A '+'T U '*30, '6A '+'T A '*30):
            for entry in ('独立战斗', '独立历练', '一键日常历练'):
                with self.subTest(entry=entry, spec=spec[:10]):
                    self.assertGreaterEqual(self.ended(entry, spec)[1], len(frames(spec))*DT - .1)

    def test_line_is_not_read_while_the_countdown_shows_nor_in_the_hotel(self):
        with patch.object(combat.fight_icon, 'full', side_effect=AssertionError('不应读目标行')):
            for entry, spec in (('独立战斗', '6A 30G'), ('独立历练', '6A 30G'), ('一键日常历练', '6A 30G'),
                                ('旅馆', '6A 30G 30T')):
                with self.subTest(entry=entry):
                    self.ended(entry, spec)


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class SameSequenceTests(unittest.TestCase):
    def each(self, spec, **options):
        """七个入口各跑一遍。返回 [(入口, sim, 信息栏)]，供用例逐个入口核对。"""
        out = []
        for entry in ENTRIES:
            sim, result, shown = play(entry, frames(spec), **options)
            self.assertNotIsInstance(result, Exception, (entry, result))
            self.assertEqual(sim.down, set(), entry)
            out.append((entry, sim, shown))
        return out

    def test_every_sequence_is_answered_once_and_alike(self):
        for name, (spec, cost) in SEQUENCES.items():
            seen = {}
            for entry, sim, _ in self.each(spec, ocr_cost=cost):
                with self.subTest(sequence=name, entry=entry):
                    result = measure(sim, spans(spec))
                    self.assertEqual({k: result[k] for k in ('missed', 'false', 'repeats')},
                                     dict(missed=0, false=0, repeats=0), sim.events)
                    # 第二次看到提示的那一帧就要派发。
                    second = 2*DT if name == '逐帧闪烁' else DT
                    self.assertTrue(all(t <= second+1e-6 for t in result['first']), result)
                    seen[entry] = sim.events
            with self.subTest(sequence=name, check='七个入口按键序列相同'):
                self.assertEqual(len({tuple(e) for e in seen.values()}), 1, seen)

    def test_switches_decide_which_keys_are_sent(self):
        spec = '4A 4P 6A 4D 8A'
        for bits in range(8):
            parry, dodge, attack = (bool(bits & n) for n in (1, 2, 4))
            for entry in ENTRIES:
                with self.subTest(entry=entry, parry=parry, dodge=dodge, attack=attack):
                    sim, _, _ = play(entry, frames(spec), 
                                     config=settings(entry, parry=parry, dodge=dodge, attack=attack))
                    self.assertEqual({key for _, _, key in sim.events},
                                     {key for key, on in (('right', parry), ('shift', dodge), ('left', attack)) if on})
                    self.assertEqual(len(answers(sim)), parry + dodge)

    def test_conflict_releases_attack_and_clears_before_answering(self):
        for entry, sim, _ in self.each('4A 3B 4P 10A'):
            with self.subTest(entry=entry):
                # 同帧两种提示：先松左键，不响应；此后只剩一种且连续两帧才响应一次。
                self.assertEqual([key for _, key in answers(sim)], ['right'])
                self.assertGreaterEqual(answers(sim)[0][0], .32)
                self.assertAlmostEqual(lefts(sim, 'up')[0], .16)

    def test_same_prompt_after_a_real_pause_is_a_new_prompt(self):
        for entry, sim, _ in self.each('4A 3P 5A 3P 5A 3D 10A'):
            with self.subTest(entry=entry):
                self.assertEqual([key for _, key in answers(sim)], ['right', 'right', 'shift'])

    def test_rearm_boundary_between_flicker_and_new_prompt(self):
        # 录像最长漏检按 65 毫秒取帧会连漏两次（相隔 0.195 秒内），仍是同一提示；相隔 0.2 秒按新提示响应。
        for gap, expected in ((.13, 1), (.18, 1), (.19, 1), (.20, 2), (.30, 2)):
            for entry in ENTRIES:
                for kind in 'PD':
                    with self.subTest(entry=entry, gap=gap, kind=kind):
                        sequence = frames('4A 3'+kind)
                        last = sequence[-1][0]
                        sequence += [(round(last+gap*n/3, 4), 'A') for n in (1, 2)]
                        sequence += frames(f'3{kind} 10A', start=round(last+gap, 4))
                        sim, _, _ = play(entry, sequence)
                        self.assertEqual(len(answers(sim)), expected, sim.events)

    def test_prompt_after_page_loss_is_not_swallowed_by_an_ended_one(self):
        # 化解已确认消失（连续两帧且恢复普攻），随后短暂丢失画面，再来的化解是新提示。
        for entry, sim, _ in self.each('4A 3P 3A 3U 3P 10A'):
            with self.subTest(entry=entry):
                self.assertEqual([key for _, key in answers(sim)], ['right', 'right'])

    def test_misses_before_page_loss_do_not_end_the_prompt_early(self):
        # 40 毫秒一帧：漏检两帧时才 0.08 秒，未确认消失就丢失画面，之后仍是同一提示。
        for kind, key in (('P', 'right'), ('D', 'shift')):
            for entry, sim, _ in self.each(f'4A 2{kind} 2A 3U 2{kind} 10A'):
                with self.subTest(entry=entry, kind=kind):
                    self.assertEqual([k for _, k in answers(sim)], [key])

    def test_page_loss_inside_one_prompt_does_not_answer_twice(self):
        for entry, sim, _ in self.each('4A 3P 4U 3P 10A'):
            with self.subTest(entry=entry):
                self.assertEqual([key for _, key in answers(sim)], ['right'])

    def test_one_misread_frame_of_the_other_kind_does_not_answer_again(self):
        for spec, key in (('4A 3P D 3P 10A', 'right'), ('4A 3D P 3D 10A', 'shift')):
            for entry, sim, _ in self.each(spec):
                with self.subTest(entry=entry, spec=spec):
                    self.assertEqual([k for _, k in answers(sim)], [key])

    def test_attack_released_before_answer_and_resumed_after_prompt(self):
        for spec, key in (('6A 6P 10A', 'right'), ('6A 6D 10A', 'shift')):
            for entry, sim, _ in self.each(spec):
                with self.subTest(entry=entry):
                    start, end = .24, .48
                    pressed = answers(sim)[0][0]
                    self.assertLessEqual(lefts(sim, 'up')[0], pressed)
                    self.assertEqual([t for t in lefts(sim) if start <= t < end], [])
                    resumed = [t for t in lefts(sim) if t >= end]
                    self.assertTrue(resumed)
                    self.assertLessEqual(resumed[0]-end, .121)

    def test_second_prompt_after_an_answered_other_prompt_is_answered(self):
        # 中间已确认并响应了另一类提示，再来的同类提示是新提示。
        for spec, keys in (('4A 5P 3D 5P 8A', ['right', 'shift', 'right']),
                           ('4A 5D 3P 5D 8A', ['shift', 'right', 'shift'])):
            for entry, sim, shown in self.each(spec):
                with self.subTest(entry=entry, spec=spec):
                    self.assertEqual([key for _, key in answers(sim)], keys)
                    first = '格挡统计' if keys[0] == 'right' else '闪避统计'
                    self.assertIn('提示 2 段', shown[first])

    def test_prompt_starting_inside_the_flicker_window_is_not_blocked_for_life(self):
        # 中断三帧后重现：持续很短按闪烁处理；一直不消失则在重现 0.4 秒后按新提示补一次，至多一次。
        for kind, key in (('P', 'right'), ('D', 'shift')):
            for again, expected in ((8, 1), (13, 2), (60, 2)):
                for entry, sim, _ in self.each(f'4A 3{kind} 3A {again}{kind} 10A'):
                    with self.subTest(entry=entry, kind=kind, again=again):
                        self.assertEqual([k for _, k in answers(sim)], [key]*expected)
                        if expected == 2:
                            self.assertAlmostEqual(answers(sim)[1][0]-.4, .4, delta=DT+1e-6)

    def test_reappearance_broken_by_page_loss_starts_waiting_again(self):
        # 重现两帧后丢失画面 0.32 秒：不能把看不到的时间算进 0.4 秒。
        for entry, sim, _ in self.each('4A 3P 3A 2P 8U 3P 10A'):
            with self.subTest(entry=entry):
                self.assertEqual([key for _, key in answers(sim)], ['right'])

    def test_due_answer_is_not_lost_on_the_first_frame_after_page_loss(self):
        # 满 0.4 秒的那一帧恰在丢失一帧画面之后：该帧只作首个样本，下一帧补响应。
        for entry, sim, _ in self.each('4A 3P 3A 9P U 10P 10A'):
            with self.subTest(entry=entry):
                self.assertEqual(answers(sim), [(.20, 'right'), (.84, 'right')])

    def test_long_prompt_with_a_short_miss_is_answered_once(self):
        for spec in ('4A 5P A 40P 10A', '4A 40P 10A', '4A 5P 2U 40P 10A'):
            for entry, sim, _ in self.each(spec):
                with self.subTest(entry=entry, spec=spec):
                    self.assertEqual([key for _, key in answers(sim)], ['right'])

    def test_alternating_frames_are_counted_as_one_segment(self):
        for spec, dodge in (('4A P D P D P D 10A', 1), ('4A B P B P B P B P 10A', 0)):
            for entry, sim, shown in self.each(spec):
                with self.subTest(entry=entry, spec=spec):
                    self.assertEqual(answers(sim), [])
                    self.assertIn('提示 1 段', shown['格挡统计'])
                    self.assertIn(f'提示 {dodge} 段', shown['闪避统计'])

    def test_prompt_statistics_count_one_segment_for_a_flickering_prompt(self):
        for entry, _, shown in self.each('4A P A P A P A P 10A'):
            with self.subTest(entry=entry):
                self.assertEqual(shown['格挡统计'], '提示 1 段，右键派发 1 次，格挡结果未核验')

    def test_slow_frames_of_one_prompt_are_answered_once(self):
        # 帧距 0.2 秒：相邻两眼都看到就在第二眼响应，全程算同一段，只响应一次。
        for kind, key, name in (('P', 'right', '格挡'), ('D', 'shift', '闪避')):
            for entry in ENTRIES:
                with self.subTest(entry=entry, kind=kind):
                    sim, _, shown = play(entry, frames('4A') + [(.2, kind), (.4, kind), (.6, kind)] + frames('6A', start=.64))
                    self.assertEqual(answers(sim), [(.4, key)])
                    self.assertIn('提示 1 段', shown[name+'统计'])

    def test_slow_sightings_that_are_not_adjacent_still_need_the_short_gap(self):
        # 中间有一眼没看到：两次看到相隔 0.24 秒，不能当作同一次确认；单独一眼更不算。
        for sequence in ([(.2, 'P'), (.32, 'A'), (.44, 'P'), (.56, 'A')], [(.2, 'P'), (.4, 'A'), (.6, 'A')]):
            for entry in ENTRIES:
                with self.subTest(entry=entry, sequence=sequence):
                    sim, _, _ = play(entry, frames('4A') + sequence + frames('6A', start=.68))
                    self.assertEqual(answers(sim), [])

    def test_second_look_reads_only_the_prompts(self):
        # 看到提示后的下一眼只核对中央提示；提示没了、变了或同时出现两种，都改读整屏。
        for after, expected in (('P', True), ('A', False), ('D', False), ('B', False)):
            with self.subTest(after=after):
                player, scene, names = combat.Player(), ['P'], []
                task = SimpleNamespace(config=dict.fromkeys(combat.OPTIONAL.values(), True))

                def hit(name, x, y, r, b, threshold=.90, scale=1.0):
                    names.append(name)
                    point = SCENES[scene[0]].get(name) if scale == 1.0 else None
                    return point[:2] if point and x <= point[0] < r and y <= point[1] < b else None
                hit.scaled = True
                frame = np.zeros((1080, 1920, 3), np.uint8)
                first = player.step(frame, task, hit, 1.)
                self.assertTrue(first['parry'])
                names.clear()
                scene[0] = after
                second = player.step(frame, task, hit, 1.05)
                self.assertEqual('combat_clock' not in names, expected)
                if expected:
                    self.assertEqual({k: second[k] for k in ('page', 'parry', 'dodge', 'layout', 'timed')},
                                     {k: first[k] for k in ('page', 'parry', 'dodge', 'layout', 'timed')})
                    names.clear()  # 只省一眼，第三眼照常读整屏
                    player.step(frame, task, hit, 1.1)
                    self.assertIn('combat_clock', names)

    def test_hotel_swords_replace_the_long_strips(self):
        # 目标行的交叉剑还在：不逐张比对完成标记和目标文字，泛红画面上读不清目标文字也照常出招。
        from src.daily_flow.modules import fight_icon
        scene = {k: v for k, v in HUD.items() if k != 'combat_objective'}
        for swords, page in ((True, 'combat'), (False, 'unknown')):
            with self.subTest(swords=swords), patch.object(fight_icon, 'visible', return_value=swords), \
                    patch.object(fight_icon, 'cleared', side_effect=AssertionError('旅馆不看击败数字')):
                names = []

                def hit(name, x, y, r, b, threshold=.90, scale=1.0):
                    names.append(name)
                    point = scene.get(name)
                    return point if point and x <= point[0] < r and y <= point[1] < b else None
                state = hotel_fight.RoomPlayer().step(np.zeros((1080, 1920, 3), np.uint8), SimpleNamespace(config={}), hit, 1.)
                self.assertEqual(state['page'], page)
                self.assertEqual(any('objective' in n for n in names), not swords)

    def test_hotel_clock_hidden_for_a_moment_is_the_same_fight(self):
        # 倒计时常被火光、闪光或伤害数字盖住：本场认过一次以后，交叉剑还在、数字没到齐就照常打，化解提示也照常认。
        from src.daily_flow.modules import fight_icon
        task = SimpleNamespace(config=dict.fromkeys(combat.OPTIONAL.values(), True))
        for name, begun, swords, cleared, page in (
                ('盖住一下', True, True, False, 'combat'), ('还没认过倒计时', False, True, False, 'unknown'),
                ('交叉剑也没了', True, False, False, 'unknown'), ('数字到齐了', True, True, True, 'unknown')):
            with self.subTest(name), patch.object(fight_icon, 'visible', side_effect=lambda frame: icon[0]), \
                    patch.object(fight_icon, 'cleared', return_value=cleared):
                scene, icon, player = dict(SCENES['P']), [True], hotel_fight.RoomPlayer()

                def hit(name, x, y, r, b, threshold=.90, scale=1.0):
                    point = scene.get(name) if scale == 1.0 else None
                    return point[:2] if point and x <= point[0] < r and y <= point[1] < b else None
                hit.scaled = True
                frame = np.zeros((1080, 1920, 3), np.uint8)
                before = player.step(frame, task, hit, 1.) if begun else None
                del scene['combat_clock']
                icon[0] = swords
                state = player.step(frame, task, hit, 1.+combat.SECOND_LOOK+.01)
                self.assertEqual(state['page'], page)
                if page == 'combat':
                    self.assertEqual(state, before)

    def test_second_look_expires(self):
        player, names = combat.Player(), []
        task = SimpleNamespace(config=dict.fromkeys(combat.OPTIONAL.values(), True))

        def hit(name, x, y, r, b, threshold=.90, scale=1.0):
            names.append(name)
            point = SCENES['P'].get(name) if scale == 1.0 else None
            return point[:2] if point and x <= point[0] < r and y <= point[1] < b else None
        hit.scaled = True
        frame = np.zeros((1080, 1920, 3), np.uint8)
        player.step(frame, task, hit, 1.)
        names.clear()
        player.step(frame, task, hit, 1.+combat.SECOND_LOOK+.01)
        self.assertIn('combat_clock', names)


@unittest.skipIf(combat is None, '需要 NumPy')
class PageLossSweepTests(unittest.TestCase):
    """提示、无提示的战斗帧、画面丢失、无提示的战斗帧、同类提示：帧距和各段长度的组合。"""
    def answered(self, kind, step, absent, lost, after):
        decision = combat.Decision()
        config = {combat.ATTACK: True, **dict.fromkeys(combat.OPTIONAL.values(), True)}
        base = dict(page='combat', timed=True, layout=0, parry=False, dodge=False,
                    ultimate_ready=False, skill_ready=False)
        seen = dict(base, **{kind: True})
        states = [base]*2 + [seen]*2 + [base]*absent + [{'page': 'unknown'}]*lost + [base]*after
        states += [seen]*2
        return [decision.next_action(s, config, i*step/1000) for i, s in enumerate(states)].count(kind)

    def test_only_confirmed_combat_frames_can_end_a_prompt(self):
        # 帧距避开恰好落在 0.10、0.195、0.50 秒边界上的取值，免受浮点误差影响。
        for kind in combat.OPTIONAL:
            for step in (16, 21, 27, 33, 41, 45, 53, 66, 81, 99):
                for absent, lost, after in product(range(9), range(13), range(4)):
                    gap = (absent+lost+after+1)*step  # 毫秒，前后两次看到提示的间隔
                    # 连续两帧确认的战斗画面看不到提示，且到该帧满 0.10 秒。画面丢失会打断连续计数。
                    before = absent if lost else absent+after
                    ended = (before >= 2 and before*step > 100
                             or after >= 2 and (absent+lost+after)*step > 100)
                    again = gap > 500 or ended and gap > 195
                    with self.subTest(kind=kind, step=step, absent=absent, lost=lost, after=after):
                        self.assertEqual(self.answered(kind, step, absent, lost, after), 2 if again else 1)


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class HotelSupplementTests(unittest.TestCase):
    """旅馆专用文字识别只作补充。"""
    def test_ocr_still_answers_when_packaged_dodge_marks_are_missing(self):
        sim, _, _ = play('旅馆', frames('4A 5D 10A'), missing=combat.DODGE_PARTS)
        self.assertEqual([key for _, key in answers(sim)], ['shift'])

    def test_local_warning_template_does_not_disable_the_packaged_marks(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, _, _ = play(entry, frames('4A 5D 10A'), local=('combat_dodge_prompt',))
                self.assertEqual([key for _, key in answers(sim)], ['shift'])


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class ReleaseTests(unittest.TestCase):
    STOPS = {'focus': '失焦', 'f10': 'F10', 'pause': '暂停', 'window': '发生变化', 'identity': '发生变化', 'error': '取帧异常'}

    def test_stop_conditions_release_every_key_without_resuming(self):
        # 普攻按住时、右键按住时（0.20 秒派发，按住 0.045 秒）各中断一次。
        for spec, at in (('30A', .30), ('4A 8P 20A', .22), ('4A 8D 20A', .22)):
            for event, reason in self.STOPS.items():
                for entry in ENTRIES:
                    with self.subTest(entry=entry, spec=spec, event=event):
                        sim, result, _ = play(entry, frames(spec), at=at, event=event)
                        self.assertIsInstance(result, RuntimeError)
                        self.assertIn(reason, str(result))
                        self.assertEqual(sim.down, set())
                        self.assertEqual([e for e in sim.events if e[1] == 'down' and e[0] > at], [])
                        if spec == '30A':
                            self.assertLessEqual(lefts(sim, 'up')[-1]-at, DT)

    def test_fight_end_and_card_screen_release_and_do_not_resume(self):
        for entry in ENTRIES:
            for end in ('C', 'W'):
                if entry == '旅馆' and end == 'W':
                    continue
                with self.subTest(entry=entry, end=end):
                    sim, _, _ = play(entry, frames(f'6A 3P 4A 20{end}'))
                    self.assertEqual(sim.down, set())
                    self.assertEqual([e for e in sim.events if e[1] == 'down' and e[0] >= .52], [])

    def test_frozen_capture_needs_two_new_frames_before_attacking_again(self):
        sequence = frames('6A') + frames('6A', start=2.2)
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, _, _ = play(entry, sequence)
                resumed = [t for t in lefts(sim) if t > .3]
                self.assertEqual(resumed[:1], [round(2.2+DT, 3)])


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class CoverTests(unittest.TestCase):
    """光标处被其他窗口遮挡：立即松键，沿用 WindowRetry 每 2 秒看一次新画面、最多 3 次。"""
    LONG = 250  # 帧，10 秒

    def fight(self, entry, spec, covers, **options):
        sim, result, shown = play(entry, frames(spec), covers=covers, **options)
        self.assertEqual(sim.down, set())
        for t, kind, key in sim.events:
            if kind == 'down':
                self.assertFalse(any(a <= t < b for a, b in covers), f'遮挡期间按下 {key}：{sim.events}')
        downs, ups = ([key for _, kind, key in sim.events if kind == k] for k in ('down', 'up'))
        self.assertEqual(sorted(downs), sorted(ups), '每次按下恰好松开一次')
        return sim, result, shown

    def test_cover_durations(self):
        # 0.32 秒发现，此后约每 2 秒看一次新画面，确认两帧、按键前再查遮挡。
        for length, resumed in ((.1, 2.36), (.5, 2.36), (1, 2.36), (3, 4.40), (7, None)):
            for entry in ENTRIES:
                with self.subTest(entry=entry, length=length):
                    sim, result, shown = self.fight(entry, f'{self.LONG}A', [(.3, .3+length)])
                    self.assertAlmostEqual(lefts(sim, 'up')[0], .32)
                    if resumed is None:
                        self.assertIsInstance(result, RetryExhausted)
                        self.assertEqual(lefts(sim), [.04])
                        self.assertTrue(6.3 <= sim.now-1 <= 6.5, sim.now-1)  # play 结束前又走了 1 秒
                    else:
                        self.assertNotIsInstance(result, Exception, result)
                        self.assertAlmostEqual(lefts(sim)[1], resumed, delta=2*DT)
                        self.assertEqual(shown['窗口遮挡复核'], '已恢复，继续当前战斗')

    def test_cover_found_before_a_defence_key_also_waits(self):
        # 提示出现、普攻已松开时才遮挡：右键和 Shift 都不按，恢复后照常响应新提示。
        for kind, key in (('P', 'right'), ('D', 'shift')):
            for entry in ENTRIES:
                with self.subTest(entry=entry, kind=kind):
                    sim, result, _ = self.fight(entry, f'4A 5{kind} 70A 5{kind} 20A', [(.17, 1.2)])
                    self.assertNotIsInstance(result, Exception, result)
                    self.assertEqual([k for _, k in answers(sim)], [key])
                    self.assertGreater(answers(sim)[0][0], 3)

    def test_opening_lock_blocked_by_cover_is_sent_after_recovery(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                config = dict(settings(entry), **{combat.LOCK_ONCE: True})
                sim, result, _ = self.fight(entry, '100L', [(0, 1.)], config=config)
                self.assertNotIsInstance(result, Exception, result)
                self.assertEqual([key for _, kind, key in sim.events if kind == 'down'][:2], ['middle', 'left'])

    def test_skill_blocked_by_cover_can_be_sent_later(self):
        for flag, option in combat.SkillEvidence.FLAGS.items():
            decision = combat.Decision()
            ready = dict(page='combat', timed=True, layout=0, parry=False, dodge=False,
                         ultimate_ready=False, skill_ready=False)
            ready[flag] = True
            sent = [decision.next_action(ready, {option: True}, t) for t in (0, .05)]
            decision.not_sent(flag)
            decision.interrupt()
            sent += [decision.next_action(ready, {option: True}, t) for t in (2.1, 2.15, 2.2)]
            self.assertEqual(sent, [None, flag, None, flag, None])

    def test_answered_prompt_is_not_repeated_by_a_cover(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, result, _ = self.fight(entry, '4A 5P 100A', [(.5, 1.5)])
                self.assertNotIsInstance(result, Exception, result)
                self.assertEqual([k for _, k in answers(sim)], ['right'])

    def test_intermittent_cover(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry, case='每次复核都碰上遮挡'):
                _, result, _ = self.fight(entry, f'{self.LONG}A', [(.3, 1.), (2., 3.), (4., 5.), (6., 7.)])
                self.assertIsInstance(result, RetryExhausted)
            with self.subTest(entry=entry, case='恢复并成功按键后重新计数'):
                covers = [(.3+3*i, 1.3+3*i) for i in range(5)]
                sim, result, _ = self.fight(entry, '450A', covers)
                self.assertNotIsInstance(result, Exception, result)
                self.assertEqual(len(lefts(sim)), 6)

    def test_stop_conditions_during_the_wait_stop_at_once(self):
        stops = {'f10': 'F10', 'takeover': '按键或鼠标', 'identity': '发生变化', 'focus': '失焦',
                 'pause_now': '暂停', 'error': '异常'}
        for event, reason in stops.items():
            for entry in ENTRIES:
                with self.subTest(entry=entry, event=event):
                    sim, result, _ = self.fight(entry, f'{self.LONG}A', [(.3, 1.3)], at=1., event=event)
                    self.assertIsInstance(result, RuntimeError)
                    self.assertIn(reason, str(result))
                    self.assertEqual(lefts(sim), [.04])
                    self.assertLessEqual(sim.now-1, 1.11)  # play 结束前又走了 1 秒

    def test_total_timeout_keeps_running_during_the_wait(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                config = dict(settings(entry), **{'总超时（秒）': 10})
                sim, result, _ = self.fight(entry, '300A', [(8.5, 20)], config=config)
                self.assertIn('总超时', str(result))
                self.assertAlmostEqual(sim.now-1, 10, delta=.1)

    def test_fight_ending_while_covered_sends_nothing_more(self):
        for entry in ENTRIES:
            for until in (1.3, 20):  # 遮挡先消失，或一直都在
                with self.subTest(entry=entry, until=until):
                    end = 'C' if entry == '旅馆' else 'W'
                    sim, result, _ = self.fight(entry, f'15A {self.LONG}{end}', [(.3, until)])
                    self.assertNotIsInstance(result, Exception, result)
                    self.assertIn('选卡' if entry == '旅馆' else '完成', result)
                    self.assertEqual(lefts(sim), [.04])
                    self.assertLess(sim.now-1, 2.5)

    def test_failed_release_on_cover_is_retried_and_never_presses_again(self):
        sim, covered, calls = Sim(), [False], []

        def release(button):
            calls.append(button)
            if len(calls) == 1:
                raise OSError('松键失败')
            sim.release(button)

        def controller(button):
            return SimpleNamespace(press=sim.press, release=release), button
        controller.cursor_covered = lambda: covered[0]
        hold = combat.AttackHold(timer_factory=sim.timer)
        with combat_clock(lambda: sim.now, lambda s: sim.advance(sim.now+s)), \
                patch.object(combat, '_controller', return_value=controller):
            self.assertTrue(hold.start(None, lambda: None))
            covered[0] = True
            with self.assertRaises(WindowTemporarilyBlocked):
                hold.start(None, lambda: None)
            with self.assertRaisesRegex(RuntimeError, '释放失败'):
                hold.stop()  # 重试松键，仍报告异常：run_combat 随即停止，不进入复核
        sim.advance(1)
        self.assertEqual(sim.down, set())
        self.assertEqual([kind for _, kind, _ in sim.events], ['down', 'up'])

    def test_freeze_right_after_the_wait_is_not_taken_for_slow_capture(self):
        # 主动等待 2 秒后只有一帧，随即断帧 3 秒：断帧后仍要两帧确认。
        sequence = frames('9A') + [(2.33, 'A')] + frames('10A', start=5.33)
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, result, _ = play(entry, sequence, covers=[(.3, 1.3)])
                self.assertNotIsInstance(result, Exception, result)
                self.assertEqual(lefts(sim), [.04, 5.37])
                self.assertEqual(sim.down, set())

    def test_wait_is_not_counted_in_the_slow_capture_note(self):
        # 等待之后只有两次 0.2 秒间隔，不足三次，不提示取帧过慢。
        sequence = frames('9A') + [(2.33, 'A'), (2.53, 'A'), (2.73, 'A')] + frames('10A', start=2.77)
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                _, _, shown = play(entry, sequence, covers=[(.3, 1.3)])
                self.assertNotIn('取帧过慢', shown)
                self.assertIn('间隔超限 0 次', shown['旅馆战斗帧统计' if entry == '旅馆' else '战斗帧统计'])

    def test_failed_release_on_cover_stops_instead_of_waiting(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, result, _ = self.fight(entry, '100A', [(.3, 1.3)], fail_release=1)
                self.assertIn('释放失败', str(result))
                self.assertLess(sim.now-1, .4)
                self.assertEqual(lefts(sim), [.04])

    def test_wait_does_not_count_as_a_lost_fight_or_a_slow_capture(self):
        # 约 4.4 秒复核结束，画面读不出直到 8.6 秒：不能把等待算进独立战斗 6 秒的丢失上限。
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, result, shown = self.fight(entry, '105A 110U 20A', [(.3, 3.)])
                self.assertNotIn('消失', str(result))
                self.assertGreater(lefts(sim)[-1], 8.5)
                self.assertNotIn('取帧过慢', shown)
                self.assertIn('间隔超限 0 次', shown['旅馆战斗帧统计' if entry == '旅馆' else '战斗帧统计'])


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class SlowCaptureTests(unittest.TestCase):
    """持续偏慢的取帧与一次性断帧不同：两帧连续新画面即可普攻。旅馆保留原有的 0.25 秒上限。"""
    def steady(self, entry, period, count=12):
        return play(entry, [(round(i*period, 3), 'A') for i in range(count)])

    def test_steady_slow_capture_still_attacks(self):
        for period in (.3, .45, .52, .6, 1.):
            for entry in ENTRIES:
                with self.subTest(entry=entry, period=period):
                    sim, _, _ = self.steady(entry, period)
                    self.assertEqual(len(lefts(sim)), 0 if entry == '旅馆' else 11 if period < .5 else 10)
                    self.assertEqual(sim.down, set())

    def test_freeze_during_slow_capture_is_reconfirmed(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, _, _ = play(entry, [(t, 'A') for t in (0, .52, 1.04, 4., 4.04, 4.08)])
                self.assertEqual(lefts(sim), [4.04] if entry == '旅馆' else [1.04, 4.04])

    def test_only_comparable_intervals_are_steady(self):
        # 前两次相隔 0.6 秒。第三次不超过它的 1.5 倍才算同样偏慢。
        for last, attacks in ((.6, True), (.85, True), (.95, False), (1.8, False)):
            for entry in ENTRIES:
                if entry == '旅馆':
                    continue
                with self.subTest(entry=entry, last=last):
                    sim, _, _ = play(entry, [(t, 'A') for t in (0, .6, 1.2, 1.2+last)])
                    self.assertEqual(len(lefts(sim)), 1+attacks)

    def test_capture_that_becomes_slow_attacks_again(self):
        # 原本每 0.04 秒一帧，之后一直每 0.6 秒一帧：只有变慢的第一帧要重新确认。
        sequence = frames('6A') + [(round(.8+.6*n, 3), 'A') for n in range(6)]
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, _, _ = play(entry, sequence)
                self.assertEqual(len(lefts(sim)), 1 if entry == '旅馆' else 6)

    def test_jittery_slow_capture_still_attacks(self):
        for period in (.45, .52, .6, .8, 1.):
            for seed in range(5):
                random, sequence = Random(seed), [(0., 'A')]
                for _ in range(20):
                    sequence.append((round(sequence[-1][0] + period*random.uniform(.8, 1.2), 3), 'A'))
                for entry in ENTRIES:
                    if entry == '旅馆':
                        continue
                    with self.subTest(entry=entry, period=period, seed=seed):
                        self.assertGreaterEqual(len(lefts(play(entry, sequence)[0])), 18)

    def test_uneven_slow_capture_keeps_attacking_until_a_real_stall(self):
        # 每隔一帧慢三倍。真正卡住时计时器仍然松键，恢复后第二帧才继续。
        times = (0, .22, .88, 1.10, 1.76, 1.98, 2.64, 3.64, 3.67, 3.70)
        for entry, scene in (('独立战斗', 'A'), ('自动悬赏', 'X')):
            with self.subTest(entry=entry):
                sim, _, _ = play(entry, [(t, scene) for t in times])
                self.assertEqual(lefts(sim), [.22, 1.10, 1.76, 1.98, 2.64, 3.67])
                self.assertEqual(lefts(sim, 'up'), [.32, 1.20, 1.86, 2.08, 2.74, 3.70])
                self.assertFalse(sim.down)

    def test_uneven_capture_does_not_pair_old_prompts(self):
        for kind, key in (('P', 'right'), ('D', 'shift')):
            with self.subTest(kind=kind):
                sequence = [(t, 'A') for t in (0, .22, .88, 1.10, 1.76)]
                sequence += [(t, kind) for t in (1.98, 2.64, 2.67)]
                sim, _, _ = play('独立战斗', sequence)
                self.assertEqual(lefts(sim), [.22, 1.10, 1.76])
                self.assertEqual(answers(sim), [(2.67, key)])

    def test_slow_recognition_cannot_supply_either_attack_frame(self):
        class SlowPlayer(combat.Player):
            def step(self, frame, task, hit, now=None):
                if now == .4:
                    task.sleep(.6)
                return super().step(frame, task, hit, now)

        sequence = [(t, 'A') for t in (0, .2, .4, 1.03, 1.06, 1.09)]
        sim, _, _ = play('独立战斗', sequence, player=SlowPlayer())
        self.assertEqual(lefts(sim), [.2, 1.06])

    def test_slow_capture_is_reported_once_with_the_gap_count(self):
        for entry in ENTRIES:
            for period in (.05, .52):
                with self.subTest(entry=entry, period=period):
                    _, _, shown = self.steady(entry, period)
                    notes = [value for key, value in shown.history if key == '取帧过慢']
                    self.assertEqual(len(notes), int(period > .5))
                    if notes:
                        self.assertIn('0.52', notes[0])
                        self.assertIn('不出招' if entry == '旅馆' else '普攻', notes[0])
                    stats = shown['旅馆战斗帧统计' if entry == '旅馆' else '战斗帧统计']
                    self.assertIn(f'间隔超限 {11 if period > .5 else 0} 次', stats)

    def test_each_isolated_freeze_is_reconfirmed_without_a_note(self):
        # 三次断帧之间取帧正常：每次都要两帧确认，不算持续偏慢，也不提示。
        starts = (0., 1.2, 2.4, 3.6)
        sequence = [item for start in starts for item in frames('6A', start=start)]
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                sim, _, shown = play(entry, sequence)
                self.assertEqual(lefts(sim), [round(start+DT, 3) for start in starts])
                self.assertNotIn('取帧过慢', shown)


@unittest.skipUnless(HAS_OK, '需要 NumPy 与 ok-script')
class NewModeTests(unittest.TestCase):
    def test_arena_waits_for_its_own_transition(self):
        def wait_reason(hit):
            if hit('combat_cinematic', 700, 120, 1220, 600, .95):
                return '竞技场演出中'

        sequence = frames('6A J') + [(4, 'J'), (7, 'U'), (7.04, 'U')]
        sim, result, shown = play('独立战斗', sequence, wait_reason=wait_reason, resume_wait=3)
        self.assertEqual(sim.events, [(.04, 'down', 'left'), (.24, 'up', 'left')])
        self.assertEqual(shown.history.count(('战斗识别', '竞技场演出中')), 1)
        self.assertEqual(result, '战斗画面消失，已停止。共操作 1 次')
        self.assertAlmostEqual(sim.now-1, 7.04)

    def test_a_new_mode_only_brings_its_own_player(self):
        """替身玩法：开关、识别补充、战后页面和说明都在自己的 Player 子类里，公共循环不用改。"""
        class Arena(combat.Player):
            place, gave_up = '竞技场', '竞技场画面没有恢复'

            def options(self, task):
                return {**super().options(task), combat.OPTIONAL['parry']: False}

            def extra(self, name, frame, task, find):
                return (1768, 897) if name == 'e_key' else None

            def handoff(self, frame, task):
                return '看到竞技场结算' if frame[29:87, 1345:1479].all() else None

        with patch.dict(SCENES, A={k: v for k, v in HUD.items() if k != 'combat_e_key'}):
            for after, expected, ends in (('4C', '看到竞技场结算', .56), ('330U', '竞技场画面没有恢复', 12.56)):
                with self.subTest(expected):
                    sim, result, shown = play('独立战斗', frames('6A 4P 4A '+after), player=Arena())
                    self.assertEqual((result, sim.down), (expected, set()))
                    self.assertAlmostEqual(sim.now-1, ends, delta=2*DT)
                    self.assertEqual({key for _, _, key in sim.events}, {'left'})
                    self.assertIn('竞技场战斗帧统计', shown)


class CallReadingTests(unittest.TestCase):
    @unittest.skipIf(combat is None, '需要 NumPy')
    def test_every_entry_call_is_exactly_as_expected(self):
        for path in CALLS:
            with self.subTest(path=path):
                checked_call(path)

    @unittest.skipIf(combat is None, '需要 NumPy')
    def test_non_literal_and_expanded_arguments_are_not_dropped(self):
        self.assertEqual(read_call('run_combat(task, untimed=flag, **extra)'),
                         (['task'], {'untimed': 'flag', None: 'extra'}))


if __name__ == '__main__':
    if sys.argv[1:] == ['--write-baseline']:
        write_baseline()
    else:
        unittest.main()
