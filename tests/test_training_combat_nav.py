"""历练寻敌决策的离线回归。观察序列均为合成数据，模拟意图不等于角色实际接敌。"""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.daily_flow.modules import combat, training_combat_nav as nav
from src.daily_flow.modules.training_combat_nav import (
    BATTLE_OVER, HAND_BACK, MIRROR_ACTION, MOVES, REOBSERVE, STEP, STOP, TURN_LEFT, TURN_RIGHT,
    YIELD, Limits, Observation, Seeker, mirror, replay)
from tests.test_combat_entries import ENTRIES, HAS_OK, call_options, combat_clock, frames, play, settings
from tests.test_training_combat_map import picture

DT = .1


def seq(*tokens, dt=DT, start=0.):
    """紧凑序列：C 战斗无目标，K 仅倒计时，N 无战斗提示，G 已接敌，P 格挡，D 闪避，
    R 领奖提示（倒计时仍在），V 完成标记，U 用户接管，数字为单个敌人位置，元组为多个敌人。"""
    out = []
    t = start
    for token in tokens:
        base = dict(t=round(t, 3), frame=len(out)+1, page='combat', clock=True)
        if isinstance(token, (int, float)):
            base['enemies'] = (float(token),)
        elif isinstance(token, tuple):
            base['enemies'] = tuple(map(float, token))
        elif token == 'K':
            base['page'] = 'unknown'
        elif token == 'N':
            base.update(page='unknown', clock=False)
        elif token == 'G':
            base['engaged'] = True
        elif token in 'PDRVU':
            base[dict(P='parry', D='dodge', R='reward', V='victory', U='user_input')[token]] = True
        elif token != 'C':
            raise ValueError(token)
        out.append(Observation(**base))
        t += dt
    return out


def moves(result):
    return [(i, a) for i, a in enumerate(result['intents']) if a in MOVES]


# 可复跑表：名称 → (观察序列, 预期动作 [(帧序号, 意图)], 预期结尾意图, 预期找回次数)
SCENARIOS = {
    '敌人在左：两次小转后前进并接敌': (
        seq(-.6, -.6, -.6, -.3, -.3, -.3, 0, 0, 0, 'G'),
        [(2, TURN_LEFT), (5, TURN_LEFT), (8, STEP)], HAND_BACK, 1),
    '已接敌：直接交还': (seq('G', 'G'), [], HAND_BACK, 0),
    '入场无目标：只等待，超时停手': (
        seq(*['C']*125), [], STOP, 0),
    '换波空窗后右侧出现新目标': (
        seq('G', 'G', 'K', 'K', 'C', .5, .5, .5, 0, 0, 'G'),
        [(7, TURN_RIGHT)], HAND_BACK, 1),
    '目标消失后重现，找回两次': (
        seq('C', .5, .5, .5, 0, 0, 0, 'G', 'C', 'C', -.5, -.5, -.5, 0, 0, 0, 'G'),
        [(3, TURN_RIGHT), (6, STEP), (12, TURN_LEFT), (15, STEP)], HAND_BACK, 2),
    '左右同时有目标：不动，持续冲突后停手': (
        seq(*[(-.5, .5)]*10), [], STOP, 0),
    '前方与侧方同时有目标：只接近前方': (
        seq((0, .6), (0, .6), (0, .6), 'G'), [(2, STEP)], HAND_BACK, 1),
    '完成标记：交回外层复核': (seq('G', 'V', 'G'), [], BATTLE_OVER, 0),
    '倒计时消失不算胜利': (seq('G', *['N']*125), [], STOP, 0),
    '转向无进展：不再同向': (
        seq(*[-.6]*40), [(2, TURN_LEFT)], REOBSERVE, 0),
    '前进无进展：不再前进': (
        seq(*[0]*40), [(2, STEP)], REOBSERVE, 0),
    '领奖提示不是敌人': (seq(*['R']*30), [], REOBSERVE, 0),
}


