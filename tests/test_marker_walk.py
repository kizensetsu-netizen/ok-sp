"""走向目标标记的决策测试。场地、墙和跑动都是合成假设（见 marker_walk_sim.py）；只有一段读数取自录像。"""
from itertools import product
from math import atan2, cos, degrees, radians, sin
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src.daily_flow.key_runtime import hold_keys
from src.daily_flow.modules import marker_walk as mw
from src.daily_flow.modules.marker_walk import ARRIVED, LOOK, SIDE, STEP, STOP, TURN, WALK, Sight, Walker, walk_to
from tests.marker_walk_sim import TURNED, Case, cases, mirror, rate_cases, run, wall


def sight(n, bearing=0., metres=60, every=.3, **more):
    """第 n 张画面，默认每 0.3 秒一张，目标在正前方。"""
    return Sight(n*every, n, bearing, metres, **more)


class Recorder(Walker):
    """记下每次决定。"""

    def __init__(self):
        super().__init__()
        self.said = []

    def decide(self, seen, walking=False):
        self.said.append(super().decide(seen, walking))
        return self.said[-1]


class SimulatedWalkTest(unittest.TestCase):
    def test_jump_before_detour_and_stop_after_two_tries(self):
        # 同一面墙，3e35ddc 直接绕行到目标用时 16.6 秒。
        for name, count in (('矮墙挡路', 1), ('第一跳没跳过', 2), ('短墙挡路', 2), ('正前方直行', 0)):
            walker = Recorder()
            result = run(next(c for c in cases() if c.name == name), walker)
            leaps = result['leaps']
            with self.subTest(name=name):
                self.assertEqual(len(leaps), count)
                self.assertTrue(result['arrived'])
                self.assertEqual(any('绕行' in i.reason for i in walker.said), name == '短墙挡路')
                if name in ('矮墙挡路', '第一跳没跳过'):
                    self.assertLess(result['seconds'], 16.6)
                if count == 2:
                    self.assertAlmostEqual(leaps[1][0]-leaps[0][0], 1., delta=.35)
                    self.assertAlmostEqual(abs(leaps[1][1]-leaps[0][1]), 25., delta=1)

    def test_first_overshoot_teaches_the_actual_step_even_across_north(self):
        for gain in (4.2, 8.4, 9):
            with self.subTest(gain=gain):
                walker = Walker()
                step = walker.decide(sight(1, 40)).step
                after = mw.wrap(40-step*TURNED*gain)
                walker.decide(sight(2, after))
                self.assertTrue(walker.learned)
                self.assertAlmostEqual(walker.gain, TURNED*gain)

    def test_large_first_error_with_and_without_a_measurement(self):
        for case in rate_cases():
            for known in (False, True):
                with self.subTest(case.name, known=known), patch.object(mw.turn_rate, 'TURN', mw.turn_rate.TurnRate()) as rate:
                    if known:
                        rate.learn(1000, 6.2*case.gain)
                    walker = Walker()
                    self.assertAlmostEqual(walker.gain, TURNED*(case.gain if known else 1))
                    first = walker.decide(sight(1, 170))
                    self.assertLessEqual(first.step*walker.gain, 20)
                    result = run(case)
                    self.assertTrue(result['arrived'], result['reason'])
                    self.assertLess(result['left'], 4)

    def test_every_situation_ends_in_front_of_the_target_or_with_a_reason(self):
        for base in cases():
            for case in (base, mirror(base)):
                with self.subTest(case.name):
                    result = run(case)
                    self.assertEqual((result['violations'], result['blind_walk']), (0, 0))
                    if not case.walls and not case.low:
                        self.assertEqual(result['leaps'], [])
                    self.assertEqual(result['arrived'], not case.expect, result['reason'])
                    if case.expect:
                        self.assertTrue(any(word in result['reason'] for word in case.expect.split('|')), result['reason'])
                    else:
                        self.assertLess(result['left'], 4)
                        if not any(case.stroll):       # 没有越过目标再折回，也没有撞上去
                            self.assertGreater(result['nearest'], 1.2 if case.tip == 2. else 1.5)

    def test_mirrored_field_gives_mirrored_input(self):
        for case in cases():
            if case.cover is not None:       # 还没看到过标记，不知道在哪一侧，固定先往右挪
                continue
            with self.subTest(case.name):
                flipped = [(key, value if key in ('w', 'space') else -value) for key, value in run(mirror(case))['calls']]
                self.assertEqual(run(case)['calls'], flipped)

    def test_short_walk_after_fast_travel_never_overruns(self):
        for distance, angle, speed, lag, tip in product((5, 7, 9, 12, 13), (-30, -5, 12), (3., 4.5, 6.9), (.2, .5, 1.2),
                                                        (None, 3.4, 2.4)):
            with self.subTest(distance=distance, angle=angle, speed=speed, lag=lag, tip=tip):
                at = distance*sin(radians(angle)), distance*cos(radians(angle))
                result = run(Case('', at, speed=speed, lag=lag, star=True, tip=tip))
                self.assertTrue(result['arrived'], result['reason'])
                self.assertLess(result['left'], 3.6)
                self.assertGreater(result['nearest'], .8 if tip == 2.4 else 1.6)

    def test_short_jump_with_slow_capture_does_not_run_past_the_star(self):
        for lag, distance in product((.1, .3, .7, 1.2), range(12, 21)):
            with self.subTest(lag=lag, distance=distance):
                result = run(Case('悬赏', (0, distance), low=(wall(-4, 6, 4, 6),), lag=lag, speed=6.9, star=True, tip=3.4))
                self.assertTrue(result['arrived'])
                self.assertEqual(len(result['leaps']), 1)
                self.assertGreaterEqual(result['nearest'], 1.)

    def test_strolling_target_is_caught_at_normal_capture_speed(self):
        for stroll, distance, lag in product(((.8, .6), (0, 1.4), (-1.2, 0)), (6, 9, 12), (.2, .4)):
            with self.subTest(stroll=stroll, distance=distance, lag=lag):
                result = run(Case('', (1, distance), lag=lag, star=True, tip=3.4, stroll=stroll))
                self.assertTrue(result['arrived'], result['reason'])
                self.assertLess(result['seconds'], 40)

    def test_detours_alternate_sides_and_are_limited(self):
        walker = Recorder()
        result = run(next(c for c in cases() if '四面围住' in c.name), walker)
        self.assertFalse(result['arrived'])
        sides = [i.reason for i in walker.said if '绕行' in i.reason and i.action != STOP]
        legs = [side for n, side in enumerate(sides) if n == 0 or side != sides[n-1]]
        self.assertEqual(len(legs), len(mw.DETOUR))
        self.assertEqual(set(legs), {'向左绕行', '向右绕行'})

    def test_every_command_fits_the_real_input_driver(self):
        try:
            from src.estate_live import LiveInput
        except ImportError:
            self.skipTest('需要 Windows 输入依赖')

        class Accepted(Exception):
            """参数已通过检查，在碰到真实鼠标键盘之前停下。"""

        def guard():
            raise Accepted
        driver = NS(size=(3840, 2160))
        driver.hotel_turn_step = lambda step, check: LiveInput.hotel_turn_step(driver, step, check)
        calls = {call for case in cases() for call in run(case)['calls']}
        self.assertEqual({key for key, _ in calls}, {'turn', 'steer', 'w', 'side', 'space', 'turning'})
        for key, value in calls:
            with self.subTest(key=key, value=value), self.assertRaises(Accepted):
                if key == 'w':
                    LiveInput.activity_keys(driver, ('w',), value, guard, release_when=lambda: False)
                elif key == 'space':
                    LiveInput.activity_keys(driver, ('space',), value, guard)
                elif key == 'turning':
                    LiveInput.view_turn(driver, value, guard)
                elif key == 'side':
                    LiveInput.activity_keys(driver, ('d' if value > 0 else 'a',), .12, guard)
                else:
                    (LiveInput.hotel_steer if key == 'steer' else LiveInput.hotel_turn_step)(driver, value, guard)


