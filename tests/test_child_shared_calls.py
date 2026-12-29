"""共用模块对输入驱动的调用，子会话驱动都要接得住；并让这些共用流程经真实子会话驱动和替身 agent 跑一遍。"""
import ast
import importlib
import importlib.util
import inspect
from itertools import product
from math import radians, tan
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src import child_session_runtime as rt
from src.daily_flow import failure
from src.daily_flow.key_runtime import check_activity_tap
from src.daily_flow.modules import combat
from tests.child_agent_fakes import FakeAgentClient

HAS_OK = importlib.util.find_spec('ok') is not None
ROOT = Path(__file__).resolve().parents[1]
F10, ONE, TWO, E, F, W, F2 = 0x79, 49, 50, 69, 70, 87, 113

# 只在本机桌面上使用、或就是驱动本身的文件
HOST_ONLY = {'estate_live.py', 'estate_input.py', 'windows.py'}
# 参数名不叫 native、但收到的就是驱动的文件
NAMED = {'src/daily_flow/estate_runner.py': {'driver': 'estate_input'}}
# (文件, 方法): 为什么子会话驱动可以没有，或参数可以不同。补上以后要从这里删掉。
EXEMPT = {
    ('src/daily_flow/modules/street_hunt.py', 'view_turn'): '自动刷狼人和自动采集不支持子会话，任务一开始就拒绝',
    ('src/daily_flow/page_run.py', '_check_binding'): '只在等窗口恢复时用；子会话失焦直接停止，不会等',
    ('src/gacha/importer.py', '_check_binding'): '同上',
    ('src/daily_flow/modules/combat.py', '_wait_keys_clear'):
        '只有自动轴按着普攻再按别的键时才用；自动轴属于实时辅助，在子会话里不接手，走不到。以后要让它接手，先补上这里',
}


class Uses(ast.NodeVisitor):
    """收集一个文件里对驱动的每次使用：(方法名, 行号, 来源, 调用节点或 None)。"""

    def __init__(self, tree, names):
        self.names, self.found, self.called = dict(names), [], set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute):
                source = node.value.func.attr
                if source in ('foreground_input', 'estate_input'):
                    self.names.update({target.id: source for target in node.targets if isinstance(target, ast.Name)})
        self.visit(tree)

    def source(self, node):
        if isinstance(node, ast.Attribute) and node.attr == 'native':
            return 'foreground_input'
        return self.names.get(node.id) if isinstance(node, ast.Name) else None

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and (source := self.source(node.func.value)):
            self.called.add(id(node.func))
            self.found.append((node.func.attr, node.lineno, source, node))
        self.generic_visit(node)

    def visit_If(self, node):
        """hasattr(native, '某方法') 成立才走的分支，不要求子会话有这个方法。"""
        start = len(self.found)
        for part in (node.test, *node.body):
            self.visit(part)
        test = node.test
        if isinstance(test, ast.Call) and getattr(test.func, 'id', '') == 'hasattr' and self.source(test.args[0]):
            self.found[start:] = [use for use in self.found[start:] if use[0] != test.args[1].value]
        for part in node.orelse:
            self.visit(part)

    def visit_Attribute(self, node):
        if id(node) not in self.called and isinstance(node.ctx, ast.Load) and (source := self.source(node.value)):
            self.found.append((node.attr, node.lineno, source, None))
        self.generic_visit(node)


def problem(driver, name, call):
    """这样用这个驱动会不会出错；会就返回原因。"""
    if not hasattr(driver, name):
        return '没有这个方法'
    if call is None or any(isinstance(arg, ast.Starred) for arg in call.args) or any(word.arg is None for word in call.keywords):
        return None
    try:
        inspect.signature(getattr(driver, name)).bind(*call.args, **{word.arg: word.value for word in call.keywords})
    except TypeError as error:
        return f'参数对不上：{error}'
    return None


def literal(node):
    try:
        return ast.literal_eval(node)
    except (TypeError, ValueError):
        return None


