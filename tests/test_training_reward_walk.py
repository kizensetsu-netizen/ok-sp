"""历练战后从屏边走到 F。全程替身输入，F 只计意图。"""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from src.daily_flow import turn_rate
from src.daily_flow.failure import known_cause
from src.daily_flow.modules import training_run as tr
from src.daily_flow.modules.training_reward_search import SearchBudget
from src.daily_flow.modules.training_reward_walk import walk_reward
from tests.marker_walk_sim import wall
from tests.training_walk_sim import RewardWorld


class RewardWalkTest(unittest.TestCase):
    def reached(self, world):
        self.assertFalse(world.reason, world.calls)
        self.assertFalse(world.down)
        self.assertEqual(world.violations, 0)
        keys = [k for k, _ in world.calls]
        self.assertEqual(keys.count('f'), 1)
        self.assertLessEqual(world.distance(), world.c.tip)
        self.assertNotIn('side', keys)
        return keys

    def test_fifteen_metres_from_both_sides(self):
        for width in (3840, 2560, 1920, 1280):
            for angle in (150, -150, 25, -25):
                with self.subTest(width=width, angle=angle):
                    world = RewardWorld(angle, width).run()
                    keys = self.reached(world)
                    self.assertLessEqual(world.seconds, 15)
                    self.assertLess(world.metres, 16)
                    self.assertEqual(keys.count('转向'), 2 if abs(angle) == 150 else 1)
                    self.assertGreater(max(v for k, v in world.calls if k == 'w'), 1)
                    self.assertLessEqual(keys.count('w'), 3)

    def test_steer_while_holding_w(self):
        world = RewardWorld(0, 3840).run()
        self.assertIn('微调', self.reached(world))
        self.assertTrue(all(abs(v)*world.rate <= 3.01 for k, v in world.calls if k == '微调'))

    def test_walk_around_a_wall(self):
        world = RewardWorld(0, 1920, (wall(-1, 5, 1, 5),)).run()
        self.reached(world)
        self.assertIn('绕行', str(world.notes))

    def test_rate_changes_after_check_or_first_turn(self):
        class Changed(RewardWorld):
            def view_turn(self, units, guard):
                if len(self.calls) == change:
                    self.rate *= 4.2
                super().view_turn(units, guard)

            def measure(self, guard):
                if self.down:
                    raise AssertionError('边走边量了转速')
                return super().measure(guard)

        # -145 度时放大后碰巧对准，直到行进中微调才暴露转速变化。
        for change in (0, 1):
            for angle in ((150, -150, -145) if change == 0 else (150, -150)):
                with self.subTest(change=change, angle=angle):
                    world = Changed(angle, 2560).run()
                    keys = self.reached(world)
                    self.assertAlmostEqual(world.learned, world.rate)
                    self.assertLessEqual(keys.count('转向'), 4)
                    self.assertLessEqual(world.seconds, 15)

    def test_learn_from_actual_camera_after_a_small_turn(self):
        from tests.test_turn_rate import view

        class Changed(RewardWorld):
            def marker(self):
                return tr.replace(super().marker(), picture=view(self.yaw))

            def view_turn(self, units, guard):
                self.rate = 2*turn_rate.START
                super().view_turn(units, guard)

        world = Changed(13, 1920).run()
        self.reached(world)
        self.assertEqual(world.checks, 1)
        self.assertAlmostEqual(world.learned, world.rate, delta=.0003)

    def test_pinned_edge_cannot_keep_turning_or_authorize_w(self):
        world = RewardWorld(150, 3840)
        with patch.object(world, 'marker', lambda: tr.Scene('reward_right_edge', reward_edge=(1646, 432))):
            world.run()
        self.assertTrue(world.reason)
        self.assertEqual([k for k, _ in world.calls], ['转向']*3)

    def test_release_on_first_prompt_or_lost_marker_and_reject_replacement(self):
        for first in ('reward_prompt', 'unknown', 'reward_world'):
            for replacement in (tr.Scene('reward_walk', reward_marker=(960, 320), reward_distance=321),
                                tr.Scene('reward_right_far', reward_marker=(1500, 320), reward_distance=14)):
                world = RewardWorld(0, 1920)
                start = world.marker()
                flashed = []

                def marker():
                    if not world.calls:
                        return start
                    flashed.append(world.down)
                    return tr.Scene(first) if len(flashed) == 1 else replacement

                with self.subTest(first=first, replacement=replacement), patch.object(world, 'marker', marker):
                    world.run()
                    self.assertIn('未重获', world.reason)
                    self.assertEqual([k for k, _ in world.calls], ['w'])
                    self.assertTrue(flashed[0])
                    self.assertFalse(any(flashed[1:]))

    def test_prompt_must_still_be_present_before_f(self):
        world = RewardWorld(0, 1920)
        start = world.marker()
        samples = iter([tr.Scene('reward_prompt')]*2 + [tr.Scene()])
        held = []

        def marker():
            if not world.calls:
                return start
            held.append(world.down)
            return next(samples)

        with patch.object(world, 'marker', marker):
            world.run()
        self.assertEqual(held, [True, False, False])
        self.assertIn('未发送', world.reason)
        self.assertEqual([k for k, _ in world.calls], ['w'])

    def test_late_prompt_cannot_resume_after_timeout(self):
        for delay, reason in ((5, '未重获'), (60, '60 秒')):
            world = RewardWorld(0, 1920)
            start = world.marker()

            def marker():
                if not world.calls:
                    return start
                if not world.down:
                    world.advance(delay)
                return tr.Scene('reward_prompt')

            with self.subTest(delay=delay), patch.object(world, 'marker', marker):
                world.run()
                self.assertIn(reason, world.reason)
                self.assertFalse(world.down)
                self.assertEqual([k for k, _ in world.calls], ['w'])

    def test_moving_away_releases_w(self):
        world = RewardWorld(0, 1920)
        start = world.marker()
        farther = tr.replace(start, reward_distance=start.reward_distance+1)
        with patch.object(world, 'marker', lambda: farther if world.calls else start):
            world.run()
        self.assertIn('距离增大', world.reason)
        self.assertFalse(world.down)
        self.assertEqual([k for k, _ in world.calls], ['w'])

    def test_battle_or_exception_while_walking_releases_w(self):
        for event in ('battle', 'F10'):
            world = RewardWorld(0, 1920)
            start = world.marker()

            def marker():
                if not world.down:
                    return start
                if event == 'F10':
                    raise RuntimeError('F10')
                return tr.Scene('battle')

            with self.subTest(event=event), patch.object(world, 'marker', marker):
                world.run()
                self.assertTrue(world.reason)
                self.assertFalse(world.down)
                self.assertEqual([k for k, _ in world.calls], ['w'])

    def test_soft_label_still_needs_f_and_all_four_characters(self):
        import cv2
        import numpy as np
        from types import SimpleNamespace as NS
        from tests.test_training_reward_glow import template

        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        label = template('training_take')
        key = template('training_reward_f')
        features = NS(feature_exists=lambda name: True, check_size=lambda f: True, feature_dict={
            'sp_auto_training_take': NS(mat=label), 'sp_auto_training_reward_f': NS(mat=key)})
        window = NS(hwnd=1)
        native = NS(check=lambda: None, size=(1920, 1080), target=1, hwnd_window=window)
        executor = NS(feature_set=features, method=NS(hwnd_window=window), check_enabled=lambda **k: None)
        task = NS(executor=executor, config={'总超时（秒）': 100}, check_exit_policy=lambda: None,
                  next_frame=frame.copy)
        session = tr.open_session(task, native, NS(assert_valid=lambda: None), target=tr.EXERCISE, settings=lambda: None)
        # 模拟整块匹配漏掉提示，仍用真实的键帽和文字复核。
        with patch.object(tr, 'unique_hit', lambda *a, **kw: None):
            text = frame[546:585, 1055:1151]
            text[:] = cv2.GaussianBlur(label, (0, 0), .8)
            self.assertNotEqual(session.sample(True).page, 'reward_prompt')
            frame[548:584, 928:961] = key
            self.assertEqual(session.sample(True).page, 'reward_prompt')
            for x in (7, 27, 47, 67):
                text[:] = label
                text[:, x:x+20] = 0
                self.assertNotEqual(session.sample(True).page, 'reward_prompt')
            text[:] = label
            text[:, 7:27] = label[:, 47:67]
            self.assertNotEqual(session.sample(True).page, 'reward_prompt')
            text[:] = label
            frame[586:625, 1055:1151] = label
            self.assertNotEqual(session.sample(True).page, 'reward_prompt')

    def test_quest_metres_never_supply_a_reward(self):
        def hit(name, *args):
            return {'hud_h': (335, 54), 'hud_alt': (1838, 104), 'training_mark': (940, 320),
                    'training_mark_close': (940, 320)}.get(name)

        with patch.object(tr, 'read_region_words', lambda *a: ('321m',)):
            self.assertEqual(tr.recognize(None, None, hit, True).page, 'unknown')


