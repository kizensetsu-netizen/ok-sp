"""#385 同一组标记、米数和中断，分别跑悬赏、狼人巡逻点、历练战后。只模拟画面和输入。
狼人只测小地图对不上时的标记走法，测到交给贴墙绕行为止。历练测到按 F 为止。
"""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src.daily_flow import key_runtime, turn_rate
from src.daily_flow.modules import bounty, marker_walk as mw, street_hunt as hunt, training_run as tr
from src.daily_flow.modules.marker_vision import screen_bearing
from src.daily_flow.window_retry import WindowTemporarilyBlocked
from tests.training_approach_sim import Handoff


def marker(dx=0, metres=40):
    page = 'reward_walk' if abs(dx) <= 180 else 'reward_right_small' if dx > 0 else 'reward_left_small'
    return tr.Scene(page, reward_marker=(960+dx, 320), reward_distance=metres)


PROMPT = tr.Scene('reward_prompt')
COVERED = tr.Scene('reward_world')


class Road:
    """在首次按 W 后逐张取样，最后一张持续出现。各入口自行决定何时松键、何时再走。"""
    size, target = (1920, 1080), 1
    hwnd_window = NS(hwnd=1)

    def __init__(self, first, frames, event):
        self.first, self.frames, self.event = first, iter(frames), event
        self.t = self.count = self.walked = 0
        self.held, self.calls, self.observed = set(), [], []
        self.durations = []
        self.last = first
        self.executor = NS(method=NS(hwnd_window=self.hwnd_window), check_enabled=lambda **kw: None, feature_set=None)
        self.config = {tr.ALLOW: True, tr.RATE: tr.SINGLE, '总超时（秒）': 600}

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def info_set(self, *args):
        pass

    def log_info(self, text):
        pass

    def in_world(self, view, _):
        return view.page == 'reward_walk'

    def check_exit_policy(self):
        pass

    def _check_binding(self):
        # 悬赏等窗口恢复时已经松键。
        assert not self.held
        self.calls.append('等')

    def check(self):
        if self.walked and self.event == '失焦':
            raise WindowTemporarilyBlocked('失焦')
        if self.held and (self.event == 'F10' or self.event == '接管' and self.entry != hunt):
            raise RuntimeError(self.event)

    def press(self, key):
        assert self.held == ({'w'} if key == 'space' else set())
        self.held.add(key)
        self.walked += key == 'w'
        self.calls.append(key)

    def release(self, key):
        self.held.remove(key)
        self.calls.append('-'+key)

    def activity_keys(self, keys, seconds, guard, release_when=None):
        if keys == ('w',):
            self.durations.append(seconds)
        key_runtime.hold_keys(lambda key: (self, key), keys, seconds, guard, release_when)
        if keys == ('f',):
            raise Handoff

    def view_turn(self, units, guard):
        guard()
        self.calls.append(('微调' if self.held else '转向', units))

    hotel_turn_step = hotel_steer = view_turn

    def frame(self):
        self.count += 1
        self.sleep(.25)
        if not self.walked:
            return marker() if self.calls else self.first
        if self.event == '定位失效':
            # 模拟上游拒绝给出位置。三个入口都还没有接入大地图定位。
            raise RuntimeError('定位失效')
        self.last = next(self.frames, self.last)
        self.observed.append(bool(self.held))
        return self.last

    def see(self):
        self.guard()
        view = self.frame()
        point = view.reward_marker
        angle = screen_bearing(*point, False) if point else None
        return mw.Sight(self.t, self.count, angle, view.reward_distance, picture=view)

    def along(self, side, until):
        assert not self.held
        self.calls.append(('贴墙', side))
        raise Handoff

    def run(self, entry):
        self.entry = entry
        lease = NS(assert_valid=lambda: None)
        journal = NS(assert_clear=lambda: None)
        if entry == tr:
            session = tr.open_session(self, self, lease, target=tr.EXERCISE, settings=lambda: None)
            tr.execute(self, self, lease, journal, lambda reward: self.frame() if reward else tr.Scene('battle'),
                       session.guard, from_restart=True, expected_energy=100, measure_turn=lambda check: True)
        elif entry == bounty:
            run = bounty.BountyRun(self, self, lease, journal, None)
            self.guard = run.guard
            end = run.approach(NS(fight=False))
            return end.action if end.action == mw.ARRIVED else end.reason
        else:
            person = NS(acting=lambda: self.held and self.event == '接管')
            run = hunt.HuntRun(self, self, lease, journal, NS(claims=0), person=person)
            self.guard = run.guard
            run.wait = lambda *args: True
            run.alarmed = lambda picture: picture == PROMPT
            run.along = self.along
            return run.approach_by_mark(10)