def refused_keys(driver, method, call):
    """直接写明的按键和时长，子会话驱动收不收；不收就返回原因。变量写的查不到。"""
    if method not in ('activity_keys', 'activity_tap_during_hold', 'send_key', 'send_key_down') or not call:
        return None
    try:
        given = inspect.signature(getattr(driver, method)).bind(*call.args, **{word.arg: word.value for word in call.keywords}).arguments
    except TypeError:       # 参数对不上由 problem() 报告；*args、**kwargs 查不到
        return None
    keys, seconds = literal(given.get('keys', given.get('key'))), literal(given.get('seconds'))

    def accepted():
        raise InterruptedError      # 范围核对通过后才会走到 guard
    try:
        for key in (keys,) if isinstance(keys, str) else keys or ():
            rt._norm_key(key)
        if method == 'activity_tap_during_hold' and keys:
            check_activity_tap(keys, literal(given.get('down_time')) or .06)    # 没写或用变量时按默认时长
        elif keys and seconds is not None:
            release = given.get('release_when')
            empty = release is None or isinstance(release, ast.Constant) and release.value is None
            driver.activity_keys(keys, seconds, accepted, None if empty else lambda: True)
    except InterruptedError:
        return None
    except RuntimeError as error:
        return str(error)
    return None


@unittest.skipUnless(HAS_OK, '需要 ok-script')
class ChildCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(rt.INTERRUPTIONS.clear)
        self.f10 = patch.object(rt, '_f10_pressed', return_value=False).start()
        patch.object(rt.time, 'sleep').start()
        self.addCleanup(patch.stopall)

    def make(self, client=None):
        client = client or FakeAgentClient()
        window = NS(hwnd=0, visible_monitors=[], is_child_session=True)
        self.adapter = rt.ChildSessionAdapter(NS(client=client, hwnd_window=window, capture_hwnd=0), window, client)
        driver = self.adapter.foreground_input()
        client.calls.clear()
        client.landed.clear()
        return client, driver


class DriverContractTests(ChildCase):
    maxDiff = None

    def test_every_driver_call_in_shared_modules_works_in_a_child_session(self):
        self.make()
        drivers = {name: getattr(self.adapter, name)() for name in ('foreground_input', 'estate_input')}
        gaps, used = {}, set()
        for path in sorted((ROOT/'src').rglob('*.py')):
            name = path.relative_to(ROOT).as_posix()
            if path.name in HOST_ONLY or path.name.startswith('child_'):
                continue
            uses = Uses(ast.parse(path.read_text(encoding='utf-8')), {'native': 'foreground_input', **NAMED.get(name, {})})
            for method, line, source, call in uses.found:
                used.add(method)
                if reason := problem(drivers[source], method, call) or refused_keys(drivers[source], method, call):
                    gaps.setdefault((name, method), []).append(f'第 {line} 行：{reason}')
        self.assertLessEqual({'hotel_turn_step', 'hotel_steer', 'activity_keys', 'view_turn', 'confirmed'}, used)  # 确实扫到了
        self.assertEqual({key: gaps[key] for key in gaps.keys()-EXEMPT.keys()}, {}, '子会话驱动缺少共用模块要用的方法')
        self.assertEqual(EXEMPT.keys()-gaps.keys(), set(), '已经补上，从 EXEMPT 里删掉')

    def test_literal_keys_a_child_session_refuses_are_found(self):
        _, driver = self.make()
        for source, refused in (("native.activity_keys(('4',), .06, guard)", True), ("native.activity_keys(('1',), .12, guard)", True),
                                ("native.activity_keys(('w',), 3., guard)", True), ("native.send_key('f3')", True),
                                ("native.send_key(key='f3')", True), ("native.activity_tap_during_hold(guard=guard, key='f3')", True),
                                ("native.activity_keys(keys=('4',), seconds=.06, guard=guard)", True),
                                ("native.activity_keys(('1',), guard=guard, seconds=.12)", True),
                                ("native.activity_keys(keys=('1',), seconds=.06, guard=guard)", False),
                                ("native.send_key(key='f2', down_time=.06)", False),
                                ("native.activity_keys(('1',), .06, guard)", False), ("native.send_key('f2', down_time=.06)", False),
                                ("native.activity_keys(('w',), 3., guard, release_when=stop)", False),
                                ("native.activity_keys((key,), .06, guard)", False),
                                ("native.activity_tap_during_hold('f', guard, down_time=.12)", True),
                                ("native.activity_tap_during_hold('esc', guard)", True),
                                ("native.activity_tap_during_hold('f', guard, down_time=.06)", False),
                                ("native.activity_tap_during_hold('f', guard)", False),
                                ("native.activity_keys(('1',), .06, guard, release_when=None)", False),
                                ("native.activity_keys(('w',), 3., guard, release_when=None)", True)):
            with self.subTest(source):
                call = ast.parse(source).body[0].value
                self.assertEqual(bool(refused_keys(driver, call.func.attr, call)), refused)

    def test_tasks_exempted_above_refuse_a_child_session(self):
        for name in ('StreetHuntTask', 'GatherTask'):
            with self.subTest(name):
                task = getattr(importlib.import_module(f'src.tasks.{name}'), name)
                with self.assertRaisesRegex(RuntimeError, '不支持子会话'):
                    task.run_flow(None, NS(is_child_session=True), None, None)