def summarize(name, observations, expected, mirrored=False):
    result = replay(observations)
    actual = moves(result)
    if mirrored:
        expected = [(i, MIRROR_ACTION.get(a, a)) for i, a in expected]
    wrong = len(set(actual) ^ set(expected))
    return dict(name=name + ('（镜像）' if mirrored else ''), found=result['found'],
                longest_no_progress=result['longest_no_progress'], wrong=wrong,
                actions=actual, final=result['final'].action)


class ReplayTableTests(unittest.TestCase):
    def test_table_and_mirrors_have_no_wrong_action(self):
        rows = []
        for name, (observations, expected, final, found) in SCENARIOS.items():
            for mirrored in (False, True):
                obs = [mirror(o) for o in observations] if mirrored else observations
                row = summarize(name, obs, expected, mirrored)
                rows.append(row)
                with self.subTest(row=row['name']):
                    self.assertEqual(row['wrong'], 0, row)
                    self.assertEqual(row['final'], final)
                    self.assertEqual(row['found'], found)
                    self.assertLessEqual(row['longest_no_progress'], 1)
        if os.environ.get('TRAINING_NAV_REPORT'):
            for row in rows:
                print(f"{row['name']}\t找回 {row['found']}\t最长无进展 {row['longest_no_progress']}"
                      f"\t误动作 {row['wrong']}\t{row['actions']}\t{row['final']}")


class DecisionTests(unittest.TestCase):
    def run_both(self, observations):
        """原序列与左右镜像各跑一次，镜像结果的转向须对调。"""
        plain, flipped = replay(observations), replay([mirror(o) for o in observations])
        self.assertEqual([MIRROR_ACTION.get(a, a) for a in plain['intents']], flipped['intents'])
        return plain

    def test_evidence_must_be_consecutive_and_fresh(self):
        for observations in (seq(-.6, -.6, 'C', -.6, -.6),
                             seq(-.6, -.6, .6, -.6, -.6),
                             seq(-.6, -.6) + seq(-.6, start=.8)[:1]):
            observations = [Observation(**{**o.__dict__, 'frame': i+1})
                            for i, o in enumerate(observations)]
            with self.subTest(observations=observations):
                self.assertEqual(moves(self.run_both(observations)), [])

    def test_each_action_waits_for_new_frames_before_the_next(self):
        result = self.run_both(seq(*[-.6]*3, -.3, -.3, -.3))
        self.assertEqual(result['intents'][3], REOBSERVE)
        self.assertEqual(moves(result), [(2, TURN_LEFT), (5, TURN_LEFT)])

    def test_turning_away_or_losing_target_is_not_progress(self):
        result = self.run_both(seq(-.6, -.6, -.6, *['C']*9, -.6, -.6, -.6, -.6))
        self.assertEqual(moves(result), [(2, TURN_LEFT)])
        self.assertEqual(result['longest_no_progress'], 1)
        self.assertIn('不重复同向', result['reasons'][-1])

    def test_all_directions_stalled_stops(self):
        result = self.run_both(seq(-.6, -.6, -.6, *['C']*9, .6, .6, .6, *['C']*9,
                                   0, 0, 0, *['C']*9, 0, 0, 0))
        self.assertEqual([a for _, a in moves(result)], [TURN_LEFT, TURN_RIGHT, STEP])
        self.assertEqual(result['final'].action, STOP)
        self.assertTrue(result['final'].release)
        self.assertEqual(result['longest_no_progress'], 3)

    def test_action_count_is_capped(self):
        tokens = []
        for k in range(8):
            tokens += [-(.9 - .06*k)]*3
        result = self.run_both(seq(*tokens))
        self.assertEqual(len(moves(result)), Limits().max_actions)
        self.assertEqual(result['final'].action, STOP)

    def test_search_time_is_capped(self):
        result = self.run_both(seq(*[-.6]*3, *['C']*9, *[-.6]*200))
        self.assertEqual(result['final'].action, STOP)
        self.assertIn('超时', result['final'].reason)

    def test_parry_and_dodge_yield_and_release(self):
        for token in 'PD':
            with self.subTest(token=token):
                result = self.run_both(seq(-.6, -.6, token, -.6, -.6, -.6))
                self.assertEqual(result['intents'][2], YIELD)
                self.assertEqual(moves(result), [(5, TURN_LEFT)])
                seeker = Seeker()
                intent = [seeker.decide(o) for o in seq(-.6, -.6, -.6, token)][-1]
                self.assertTrue(intent.release)
                self.assertIsNotNone(seeker.pending)  # 防御让出控制，但上一动作仍待核验

    def test_user_takeover_releases_and_stays_stopped(self):
        seeker = Seeker()
        intents = [seeker.decide(o) for o in seq('G', 'U', -.6, -.6, -.6, 'G')]
        self.assertEqual(intents[1].action, STOP)
        self.assertTrue(intents[1].release)
        self.assertTrue(all(i is intents[1] for i in intents[1:]))

    def test_duplicate_or_backwards_frame_stops(self):
        first = seq(-.6, -.6)
        for bad in (first[1], Observation(t=0., frame=3, enemies=(-.6,), page='combat')):
            with self.subTest(bad=bad):
                seeker = Seeker()
                for o in first:
                    seeker.decide(o)
                self.assertEqual(seeker.decide(bad).action, STOP)

    def test_reward_prompt_never_moves_or_ends_battle(self):
        # 负对照：同一位置的敌人信号会触发转向，换成领奖提示则不会。
        enemy = self.run_both(seq(-.6, -.6, -.6))
        self.assertEqual(moves(enemy), [(2, TURN_LEFT)])
        reward = [Observation(**{**o.__dict__, 'reward': True}) for o in seq(-.6, -.6, -.6)]
        result = self.run_both(reward)
        self.assertEqual(moves(result), [])
        self.assertNotIn(BATTLE_OVER, result['intents'])
        after = seq('G', *['N']*125)
        after = [Observation(**{**o.__dict__, 'reward': o.page != 'combat'}) for o in after]
        self.assertEqual(replay(after)['final'].action, STOP)

    def test_countdown_gone_alone_is_not_victory(self):
        result = self.run_both(seq('G', 'N', 'N'))
        self.assertNotIn(BATTLE_OVER, result['intents'])
        self.assertEqual(result['intents'][1:], [REOBSERVE, REOBSERVE])
        # 正对照：已核实的完成标记才是战斗结束候选。
        self.assertEqual(replay(seq('G', 'N', 'V'))['final'].action, BATTLE_OVER)

    def test_cinematic_waits_without_counting_as_lost(self):
        frames = seq(-.6, -.6, -.6)
        frames.insert(2, Observation(t=.15, frame=3, page='cinematic'))
        frames = [Observation(**{**o.__dict__, 'frame': i+1}) for i, o in enumerate(frames)]
        self.assertEqual(moves(self.run_both(frames)), [])


