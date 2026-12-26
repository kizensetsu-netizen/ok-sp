"""「模式切换」弹窗：别的弹窗不碰，只点「取消」，每个任务取画面时都会处理。画面现画，不启动游戏，不发真实输入。"""
import ast
from contextlib import nullcontext
import importlib
import importlib.util
from pathlib import Path
from time import monotonic
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

try:
    import cv2
    import numpy as np
    from src import child_session_runtime as rt
    from src.daily_flow import battle_mode
    from src.daily_flow.failure import Kind, known_cause
    from src.daily_flow.modules import marker_walk
    from src.resolution import MAX_SIZE, MIN_SIZE
    from tests.child_agent_fakes import FakeAgentClient
    from tests.test_window_sizes import HWND, FakeDesktop, load_live
except ModuleNotFoundError as error:
    if error.name not in ('numpy', 'cv2'):
        raise
    np = None
try:  # 旧源码没有这个模块，对照时用例应因行为失败，而不是整个文件无法导入
    from src.daily_flow import mode_prompt
except ImportError:
    mode_prompt = None

ASKED = '您的操作水平完全能够应对简化模式下的战斗，是否切换为经典模式？即使暂不切换，后续也可在设置中自行更改'
CANCEL, CONFIRM = (788, 726), (1132, 726)
BUTTONS = ('取消', *CANCEL), ('确认', *CONFIRM)
WORDS = ('模式切换', 519, 326), (ASKED, 960, 526), *BUTTONS
WORLD = ()
GOLD, GOLD_DIM = (168, 211, 226), (97, 150, 172)    # 金底上有一道光来回走：玩家截图里的，和录像里量到最暗的


def picture(words=WORDS, *, back=40, black=10, gold=GOLD, size=(1920, 1080)):
    """照玩家截图量到的位置画：背景、中间的深色底板、左黑右金两个按钮。文字由 Reader 给出。"""
    frame = np.empty((1080, 1920, 3), np.uint8)
    frame[:] = back
    if words:
        frame[298:779, 421:1500] = 18
        frame[698:754, 629:948], frame[698:754, 973:1292] = (189, 227, 239), gold   # 黑底按钮有一圈亮边
        frame[700:752, 631:946] = black
    return frame if size == (1920, 1080) else cv2.resize(frame, size, interpolation=cv2.INTER_CUBIC)