class Agent(FakeAgentClient):
    """相对移动和按键都记下；when(命令, 第几次, 变化) 在那条命令到达时先改变现状，核验照样按现状回答。"""

    def __init__(self):
        super().__init__()
        self.count, self.plans, self.sent = {}, {}, []

    def when(self, cmd, number, change):
        self.count.clear()
        self.plans[cmd, number] = change

    def call(self, cmd, **kwargs):
        self.count[cmd] = self.count.get(cmd, 0) + 1
        change = self.plans.pop((cmd, self.count[cmd]), None)
        reply = change() if change else None
        if isinstance(reply, BaseException):
            super().call(cmd, **kwargs)     # 已经生效，只是没有收到回执
            if cmd != 'ok_probe':
                self.sent.append((cmd, kwargs))
            raise reply
        if reply:
            self.calls.append((cmd, kwargs))
            return reply
        reply = super().call(cmd, **kwargs)
        if not reply.get('error') and cmd != 'ok_probe':
            self.sent.append((cmd, kwargs))
        return reply

    def turned(self):
        return [kwargs['dx'] for cmd, kwargs in self.sent if cmd == 'move_relative']

    def keys(self):
        return [(cmd, kwargs['key']) for cmd, kwargs in self.sent if cmd.startswith('key_')]


def nothing():
    pass


PRESS = {'f2': lambda driver: driver.send_key('f2', down_time=.06),
         **{key: lambda driver, key=key: driver.activity_keys((key,), .06, nothing) for key in ('1', 'v', 'm')}}


