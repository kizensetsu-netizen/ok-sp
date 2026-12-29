"""用短序列核对入口选择、重复画面和交互次数，不操作窗口。"""
import unittest
from unittest.mock import Mock, patch

import numpy as np

try:
    import cv2
except ModuleNotFoundError:
    cv2 = None

from src.daily_flow.modules import activity_nav as nav


class NavigationTests(unittest.TestCase):
    def run_steps(self, mode, events):
        native, task = Mock(), Mock()
        with patch.object(nav, 'observe', side_effect=events[1:]):
            status = nav.navigate(mode, events[0], task, native, Mock(assert_clear=Mock()), Mock(), Mock(), Mock())
        return native, status

    def test_world_or_open_menu_and_no_reentry_after_fast_travel(self):
        for world in (True, False):
            frames = ([('menu','esc')]*3 if world else []) + [
                ('city',(449,598)), ('hub',(960,412)), ('vine',(786,534)), ('travel',(1618,988)),
                ('menu','esc'), ('approach','w'), ('interact','f'), ('approach','w'),
                ('interact','f'), ('ready',None)]
            native,status = self.run_steps('vine', [event for event in frames for _ in range(2)])
            self.assertIsNone(status)
            self.assertEqual(native.send_reward_esc.call_count, int(world))
            self.assertEqual([c.args[0] for c in native.click_client.call_args_list],
                             ['activity_city','activity_hub','activity_vine','activity_travel'])
            self.assertEqual([c.args[:2] for c in native.activity_keys.call_args_list],
                             [(('w',),.12), (('f',),.06)])

    def test_match_label_and_illustration_in_same_column(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        hits = {'activity_coffee': (183, 784), 'activity_riding': (485, 784), 'activity_vine': (790, 784)}

        def hit(key, *args, **kwargs):
            return hits.get(key)

        for mode, point in (('coffee', (203, 544)), ('vine', (786, 534))):
            with self.subTest(mode=mode), patch.object(nav.ROUTES[mode], 'step', return_value=None):
                def observe():
                    return nav.observe(mode, frame, None, hit)

                self.assertIsNone(observe())
                key = 'activity_'+mode+'_art'
                hits[key] = point
                self.assertIsNone(observe())  # 图案仍被遮罩压暗
                x, y = point
                frame[y-25:y+25, x-25:x+25] = 180
                self.assertEqual(observe(), (mode, point))
                # 只看到目标与中间列时，仍能定位。连中间的标签也消失时禁止操作。
                other = 'activity_vine' if mode == 'coffee' else 'activity_coffee'
                edge = hits.pop(other)
                self.assertEqual(observe(), (mode, point))
                middle = hits.pop('activity_riding')
                self.assertIsNone(observe())
                hits.update({other: edge, 'activity_riding': middle})
                label = hits.pop('activity_'+mode)
                self.assertIsNone(observe())
                hits['activity_'+mode] = label
                hits[key] = (x+100, y)
                self.assertIsNone(observe())
                del hits[key]

    def test_card_waits_for_new_frame_and_never_reuses_old_label(self):
        card = ('vine', (786, 534))
        native, task = Mock(), Mock()
        observations = [None, card, card, card, ('travel', (1618, 988)), ('travel', (1618, 988)), ('ready', None)]
        with patch.object(nav, 'observe', side_effect=observations):
            status = nav.navigate('vine', card, task, native, Mock(assert_clear=Mock()), Mock(), Mock(), Mock())
        self.assertIsNone(status)
        self.assertEqual(task.sleep.call_args_list[0].args, (.70,))
        self.assertEqual([call.args[:2] for call in native.click_client.call_args_list],
                         [('activity_vine', card[1]), ('activity_travel', (1618, 988))])
        native, status = self.run_steps('vine', [('vine', (801, 784))]*2)
        self.assertIn('位置异常', status)
        native.click_client.assert_not_called()

    def test_focus_loss_during_card_animation_never_clicks(self):
        native, guard = Mock(), Mock(side_effect=RuntimeError('失焦'))
        with self.assertRaisesRegex(RuntimeError, '失焦'):
            nav.navigate('coffee', ('coffee', (203, 544)), Mock(), native, Mock(), guard, Mock(), Mock())
        native.click_client.assert_not_called()

    def test_approach_stops_without_interaction_and_no_blind_click(self):
        native,status = self.run_steps('coffee',[('approach','w')]*20)
        self.assertIn('停止前进',status)
        self.assertEqual(native.activity_keys.call_count,8)
        native,status = self.run_steps('vine',[('travel',(1419,990))]*2)
        self.assertIn('位置异常',status)
        native.click_client.assert_not_called()


@unittest.skipIf(cv2 is None, '需要 opencv')
class BrightSkyTests(unittest.TestCase):
    """天空太亮时左上角整块 H 模板没过线。画面用仓库内模板合成，不含游戏截图。"""

    def test_inner_keys_open_menu_and_confirm_activity_markers(self):
        from types import SimpleNamespace as NS
        from tests.test_training_reward_glow import template
        keys = {'sp_auto_'+name: NS(mat=template(name)) for name in ('hud_h', 'hud_tab')}
        from tests.test_combat_task_entry import load_entry
        task = load_entry().BaseSPTask()
        task.executor.feature_set = NS(feature_dict=keys)
        frame = np.zeros((1080, 1920, 3), np.uint8)
        for name, x, y in (('hud_h', 322, 41), ('hud_tab', 1822, 1026)):
            key = keys['sp_auto_'+name].mat
            h, w = key.shape[:2]
            frame[y+4:y+h-4, x+4:x+w-4] = key[4:-4, 4:-4]

        hits = {}
        def hit(name, *args, **kwargs):
            return hits.get(name)

        def match(frame, features, spec, *args):
            return (1838, 104) if spec.name == 'sp_auto_hud_alt' else None

        with patch('src.daily_flow.modules.pc_ui.unique_hit', match):
            for mode in ('coffee', 'vine'):
                self.assertEqual(nav.observe(mode, frame, task, hit), ('menu', 'esc'))
            frame[980:1012] = frame[1022:1054]
            frame[1022:1054] = 0
            self.assertEqual(nav.observe('coffee', frame, task, hit), ('menu', 'esc'))
        for mode, markers, action in (
                ('coffee', dict(coffee_nav_cup=(839, 375), coffee_nav_counter=(837, 433)), ('approach', 'w')),
                ('vine', dict(vine_nav_cards=(944, 266), vine_nav_title=(946, 312)), ('approach', 'w')),
        ):
            hits = markers
            self.assertEqual(nav.observe(mode, frame, task, hit, local_only=True), action, mode)

    def start_from_world(self, border):
        """用真的 run_activity 走到第一次操作。整块模板一律当作没过线，只看补充核对。"""
        from pathlib import Path
        from types import SimpleNamespace as NS
        from src.daily_flow.activities import run_activity
        path = next((Path(__file__).resolve().parents[1]/'assets'/'templates').glob('sp_auto_hud_h_1920x1080_*.png'))
        key = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
        frame = np.full((1080, 1920, 3), 60, np.uint8)
        if border is not None:
            h, w = key.shape[:2]
            frame[41:41+h, 322:322+w] = border
            frame[44:38+h, 325:319+w] = key[3:-3, 3:-3]
        seen, answers = {'sp_auto_hud_tab': (1842, 1038), 'sp_auto_hud_alt': (1838, 104)}, []

        class Player:
            def step(self, frame, task, hit):
                answers.append((hit('hud_h', 310, 25, 365, 88, threshold=.84), hit('menu_anchor', 250, 255, 475, 355)))
                return {'page': 'unknown'}

        from tests.test_combat_task_entry import load_entry
        window, task = NS(hwnd=1), load_entry().BaseSPTask()
        task.sleep = Mock()
        task.check_exit_policy = Mock()
        features = NS(check_size=lambda frame: True, feature_exists=lambda name: True,
                      feature_dict={'sp_auto_hud_h': NS(mat=key)})
        task.executor = NS(method=NS(hwnd_window=window), feature_set=features, _last_frame_time=0)
        task.config = {'总超时（秒）': 60, '末关额外次数': 0, '当前关为末关': False, '通关后进入下一关': False, '领取次数': 0}
        task.ocr = Mock(return_value=[])

        def next_frame():
            task.executor._last_frame_time += 1
            if task.executor._last_frame_time > 6:
                raise StopIteration
            return frame.copy()

        task.next_frame = next_frame
        native = Mock(hwnd_window=window, target=1, size=(1920, 1080))
        match = lambda frame, features, spec, *a, **k: seen.get(spec.name)
        with patch('src.daily_flow.activities.unique_hit', match), patch('src.daily_flow.modules.pc_ui.unique_hit', match):
            with self.assertRaises(StopIteration):
                run_activity(task, native, NS(assert_valid=Mock()), NS(assert_clear=Mock()), 'coffee', Player, ())
        return native, answers

    def test_world_opens_the_menu_once_when_only_the_key_is_readable(self):
        native, answers = self.start_from_world(border=255)
        native.send_reward_esc.assert_called_once()
        point, other = answers[0]
        self.assertTrue(310 <= point[0] < 365 and 25 <= point[1] < 88 and all(type(v) is int for v in point))
        self.assertIsNone(other)    # 只补 H，其他模板没过线照旧算没有

    def test_page_without_the_key_never_gets_input(self):
        native, answers = self.start_from_world(border=None)
        native.send_reward_esc.assert_not_called()
        native.click_client.assert_not_called()
        self.assertEqual(set(answers), {(None, None)})


class CoffeeAlignScenarioTests(unittest.TestCase):
    """合成场景：几何与步长均为假设值，只比较动作序列，不代表实机步长。"""

    def run_case(self, name):
        from tests import coffee_align_sim as sim
        r = sim.run(sim.SCENARIOS[name]())
        self.assertEqual((r['wrong'], r['violations']), (0, 0), (name, r))
        return r

    def test_centered_keeps_original_path(self):
        r = self.run_case('正对')
        self.assertTrue(r['ready'])
        self.assertEqual(r['inputs'], ['w']*6)

    def test_mirrored_offsets_realign_then_approach(self):
        for name, side in (('左偏', 'a'), ('右偏', 'd'), ('左偏丢标恢复', 'a'), ('右偏丢标恢复', 'd')):
            with self.subTest(name=name):
                r = self.run_case(name)
                self.assertTrue(r['ready'], r)
                self.assertEqual(r['inputs'], [side]*3+['w']*6)
        for name, side in (('左偏识别抖动 1 像素', 'a'), ('右偏识别抖动 1 像素', 'd')):
            with self.subTest(name=name):
                r = self.run_case(name)
                self.assertTrue(r['ready'], r)
                self.assertEqual(r['inputs'], [side]*3+['w']*6)
        r = self.run_case('前进中偏出后再对正')
        self.assertTrue(r['ready'], r)
        self.assertEqual(r['inputs'], ['w', 'w', 'w', 'd', 'w', 'w', 'w'])

    def test_no_progress_growth_crossing_and_caps_stop_without_oscillation(self):
        for name, inputs, cause in (
                ('左偏无进展', ['a', 'a'], '无进展'), ('右偏无进展', ['d', 'd'], '无进展'),
                ('左偏偏差增大', ['a'], '偏差增大'), ('右偏偏差增大', ['d'], '偏差增大'),
                ('左偏越过目标', ['a'], '越过正前方'), ('右偏越过目标', ['d'], '越过正前方'),
                ('纠偏步长过小（次数上限）', ['a']*6, '已达 6 次'),
                ('纠偏中长时间丢标', ['a'], '未确认下一步')):
            with self.subTest(name=name):
                r = self.run_case(name)
                self.assertFalse(r['ready'])
                self.assertEqual(r['inputs'], inputs)
                self.assertIn(cause, r['status'])

    def test_jitter_keeps_crossing_growth_and_stall_protection(self):
        from tests import coffee_align_sim as sim
        for lateral, side in ((-1., 'a'), (1., 'd')):
            for kwargs, inputs, cause in (({'strafe_gain': 0.}, [side]*2, '无进展'),
                                          ({'strafe_gain': -1.}, [side], '偏差增大'),
                                          ({'strafe': 2.}, [side], '越过正前方'),
                                          ({'strafe': .06}, [side]*6, '已达 6 次'),
                                          ({'hide_after': {1: 400}}, [side], '未确认下一步')):
                with self.subTest(side=side, **{k: str(v) for k, v in kwargs.items()}):
                    r = sim.run(sim.World(lateral, jitter=True, **kwargs))
                    self.assertEqual((r['wrong'], r['violations']), (0, 0), r)
                    self.assertEqual(r['inputs'], inputs, r)
                    self.assertIn(cause, r['status'])

    def test_wrong_target_or_partial_prompt_never_walks_blind(self):
        for name in ('错列（店名不在杯下）', '远近标记指向两处', '正对但另一套标记指向别处'):
            with self.subTest(name=name):
                r = self.run_case(name)
                self.assertEqual(r['inputs'], [])
                self.assertIn('未确认下一步', r['status'])
        r = self.run_case('只见部分交互提示')
        self.assertEqual(r['inputs'], ['w']*6)   # 部分提示出现后不再前进
        self.assertIn('未确认下一步', r['status'])

    def test_driver_contract_matches_both_input_drivers(self):
        from tests import coffee_align_sim as sim
        for keys, seconds in ((('a',), .12), (('d',), .12), (('w',), .12)):
            self.assertTrue(sim.driver_accepts(keys, seconds), (keys, seconds))
        for keys, seconds in ((('a',), .06), (('d',), .24), (('s',), 1.5), (('a', 'w'), .12)):
            self.assertFalse(sim.driver_accepts(keys, seconds), (keys, seconds))
        try:
            from src.estate_live import LiveInput
        except ModuleNotFoundError:
            return  # 前台驱动依赖 Win32，仅在 Windows 上核对两份规则一致
        # activity_keys 通过类直接调用 LiveInput._guarded_activity_keys，只替换该发送入口。
        with patch.object(LiveInput, '_guarded_activity_keys', return_value=None) as send:
            for keys in (('a',), ('d',), ('w',), ('s',), ('w', 'a')):
                for seconds in (.06, .12, .24):
                    try:
                        LiveInput.activity_keys(object(), keys, seconds, lambda: None)
                        live = True
                    except RuntimeError as exc:
                        self.assertEqual(str(exc), '不支持的操作')
                        live = False
                    self.assertEqual(live, sim.driver_accepts(keys, seconds), (keys, seconds))
        self.assertTrue(send.called)

    def test_align_target_is_ignored_outside_coffee(self):
        events = [('travel', (1618, 988))]*2 + [('align', ('a', 700))]*30
        native, task = Mock(), Mock()
        clock = iter(range(0, 10**6))   # 每次读时钟前进 1 秒，超时后停止
        with patch.object(nav, 'observe', side_effect=events[1:]+[None]*400), \
                patch.object(nav, 'monotonic', lambda: next(clock)):
            status = nav.navigate('vine', events[0], task, native, Mock(assert_clear=Mock()),
                                  Mock(), Mock(), Mock())
        native.activity_keys.assert_not_called()
        self.assertIn('未确认下一步', status)


if __name__ == '__main__':
    unittest.main()