class WalkerTest(unittest.TestCase):
    def test_jump_again_only_at_a_new_obstacle(self):
        walker = Walker()
        said = [walker.decide(sight(n, metres=60 if n < 8 else 54, every=.5, still=n != 8), walking=n > 0)
                for n in range(13)]
        self.assertEqual([i.step for i in said if i.action == mw.JUMP], [0, 25, 0])

    def test_no_jump_within_five_metres_or_without_a_clear_direction(self):
        for metres, rough in ((5, False), (4, False), (60, True)):
            walker = Walker()
            said = [walker.decide(sight(n, metres=metres, rough=rough, still=True), walking=n > 0) for n in range(20)]
            self.assertNotIn(mw.JUMP, [i.action for i in said])

    def test_lost_or_stale_picture_cancels_the_second_jump(self):
        for lost in (sight(4, every=.5), sight(5, None, None, every=.5), sight(5, metres=None, every=.5)):
            walker = Walker()
            for n in range(5):
                walker.decide(sight(n, every=.5, still=True), walking=n > 0)
            self.assertEqual(walker.sent.action, mw.JUMP)
            self.assertTrue(walker.decide(lost, walking=True).release)
            self.assertEqual(walker.decide(sight(7, every=.5)).action, WALK)

    def test_detour_can_jump_once_at_a_second_wall(self):
        walker = Walker()
        walker.decide(sight(0))
        walker.detour = [1, 90, 7., True]
        walker.jumps = 2
        said = [walker.decide(sight(n, -90, every=.5, still=n >= 5), walking=True) for n in range(1, 11)]
        self.assertEqual([i.step for i in said if i.action == mw.JUMP], [0])
        self.assertIsNone(walker.detour)
        self.assertEqual(walker.jumps, 2)

    def test_steady_progress_with_only_a_far_arrow_is_not_a_wall(self):
        walker = Walker()
        said = [walker.decide(sight(n, metres=14, by_motion=True), walking=True) for n in range(24)]
        self.assertNotIn(mw.JUMP, [i.action for i in said])

    def test_lost_marker_releases_at_once_and_stops_after_a_while(self):
        walker = Walker()
        self.assertEqual(walker.decide(sight(1)).action, WALK)
        lost = walker.decide(sight(2, None, None), walking=True)
        self.assertEqual((lost.action, lost.release), (LOOK, True))
        said = [walker.decide(sight(n, None, None)) for n in range(3, 40)]
        self.assertEqual([i.step for i in said if i.action == SIDE], [1, 2, -6])     # 可能被别的标记盖住，先往旁边挪
        self.assertEqual({i.action for i in said}, {LOOK, SIDE, STOP})
        self.assertIn('看不到目标标记超过 4 秒', said[-1].reason)
        self.assertEqual(walker.decide(sight(40)).action, STOP)       # 停下以后不再恢复

    def test_moves_aside_towards_the_side_where_the_marker_was(self):
        for bearing, steps in ((-5., [-1, -2, 6]), (5., [1, 2, -6])):
            walker = Walker()
            walker.decide(sight(1, bearing))
            said = [walker.decide(sight(n, None if n % 9 else -bearing, None)) for n in range(2, 40)]
            self.assertEqual([i.step for i in said if i.action == SIDE], steps)   # 挪动中瞥见一眼不改方向

    def test_reading_the_distance_again_allows_moving_aside_again(self):
        walker, moved = Walker(), 0
        for n in range(1, 60):
            hidden = n % 10 > 3
            moved += walker.decide(sight(n, None if hidden else 0., None if hidden else 60)).action == SIDE
        self.assertEqual(moved, 6)
        self.assertIsNone(walker.done)

    def test_marker_that_comes_back_is_followed_again(self):
        walker = Walker()
        walker.decide(sight(1))
        walker.decide(sight(2, None, None), walking=True)
        self.assertEqual(walker.decide(sight(8)).action, WALK)
        self.assertEqual(walker.decide(sight(9, None, None)).action, LOOK)
        self.assertEqual(walker.decide(sight(12, None, None)).action, LOOK)   # 上一次消失的时间不累计

    def test_repeated_frames_are_not_evidence(self):
        walker = Walker()
        walker.decide(sight(3))
        for old in (sight(3), sight(2), sight(3, metres=2), sight(3, arrived=True)):
            self.assertEqual(walker.decide(old, walking=True).action, LOOK)
        self.assertEqual(walker.metres, 60)
        self.assertIn('画面一直没有更新', walker.decide(sight(3)).reason)

    def test_unreadable_distance_is_never_progress(self):
        walker = Walker()
        walker.decide(sight(1))
        for n in range(2, 5):       # 走动中漏读一两张不停步，但画面不动照样累计
            self.assertEqual(walker.decide(sight(n, metres=None, still=True), walking=True).action, WALK)
        self.assertAlmostEqual(walker.held_still, .6)
        self.assertEqual(walker.decide(sight(5, metres=None, still=True), walking=True).action, LOOK)
        said = [walker.decide(sight(n, metres=None)) for n in range(6, 40)]
        self.assertEqual({i.action for i in said}, {LOOK, SIDE, STOP})
        self.assertIn('读不到目标距离超过 4 秒', said[-1].reason)

    def test_no_step_forward_before_a_distance_is_read(self):
        walker = Walker()
        for n, bearing in enumerate((150., 80., 5., 4., 6.), 1):
            self.assertIn(walker.decide(sight(n, bearing, None, rough=True)).action, (TURN, LOOK))
        self.assertIn(walker.decide(sight(6, 4., 12)).action, (STEP, WALK))

    def test_blocked_counts_only_while_w_is_down(self):
        walker = Walker()
        for n in range(1, 40):
            intent = walker.decide(sight(n, still=True))       # 站着，画面当然不动
            self.assertNotIn('绕行', intent.reason)
        walker = Walker()
        walker.decide(sight(0))
        said = [walker.decide(sight(n, still=True), walking=True) for n in range(1, 7)]
        self.assertEqual([i.action for i in said], [WALK]*4+[mw.JUMP, WALK])
        self.assertEqual(said[4].reason, '被挡住，跳一下')
        self.assertFalse(said[4].release)

    def test_busy_picture_still_counts_as_blocked_when_distance_stays(self):
        walker = Walker()
        walker.decide(sight(0))
        said = [walker.decide(sight(n), walking=True) for n in range(1, 24)]
        first = next(n for n, intent in enumerate(said, 1) if intent.action == mw.JUMP)
        self.assertAlmostEqual(first*.3, mw.Limits().idle, delta=.7)

    def test_contradicting_distance_releases_and_needs_three_readings(self):
        walker = Walker()
        walker.decide(sight(1, metres=22))
        self.assertEqual(walker.decide(sight(2, metres=2), walking=True).action, LOOK)      # 对不上就先松键
        self.assertEqual(walker.decide(sight(3, metres=20)).action, WALK)                   # 只错一张，接着走
        for n in (4, 5):
            self.assertEqual(walker.decide(sight(n, metres=2), walking=n == 4).action, LOOK)
        self.assertEqual(walker.metres, 20)
        self.assertIn('核对', walker.decide(sight(6, metres=2)).reason)                     # 连续三张一致才相信
        self.assertEqual(walker.decide(sight(7, metres=2)).action, ARRIVED)

    def test_old_distance_is_not_taken_as_the_present_one(self):
        """12 米处起读不到距离：下一步要扣掉这段时间里可能已走的路，不照旧数再走一遍。"""
        walker = Walker()
        for n, metres in enumerate((20, 18, 16, 14, 12), 1):
            self.assertEqual(walker.decide(sight(n, metres=metres), walking=n > 1).action, WALK)
        step = walker.decide(sight(6, metres=None), walking=True)
        self.assertEqual(step.action, STEP)
        self.assertLess(step.seconds, (12-2.5)/mw.SPEED-.3)
        self.assertEqual(walker.decide(sight(9, metres=None)).action, LOOK)

    def test_arrival_by_distance_needs_two_readings(self):
        walker = Walker()
        walker.decide(sight(1, metres=5))
        self.assertEqual(walker.decide(sight(2, metres=3)).action, LOOK)
        self.assertEqual(walker.decide(sight(3, metres=3)).action, ARRIVED)

    def test_callers_check_decides_arrival_when_given(self):
        walker = Walker()
        self.assertEqual(walker.decide(sight(1, metres=60, arrived=False)).action, WALK)
        self.assertEqual(walker.decide(sight(2, metres=58, arrived=True), walking=True).action, ARRIVED)
        walker, said = Walker(), []
        for n in range(1, 30):
            said.append(walker.decide(sight(n, metres=3, arrived=False)))
            if said[-1].action == STOP:
                break
        self.assertEqual({i.action for i in said[:-1]}, {STEP})
        self.assertEqual(len(said)-1, mw.Limits().nudges)
        self.assertLessEqual(max(i.seconds for i in said), .75)
        self.assertIn('没有出现到达提示', said[-1].reason)

    def test_does_not_step_into_the_target(self):
        """到了跟前就原地等提示：实机里人物侧着身子时没有「宣战」，转过来才有。等够时间仍没有才放弃。"""
        walker, start = Walker(), None
        for n in range(1, 60):
            seen = sight(n, metres=1, arrived=False)
            start = seen.t if start is None else start
            said = walker.decide(seen)
            if said.action != LOOK:
                break
        self.assertEqual((said.action, round(seen.t-start)), (STOP, round(mw.Limits().patience)))
        self.assertIn('没有出现到达提示', said.reason)
        walker = Walker()
        self.assertEqual([walker.decide(sight(n, metres=1, arrived=n == 6)).action for n in range(1, 7)], [LOOK]*5+[ARRIVED])

    def test_recorded_approach_to_a_street_fight(self):
        """12-23 录像 624～627 秒：人手跑向「对决强敌」，距离 15→2 米，最后标记压到画面下沿。"""
        seen = ((0., 980, 15), (.33, 961, 14), (.67, 934, 12), (1., 918, 10), (1.33, 907, 7), (1.67, 933, 6),
                (2., 927, 4), (2.33, 914, 3), (2.67, 900, 2))
        walker = Walker()
        said = [walker.decide(Sight(t, n, degrees(atan2(x-960, 975)), metres), walking=n > 0)
                for n, (t, x, metres) in enumerate(seen)]
        self.assertFalse([i.reason for i in said if i.action in (TURN, STOP)])
        released = next(n for n, i in enumerate(said) if i.release and n)
        self.assertGreaterEqual(seen[released][2], 6)          # 到 3 米之前就先松键，不靠最后一张刹车
        self.assertEqual(said[-1].action, ARRIVED)