class Reader:
    """文字识别的替身：由裁块在整幅画面里的位置，给出落在里面的字。"""

    def __init__(self, words=WORDS):
        self.words, self.calls = words, 0

    def ocr(self, *, frame, **_):
        self.calls += 1
        whole = frame.base
        top, left = divmod((frame.ctypes.data-whole.ctypes.data)//3, whole.shape[1])
        high, wide = frame.shape[:2]
        return [NS(name=text, x=x-left-10, y=y-top-5, width=20, height=10) for text, x, y in self.words
                if left <= x < left+wide and top <= y < top+high]


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class ReadingTests(unittest.TestCase):
    def test_found_at_every_size_on_dark_and_bright_backgrounds(self):
        noise = np.random.default_rng(1).integers(0, 256, (1080, 1920, 3), np.uint8)
        for size in (MAX_SIZE, (2560, 1440), (1920, 1080), MIN_SIZE):
            for name, back in (('黑', 0), ('暗', 40), ('亮', 235), ('杂', noise)):
                with self.subTest(size=size, back=name):
                    self.assertEqual(mode_prompt.cancel_button(picture(back=back, size=size), Reader()), CANCEL)

    def test_found_while_the_buttons_change_their_colour(self):
        """光标停到「取消」上时黑底变亮（录像里最亮 48），认不出就过不了按下前的最后一眼；金底的亮光走开时变暗。"""
        for name, colours in (('光标停在取消上', {'black': 48}), ('金底变暗', {'gold': GOLD_DIM}), ('都有', {'black': 48, 'gold': GOLD_DIM})):
            for size in (MAX_SIZE, MIN_SIZE):
                with self.subTest(name, size=size):
                    self.assertEqual(mode_prompt.cancel_button(picture(size=size, **colours), Reader()), CANCEL)

    def test_other_boxes_are_left_alone(self):
        """两个按钮都摆在同一处，只有文字不同。取消掉线重连、退出、购买这些框会坏事，一个都不能碰。"""
        for title, text in (
                ('提示', '网络连接已断开，是否重新连接？'), ('提示', '是否返回登录界面？'), ('退出游戏', '是否退出游戏？'),
                ('提示', '当前位置更接近目标点，是否确认使用快速移动？'), ('提示', '是否快速移动到距离最近的思维图钉处并追踪目标？'),
                ('结束经营', '是否结束当前的日常营业关卡？'), ('精力补充', '兑换次数:1'), ('购买确认', '是否花费60古董币购买？'),
                ('退出战斗', '是否保留进度并退出？'), ('住宿激励', '消耗精力获得住宿激励'), ('提示', '是否确认向塞西莉赠送礼物？'),
                ('模式切换', '是否切换为简化模式？'), ('模式切换', ''), ('操作模式', ASKED), ('', ASKED)):
            with self.subTest(title=title, text=text):
                words = (title, 519, 326), (text, 960, 526), *BUTTONS
                self.assertIsNone(mode_prompt.cancel_button(picture(), Reader([w for w in words if w[0]])))

    def test_both_buttons_must_be_read_at_their_places(self):
        head = WORDS[:2]
        for name, buttons in (('没有取消', BUTTONS[1:]), ('没有确认', BUTTONS[:1]),
                              ('左右调换', (('确认', *CANCEL), ('取消', *CONFIRM))), ('两个都是取消', (BUTTONS[0], ('取消', *CONFIRM))),
                              ('放弃', (('放弃', *CANCEL), BUTTONS[1]))):
            with self.subTest(name):
                self.assertIsNone(mode_prompt.cancel_button(picture(), Reader((*head, *buttons))))

    def test_ordinary_pictures_are_not_read_at_all(self):
        """每个任务的每张画面都要过这一关，所以没有这两个按钮时不认字。"""
        reader = Reader()
        for name, frame in (('大世界', picture(WORLD)), ('亮处', picture(WORLD, back=235)), ('没有画面', None),
                            ('不是 16:9', picture()[:, :1600])):
            with self.subTest(name):
                self.assertIsNone(mode_prompt.cancel_button(frame, reader))
        self.assertEqual(reader.calls, 0)


class Game:
    """弹窗一直开到「取消」点中第 shut 次；script 则按顺序给出前几张画面上的文字。每张画面过 0.1 秒。hands 是真的驱动。"""

    def __init__(self, *script, shut=1, background=False, hands=None):
        self.script, self.shut, self.hands = list(script), shut, hands
        self.now, self.clicks, self.info, self.reader = 0., [], {}, Reader()
        if hands:
            self.window, self.driver = hands.window, hands.driver
        else:
            self.window = NS(hwnd=7, visible_monitors=[])
            self.driver = NS(point=None, size=(1920, 1080), target=7, hwnd_window=self.window, is_background=background,
                             check=lambda: None, click_client=self.click, busy=False)
            self.window.visible_monitors += [object(), self.driver]     # 框架自己的键鼠也登记在这里
        self.task = self.make()

    @property
    def points(self):
        """点过的地方，按先后。"""
        if self.hands:
            return [point for what, point in self.hands.log if what == 'click']
        return [point for _, point in self.clicks]

    @property
    def open(self):
        return self.shut is None or self.points.count(CANCEL) < self.shut

    def capture(self):
        self.now += .1
        self.task.executor._last_frame_time += 1
        self.reader.words = self.script.pop(0) if self.script else WORDS if self.open else WORLD
        return picture(self.reader.words)

    def click(self, action, point, guard):
        """照真实输入的顺序：先核对，光标落稳后再核对一次，都过了才按下。"""
        self.driver.point = None
        guard()
        self.driver.point = point
        guard()
        self.clicks.append((round(self.now, 1), point))

    def make(self):
        """真的 BaseSPTask，只替换框架的 BaseTask。"""
        game = self

        class Base:
            executor = NS(method=NS(hwnd_window=game.window), feature_set=None, _last_frame_time=0, paused=False,
                          check_enabled=lambda check_pause: None)
            ocr = staticmethod(game.reader.ocr)
            next_frame = lambda self: game.capture()
            info_set = lambda self, key, value: game.info.update({key: value})
            sleep = lambda self, seconds: None
        with patch.dict('sys.modules', ok=NS(BaseTask=Base)) as modules:
            modules.pop('src.tasks.BaseSPTask', None)
            return importlib.import_module('src.tasks.BaseSPTask').BaseSPTask()

    def clock(self):
        return patch.object(mode_prompt, 'monotonic', lambda: self.now) if mode_prompt else nullcontext()

    def play(self, pictures):
        """任务连着取这么多张画面，返回它有没有看到弹窗。"""
        with self.clock():
            return any([(self.task.next_frame()[CONFIRM[1], 1200] == GOLD).all() for _ in range(pictures)])


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class AnswerTests(unittest.TestCase):
    def test_every_task_gets_its_picture_after_the_box_is_cancelled(self):
        game = Game()
        self.assertFalse(game.play(5))
        self.assertEqual(game.points, [CANCEL])
        self.assertIn('简化模式', game.info['模式切换弹窗'])
        self.assertIsNone(game.driver.point)

    def test_one_picture_or_a_change_before_the_press_gets_no_click(self):
        other = ('提示', 519, 326), ('是否返回登录界面？', 960, 526), *BUTTONS
        moving = (*WORDS[:2], ('取消', 788, 710), BUTTONS[1])
        for name, script in (('只闪过一张', (WORDS, WORLD)), ('还在滑进来', (moving, WORDS)), ('按下前关了', (WORDS, WORDS, WORLD)),
                             ('按下前换成别的弹窗', (WORDS, WORDS, other))):
            with self.subTest(name):
                game = Game(*script, shut=0)
                game.play(5)
                self.assertEqual(game.clicks, [])
                self.assertEqual(game.script, [])

    def test_a_swallowed_click_is_repeated_later_and_never_without_end(self):
        game = Game(shut=2)
        self.assertFalse(game.play(1))
        (first, _), (second, _) = game.clicks
        self.assertGreaterEqual(second-first, 1.5)
        game = Game(shut=None)
        with self.assertRaisesRegex(RuntimeError, '点了 3 次「取消」还在') as caught:
            game.play(5)
        self.assertEqual(game.points, [CANCEL]*3)
        cause = known_cause(str(caught.exception))
        self.assertEqual(cause.kind, Kind.TIMEOUT)
        self.assertIn('不要点「确认」', cause.action)

    def test_a_busy_driver_is_left_alone(self):
        """任务正按着键或点到一半：画面照常交给它，空出来以后再点。登记了不止一个驱动时，有一个忙就不点。"""
        for name in ('正在用的', '另一个'):
            with self.subTest(name):
                game = Game()
                driver = game.driver if name == '正在用的' else NS(click_client=None)
                if driver is not game.driver:
                    game.window.visible_monitors.append(driver)
                driver.busy = True
                self.assertTrue(game.play(5))
                self.assertEqual(game.clicks, [])
                driver.busy = False
                self.assertFalse(game.play(5))
                self.assertEqual(game.points, [CANCEL])

    def test_no_click_without_a_foreground_driver(self):
        """只读画面的时候没有键鼠；后台模式不动真实光标，也不点。"""
        reading, background = Game(), Game(background=True)
        reading.window.visible_monitors.remove(reading.driver)
        for game in (reading, background):
            self.assertTrue(game.play(5))
            self.assertEqual(game.clicks, [])

    def test_every_task_that_sends_input_takes_its_pictures_here(self):
        """新任务不从 BaseSPTask 来的话，它运行时就没人管这个弹窗。"""
        bases, sends = {}, set()
        for path in (Path(__file__).resolve().parents[1]/'src/tasks').glob('*.py'):
            source = path.read_text(encoding='utf8')
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.ClassDef):
                    bases[node.name] = [ast.unparse(base).split('.')[-1] for base in node.bases]
                    if any(name in ast.get_source_segment(source, node) for name in ('foreground_input', 'estate_input')):
                        sends.add(node.name)

        def family(name):
            return {name}.union(*(family(base) for base in bases.get(name, ())))
        tasks = {name for name in set(bases).difference(*bases.values()) if family(name) & sends}
        self.assertGreater(len(tasks), 10)
        self.assertEqual([name for name in tasks if 'BaseSPTask' not in family(name)], [])

    def test_the_mode_check_at_the_start_goes_on(self):
        """以前：认不出这一页，6 秒后报「未确认简化模式或返回页面」。"""
        game = Game()
        with game.clock(), patch.object(battle_mode, 'monotonic', lambda: game.now), \
                patch.object(battle_mode, 'classify', lambda *_, **__: None if game.open else ('in_combat', None)):
            result = battle_mode.ensure_simple(game.task, game.driver, NS(assert_valid=lambda: None),
                                               NS(assert_clear=lambda: None), combat=True)
        self.assertEqual(result, '战斗中已显示简化模式')