def chest(y, metres):
    return tr.Scene('reward_walk', reward_marker=(960, y), reward_distance=metres)


class Tape:
    """按脚本给画面。时钟只在取帧、等待和按键时往前走，方便卡在 5 秒这道旧门槛上。"""

    def __init__(self, script):
        self.t = 0.
        self.calls = []
        self.script = script
        self.down = False

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def sample(self, reward):
        view = self.script(self)
        self.t += .2
        return view

    def view_turn(self, units, guard):
        guard()
        self.calls.append(('转向', units))
        self.t += .05

    def activity_keys(self, keys, seconds, guard, release_when=None):
        guard()
        self.calls.append((keys[0], seconds))
        if keys != ('w',) or release_when is None:
            self.t += seconds
            return
        self.down = True
        end = self.t + seconds
        try:
            while self.t < end-1e-9 and not release_when():
                self.t += .02
        finally:
            self.down = False


def walk(tape, anchor=(960, 320)):
    task = NS(sleep=tape.sleep, info_set=lambda *a: None)
    native = NS(view_turn=tape.view_turn, activity_keys=tape.activity_keys)
    return walk_reward(task, native, tape.sample, lambda: None, None, SearchBudget(), tape.clock, anchor)


class FarJump:
    """标记一直可见，纵跳 160 像素后停在新位置约 5.4 秒。横跳 160 仍在锚点门限内，所以必须纵跳。"""

    def __init__(self):
        self.phase, self.mark, self.span = 'settle', None, 0.

    def __call__(self, tape):
        if self.phase == 'settle':
            if any(key == 'w' for key, _ in tape.calls):
                self.phase, self.mark = 'jump', tape.t
            else:
                return chest(320, 20)
        if self.phase == 'jump':
            self.span = tape.t-self.mark
            if self.span < 5.4:
                return chest(480, 20)
            self.phase = 'prompt'
        return tr.Scene('reward_prompt')