class WalkCases:
    # 31aad27 的悬赏、巡逻点。转向按步数记，历练按鼠标单位记。
    turn, steer = 1241, [('微调', 60)]
    finish, aside, wall, retry = [], ['d', '-d'], [], []
    lost_steps = ['d', '-d']*3 + ['a', '-a']*6
    start, interval = 90, 15
    limit, holds = 240, 41

    def play(self, *frames, first=marker(), event=None):
        road = Road(first, frames, event)
        with patch.object(key_runtime, 'monotonic', road.clock), patch.object(key_runtime, 'sleep', road.sleep), \
                patch.object(turn_rate, 'TURN', turn_rate.TurnRate()), patch.object(turn_rate, 'ready', lambda *a: True), \
                patch.object(hunt, 'monotonic', road.clock), patch.object(tr, 'monotonic', road.clock), \
                patch.object(mw.Eyes, '__call__', lambda eyes: road.see()), \
                patch.object(bounty.street_vision, 'watching', lambda frame: None), \
                patch.object(bounty.ui, 'prompt', lambda picture, *a: picture == PROMPT), \
                patch.object(tr.combat, 'run_combat', lambda *a, **kw: None):
            try:
                road.end = road.run(self.entry)
            except Handoff:
                road.end = '交接'
            except RuntimeError as error:
                road.end = str(error)
            finally:
                self.assertFalse(road.held, road.calls)
        return road

    def test_turn_steer_and_arrive(self):
        for side in (1, -1):
            with self.subTest(side=side):
                road = self.play(marker(35, 38), marker(70, 36), PROMPT, first=marker(300*side))
                self.assertEqual(road.end, self.arrived)
                self.assertEqual(road.calls, [('转向', side*self.turn), 'w', *self.steer, '-w', *self.finish])

    def test_approach_from_twenty_metres(self):
        road = self.play(*(marker(0, m) for m in range(18, 3, -2)), PROMPT, first=marker(0, 20))
        self.assertEqual(road.end, self.arrived)
        self.assertEqual(road.calls, ['w', '-w']*len(self.steps) + self.finish)
        self.assertEqual([round(s, 2) for s in road.durations], self.steps)
        self.assertEqual(road.observed, self.seen_while_held)

    def test_brief_cover_releases_then_resumes(self):
        road = self.play(*([COVERED]*6 + [marker()]*2 + [PROMPT]))
        self.assertEqual(road.end, self.arrived)
        self.assertEqual(road.calls, ['w', '-w', *self.aside, 'w', '-w', *self.finish])
        self.assertEqual(road.observed[:6], [True]+[False]*5)

    def test_marker_never_returns(self):
        road = self.play(COVERED)
        self.assertIn(self.lost, road.end)
        self.assertEqual(road.calls, ['w', '-w'] + self.lost_steps + self.wall)

    def test_stuck_no_progress_then_no_turn_response(self):
        road = self.play(marker())
        self.assertIn(self.stuck, road.end)
        self.assertEqual(road.calls, self.blocked + self.wall)

    def test_walk_time_limit(self):
        # 在判定受阻之前近一米，始终有进展，走到时限还离得很远。
        road = self.play(*(marker(0, self.start-i//self.interval) for i in range(1200)), first=marker(0, self.start))
        self.assertIn(self.timeout, road.end)
        self.assertAlmostEqual(road.t, self.limit, delta=2)
        self.assertEqual(road.calls, ['w', '-w']*self.holds + self.wall)

    def test_stop_during_w(self):
        for event in ('失焦', 'F10', '接管', '定位失效'):
            with self.subTest(event=event):
                road = self.play(event=event)
                reason = '手动操作' if event == '接管' and self.entry == hunt else event
                self.assertIn(reason, road.end)
                self.assertEqual(road.calls, ['w', '-w'] + (self.retry if event == '失焦' else []))


JUMPS = ['w', 'space', '-space', ('微调', 4032), 'space', '-space', '-w']


class BountyTests(WalkCases, unittest.TestCase):
    entry, arrived = bounty, mw.ARRIVED
    steps = [1.5, .79, .79, .5, .21]
    seen_while_held = [True]*5 + [False]*4   # 看到对话提示
    retry = ['等']*30
    blocked = ['w', '-w'] + JUMPS + [('转向', 1600)]*5
    lost, stuck, timeout = '看不到目标标记', '反复转动', '超过 240 秒'


class HuntTests(WalkCases, unittest.TestCase):
    entry, arrived = hunt, 0
    start, interval, holds = 110, 10, 45    # 2.5 秒近一米，超过 2.7 秒会试跳
    blocked = JUMPS + ['w', '-w'] + [('转向', 1600)]*5
    steps = [1.5, .79, .79, .5]
    seen_while_held = [True]*5 + [False]*3   # 进入 5 米内，没等到外圈变红
    wall = [('贴墙', 1)]
    lost = stuck = timeout = '交接'

    def test_patrol_marker_disappears_within_25_metres(self):
        road = self.play(COVERED, first=marker(0, 25))
        self.assertEqual(road.end, 0)
        self.assertEqual(road.calls, ['w', '-w'])


class TrainingTests(WalkCases, unittest.TestCase):
    entry, arrived = tr, '交接'
    steps = [2.64]
    seen_while_held = [True]*9 + [False]*2   # 第一张提示松键，再核对两张才按 F
    turn, steer = 2915, [('微调', 211)]
    finish, aside, lost_steps = ['f', '-f'], [], []
    lost, stuck, timeout = '未重获', '转向后宝箱', '60 秒'
    limit, holds = 60, 10
    blocked = ['w', '-w']*2 + [('转向', 4032)]*3

    def test_unreadable_distance_ends_long_hold_before_short_steps(self):
        road = self.play(*([marker(0, None)]*6 + [PROMPT]))
        self.assertEqual(road.end, self.arrived)
        self.assertEqual(road.observed[:2], [True, False])
        self.assertGreater(road.durations[0], 1)
        self.assertGreater(len(road.durations), 1)
        self.assertEqual(set(road.durations[1:]), {.12})