class Host:
    """真的 LiveInput。Windows 换成假桌面，down 是正按着的键，按键、光标和点击都记在 log 里。"""

    def __init__(self):
        desktop, cursor = FakeDesktop((1920, 1080)), [0, 0]
        live, self.log, self.down = load_live(desktop), [], set()
        live.time = NS(sleep=lambda seconds: None, monotonic=monotonic)
        live.win32api.GetAsyncKeyState = lambda key: 0x8000 if key in self.down else 0
        live.win32gui.GetCursorPos = lambda: tuple(cursor)

        def move(x, y):
            self.log.append(('move', (x, y)))
            cursor[:] = desktop.to_screen(HWND, (x, y))

        def controller(key):
            def press(code):
                self.log.append(('down', code))
                self.down.add(ord(code.upper()))

            def release(code):
                self.log.append(('up', code))
                self.down.discard(ord(code.upper()))
            return NS(press=press, release=release), key
        self.window, self.driver = NS(hwnd=HWND, visible_monitors=[]), object.__new__(live.LiveInput)
        vars(self.driver).update(
            target=HWND, size=(1920, 1080), point=None, hwnd_window=self.window, check=lambda: None, move=move,
            capture=NS(get_abs_cords=lambda x, y: desktop.to_screen(HWND, (x, y))), _key_controller=controller,
            click=lambda **_: self.log.append(('click', self.driver.point)))
        self.window.visible_monitors.append(self.driver)