class LostAfterApproach:
    """距离从 10 降到 6 之后，标记空 6.2 秒，再回到同一点，然后出现领取提示。"""

    def __init__(self):
        self.phase, self.near, self.back = 'far', 0, 0
        self.mark, self.span = None, 0.

    def __call__(self, tape):
        if self.phase == 'far':
            if any(key == 'w' for key, _ in tape.calls):
                self.phase = 'near'
            else:
                return chest(320, 10)
        if self.phase == 'near':
            self.near += 1
            if self.near >= 3:
                self.phase, self.mark = 'gap', tape.t
            return chest(320, 6)
        if self.phase == 'gap':
            self.span = tape.t-self.mark
            if self.span < 6.2:
                return tr.Scene('reward_walk')
            self.phase = 'back'
        if self.phase == 'back':
            self.back += 1
            if self.back >= 2:
                self.phase = 'prompt'
            return chest(320, 6)
        return tr.Scene('reward_prompt')


class MetreJump:
    """同一个像素上，米数在 8 和 14 之间来回跳约 5.4 秒。"""

    def __init__(self):
        self.phase, self.mark, self.span, self.high = 'steady', None, 0., False

    def __call__(self, tape):
        if self.phase == 'steady':
            if any(key == 'w' for key, _ in tape.calls):
                self.phase, self.mark = 'jump', tape.t
            else:
                return chest(320, 8)
        if self.phase == 'jump':
            self.span = tape.t-self.mark
            if self.span < 5.4:
                self.high = not self.high
                return chest(320, 14 if self.high else 8)
            self.phase = 'prompt'
        return tr.Scene('reward_prompt')


