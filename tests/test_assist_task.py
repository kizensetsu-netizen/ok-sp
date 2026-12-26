import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

try:
    import numpy as np
    import win32api  # noqa: F401
    from src.tasks import AssistTask as module
except ImportError as error:
    raise unittest.SkipTest(f'需要 Windows 和 OK 运行库：{error}')
from src.daily_flow import player_input
from src.daily_flow.window_retry import blocked


class Probe(module.Assist):
    def __init__(self, error=None):
        self.engaged, self.error, self.info = 0, error, {}
        monitors = []
        native = SimpleNamespace(hwnd_window=SimpleNamespace(visible_monitors=monitors))
        self._executor = SimpleNamespace(interaction=SimpleNamespace(on_run=lambda: None, foreground_input=lambda: native), pause=MagicMock())

    executor = property(lambda self: self._executor)
    on_foreground = picture = seen = lambda self, *_: True
    info_set = lambda self, key, value: self.info.update({key: value})

    def engage(self, native, lease):
        self.engaged += 1
        if self.error:
            raise self.error
        return '完'


class AssistTests(unittest.TestCase):
    def run_twice(self, task, idle=5, f10=(False, False, False)):
        with patch.object(module, 'player_idle', return_value=idle), patch.object(module, 'f10_down', side_effect=f10):
            return task.run(), task.run()

    def test_takes_over_only_after_two_sightings_and_a_quiet_player(self):
        task = Probe()
        self.assertEqual(self.run_twice(task), (False, True))
        task = Probe()
        self.run_twice(task, idle=.2)
        self.assertEqual(task.engaged, 0)

    def test_waits_while_a_start_is_resizing_the_window(self):
        """启动正在调整窗口时先让开，不当成故障关掉开关；调整完照常接手。"""
        from src.daily_flow.actions import acquire_window_lease
        task = Probe()
        with acquire_window_lease():
            self.assertEqual(self.run_twice(task), (False, True))
        self.assertEqual(task.engaged, 0)
        self.assertIn('先让开', task.info['状态'])
        self.run_twice(task)
        self.assertEqual(task.engaged, 1)

    def test_player_input_or_covered_window_only_steps_aside(self):
        for error in (blocked('所选窗口不在前台，已停止输入。'), RuntimeError('检测到手动技能按键，停止战斗任务'),
                      RuntimeError('限时战斗任务达到总超时')):
            task = Probe(error)
            self.run_twice(task)
            self.assertIn('先让开', task.info['状态'])
            task.executor.pause.assert_not_called()

    def test_held_notice_follows_the_keys_not_the_wait_duration(self):
        task = Probe(RuntimeError('检测到按键或鼠标按下（Shift），停止输入。'))
        with patch.object(task, 'info_set', wraps=task.info_set) as show:
            self.run_twice(task)
            for keys in ('Shift', 'Shift、Ctrl'):
                task.error = RuntimeError(f'检测到按键或鼠标持续按下（{keys}），停止输入。')
                self.run_twice(task)
            self.assertEqual(show.call_count, 2)
            self.assertIn('Shift、Ctrl', task.info['状态'])
            task.error = None
            self.run_twice(task)
            task.error = RuntimeError('检测到按键或鼠标持续按下（Shift、Ctrl），停止输入。')
            self.run_twice(task)
            self.assertEqual(show.call_count, 4)

    def test_held_notice_once_until_release_and_fight_resumes(self):
        from src import estate_live as live
        down, notices, attacks = {16}, [], []

        class Fight(Probe, module.CombatAssist):
            config = {}
            engage = module.CombatAssist.engage

            def info_set(self, key, value):
                super().info_set(key, value)
                if value.startswith('先让开'):
                    notices.append(value)

        def driver():
            native = live.LiveInput.__new__(live.LiveInput)
            native.check = native.on_destroy = lambda: None
            native.identity = 101
            return native

        def fight(task, native, *args, **kwargs):
            native._wait_keys_clear(retries=0)
            attacks.append(1)
            if len(attacks) == 1:  # 同一场里松开后再按住
                down.add(16)
                native._wait_keys_clear(retries=0)
            return '战斗画面消失'

        task = Fight()
        task.executor.interaction.foreground_input = driver
        with (patch.object(module, 'PlayerInput'), patch.object(module, 'ActionJournal', autospec=True),
              patch.object(module.mode_prompt, 'cancel_button', return_value=None),
              patch.object(module.combat, 'run_combat', fight),
              patch.object(live.win32api, 'GetAsyncKeyState', side_effect=lambda k: 0x8000 if k in down else 0)):
            for _ in range(3):
                self.assertEqual(self.run_twice(task), (False, True))
            self.assertEqual((len(notices), attacks), (1, []))
            self.assertIn('持续按下（Shift）', notices[0])
            self.assertIn('松开', notices[0])
            self.assertIn('自动继续', notices[0])
            self.assertEqual(task.info['状态'], notices[0])
            down.clear()
            self.run_twice(task, idle=.2)
            self.assertEqual(attacks, [])
            self.run_twice(task)
            self.assertEqual((len(notices), attacks), (2, [1]))
            down.clear()
            self.run_twice(task)
            self.assertEqual(attacks, [1, 1])
            self.assertEqual(task.info['状态'], '战斗结束，继续等下一场')
            task.executor.pause.assert_not_called()

    def test_wrong_window_size_is_corrected_instead_of_ignored(self):
        for size, wrong in (((1920, 1200), True), ((1024, 768), True), ((1920, 1080), False), ((2560, 1440), False)):
            with self.subTest(size=size):
                fix = MagicMock()
                task = SimpleNamespace(frame=np.zeros((*size[::-1], 3), np.uint8), _bound=True,
                                       executor=SimpleNamespace(feature_set=MagicMock()))
                with patch.dict(sys.modules, {'src.windows': SimpleNamespace(fix_live_size=fix)}):
                    picture = module.Assist.picture(task)
                self.assertEqual((picture is None, fix.called, task._bound), (wrong, wrong, not wrong))

    def test_f10_pauses_and_other_errors_are_reported(self):
        task = Probe(RuntimeError('按下 F10，停止本次前台操作'))
        self.run_twice(task, f10=(False, False, True))
        task.executor.pause.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, '普攻释放失败'):
            self.run_twice(Probe(RuntimeError('普攻释放失败，停止战斗任务')))

    def test_failed_story_click_waits_for_the_mouse_instead_of_switching_off(self):
        class Story(Probe, module.StoryAssist):
            _stuck_tick = None
            log_info = lambda self, text: None
            run = lambda self: module.StoryAssist.run(self)
        with patch.object(module, 'last_input_tick', return_value=100) as tick, \
                patch.object(module, 'player_idle', return_value=5), patch.object(module, 'f10_down', return_value=False):
            task = Story(RuntimeError('点击目标被遮挡，停止点击。'))
            for _ in range(6):
                task.run()
            self.assertEqual((task.engaged, task.info['状态']), (1, module.NUDGE))  # 没动鼠标就不再空点
            tick.return_value, task.error = 200, None
            for _ in range(2):
                task.run()
            self.assertEqual((task.engaged, task.info['状态']), (2, '完'))
            with self.assertRaisesRegex(RuntimeError, '释放'):
                task.error = RuntimeError('按键释放失败')
                for _ in range(2):
                    task.run()

    def test_qte_is_taken_on_first_sight(self):
        class Story(Probe, module.StoryAssist):
            _skips = _control_since = _stuck_tick = None
            seen = module.StoryAssist.seen
        task = Story()
        with patch.object(module.story, 'skip_button', return_value=(0., None)), \
                patch.object(module.qte, 'find', return_value=(600, 720)):
            self.assertTrue(task.seen(None))
        self.assertEqual(task._hits, 1)  # run 再加一次就够两次

    def test_unfinished_qte_is_left_alone_until_the_disc_is_gone(self):
        """真的跑 qte.play：放弃后外层再来多少轮都不接手，圆盘确认消失后才认下一个。"""
        qte, now, shown, pressed = module.qte, [0.], [True], []

        class Story(Probe, module.StoryAssist):
            _skips = _control_since = _stuck_tick = None
            seen, run = module.StoryAssist.seen, module.StoryAssist.run

            def engage(self, native, lease):
                self.engaged += 1
                def keys(names, seconds, guard, release_when=None):
                    pressed.append(names)
                    now[0] += seconds
                    if release_when:  # 按住时照常看画面
                        release_when()
                return qte.play(self, SimpleNamespace(activity_keys=keys), lambda: None, lambda: None, (600, 720))
        task = Story()
        self.addCleanup(setattr, qte, '_left', None)
        with patch.object(qte, 'monotonic', lambda: now[0]), patch.object(qte, 'yellow', return_value=False), \
                patch.object(qte, 'find', side_effect=lambda _: (600, 720) if shown[0] else None), \
                patch.object(module.story, 'skip_button', return_value=(0., None)), \
                patch.object(module, 'player_idle', return_value=5), patch.object(module, 'f10_down', return_value=False):
            def rounds(count):
                for _ in range(count):
                    task.run()
                    now[0] += .15
            rounds(1)
            self.assertEqual((task.engaged, task.info['状态']), (1, qte.GIVE_UP))
            count = len(pressed)
            rounds(20)
            self.assertEqual((task.engaged, len(pressed)), (1, count))
            shown[0] = False
            rounds(1)  # 只是被火光盖住一下
            shown[0] = True
            rounds(3)
            self.assertEqual(task.engaged, 1)
            shown[0] = False
            rounds(5)
            shown[0] = True
            rounds(1)
            self.assertEqual(task.engaged, 2)

    def test_story_ends_only_after_control_is_back(self):
        class Story(Probe, module.StoryAssist):
            _skips = _control_since = _stuck_tick = None
            seen, engage = module.StoryAssist.seen, module.StoryAssist.engage
            run_loop = lambda self, *_, **__: 1
        task, now = Story(), [0.]
        with patch.object(module, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(module.story, 'skip_button') as button, patch.object(module.story, 'in_control') as control, \
                patch.object(module.qte, 'find', new=lambda _: None):
            def watch(shown, able, seconds):
                button.return_value, control.return_value = (1. if shown else 0., None), able
                for _ in range(int(seconds*5)):
                    task.seen(None)
                    now[0] += .2
            for _ in range(2):  # 两小段剧情，中间黑屏或无按钮过场很久
                task.engage(None, None)
                watch(False, False, 80)
                watch(False, True, 1)  # 只闪了一下可操作的画面
                watch(True, False, 1)
                self.assertNotIn('状态', task.info)
            watch(False, True, 3)
            self.assertEqual(task.info.pop('状态'), '剧情结束，跳过 2 次')
            watch(False, True, 10)
            self.assertNotIn('状态', task.info)  # 只说一次

    def test_resident_fight_closes_the_mode_question_and_goes_on_waiting(self):
        """打完后弹出「模式切换」：没有战斗画面也要接手，点掉「取消」就接着等，不当成开打。"""
        shown, asked, fights = [True], [], []

        class Fight(Probe, module.CombatAssist):
            config, picture = {}, lambda self: 'box' if shown[0] else 'world'
            seen, engage = module.CombatAssist.seen, module.CombatAssist.engage

            def next_frame(self):   # 真的点击见 test_mode_prompt
                asked.append(1)
                shown[0] = False
        with patch.object(module.mode_prompt, 'cancel_button', lambda frame, _: (788, 726) if frame == 'box' else None), \
                patch.object(module.combat, 'frame_hit'), patch.object(module.combat, 'Player') as player, \
                patch.object(module.combat, 'run_combat', lambda *_, **__: fights.append(1) or ''):
            player.return_value.step.return_value = {'page': 'unknown'}
            task = Fight()
            task.executor.feature_set = None
            self.assertEqual((self.run_twice(task), asked), ((False, True), [1]))
            self.assertEqual(self.run_twice(task), (False, False))
            shown[0], task.config = True, {module.BG_INPUT: True}     # 后台出招时不动真实光标，也就点不了
            task.can_run_window = lambda: True
            self.assertEqual(self.run_twice(task), (False, False))
        self.assertEqual((asked, fights), ([1], []))

    def test_f10_while_waiting_pauses_for_good(self):
        task = Probe()
        self.assertEqual(self.run_twice(task, f10=(True, True)), (False, False))
        task.executor.pause.assert_called()  # 暂停后 OK 不再调用触发器，松开 F10 也不会接手
        self.assertEqual(task.engaged, 0)


class AutoPlayTests(unittest.TestCase):
    def clicks(self, sights, mode=None, touch_at=None):
        """sights：每帧 (右上角剧情按钮在不在, 圆形按钮状态)。返回点了哪些目标。touch_at：玩家从这时起在操作。"""
        import numpy as np
        from src.tasks import StoryTask as story_task
        class Over(Exception):
            pass
        now, current, clicked = [0.], [None], []
        frames = iter(sights)
        def next_frame():
            now[0] += .1
            current[0] = next(frames, None)
            if current[0] is None:
                raise Over
            return np.zeros((1080, 1920, 3), np.uint8)
        task = SimpleNamespace(config={story_task.MODE: mode or story_task.AUTO}, executor=None, next_frame=next_frame,
                               info_set=lambda *a: None, sleep=lambda s: None, notification=lambda *a, **k: None)
        native = SimpleNamespace(size=(1920, 1080), check=lambda: None,
                                 click_client=lambda name, point, guard: clicked.append(name))
        with patch.object(story_task, 'monotonic', lambda: now[0]), \
                patch.object(story_task, 'check_task_runtime'), patch.object(story_task, 'FrameGate') as gate, \
                patch.object(story_task.story, 'skip_button', lambda f: (1. if current[0][0] else 0., (1840, 78))), \
                patch.object(story_task.story, 'auto_button', lambda f: (current[0][1], (1735, 78))), \
                patch.object(story_task.story, 'option_key', lambda f: (0., None)):
            if hasattr(story_task, 'qte'):
                gate_find = patch.object(story_task.qte, 'find', lambda f: None)
                gate_find.start()
                self.addCleanup(gate_find.stop)
            gate.return_value.accept = lambda frame, *a, **k: frame
            try:
                story_task.StoryTask.run_loop(task, native, SimpleNamespace(assert_valid=lambda: None), lost_after=2.,
                                               player_acting=lambda: touch_at is not None and now[0] >= touch_at)
            except Over:
                pass
            except RuntimeError as error:
                self.assertIsNotNone(touch_at)
                self.assertTrue(any(word in str(error) for word in module.YIELD))
                clicked.append('让开')
        return clicked

    def test_player_input_before_a_story_click_yields_without_clicking(self):
        from src.tasks import StoryTask as story_task
        for mode, name in ((story_task.SKIP, 'story_skip'), (story_task.AUTO, 'story_auto')):
            self.assertIn(name, self.clicks([(True, 'off')]*5, mode))
            # 第一帧已看到按钮，等第二帧确认时玩家动了：不点，直接让开
            self.assertEqual(self.clicks([(True, 'off')]*5, mode, touch_at=.1), ['让开'])

    def test_resident_story_passes_player_input_to_the_loop(self):
        seen = []

        class Story(Probe, module.StoryAssist):
            _skips = _control_since = _stuck_tick = None
            engage = module.StoryAssist.engage

            def run_loop(self, native, lease, lost_after=None, player_acting=None):
                seen.append(player_acting())
                watch.touched = True
                seen.append(player_acting())
                return 0
        watch = SimpleNamespace(touched=False)
        with patch.object(module, 'PlayerInput') as listener:
            listener.return_value.__enter__.return_value = watch
            Story().engage(None, None)
        self.assertEqual(seen, [False, True])

    def test_auto_play_is_clicked_only_while_the_story_is_on_screen(self):
        self.assertEqual(self.clicks([(True, 'off')]*5), ['story_auto'])
        # 剧情已经离开，2 秒等待期内同一位置出现相似的圆形按钮：不点
        self.assertEqual(self.clicks([(True, 'on')]*5 + [(False, 'off')]*40), [])


class PlayerInputTests(unittest.TestCase):
    def item(self, kind, device=1, **data):
        item = player_input._Input()
        item.header.type, item.header.device = kind, device
        part = item.data.mouse if kind == 0 else item.data.keyboard
        for name, value in data.items():
            setattr(part, name, value)
        return item

    def acting(self, *items, until=None):
        """items：(时刻, 输入)。返回最后（或 until 时刻）算不算玩家要接管。"""
        watch = player_input.PlayerInput()
        for at, item in items:
            watch.feed(item, 100+at)
        self.watch = watch
        return watch.acting(100+(items[-1][0] if until is None else until))

    def tap(self, at, key=0x57, **more):
        return (at, self.item(1, key=key, **more)), (at+.08, self.item(1, key=key, flags=1, **more))

    def test_one_or_two_accidental_touches_do_not_take_over(self):
        self.assertFalse(self.acting(*self.tap(0), until=5))
        self.assertFalse(self.acting(*self.tap(0), *self.tap(.3, key=0x51), until=5))
        self.assertFalse(self.acting(*self.tap(0), *self.tap(2), *self.tap(4), until=9))
        self.assertFalse(self.acting((0, self.item(0, buttons=1)), (.1, self.item(0, buttons=2)), until=5))
        self.assertFalse(self.acting(*[(i*.01, self.item(0, x=60)) for i in range(10)], until=5))  # 碰到鼠标，一下就停
        self.assertFalse(self.acting(*[(i*.2, self.item(0, x=60)) for i in range(20)], until=9))  # 断断续续地抖

    def test_holding_repeating_or_turning_takes_over(self):
        self.assertFalse(self.acting((0, self.item(1, key=0x57)), until=.3))
        self.assertTrue(self.acting((0, self.item(1, key=0x57)), until=.4))
        self.assertTrue(self.acting((0, self.item(0, buttons=4)), until=.4))
        self.assertTrue(self.acting(*self.tap(0), *self.tap(.3), *self.tap(.6)))
        self.assertTrue(self.acting(*[(i*.01, self.item(0, x=-10)) for i in range(40)]))

    def test_touched_follows_a_key_that_is_still_held(self):
        watch = player_input.PlayerInput()
        with patch.object(player_input.time, 'monotonic', side_effect=[100.3, 100.4]):
            watch.feed(self.item(1, key=0x57), 100)
            self.assertEqual((watch.touched, watch.touched), (False, True))

    def test_key_repeat_is_one_press(self):
        self.assertFalse(self.acting(*[(i*.03, self.item(1, key=0x57)) for i in range(8)], until=.3))

    def test_simulated_input_and_hotkeys_do_not_count(self):
        self.assertFalse(self.acting((0, self.item(1, device=None, key=0x57)),
                                     *[(i*.01, self.item(0, device=None, buttons=1, x=90)) for i in range(40)], until=5))
        self.assertFalse(self.acting((0, self.item(1, key=0x79)), until=5))

    def test_left_click_is_reported_once_so_attack_can_be_held_again(self):
        self.acting((0, self.item(0, buttons=1)), (.1, self.item(0, buttons=2)))
        self.assertEqual((self.watch.take_click(), self.watch.take_click()), (True, False))


if __name__ == '__main__':
    unittest.main()