class Child:
    """真的子会话驱动，对面是替身 agent。"""
    SENT = {'key_down': 'down', 'key_up': 'up', 'move': 'move', 'click': 'click'}

    def __init__(self):
        self.client, self.window = FakeAgentClient(), NS(hwnd=0, visible_monitors=[], is_child_session=True)
        capture = NS(client=self.client, hwnd_window=self.window, capture_hwnd=0)
        self.driver = rt.ChildSessionAdapter(capture, self.window, self.client).foreground_input()

    @property
    def log(self):
        return [(self.SENT[cmd], sent['key'] if cmd.startswith('key') else (sent['x'], sent['y']))
                for cmd, sent in self.client.calls if cmd in self.SENT]


HANDS = (Host, Child) if importlib.util.find_spec('ok') else (Host,)
ANSWER = [('move', CANCEL), ('click', CANCEL)]


@unittest.skipIf(np is None, '需要 NumPy 与 OpenCV')
class BusyTests(unittest.TestCase):
    """弹窗在任务操作到一半时出来，主机和子会话的真驱动都要先把手上的事做完。"""

    def setUp(self):
        self.enterContext(patch.object(rt, '_f10_pressed', return_value=False))

    def test_a_box_during_a_walk_waits_until_the_key_is_up(self):
        """按着 W 走路时每张画面都由走路的判断看。弹窗先原样交给它，松开以后才点「取消」。"""
        for hands in HANDS:
            with self.subTest(hands.__name__):
                game, seen = Game(WORLD, WORLD, hands=hands()), []

                def release():
                    seen.append(game.play(1))
                    return seen[-1]
                game.driver.activity_keys(('w',), 1., lambda: None, release_when=release)
                self.assertEqual((seen, game.hands.log), ([False, False, True], [('down', 'w'), ('up', 'w')]))
                self.assertFalse(game.play(1))
                self.assertEqual(game.hands.log[2:], ANSWER)

    def test_the_walk_lets_go_by_itself_and_goes_on_afterwards(self):
        """真的走路判断：弹窗盖住标记，第一张就松开 W；弹窗点掉后接着走到。"""
        for hands in HANDS:
            with self.subTest(hands.__name__):
                game, boxes = Game(WORLD, WORLD, WORLD, hands=hands()), []

                def see():
                    boxes.append(game.play(1))
                    return marker_walk.Sight(game.now, len(boxes), None if boxes[-1] else 0., None if boxes[-1] else 60)
                end = marker_walk.walk_to(game.driver, see, lambda: None, arrived=lambda sight: sight.frame > 8, jump=self.fail)
                self.assertEqual((end.action, sum(boxes)), (marker_walk.ARRIVED, 1))
                self.assertEqual(game.hands.log, [('down', 'w'), ('up', 'w'), *ANSWER, ('down', 'w'), ('up', 'w')])

    def test_a_box_under_a_waiting_click_is_not_answered_in_between(self):
        """光标停在别的按钮上、按下前再看一眼时弹出来：那一下照它自己的核对作罢，不插进另一次点击。"""
        class Changed(Exception):
            pass
        for hands in HANDS:
            with self.subTest(hands.__name__):
                game = Game(hands=hands())

                def guard():
                    if game.driver.point is not None and game.play(1):
                        raise Changed
                with self.assertRaises(Changed):
                    game.driver.click_client('vine_claim', (163, 946), guard)
                self.assertEqual(game.hands.log, [('move', (163, 946))])
                self.assertFalse(game.play(1))
                self.assertEqual(game.hands.log[1:], ANSWER)

    def test_anything_held_makes_the_driver_busy(self):
        host = Host()
        for key in (1, 2, 4, 16, 17, 18, 32, *map(ord, 'WASDQEF1')):
            host.down = {key}
            self.assertTrue(host.driver.busy, key)
        host.down = {0xF3}      # 日文键盘的「半角/全角」松开后仍显示按着
        self.assertFalse(host.driver.busy)
        if Child in HANDS:
            driver = Child().driver
            for key in ('w', 'shift', 'left'):
                device, code = driver._key_controller(key)
                device.press(code)
                self.assertTrue(driver.busy, key)
                device.release(code)
                self.assertFalse(driver.busy, key)

    def test_a_new_input_cannot_forget_the_mark(self):
        """两个驱动里凡是收 guard 的输入，中途都会回头看画面：自己标上 one_action，或者整个交给标了的那一个。"""
        for path, driver in (('src/estate_live.py', 'LiveInput'), ('src/child_session_runtime.py', 'ChildInputBase')):
            source = ast.parse((Path(__file__).resolve().parents[1]/path).read_text(encoding='utf8'))
            body = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == driver).body
            methods = [node for node in body if isinstance(node, ast.FunctionDef)]
            marked = {node.name for node in methods if any(getattr(mark, 'id', '') == 'one_action' for mark in node.decorator_list)}
            for node in methods:
                if node.name.startswith('_') or node.name in marked or 'guard' not in [arg.arg for arg in node.args.args]:
                    continue
                calls = [call.func for call in ast.walk(node) if isinstance(call, ast.Call)]
                called = {getattr(func, 'attr', getattr(func, 'id', '')) for func in calls}
                self.assertTrue(called & marked and 'guard' not in called, f'{driver}.{node.name}')


if __name__ == '__main__':
    unittest.main()