def renumber(observations):
    return [Observation(**{**o.__dict__, 'frame': i+1}) for i, o in enumerate(observations)]


class ReviewRegressionTests(unittest.TestCase):
    """PR #33 审查意见的回归，均在 d3164cb 版本上失败。"""
    def run_both(self, observations):
        plain, flipped = replay(observations), replay([mirror(o) for o in observations])
        self.assertEqual([MIRROR_ACTION.get(a, a) for a in plain['intents']], flipped['intents'])
        return plain

    def test_lost_or_defense_frames_keep_the_pending_action(self):
        # 1：丢帧或防御后，旧证据不能让同一转向在核验前再发一次。
        for token in 'NPK':
            with self.subTest(token=token):
                result = self.run_both(seq(-.6, -.6, -.6, token, *[-.6]*12))
                self.assertEqual(moves(result), [(2, TURN_LEFT)])
                self.assertEqual(result['longest_no_progress'], 1)

    def test_progress_on_one_direction_keeps_other_stalls_blocked(self):
        # 2：前进停滞后，左转有进展也不能解封前进；接敌才结束本次寻敌。
        result = self.run_both(seq(0, 0, 0, *['C']*9, -.6, -.6, -.6, 0, 0, 0, 0))
        self.assertEqual(moves(result), [(2, STEP), (14, TURN_LEFT)])
        self.assertIn('不重复同向', result['reasons'][-1])
        after = self.run_both(seq(0, 0, 0, *['C']*9, 'G', 'C', 0, 0, 0))
        self.assertEqual(moves(after), [(2, STEP), (16, STEP)])

    def test_clock_without_combat_page_never_moves(self):
        # 3：倒计时只说明战斗可能仍在，未确认战斗页不产生动作。
        unknown = [Observation(t=i*DT, frame=i+1, page='unknown', clock=True, enemies=(-.6,))
                   for i in range(6)]
        result = self.run_both(unknown)
        self.assertEqual(moves(result), [])
        engaged = [Observation(**{**o.__dict__, 'enemies': (), 'engaged': True}) for o in unknown]
        self.assertNotIn(HAND_BACK, replay(engaged)['intents'])
        combat_page = [Observation(**{**o.__dict__, 'page': 'combat'}) for o in unknown]
        self.assertEqual(moves(self.run_both(combat_page)), [(2, TURN_LEFT)])  # 正对照

    def test_conflict_count_resets_when_streak_breaks(self):
        # 4：冲突只按连续帧计；被接敌或其他帧打断后重新计数。
        both = (-.5, .5)
        for breaker in ('G', 'C', 'P', 'N', 'K'):
            with self.subTest(breaker=breaker):
                result = self.run_both(seq(*[both]*9, breaker, *[both]*9))
                self.assertNotEqual(result['final'].action, STOP)
                self.assertEqual(moves(result), [])
        self.assertEqual(replay(seq(*[both]*10))['final'].action, STOP)  # 正对照：连续 10 帧

    def test_clear_cinematic_breaks_continuous_loss(self):
        # 5：维护者复现序列。
        frames = [Observation(t=0., frame=1, page='combat', clock=True, engaged=True),
                  Observation(t=.1, frame=2)]
        frames += [Observation(t=round(.2+i*DT, 3), frame=3+i, page='cinematic') for i in range(121)]
        frames += [Observation(t=12.3, frame=124),
                   Observation(t=12.4, frame=125, page='combat', clock=True, engaged=True)]
        self.assertEqual(replay(frames)['intents'][-3:], [REOBSERVE, REOBSERVE, HAND_BACK])
        # 对照：真正连续丢失仍会停手，且不当作胜利。
        lost = replay(seq('G', *['N']*125))
        self.assertEqual(lost['final'].action, STOP)
        self.assertNotIn(BATTLE_OVER, lost['intents'])
        # 演出不重置总时长上限。
        long = [Observation(t=0., frame=1, page='combat', clock=True, engaged=True)]
        long += [Observation(t=i*.5, frame=i+1, page='cinematic') for i in range(1, 402)]
        final = replay(long)['final']
        self.assertEqual(final.action, STOP)
        self.assertIn('总时长', final.reason)

    def test_invalid_coordinates_are_not_evidence(self):
        # 6：NaN、无穷和超出 [-1, 1] 的坐标不产生方向，并打断连续证据。
        for bad in (float('nan'), float('inf'), -float('inf'), 1.1, -1.1, (-.6, -1.5), (.6, 1.5),
                    (-.6, float('nan'))):
            with self.subTest(bad=bad):
                self.assertEqual(moves(self.run_both(seq(bad, bad, bad))), [])
                self.assertEqual(moves(self.run_both(seq(-.6, -.6, bad, -.6))), [])
        result = self.run_both(seq(-.6, -.6, float('nan'), -.6, -.6, -.6))
        self.assertEqual(moves(result), [(5, TURN_LEFT)])
        self.assertEqual(moves(self.run_both(seq(-1., -1., -1.))), [(2, TURN_LEFT)])  # 边界值有效