class Keyboard:
    def __init__(self):
        self.down, self.presses = set(), 0

    def press(self, code):
        self.down.add(code)
        self.presses += 1

    def release(self, code):
        self.down.discard(code)


class WalkToTest(unittest.TestCase):
    """walk_to 配上程序真实的持键函数，只替换最底层的键盘和取帧。"""

    def setUp(self):
        self.keyboard, self.turned = Keyboard(), []
        self.native = NS(
            activity_keys=lambda keys, seconds, guard, release_when=None: hold_keys(
                lambda key: (self.keyboard, key), keys, min(seconds, .2), guard, release_when),
            hotel_turn_step=lambda step, guard: self.turned.append(step),
            hotel_steer=lambda step, guard: self.turned.append(step))

    def feed(self, *seen):
        seen = iter(seen)

        def see():
            item = next(seen)
            if isinstance(item, Exception):
                raise item
            return item
        return see

    def test_f10_takeover_and_capture_error_around_a_jump_release_both_keys(self):
        for cause in ('接管', 'F10', '取帧失败'):
            keyboard, notes = Keyboard(), []
            self.keyboard = keyboard
            def guard():
                if cause == 'F10' and 'space' in keyboard.down:
                    raise RuntimeError(cause)

            def jump(frame, angle):
                self.assertEqual(keyboard.down, {'w'})
                if cause == '接管':
                    raise RuntimeError(cause)
                mw.jump_forward(self.native, guard, notes.append, angle)
            see = self.feed(*(sight(n, still=True) for n in range(6)), RuntimeError('取帧失败'))
            with self.subTest(cause=cause), self.assertRaisesRegex(RuntimeError, cause):
                walk_to(self.native, see, guard, jump=jump)
            self.assertEqual(keyboard.down, set())
            self.assertEqual(keyboard.presses, 1 if cause == '接管' else 2)
            self.assertEqual(notes, [] if cause == '接管' else ['被挡住，跳一下'])

    def test_w_is_released_when_the_picture_or_the_guard_fails(self):
        with self.assertRaisesRegex(RuntimeError, '未取得画面'):
            walk_to(self.native, self.feed(sight(1), sight(2), RuntimeError('未取得画面')), lambda: None, jump=self.fail)
        self.assertEqual((self.keyboard.presses, self.keyboard.down), (1, set()))

        def guard():
            if self.keyboard.down:
                raise RuntimeError('按下 F10')
        with self.assertRaisesRegex(RuntimeError, 'F10'):
            walk_to(self.native, self.feed(*(sight(n) for n in range(1, 9))), guard, jump=self.fail)
        self.assertEqual((self.keyboard.presses, self.keyboard.down), (2, set()))

    def test_w_is_released_as_soon_as_the_marker_is_gone(self):
        def see():
            see.n += 1
            see.held.append(bool(self.keyboard.down))
            return sight(see.n) if see.n < 3 else sight(see.n, None, None, every=2.)
        see.n, see.held = 0, []
        end = walk_to(self.native, see, lambda: None, jump=self.fail)
        self.assertEqual(end.action, STOP)
        self.assertEqual(see.held, [False, True, True]+[False]*(see.n-3))
        self.assertEqual((self.keyboard.presses, self.keyboard.down), (1+1+2+6, set()))   # W 一次，其余是往旁边挪

    def test_callers_check_is_asked_for_every_picture_and_stops_the_walk(self):
        asked = []

        def arrived(seen):
            asked.append((seen.picture, bool(self.keyboard.down)))
            return seen.picture == '宣战'
        end = walk_to(self.native, self.feed(*(sight(n, picture=text) for n, text in
                                               enumerate(('抓取', '抓取', '抓取', '宣战'), 1))), lambda: None, arrived=arrived, jump=self.fail)
        self.assertEqual(end.action, ARRIVED)
        self.assertEqual(asked, [('抓取', False), ('抓取', True), ('抓取', True), ('宣战', True)])
        self.assertEqual((self.keyboard.presses, self.keyboard.down, self.turned), (1, set(), []))

    def test_no_input_when_already_there(self):
        self.assertEqual(walk_to(self.native, self.feed(sight(1, 40., 3)), lambda: None, arrived=lambda seen: True, jump=self.fail).action,
                         ARRIVED)
        self.assertEqual((self.keyboard.presses, self.turned), (0, []))


if __name__ == '__main__':
    unittest.main()