class RepeatedMisread:
    """按着走之后，同一个错的米数连着出现几张，然后是领取提示。"""

    def __init__(self, start, wrong, copies):
        self.start, self.wrong, self.copies = start, wrong, copies
        self.phase, self.left, self.bad = 'steady', copies, 0

    def __call__(self, tape):
        if self.phase == 'steady':
            if any(key == 'w' for key, _ in tape.calls):
                self.phase = 'bad'
            else:
                return chest(320, self.start)
        if self.phase == 'bad':
            if self.left:
                self.left -= 1
                self.bad += 1
                return chest(320, self.wrong)
            self.phase = 'prompt'
        return tr.Scene('reward_prompt')


class MisreadWhileClosing:
    """一路走近。中途连着几张把米数读成 28，然后继续变近，直到领取提示。"""

    def __init__(self, copies):
        self.copies = copies
        self.metres, self.good, self.bad = 20, 0, 0
        self.seen_w = False

    def __call__(self, tape):
        if not self.seen_w:
            if any(key == 'w' for key, _ in tape.calls):
                self.seen_w = True
            else:
                return chest(320, self.metres)
        if self.good < 3:
            self.good += 1
            self.metres -= 2
            return chest(320, self.metres)
        if self.bad < self.copies:
            self.bad += 1
            return chest(320, 28)
        self.metres = max(2, self.metres-2)
        if self.metres <= 2:
            return tr.Scene('reward_prompt')
        return chest(320, self.metres)


class MisreadBeforeWalking:
    """刚站定就按给定的米数逐张出现，然后每张近一米，直到领取提示。"""

    def __init__(self, *readings):
        self.left = list(readings)
        self.metres = 20

    def __call__(self, tape):
        if self.left:
            return chest(320, self.left.pop(0))
        if tape.down:
            self.metres -= 1
        if self.metres <= 2:
            return tr.Scene('reward_prompt')
        return chest(320, self.metres)


class SecondMarker:
    """A、B、A、B。两点相距 160 像素，隔一帧就换。"""

    def __init__(self):
        self.n = 0
        self.spots = ((960, 320), (1120, 320))

    def __call__(self, tape):
        spot = self.spots[self.n % 2]
        self.n += 1
        return tr.Scene('reward_walk', reward_marker=spot, reward_distance=10)