class SearchLimitTests(unittest.TestCase):
    """维护者 2026-12-22 指引：丢失后停手、重现后重新确认、时限不因重新搜索而延长。"""
    def run_both(self, observations):
        plain, flipped = replay(observations), replay([mirror(o) for o in observations])
        self.assertEqual([MIRROR_ACTION.get(a, a) for a in plain['intents']], flipped['intents'])
        return plain

    def test_target_back_after_a_short_loss_is_confirmed_again(self):
        for lost in 'CKNPDR':
            with self.subTest(lost=lost):
                same = self.run_both(seq(-.6, -.6, lost, -.6, -.6, -.6))
                self.assertEqual(moves(same), [(5, TURN_LEFT)])
                other = self.run_both(seq(-.6, -.6, lost, .6, .6, .6))   # 从另一侧重现，不沿用旧方向
                self.assertEqual(moves(other), [(5, TURN_RIGHT)])

    def test_loss_after_a_turn_stops_without_repeating_the_old_direction(self):
        result = self.run_both(seq(-.6, -.6, -.6, *['C']*130))
        self.assertEqual(moves(result), [(2, TURN_LEFT)])
        self.assertEqual(result['final'].action, STOP)
        self.assertTrue(result['final'].release)

    def test_swinging_without_getting_closer_stops_turning(self):
        # 目标在左右两侧来回、偏移不缩小：每个方向最多一次，随后只等待，到时停手。
        result = self.run_both(seq(*([-.6]*12 + [.6]*12)*10))
        self.assertEqual([a for _, a in moves(result)], [TURN_LEFT, TURN_RIGHT])
        self.assertEqual(result['final'].action, STOP)
        # 每次都略有靠近的来回纠偏算进展，但仍受次数上限约束。
        shrinking = [(-1)**(k+1)*(.95-.06*k) for k in range(12) for _ in range(3)]
        result = self.run_both(seq(*shrinking))
        self.assertEqual([a for _, a in moves(result)], [TURN_LEFT, TURN_RIGHT]*3)
        self.assertEqual(result['final'].action, STOP)

    def test_parry_and_flicker_do_not_extend_the_search_limit(self):
        for breaker in ('P', 'D', 'C', 'R'):
            with self.subTest(breaker=breaker):
                # 每 2 帧方向证据就被打断一次，始终凑不满连续证据。
                observations = seq(*[-.6, -.6, breaker]*80)
                result = self.run_both(observations)
                self.assertEqual(moves(result), [])
                stop = result['intents'].index(STOP)
                self.assertLessEqual(observations[stop].t, Limits().search_seconds + DT)

    def test_searching_again_never_extends_the_total_limit(self):
        # 反复「接敌 → 丢失 → 转向 → 再接敌」：每次寻敌重新计次，但总时长只从首帧算起。
        cycle = ['G', 'C', 'C', -.6, -.6, -.6, 0, 0, 0, 'G']
        observations = seq(*cycle*250)
        result = self.run_both(observations)
        self.assertGreater(result['found'], 100)
        stop = result['intents'].index(STOP)
        self.assertAlmostEqual(observations[stop].t, Limits().total_seconds, delta=DT)
        self.assertEqual(set(result['intents'][stop:]), {STOP})
        self.assertIn('总时长', result['final'].reason)