class MethodTests(ChildCase):
    def test_turn_scale_and_limits_match_the_desktop_driver(self):
        for step, parts in ((1, [2]), (-60, [-120]), (61, [120, 2]), (-150, [-120, -120, -60]), (1600, [120]*26+[80])):
            with self.subTest(step):
                agent, driver = self.make(Agent())
                self.assertEqual(driver.hotel_turn_step(step, nothing), 'turned')
                self.assertEqual(agent.turned(), parts)
                self.assertEqual(agent.state['cursor_client'], [960, 540])
                window = dict(hwnd=101, game_pid=88, width=1920, height=1080)
                self.assertTrue(all(kwargs['expected_window'] == window for _, kwargs in agent.sent))
        agent, driver = self.make(Agent())
        driver.hotel_steer(-60, nothing)
        self.assertEqual(agent.turned(), [-120])

    def test_out_of_range_requests_send_nothing(self):
        stop = lambda: False
        agent, driver = self.make(Agent())
        for name, act in {
            **{f'turn {step}': lambda step=step: driver.hotel_turn_step(step, nothing) for step in (0, 1601, -1601, 1., True)},
            **{f'steer {step}': lambda step=step: driver.hotel_steer(step, nothing) for step in (0, 61, -61, 1.)},
            **{f'hold {seconds} {release}': lambda seconds=seconds, release=release:
               driver.activity_keys(('f',), seconds, nothing, release)
               for seconds, release in ((2.2, None), (2.2, True), (2.1, stop), (2.3, stop), (.06, stop), (.12, None))},
            **{f'card {keys} {seconds} {release}': lambda keys=keys, seconds=seconds, release=release:
               driver.activity_keys(keys, seconds, nothing, release)
               for keys, seconds, release in ((('1',), .12, None), (('2',), .06, stop), (('3',), 2.2, stop), (('4',), .06, None),
                                              (('1', '2'), .06, None), (('w', '1'), .06, None))},
            'hold esc': lambda: driver.activity_keys(('esc',), 2.2, nothing, stop),
        }.items():
            with self.subTest(name), self.assertRaises(RuntimeError):
                act()
        self.assertEqual(agent.calls, [])

    def test_watched_keys_are_pressed_once_and_a_manual_press_stops(self):
        for key, press in PRESS.items():
            with self.subTest(key):
                agent, driver = self.make(Agent())
                press(driver)
                self.assertEqual(agent.keys(), [('key_down', key), ('key_up', key)])
                agent.state['down'].append(rt._KEY_VK[key])
                with self.assertRaisesRegex(RuntimeError, '手动按键'):
                    driver.check()
                with self.assertRaisesRegex(RuntimeError, '手动按键'):
                    press(driver)
                self.assertEqual(len(agent.keys()), 2)

    def test_old_agent_that_does_not_watch_a_key_does_not_get_it(self):
        for watched, (key, press) in product((None, [E, W, TWO]), PRESS.items()):
            with self.subTest(watched=watched, key=key):
                agent = Agent()
                agent.state['watched'] = watched
                if watched is None:
                    del agent.state['watched']
                agent, driver = self.make(agent)
                driver.send_key('e')            # 原有的键照常
                driver.send_key_down('w')
                with self.assertRaisesRegex(RuntimeError, '旧版本') as stopped:
                    press(driver)
                self.assertIn('先停止再启动子会话', failure.error_cause(stopped.exception).action)
                self.assertEqual(agent.keys(), [('key_down', 'e'), ('key_up', 'e'), ('key_down', 'w'), ('key_up', 'w')])
                self.assertEqual(driver.held_names(), [])


    def test_old_agent_gets_no_card_key_but_support_keys_still_work(self):
        previous = [1, 2, 4, 5, 6, 16, 17, 18, 27, 32, 50, 51, 52, 65, 68, 69, 70, 81, 83, 87,
                    91, 92, 113, 121, 160, 161]     # #635 的 agent：会查 2、3，不查 1，玩家按着 1 时发现不了
        for watched in (None, [E, W], previous):
            with self.subTest(watched):
                agent = Agent()
                agent.state['watched'] = watched
                agent, driver = self.make(agent)
                for key in '123':
                    with self.assertRaisesRegex(RuntimeError, '旧版本'):
                        driver.activity_keys((key,), .06, nothing)
                self.assertEqual(agent.names(), [])
                with self.assertRaisesRegex(RuntimeError, '旧版本'):    # 不经过 activity_keys 也一样
                    device, code = combat._controller(driver, nothing)('1')
                    device.press(code)
                self.assertEqual(agent.keys(), [])
                for key in '234':
                    device, code = combat._controller(driver, nothing)(key)
                    device.press(code)
                    device.release(code)
                self.assertEqual(agent.keys(), [(cmd, key) for key in '234' for cmd in ('key_down', 'key_up')])