class PairedMarkers:
    """两个标记轮流出现，每个连着几张：甲、甲、乙、乙、甲、甲……"""

    def __init__(self, other, run, first):
        self.spots, self.run, self.n = ((960, 320), other), run, first

    def __call__(self, tape):
        spot = self.spots[self.n//self.run % 2]
        self.n += 1
        return tr.Scene('reward_walk', reward_marker=spot, reward_distance=10)


class NoMarker:
    def __call__(self, tape):
        if any(key == 'w' for key, _ in tape.calls):
            return tr.Scene('reward_walk')
        return chest(320, 12)


class ClaimRecoveryTest(unittest.TestCase):
    def keys(self, tape):
        return [key for key, _ in tape.calls]

    def claim(self, tape, view):
        """与领奖前再看一帧相同：仍是领取提示才按 F。走路本身不按。"""
        self.assertNotIn('f', self.keys(tape), tape.calls)
        fresh = tape.sample(True)
        self.assertEqual(view.page, fresh.page)
        self.assertEqual(fresh.page, 'reward_prompt')
        tape.activity_keys(('f',), .06, lambda: None)
        self.assertEqual(self.keys(tape).count('f'), 1)
        self.assertEqual(tape.calls[-1][0], 'f')
        self.assertFalse(tape.down)

    def test_marker_jumps_far_then_claim_continues(self):
        script = FarJump()
        tape = Tape(script)
        view = walk(tape)
        self.assertGreaterEqual(script.span, 5.4)
        self.claim(tape, view)

    def test_marker_lost_after_approach_then_claim_continues(self):
        script = LostAfterApproach()
        tape = Tape(script)
        view = walk(tape)
        self.assertGreaterEqual(script.near, 3)
        self.assertGreaterEqual(script.span, 6.2)
        self.claim(tape, view)

    def test_metre_jumps_then_claim_continues(self):
        script = MetreJump()
        tape = Tape(script)
        view = walk(tape)
        self.assertGreaterEqual(script.span, 5.4)
        self.assertTrue(script.high)
        self.claim(tape, view)

    def test_repeated_wrong_metres_then_claim_continues(self):
        # 错数每张都换的旧测试盖不住「连着两张一样」。这些连着出现时，主线能走到。
        cases = ((8, 14, 2), (12, 17, 2), (20, 24, 2), (20, 28, 2), (20, 28, 3))
        for start, wrong, copies in cases:
            with self.subTest(start=start, wrong=wrong, copies=copies):
                script = RepeatedMisread(start, wrong, copies)
                tape = Tape(script)
                view = walk(tape)
                self.assertEqual(script.bad, copies)
                self.claim(tape, view)

    def test_wrong_metres_while_closing_then_claim_continues(self):
        for copies in (2, 3):
            with self.subTest(copies=copies):
                script = MisreadWhileClosing(copies)
                tape = Tape(script)
                view = walk(tape)
                self.assertEqual(script.bad, copies)
                self.assertLessEqual(script.metres, 2)
                self.claim(tape, view)

    def test_wrong_metres_before_walking_then_claim_continues(self):
        # 第一次按下 W 之前就读错：只错一张、连错两张，读小和读大都要能走到。
        cases = ((20, 14, 20), (14, 20), (20, 14, 14), (20, 20, 14, 14),
                 (20, 26, 20), (26, 20), (20, 26, 26), (20, 20, 26, 26))
        for readings in cases:
            with self.subTest(readings=readings):
                tape = Tape(MisreadBeforeWalking(*readings))
                self.claim(tape, walk(tape))

    def test_one_slightly_larger_metre_does_not_stop(self):
        # 走着时只有一张多出 1～3 米，松键再看，不当成走过了宝箱。
        for wrong in (21, 23):
            with self.subTest(wrong=wrong):
                tape = Tape(RepeatedMisread(20, wrong, 1))
                self.claim(tape, walk(tape))

    def test_growing_metres_still_stop_as_passed(self):
        # 米数一米一米变远才是真走过了宝箱，仍要停下。
        script = MisreadBeforeWalking(10, 10, 10, 11, 12, 13)
        tape = Tape(script)
        with self.assertRaisesRegex(RuntimeError, '疑似越过宝箱'):
            walk(tape)
        self.assertNotIn('f', self.keys(tape), tape.calls)

    def test_second_marker_stops_without_pressing_f(self):
        tape = Tape(SecondMarker())
        with self.assertRaises(RuntimeError) as caught:
            walk(tape)
        text = str(caught.exception)
        self.assertIn('旁边多了一个领奖标记', text)
        self.assertIn('未按交互', text)
        self.assertIn('退出副本会丢掉未领的奖励', text)
        self.assertNotIn('f', self.keys(tape), tape.calls)
        cause = known_cause(text)
        self.assertIn('不能退出', cause.action)
        self.assertNotIn('放弃', cause.action)

    def test_paired_markers_stop_without_moving(self):
        for other in ((1100, 160), (1120, 320), (1100, 320)):
            for run, first in ((2, 0), (2, 1), (3, 0), (3, 2)):
                with self.subTest(other=other, run=run, first=first):
                    tape = Tape(PairedMarkers(other, run, first))
                    with self.assertRaisesRegex(RuntimeError, '旁边多了一个领奖标记，分不清是哪一个'):
                        walk(tape)
                    self.assertEqual(tape.calls, [])

    def test_no_marker_stops_without_leaving(self):
        tape = Tape(NoMarker())
        with self.assertRaises(RuntimeError) as caught:
            walk(tape)
        text = str(caught.exception)
        self.assertIn('完全没有领奖标记', text)
        self.assertIn('退出副本会丢掉未领的奖励，所以不退出', text)
        self.assertNotIn('f', self.keys(tape), tape.calls)
        self.assertNotIn('esc', self.keys(tape))
        cause = known_cause(text)
        self.assertIn('不能退出', cause.action)
        self.assertIn('后面的日常先不开始', cause.action)
        nearby = ('近点横移或前进未确认领奖：近点，末帧=reward_walk，'
                  '原因=连续 5 秒未重获同一领奖标记；未领奖')
        self.assertIn('放弃本场', known_cause(nearby).action)