class ShadowRecorderTests(unittest.TestCase):
    def test_current_state_has_no_direction_so_never_moves(self):
        task = SimpleNamespace(info_set=Mock())
        recorder = nav.ShadowRecorder(task)
        state = dict(page='combat', timed=True, parry=False, dodge=False)
        intents = [recorder.record(state, i*.1) for i in range(200)]
        self.assertFalse(any(i.action in MOVES for i in intents))
        self.assertEqual(intents[-1].action, STOP)
        self.assertIn('缺少可靠敌人方向', intents[-1].reason)
        self.assertEqual({c.args[0] for c in task.info_set.call_args_list}, {nav.OPTION})


class CombatWiringTests(unittest.TestCase):
    """真实 run_combat 循环 + 模板替身：寻敌只在历练且显式开启时创建，且不改变输入。历练按 training_run 的写法交来 watch。"""
    def setUp(self):
        self.window = SimpleNamespace(hwnd=7)

    def play(self, entry, config):
        now = [0.]
        events = []
        scenes = iter([(0, 'combat'), (.05, 'combat'), (.1, 'combat'), (.15, 'done')])
        native = SimpleNamespace(hwnd_window=self.window, target=7, size=(1920, 1080), check=Mock())
        executor = SimpleNamespace(feature_set=Mock(), method=SimpleNamespace(hwnd_window=self.window),
                                   check_enabled=Mock(), _last_frame_time=1.)
        executor.feature_set.check_size = lambda frame: True
        task = SimpleNamespace(executor=executor, info_set=Mock(), sleep=Mock(), ocr=Mock(),
                               config={'总超时（秒）': 90, combat.ATTACK: True, combat.SINGLE: True,
                                       '技能 E': False, '大招 Q': False, **config})
        image = picture((-48, 0))
        scene = ['']
        kwargs = call_options(ENTRIES[entry][1], task, None)
        device = SimpleNamespace(press=lambda k: events.append((now[0], 'down', k)),
                                 release=lambda k: events.append((now[0], 'up', k)))
        hold = combat.AttackHold(timer_factory=Mock())

        def capture():
            now[0], scene[0] = next(scenes)
            executor._last_frame_time += 1
            return image.copy()  # 真实后端每次采集都分配新缓冲区（#69）

        def hit(frame, features, feature, threshold, *, scale=1.0):
            key = feature.name.removeprefix('sp_auto_combat_')
            if scene[0] == 'combat':
                if key == 'e_key':
                    return 1768, 897
                if key in ('clock', 'objective', 'shift'):
                    return 1, 1
            if scene[0] == 'done' and key == 'objective_done':
                return 1, 1

        task.next_frame = capture
        with (combat_clock(lambda: now[0], task.sleep),
              patch.object(combat, 'AttackHold', return_value=hold),
              patch.object(combat, '_controller', return_value=lambda k: (device, k)),
              patch.object(combat, 'send_action', side_effect=AssertionError('不应发技能')),
              patch('src.daily_flow.template_match.unique_hit', new=hit),
              patch('src.daily_flow.ocr.read_region_words', new=lambda *args, **kwargs: ())):
            result = combat.run_combat(task, native, SimpleNamespace(assert_valid=Mock()),
                                       SimpleNamespace(assert_clear=Mock()), **kwargs)
        keys = {c.args[0] for c in task.info_set.call_args_list}
        return result, events, keys

    def test_hotel_standalone_and_default_training_never_create_seeker(self):
        cases = (('旅馆', {nav.OPTION: True}), ('独立战斗', {nav.OPTION: True}),
                 ('独立历练', {}), ('独立历练', {nav.OPTION: False}), ('独立历练', {nav.OPTION: 1}))
        for entry, config in cases:
            with self.subTest(entry=entry, config=config), \
                    patch.object(nav, 'ShadowRecorder', side_effect=AssertionError('不应创建寻敌')), \
                    patch.object(nav.Seeker, 'decide', side_effect=AssertionError('不应决策')):
                result, events, keys = self.play(entry, config)
                self.assertNotIn(nav.OPTION, keys)
                self.assertIn('目标完成', result)

    def test_enabled_shadow_only_records_and_input_is_unchanged(self):
        baseline = self.play('独立历练', {})
        actions = []
        record = nav.ShadowRecorder.record

        def observe(recorder, state, now):
            actions.append(record(recorder, state, now).action)

        with patch.object(nav.ShadowRecorder, 'record', new=observe):
            shadow = self.play('独立历练', {nav.OPTION: True})
        self.assertEqual(actions, [REOBSERVE, REOBSERVE, TURN_LEFT, BATTLE_OVER])
        self.assertIn(nav.OPTION, shadow[2])
        self.assertEqual(shadow[:2], baseline[:2])
        self.assertTrue(baseline[1])
        # 不触发领奖、重开或精力设置：只多出寻敌记录这一项。
        self.assertEqual(shadow[2] - baseline[2], {nav.OPTION})

    @unittest.skipUnless(HAS_OK, '需要 OK 运行库')
    def test_full_count_also_ends_recording(self):
        config = settings('独立历练')
        config[nav.OPTION] = True
        _, result, shown = play('独立历练', frames('6A 60T'), config=config)
        self.assertIn('目标完成', result)
        self.assertIn('已见完成标记', shown[nav.OPTION])


if __name__ == '__main__':
    unittest.main()