class InterruptionTests(ChildCase):
    """按着键时出事：已按下的键各松开一次，之后不再按键也不再转动。"""

    def faults(self, agent):
        def change(**state):
            return lambda: agent.state.update(state)

        def press(vk):
            return lambda: agent.state['down'].append(vk)
        return {
            'F10': press(F10), '宿主 F10': lambda: setattr(self.f10, 'return_value', True), '玩家按键': press(E),
            '失焦': change(foreground=False), '窗口换了': change(hwnd=202, match_hwnds=[202]), '进程换了': change(game_pid=99),
            '尺寸变了': change(width=1280, height=720), 'agent 换了': change(agent_pid=77),
            'agent 出错': lambda: {'error': 'boom'}, '没有回执': lambda: TimeoutError('timed out'),
        }

    def walk(self, agent, driver):
        """按着 W，在回调里转 5 片。"""
        driver.activity_keys(('w',), 3., nothing, release_when=lambda: driver.hotel_turn_step(300, nothing) and False)

    def hold(self, agent, driver):
        driver.activity_keys(('f',), 2.2, nothing, release_when=lambda: False)

    def steer(self, agent, driver):
        driver.activity_keys(('w',), 3., nothing, release_when=lambda: driver.hotel_steer(60, nothing) and False)

    def f2(self, agent, driver):
        driver.send_key('f2', down_time=.06)

    def card(self, agent, driver):
        driver.activity_keys(('1',), .06, nothing)

    def test_any_fault_releases_each_key_once_and_sends_nothing_more(self):
        # 核验和发送都可能是出事的那一刻：核验后才变化的，由 agent 自己拒绝。
        moments = {('walk', 'ok_probe'): 5, ('walk', 'move_relative'): 3, ('walk', 'move'): 2, ('steer', 'move_relative'): 1,
                   ('hold', 'ok_probe'): 5, ('hold', 'key_down'): 1, ('walk', 'key_down'): 1, ('f2', 'key_down'): 1,
                   ('card', 'key_down'): 1, ('card', 'ok_probe'): 3}
        for (act, cmd), number in moments.items():
            for name in self.faults(Agent()):
                if name in ('宿主 F10', 'agent 换了') and cmd != 'ok_probe':
                    continue    # 这两项由宿主在核验时发现，已经发出的那一条拦不住
                with self.subTest(act=act, cmd=cmd, fault=name):
                    rt.INTERRUPTIONS.clear()
                    self.f10.return_value = False
                    agent, driver = self.make(Agent())
                    marks = []
                    fault = self.faults(agent)[name]

                    def happen():
                        marks.append(len(agent.sent))
                        return fault()
                    agent.when(cmd, number, happen)
                    with self.assertRaises(RuntimeError):
                        getattr(self, act)(agent, driver)
                    self.assertEqual(len(marks), 1)
                    after = agent.sent[marks[0]:]
                    if name == '没有回执' and cmd != 'ok_probe':
                        after = after[1:]     # 出事的这一条本身已经生效
                    self.assertEqual({sent for sent, _ in after}-{'key_up'}, set())
                    key = {'hold': 'f', 'f2': 'f2', 'card': '1'}.get(act, 'w')
                    ups = agent.names().count('key_up')
                    pressed = agent.keys().count(('key_down', key))
                    self.assertLessEqual(pressed, 1)
                    if name != 'agent 换了':      # 换了 agent 不能替它松键
                        self.assertEqual(ups, 1 if pressed or name == 'agent 出错' else 0)
                        self.assertEqual(driver.held_names(), [])
                        self.assertNotIn(rt._KEY_VK[key], agent.state['down'])

    def test_no_reply_is_never_sent_again(self):
        for act, cmd in (('walk', 'move_relative'), ('walk', 'move'), ('hold', 'key_down'), ('f2', 'key_down'), ('card', 'key_down')):
            with self.subTest(act=act, cmd=cmd):
                rt.INTERRUPTIONS.clear()
                agent, driver = self.make(Agent())
                agent.when(cmd, 1, lambda: TimeoutError('timed out'))
                with self.assertRaises(rt.InputUnclear):
                    getattr(self, act)(agent, driver)
                self.assertEqual(agent.names().count(cmd), 1)
                calls = len(agent.sent)
                for again in (lambda: driver.hotel_turn_step(5, nothing), lambda: driver.send_key('f2')):
                    with self.assertRaisesRegex(rt.InputNotSent, '不再发送输入'):
                        again()
                self.assertEqual(len(agent.sent), calls)

    def test_early_release_lets_go_once(self):
        agent, driver = self.make(Agent())
        looks = iter((False, False, True))
        driver.activity_keys(('f',), 2.2, nothing, release_when=lambda: next(looks))
        self.assertEqual(agent.keys(), [('key_down', 'f'), ('key_up', 'f')])
        self.assertEqual(agent.state['down'], [])

    def test_guard_stops_the_turn_between_parts(self):
        agent, driver = self.make(Agent())

        def guard():
            if len(agent.turned()) == 2:
                raise RuntimeError('任务已停止')
        with self.assertRaisesRegex(RuntimeError, '任务已停止'):
            driver.activity_keys(('w',), 3., nothing, release_when=lambda: driver.hotel_turn_step(600, guard))
        self.assertEqual(agent.turned(), [120, 120])
        self.assertEqual(agent.keys(), [('key_down', 'w'), ('key_up', 'w')])


