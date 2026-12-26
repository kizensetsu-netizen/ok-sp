"""常驻战斗跑真实的战斗循环和设置流程，画面、时钟和键鼠用替身。"""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

try:
    import win32api  # noqa: F401
    from src.tasks import AssistTask as assist
except ImportError as error:
    raise unittest.SkipTest(f'需要 Windows 和 OK 运行库：{error}')

from src.daily_flow import battle_mode, player_input
from src.daily_flow.actions import default_lease_manager
from tests.test_axis_task import make
from tests.test_combat_entries import combat_clock

combat = assist.combat
OPENED = '已在设置里打开简化模式，下一场生效'
FAILED = '没能自己打开简化模式，请到战斗设置里打开'
OBSTRUCTIONS = ('story', 'choice', 'map', 'travel', 'dialog', 'qte')
OVER_WORLD = (*OBSTRUCTIONS, 'swords', 'clock', 'cinematic')


class SimpleModeTests(unittest.TestCase):
    def setUp(self):
        self.now, self.idle, self.page = 100., 5., 'world'
        self.hover = 0
        self.f10, self.front, self.simple = False, True, False
        self.actions, self.notes, self.modes = [], [], []
        self.on_read = self.on_click = self.on_esc = lambda: None
        task = self.task = make(assist.CombatAssist)
        task.config[combat.ATTACK] = False
        task._enabled = True
        task.on_foreground = lambda: self.front
        task.picture = lambda: self.frame(self.page)
        task.in_world = lambda frame: frame.page == 'world' or frame.page in OVER_WORLD
        task.sleep = self.advance
        task.info_set = lambda key, value: self.notes.append(value)
        notice = task.on_combat_mode

        def record(simple, timed):
            self.modes.append((simple, timed))
            notice(simple, timed)
        task.on_combat_mode = record

        window = NS(hwnd=7)
        self.native = NS(identity=1, hwnd_window=window, busy=False, is_background=False, size=(1920, 1080), target=7,
                         on_destroy=lambda: None, check=self.check, send_reward_esc=self.esc,
                         send_reward_point=self.click)
        executor = task.executor
        executor.current_task, executor.onetime_tasks = task, []
        executor.paused = executor.exit_after_task = False
        executor.exit_event = executor._last_frame_time = None
        executor.method.hwnd_window = window
        executor.next_frame = self.read
        executor.interaction.foreground_input.return_value = self.native
        executor.interaction.background_input.return_value = self.native
        self.enterContext(combat_clock(lambda: self.now, self.advance))
        for module, name, value in (
                (assist, 'monotonic', lambda: self.now), (battle_mode, 'monotonic', lambda: self.now),
                (assist, 'player_idle', lambda: self.idle), (assist, 'f10_down', lambda: self.f10),
                (assist.mode_prompt, 'cancel_button', lambda *_: None),
                (assist.mode_prompt, 'dialog_buttons', lambda f: f.page == 'dialog'),
                (assist.story, 'skip_button', lambda f: (float(f.page == 'story'), None)),
                (assist.story, 'option_key', lambda f: (float(f.page == 'choice'), None)),
                (assist.map_travel, 'panel_open', lambda f: f.page == 'map'),
                (assist.map_travel, 'confirm_button', lambda f: f.page == 'travel'),
                (assist.qte, 'find', lambda f: f.page == 'qte'), (assist.qte, 'unfinished', lambda _: False),
                (assist.fight_icon, 'visible', lambda f: f.page == 'swords'),
                (assist.fight_icon, 'simple_mode', lambda f: f.simple),
                (combat, 'frame_hit', lambda *_: None), (combat, 'prompt_regions', lambda *_: {}),
                (combat.Player, 'step', self.step),
                (battle_mode, 'classify', self.classify),
                (player_input.PlayerInput, '__enter__', self.listen),
                (player_input.PlayerInput, '__exit__', lambda *_: None)):
            self.enterContext(patch.object(module, name, value))
        self.journal = self.enterContext(patch.object(assist, 'ActionJournal', spec=True)).return_value

    def listen(self):
        self.player = player_input.PlayerInput()
        return self.player

    def advance(self, seconds):
        self.now += seconds

    @staticmethod
    def step(player, frame, *args):
        player.clock = frame.page == 'clock'
        return frame.state

    def frame(self, page, simple=False):
        state = dict(page=page if page in ('combat', 'settlement', 'cinematic') else 'unknown', label=page,
                     timed=self.timed, parry=False, dodge=False, skill_ready=False, ultimate_ready=False)
        return NS(shape=(1080, 1920, 3), page=page, state=state, simple=simple)

    def check(self):
        if self.f10:
            raise RuntimeError('按下 F10，停止本次前台操作')
        if not self.front and not self.native.is_background:
            raise assist.WindowTemporarilyBlocked('所选窗口不在前台，已停止输入。')

    def read(self):
        self.on_read()
        return self.frame(self.page)

    def classify(self, *args, **kwargs):
        if self.page in OVER_WORLD:  # 挡住了中间，四角仍能认出大世界
            return 'world', None
        if self.page == 'pick_simple':     # 光标移上去那一行会变亮，右边的空圈认不出
            if self.hover and not kwargs.get('hover'):
                return None
            return self.page, (1630+self.hover, 708)
        if self.page != 'unknown':
            return self.page, None

    def send(self, action, page, guard):
        self.assertTrue(default_lease_manager().held)
        guard()
        self.actions.append(action)
        self.page = page

    def esc(self, guard):
        destination = 'world' if self.page == 'menu' else 'menu'
        self.on_esc()
        self.send('Esc', destination, guard)

    def click(self, action, point, guard):
        next_page = {'menu': 'settings', 'settings': 'simple' if self.simple else 'classic',
                     'classic': 'pick_simple', 'pick_simple': 'simple', 'simple': 'menu'}
        self.assertEqual(action, 'settings_' + self.page)
        page = self.page
        guard()
        self.hover = 1 if page == 'pick_simple' else 0
        self.on_click()
        self.send(page, next_page[page], guard)
        self.hover = 0
        if action == 'settings_pick_simple':
            self.simple = True

    def rounds(self, page, count=2):
        self.page = page
        for _ in range(count):
            self.task.run()

    def fight(self, *, timed=False, simple=False, late=False, manual=False):
        self.timed = timed
        at = self.now
        frames = iter([simple, simple, simple or late])

        def next_frame():
            nonlocal at
            at += 4
            self.now = at
            shown = next(frames, None)
            if shown is None and manual:
                raise RuntimeError('检测到手动操作键盘或鼠标')
            return self.frame('settlement' if shown is None else 'combat', shown)
        self.task.next_frame = next_frame
        before = list(self.actions)
        self.rounds('combat')
        self.assertEqual(self.actions, before)

    def test_classic_then_simple_and_next_fight(self):
        self.fight()
        self.rounds('world')
        self.assertEqual(self.actions, ['Esc', 'menu', 'settings', 'classic', 'pick_simple', 'simple', 'Esc'])
        self.assertTrue(self.simple)
        self.assertEqual(self.page, 'world')
        self.assertGreater(self.journal.assert_clear.call_count, len(self.actions))
        self.fight(simple=True)
        self.rounds('world', 5)
        self.assertEqual(self.modes, [(False, False), (True, False)])
        self.assertEqual(self.actions.count('menu'), 1)
        self.assertEqual(self.notes.count(OPENED), 1)

    def test_already_simple_only_rechecks_after_ten_minutes_in_a_normal_fight(self):
        self.simple = True
        self.fight(timed=True)
        self.rounds('world')
        checked = self.now
        self.assertEqual(self.actions, ['Esc', 'menu', 'settings', 'simple', 'Esc'])
        self.assertNotIn(OPENED, self.notes)
        self.now = checked + 600 - 8  # 第二帧才判定没看到
        self.fight()
        self.rounds('world')
        self.fight(timed=True)
        self.rounds('world')
        self.assertEqual(self.actions.count('menu'), 1)
        self.simple = False
        self.fight()
        self.rounds('world')
        self.assertEqual(self.actions.count('menu'), 2)
        self.assertIn(OPENED, self.notes)

    def test_second_fight_and_late_label_cancel_the_check(self):
        self.fight()
        self.rounds('world', 1)
        self.rounds('combat', 1)
        self.assertEqual(self.modes, [(False, False)])
        self.fight(late=True)
        self.rounds('world', 4)
        self.assertEqual(self.modes, [(False, False), (False, False), (True, False)])
        self.assertEqual(self.actions, [])

    def test_given_back_waits_for_quiet_and_a_clear_world(self):
        self.fight(manual=True)
        self.advance(assist.FIGHT_LOST)
        driver = self.task.executor.interaction.foreground_input
        driver.reset_mock()
        self.idle = assist.QUIET + .99
        self.rounds('world')
        driver.assert_not_called()
        self.idle = assist.QUIET + 1
        for page in ('menu', 'settings', 'unknown'):
            self.rounds(page)
        self.native.busy = True
        self.rounds('world')
        self.assertFalse(self.actions)
        self.native.busy = False
        self.rounds('world')
        self.assertIn(OPENED, self.notes)

    def test_obstruction_over_world_blocks_binding_and_last_frame_before_esc(self):
        self.fight()
        driver = self.task.executor.interaction.foreground_input
        for page in OVER_WORLD:
            with self.subTest(page=page):
                self.advance(assist.FIGHT_LOST)
                driver.reset_mock()
                self.rounds(page)
                driver.assert_not_called()
                self.advance(assist.FIGHT_LOST)
                self.on_esc = lambda: setattr(self, 'page', page)
                self.rounds('world')
                driver.assert_called_once()
                self.assertFalse(self.actions)
        self.on_esc = lambda: None
        self.advance(assist.FIGHT_LOST)
        self.rounds('world')
        self.assertIn(OPENED, self.notes)

    def test_ultimate_after_manual_takeover_is_not_the_end(self):
        self.fight(manual=True)
        self.advance(6)
        self.rounds('world')
        self.assertFalse(self.actions)
        self.rounds('combat', 1)
        self.advance(6)
        self.rounds('world')
        self.assertFalse(self.actions)
        self.advance(assist.FIGHT_LOST - 6)
        self.rounds('world')
        self.assertIn(OPENED, self.notes)

    def test_ordinary_task_running_or_queued_has_priority(self):
        self.fight()
        executor = self.task.executor
        other = NS(enabled=False)
        executor.onetime_tasks = [other]
        executor.current_task = other
        driver = executor.interaction.foreground_input
        driver.reset_mock()
        self.rounds('world')
        driver.assert_not_called()
        executor.current_task, other.enabled = self.task, True
        self.rounds('world')
        driver.assert_not_called()
        other.enabled = False
        self.rounds('world')
        self.assertIn(OPENED, self.notes)

    def test_task_queued_during_click_stops_before_gear(self):
        self.fight()
        self.on_click = lambda: self.task.executor.onetime_tasks.append(NS(enabled=True))
        self.rounds('world')
        self.assertEqual(self.actions, ['Esc'])
        self.assertNotIn(FAILED, self.notes)

    def test_obstruction_after_moving_to_gear(self):
        def behind(*args, **kwargs):
            return ('menu' if self.page in OBSTRUCTIONS else self.page), None
        with patch.object(battle_mode, 'classify', behind):
            for page in OBSTRUCTIONS:
                with self.subTest(page=page):
                    self.fight()
                    self.actions.clear()
                    self.on_click = lambda: setattr(self, 'page', page)
                    self.rounds('world')
                    self.assertEqual(self.actions, ['Esc'])
                    self.assertNotIn(FAILED, self.notes)

    def test_unconfirmed_world_waits_without_disabling_future_checks(self):
        self.fight()
        with patch.object(battle_mode, 'classify', lambda *a, **k: None):
            self.rounds('world')
        self.assertFalse(self.actions)
        self.assertNotIn(FAILED, self.notes)
        self.rounds('world')
        self.assertIn(OPENED, self.notes)

    def test_page_changes_before_esc(self):
        self.fight()
        for page in ('menu', 'story', 'combat'):
            self.on_read = lambda: setattr(self, 'page', page)
            self.rounds('world')
        self.assertFalse(self.actions)
        self.on_read = lambda: None
        self.advance(assist.FIGHT_LOST)
        self.rounds('world')
        self.assertIn(OPENED, self.notes)

    def touch(self, kind, device=1):
        item = player_input._Input()
        item.header.type, item.header.device = kind, device
        if kind:
            item.data.keyboard.key = 0x57
        else:
            item.data.mouse.x = 1
        self.player.feed(item, self.now)

    def test_one_mouse_move_or_key_yields_until_another_fight(self):
        for kind in (0, 1):
            self.fight()
            self.actions.clear()
            self.on_click = lambda: self.touch(kind)
            self.rounds('world')
            self.assertEqual(self.page, 'menu')
            self.rounds('world', 5)
            self.assertEqual(self.actions, ['Esc'])
        self.fight()
        self.on_click = lambda: self.touch(0, device=None)
        self.rounds('world')
        self.assertIn(OPENED, self.notes)
        self.assertNotIn(FAILED, self.notes)

    def test_touch_before_esc_does_not_reopen_when_idle(self):
        self.fight()
        self.on_esc = lambda: self.touch(0)
        self.rounds('world')
        self.on_esc = lambda: None
        self.advance(30)
        self.rounds('world')
        self.assertFalse(self.actions)
        self.assertNotIn(FAILED, self.notes)

    def test_moving_away_from_the_gear_does_not_pull_the_cursor_back(self):
        from tests.test_mode_prompt import Host
        host = Host()
        self.fight()
        def move(x, y):
            host.log.append(('move', (x, y)))
            self.touch(0)  # 鼠标已经移走，光标不在齿轮上
        host.driver.move = move
        self.native.send_reward_point = lambda name, _, guard: host.driver.send_reward_point(name, (1550, 320), guard)
        self.rounds('world')
        self.assertEqual(host.log, [('move', (1550, 320))])
        self.assertEqual(self.actions, ['Esc'])

    def test_unrecognised_settings_fail_once_and_keep_fighting(self):
        self.fight()
        def lose_page():
            if self.page == 'settings':
                self.page = 'unknown'
        self.on_read = lose_page
        self.rounds('world')
        self.on_read = lambda: None
        self.advance(900)
        self.fight()
        self.rounds('world')
        self.assertEqual(self.actions, ['Esc', 'menu'])
        self.assertEqual(self.notes.count(FAILED), 1)
        self.assertEqual(len(self.modes), 2)

    def test_no_gear_template_never_opens_menu(self):
        self.fight()
        with patch.object(battle_mode, 'available', return_value=False):
            self.rounds('world')
        self.fight()
        self.rounds('world')
        self.assertFalse(self.actions)
        self.assertEqual(self.notes.count(FAILED), 1)

    def test_background_fight_waits_for_foreground_to_change_settings(self):
        self.task.config[assist.BG_INPUT] = True
        self.task.can_run_window = lambda: True
        self.native.is_background = True
        self.front = False
        self.fight()
        self.rounds('world')
        self.assertFalse(self.actions)
        self.front = True
        self.native.is_background = False
        self.rounds('world')
        self.task.executor.interaction.background_input.assert_called_once()
        self.task.executor.interaction.foreground_input.assert_called_once_with(no_steal_focus=True)
        self.assertIn(OPENED, self.notes)

    def test_binding_preserves_focus_policy(self):
        from src import child_session_runtime as child, windows
        host = NS(_new_input=lambda driver: driver('capture', refresh=True))
        with patch('src.estate_live.LiveInput') as driver:
            windows.地产前台键鼠.foreground_input(host, no_steal_focus=True)
            driver.assert_called_once_with('capture', refresh=True, no_steal_focus=True)
            windows.地产前台键鼠.foreground_input(host)
            driver.assert_called_with('capture', refresh=True)
        adapter = NS(_new=lambda estate: 'child' if not estate else 'estate')
        self.assertEqual(child.ChildSessionAdapter.foreground_input(adapter, no_steal_focus=True), 'child')
        with self.assertRaisesRegex(RuntimeError, '截图和输入没有连接'):
            child._Disconnected().foreground_input(no_steal_focus=True)

    def test_switch_is_folded_and_only_for_resident_combat(self):
        key = '没开简化模式时自动打开'
        self.assertIs(self.task.default_config[key], True)
        self.assertIn(key, self.task.advanced_keys)
        self.assertEqual(self.task.config_description[key], '打完这场去设置里切，不在战斗中切')
        for cls in (assist.CombatTask, assist.AxisTask):
            self.assertNotIn(key, make(cls).default_config)
        self.task.config[key] = False
        self.fight()
        self.rounds('world')
        self.task.config[key] = True
        self.rounds('world')
        self.assertFalse(self.actions)

    def test_enabling_axis_discards_the_waiting_check(self):
        self.fight()
        axis = make(assist.AxisTask)
        self.task.executor.trigger_tasks = axis.executor.trigger_tasks = [self.task, axis]
        axis.enable()
        self.assertFalse(self.task.enabled)
        self.task.enable()
        self.rounds('world')
        self.assertFalse(self.actions)

    def test_f10_when_opening_stops_without_closing(self):
        self.fight()
        self.on_click = lambda: setattr(self, 'f10', True)
        self.rounds('world')
        self.task.executor.pause.assert_called_once()
        self.assertEqual(self.actions, ['Esc'])
        self.assertNotIn(FAILED, self.notes)

    def test_focus_loss_or_different_window_stops_input(self):
        self.fight()
        self.native.identity = 2
        self.rounds('world')
        self.assertFalse(self.actions)
        self.fight()
        self.on_click = lambda: setattr(self, 'front', False)
        self.rounds('world')
        self.front = True
        self.rounds('world')
        self.assertEqual(self.actions, ['Esc'])
        self.assertNotIn(FAILED, self.notes)