class SharedFlowTests(ChildCase):
    """共用流程不改，只把驱动换成子会话的。"""

    def test_walk_to_turns_then_steers_while_running(self):
        from src.daily_flow.modules import marker_walk as mw
        agent, driver = self.make(Agent())
        seen = []

        def see():
            seen.append(agent.keys()[-1:] == [('key_down', 'w')])     # 这张画面是不是按着 W 取的
            number = len(seen)
            return mw.Sight(number*.3, number, 40. if number == 1 else 8., 60, arrived=number == 5)
        end = mw.walk_to(driver, see, nothing, arrived=lambda sight: sight.arrived, jump=None)
        self.assertEqual(end.action, mw.ARRIVED)
        self.assertGreater(agent.turned()[0], 0)
        self.assertIn(True, seen)
        first_down = agent.sent.index(next(item for item in agent.sent if item[0] == 'key_down'))
        order = [cmd for cmd, _ in agent.sent[first_down:] if cmd != 'move']
        self.assertIn('move_relative', order[1:-1])
        self.assertEqual((order[0], order[-1], agent.keys()), ('key_down', 'key_up', [('key_down', 'w'), ('key_up', 'w')]))

    def test_page_run_child_focus_loss_stops_without_window_retry(self):
        from src.daily_flow.modules.go_home import HomeRun

        agent, driver = self.make(Agent())
        waits = []
        task = NS(sleep=waits.append, info_set=lambda *item: None, paused=False,
                  executor=NS(check_enabled=lambda check_pause=True: None,
                              method=NS(hwnd_window=driver.hwnd_window)))
        run = HomeRun(task, driver, NS(assert_valid=nothing), NS(), leave=False)
        agent.state['foreground'] = False
        with self.assertRaisesRegex(RuntimeError, '安全停止.*失焦|不在前台'):
            run.fresh()
        self.assertEqual(run.reading.count, 0)
        self.assertEqual(waits, [])
        self.assertEqual(agent.keys(), [])
        self.assertEqual(agent.turned(), [])
        self.assertFalse(hasattr(driver, '_check_binding'))

    def test_open_board_turns_walks_and_presses_f(self):
        from src.daily_flow.modules import bounty
        agent, driver = self.make(Agent())
        task = NS(sleep=lambda seconds: None, info_set=lambda *item: None, paused=False,
                  executor=NS(check_enabled=lambda check_pause=True: None, method=NS(hwnd_window=driver.hwnd_window)))
        run = bounty.BountyRun(task, driver, NS(assert_valid=nothing), NS(), bounty.settings({}))
        label = lambda *_: None if agent.turned() else (960+bounty.FOCAL*tan(radians(20)), 500)
        board = lambda *_: any(key == ('key_up', 'w') for key in agent.keys())
        with patch.object(run, 'fresh', lambda: run.guard()), patch.object(run, 'act', lambda action, *_: action()), \
                patch.object(bounty.turn_rate, 'ready', return_value=True), \
                patch.multiple(bounty.ui, prompt=board, board_label=label):
            run.open_board()
        self.assertEqual(sum(agent.turned()), 2*min(600, round(20*.9/bounty.start_gain())))
        self.assertEqual(agent.keys(), [('key_down', 'w'), ('key_up', 'w'), ('key_down', 'f'), ('key_up', 'f')])

    def qte(self, agent, driver, finish):
        """按着 F 时取到第 3 张画面后圆盘消失（finish）；假时钟每张画面过 .3 秒。"""
        from src.daily_flow.modules import qte
        now, frames = [0.], []

        def read():
            now[0] += .3
            frames.append(1)
            return len(frames)
        with patch.object(qte, 'monotonic', lambda: now[0]), patch.object(qte, 'yellow', return_value=False), \
                patch.object(qte, 'find', lambda frame: None if finish(frame) else (600, 720)):
            return qte.play(NS(info_set=lambda *item: None), driver, read, nothing, (600, 720))

    def test_qte_holds_f_until_the_disc_is_gone(self):
        agent, driver = self.make(Agent())
        self.assertEqual(self.qte(agent, driver, lambda frame: frame > 3), 'QTE 结束')
        self.assertEqual(agent.keys(), [('key_down', 'f'), ('key_up', 'f')])

    def test_qte_leaves_the_key_to_the_player_and_stops_on_f10(self):
        for vk, stops in ((E, False), (F10, True)):
            with self.subTest(vk):
                agent, driver = self.make(Agent())

                def finish(frame):
                    if frame == 2:
                        agent.state['down'].append(vk)
                    return False
                if stops:
                    self.assertRaisesRegex(RuntimeError, 'F10|安全停止', self.qte, agent, driver, finish)
                else:
                    self.assertIsNone(self.qte(agent, driver, finish))
                self.assertEqual(agent.keys(), [('key_down', 'f'), ('key_up', 'f')])

    def hotel(self, agent, driver, slot):
        """真实的旅馆流程选一张卡再确认，按键交给子会话驱动。"""
        from src.daily_flow.modules import hotel
        from tests.test_hotel_flow import HotelFlowTests, scene
        case = HotelFlowTests('simulate')
        case.setUp()
        self.addCleanup(case.doCleanups)
        run = hotel.run_hotel

        def with_child(task, native, *args, **kwargs):
            native.activity_keys = driver.activity_keys
            return run(task, native, *args, **kwargs)
        with patch.object(hotel, 'run_hotel', with_child):
            return case.simulate([scene('l'), scene('lc'), scene('paid')], courtesy_slot=slot)

    def test_hotel_chooses_each_card_with_its_number(self):
        for slot in (1, 2, 3):
            with self.subTest(slot):
                agent, driver = self.make(Agent())
                self.hotel(agent, driver, slot)
                self.assertEqual(agent.keys(), [('key_down', str(slot)), ('key_up', str(slot)), ('key_down', 'f'), ('key_up', 'f')])

    def test_hotel_card_stops_on_a_fault_and_is_not_pressed_again(self):
        for name, fault, pattern in (('F10', lambda agent: agent.state['down'].append(F10), 'F10|安全停止|manual key'),
                                     ('玩家按 1', lambda agent: agent.state['down'].append(ONE), '手动按键|manual key'),
                                     ('没有回执', lambda agent: TimeoutError('timed out'), '结果不明')):
            with self.subTest(name):
                rt.INTERRUPTIONS.clear()
                agent, driver = self.make(Agent())
                agent.when('key_down', 1, lambda: fault(agent))
                with self.assertRaisesRegex(RuntimeError, pattern):
                    self.hotel(agent, driver, 1)
                self.assertEqual(agent.names().count('key_down'), 1)
                self.assertEqual(agent.keys(), [('key_down', '1'), ('key_up', '1')] if name == '没有回执' else [])

    def weekly(self, prepare=lambda agent: None):
        """从大世界跑真实的重案回顾模块，待办事项一直不出现，所以只走到 F2 这一步。"""
        from tests.test_weekly_review_runner import WeeklyRunnerFlowTests
        case = WeeklyRunnerFlowTests('test_missing_todo_after_f2_times_out_without_further_input')
        case.setUp()
        self.addCleanup(case.doCleanups)
        agent, driver = self.make(Agent())
        case.task.executor.interaction.foreground_input = lambda: driver
        case.task.executor.method = NS(hwnd_window=driver.hwnd_window)
        prepare(agent)
        return agent, case

    def test_weekly_review_opens_its_page_with_f2(self):
        agent, case = self.weekly()
        self.assertIn('按 F2 后未确认', case._run().note)
        self.assertEqual(agent.keys(), [('key_down', 'f2'), ('key_up', 'f2')])
        self.assertEqual(agent.landed.count('click'), 1)

    def test_weekly_review_stops_when_the_player_holds_f2(self):
        agent, case = self.weekly(lambda agent: agent.state['down'].append(F2))
        try:
            note = case._run().note
        except RuntimeError as error:
            note = str(error)
        self.assertIn('手动按键', note)
        self.assertEqual(agent.landed, [])


if __name__ == '__main__':
    unittest.main()
