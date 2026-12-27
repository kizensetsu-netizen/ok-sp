"""由录像测小地图参数（#188）。录像由代码画出，参数对被测代码隐藏；不代表游戏内效果。"""
import contextlib
import io
import json
from math import cos, hypot, pi, radians, sin
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow.modules.exploration import calibrate as cal
from src.daily_flow.modules.exploration.geo import angle_diff
from src.daily_flow.modules.exploration.locate import Match
from src.daily_flow.modules.exploration.replay import synthetic_map
from tests.test_explore_map import write_pack
from tools import explore_replay

BOX = 241


def recording(ground, *, center=(131, 112), outer=80, scale=1.2, rotates=True, start=(420, 330), opacity=1.0,
              turn=True, walk=True, bend=90, covered=0, frames=22, seed=1, facing=40.0):
    """先原地转镜头，再走一个直角弯。场景另取一张地图并逐帧移动，圆边、图标、箭头和文字条都画在上面。"""
    rng = np.random.default_rng(seed)
    scene = synthetic_map(99)
    yy, xx = np.mgrid[:BOX, :BOX].astype(np.float32)
    dx, dy = xx - center[0], yy - center[1]
    inside = np.hypot(dx, dy)
    (u, v), heading, way = start, facing, 0.3
    for i in range(frames):
        if i < frames // 2:
            heading += 18 if turn else 0
        elif walk:
            if i == frames * 3 // 4:
                way += radians(bend)
                heading += bend if turn else 0
            u, v = u + 6 * cos(way), v + 6 * sin(way)
        a = radians(heading) if rotates else 0.0
        mapped = cv2.remap(ground, u - .5 + scale * (cos(a) * dx - sin(a) * dy), v - .5 + scale * (sin(a) * dx + cos(a) * dy),
                           cv2.INTER_LINEAR, borderValue=30).astype(np.float32)
        behind = scene[40 + 5 * i:40 + 5 * i + BOX, 30 + 11 * i:30 + 11 * i + BOX].astype(np.float32)
        image = np.where(inside <= outer, mapped * opacity + behind * (1 - opacity), behind)
        image[(inside > outer) & (inside <= outer + 3)] = 210
        for k in range(4):
            at = 2 * pi * k / 4 + .4 - a
            cv2.circle(image, (int(center[0] + outer * .6 * cos(at)), int(center[1] + outer * .6 * sin(at))), 4, 245, -1)
        cv2.rectangle(image, (center[0] - 30, int(center[1] + outer * .7)), (center[0] + 25, int(center[1] + outer * .7) + 12), 235, -1)
        cv2.circle(image, center, 6, 250, -1)
        if covered:
            image[:, :covered] = 60
        yield 1 + i / 5, np.clip(image + rng.normal(0, 3, image.shape), 0, 255).astype(np.uint8)


class CalibrateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name, value in (('MAX_FRAMES', 16), ('TRIED', 2)):  # 减少计算量，规则不变
            less = patch.object(cal, name, value)
            less.start()
            cls.addClassCleanup(less.stop)
        cls.ground = synthetic_map(1)
        cls.features = cal.FeatureMap(cls.ground)
        found, view = {}, cls.features.view

        def once(stamp, crop):  # 多个用例用同一段录像，相同画面只配对一次
            key = stamp, crop.tobytes()
            if key not in found:
                found[key] = view(stamp, crop)
            return found[key]
        cls.features.view = once

    def measure(self, **kw):
        return cal.calibrate(recording(self.ground, **kw), self.ground, self.features)

    def check(self, result, center, outer, scale):
        self.assertTrue(result.complete, result.notes)
        self.assertEqual((result.missing, result.rotates), ([], True))
        self.near(result, result.center, result.outer, result.inner, center, outer, scale)
        self.assertIn('试定位 2 帧', result.notes['定位'])

    def near(self, result, at, radius, inner, center, outer, scale):
        self.assertLessEqual(hypot(at[0] - center[0], at[1] - center[1]), 2.5)
        self.assertTrue(outer - 8 <= radius <= outer + 2, radius)
        self.assertTrue(4 <= inner <= 14, inner)
        self.assertLess(abs(result.scale / scale - 1), .015)

    def check_no_turn(self, result, center, outer, scale):
        """没有看到转动：比例照常给出，圆只列为未确认，从不写「不转」。"""
        self.assertEqual((result.center, result.outer, result.rotates, result.complete), (None, None, None, False))
        self.near(result, result.guess[:2], *result.guess[2:], center, outer, scale)
        self.assertEqual(result.missing, [cal.NO_TURN])
        report = explore_replay.calibrated(result, (0, 0))
        self.assertEqual((report['rotates'], report['center'], 'next' in report), ('无法判断', '无法判断', False))
        self.assertIn('没有得到核对', report['unconfirmed']['note'])

    def test_turning_and_fixed_maps(self):
        turning = self.measure()
        self.check(turning, (131, 112), 80, 1.2)
        self.assertNotIn('接受 0 帧', turning.notes['定位'])
        self.check_no_turn(self.measure(rotates=False, center=(110, 125), outer=95, scale=.8, seed=2), (110, 125), 95, .8)

    def test_half_transparent_map(self):
        self.check(self.measure(opacity=.65, seed=3), (131, 112), 80, 1.2)

    def test_averaging_is_tried_when_single_frames_fail(self):
        samples = list(recording(self.ground, rotates=False, opacity=.6, walk=False, frames=30))
        single, real = {crop.tobytes() for _, crop in samples}, self.features.view
        with patch.object(self.features, 'view', lambda t, c: None if c.tobytes() in single else real(t, c)):
            result = cal.calibrate(samples, self.ground, self.features)
        self.assertIn('半透明', result.notes['平均'])
        self.assertLess(abs(result.scale / 1.2 - 1), .015)
        self.assertIsNone(result.center)  # 站着不动时圆心没有得到核对

    def test_unusable_recordings_give_no_values(self):
        rng = np.random.default_rng(4)
        noise = [(1 + i / 5, cv2.resize(rng.integers(0, 255, (30, 30), np.uint8), (BOX, BOX))) for i in range(20)]
        black = [(1 + i / 5, np.zeros((BOX, BOX), np.uint8)) for i in range(20)]
        elsewhere = recording(synthetic_map(50), seed=5)
        for name, samples in (('噪声', noise), ('黑屏', black), ('地图外', elsewhere), ('没有画面', []),
                              ('太短', recording(self.ground, frames=6))):
            with self.subTest(name):
                result = cal.calibrate(samples, self.ground, self.features)
                self.assertEqual((result.center, result.outer, result.inner, result.scale, result.rotates), (None,) * 5)
                self.assertIn('结论', result.notes)
                self.assertIsNone(result.guess)
                self.assertIn('太少', result.missing[0])

    def test_turning_is_unknown_without_the_right_movement(self):
        # 没转过方向：上方恒定可能只是没转，不能断定。
        for name, kw in (('地图会转但没转', dict(turn=False)), ('不转，走了弯路', dict(rotates=False)),
                         ('不转且没走动', dict(rotates=False, walk=False))):
            with self.subTest(name):
                self.assertIsNone(self.measure(**kw).rotates)

    def test_unseen_turning_is_never_called_fixed(self):
        # 会转的地图恰好一直朝北、转过的画面没对上，都和「地图不转」看起来一样：从不断定不转。
        noise = np.random.default_rng(8).integers(0, 255, (BOX, BOX), np.uint8)
        north = list(recording(self.ground, facing=0.0, turn=False))
        for name, samples in (('一直朝北', north), ('转过的没对上', north[:8] + [(t, noise) for t, _ in north[8:12]] + north[12:]),
                              ('确实不转', list(recording(self.ground, rotates=False)))):
            with self.subTest(name):
                self.check_no_turn(cal.calibrate(samples, self.ground, self.features), (131, 112), 80, 1.2)

    def test_zoom_change_in_the_middle_is_reported(self):
        def clip(second):  # 22 帧里有几帧是另一个缩放
            other = list(recording(self.ground, scale=1.6))
            return [other[i] if i in second else s for i, s in enumerate(recording(self.ground))]
        for second, matched in ((range(18, 22), True), (range(11, 22), False)):
            with self.subTest(len(second)):
                result = cal.calibrate(clip(second), self.ground, self.features)
                self.assertEqual((result.scale, result.complete, result.matched > 0), (None, False, matched))
                self.assertIn('缩放变了', '；'.join(result.missing))
        # 录像结尾打开大地图也是另一个比例，但占满整个画面，不算缩放变化。
        big = self.ground[100:100 + 2 * BOX, 200:200 + 2 * BOX]
        opened = cv2.resize(big, (BOX, BOX), interpolation=cv2.INTER_AREA)
        samples = [(t, opened if i >= 18 else crop) for i, (t, crop) in enumerate(recording(self.ground))]
        self.check(cal.calibrate(samples, self.ground, self.features), (131, 112), 80, 1.2)

    def test_inner_radius_always_covers_the_arrow(self):
        with patch.object(cal, '_shape', return_value=(131, 112, 78, 2, .9, 0, 10)):
            self.assertEqual(self.measure().inner, 6)

    def test_seen_turning_beats_a_north_majority(self):
        still = list(recording(self.ground, turn=False, walk=False, facing=0.0, frames=6))
        turning = [(t + 1.2, c) for t, c in recording(self.ground, walk=False, facing=20.0, frames=8)][:4]
        north = [(t + 2, c) for t, c in recording(self.ground, turn=False, facing=0.0, frames=18)]
        result = cal.calibrate(still + turning + north[3:], self.ground, self.features)
        self.assertIs(result.rotates, True, result.notes)
        # 只有一帧转过，不足以断定会转，圆心也没有得到核对。
        result = cal.calibrate(still[:3] + turning[:1] + north[3:15], self.ground, self.features)
        self.assertEqual((result.rotates, result.center), (None, None), result.notes)

    def test_long_recording_asks_to_cut_it_to_the_turn(self):
        """60 秒里只在第 2～10 秒转镜头：均匀抽取的画面相隔太久。不猜，请玩家截短；截短后能测出。"""
        def shot(i):  # 每秒 5 帧；转一整圈共 40 帧，之后慢慢往前走
            return next(crop for _, crop in recording(self.ground, start=(420 + max(0, i - 50) / 3, 330), turn=False, frames=1,
                                                      seed=i % 20, facing=9 * min(max(i - 10, 0), 40)))
        samples = [(1 + i / 5, shot(i)) for i in range(300)]
        result = cal.calibrate(samples, self.ground, self.features)
        self.assertFalse(result.complete, result.notes)
        self.assertEqual((result.center, result.rotates), (None, None), result.notes)
        self.assertEqual(result.missing[0], cal.CUT_SHORT)
        result = cal.calibrate(samples[:100], self.ground, self.features)
        self.assertIs(result.rotates, True, result.notes)
        self.assertNotIn(cal.CUT_SHORT, result.missing)
        for few in (samples[50:210], [(i * 2.0, crop) for i, (_, crop) in enumerate(samples[60:72])]):  # 32 秒；只有 12 帧但相隔 2 秒
            with patch.object(cal, 'MAX_FRAMES', 30):  # 用实际的抽取数，时长上限才对得上
                result = cal.calibrate(few, self.ground, self.features)
            self.assertIsNone(result.rotates)
            self.assertNotIn(cal.CUT_SHORT, result.missing)

    def test_too_little_turning_says_what_to_record(self):
        # 只转了 10 度：形状看得清，但圆心没有核对，只能列为未确认，并说明还要录什么。
        samples = [(1 + i / 5, next(crop for _, crop in recording(self.ground, start=(420 + 2 * i, 330), turn=False, frames=1, seed=i,
                                                           facing=40 + i / 2))) for i in range(20)]
        result = cal.calibrate(samples, self.ground, self.features)
        self.assertEqual((result.center, result.outer, result.inner, result.rotates, result.complete), (None,) * 4 + (False,))
        self.assertLess(abs(result.scale / 1.2 - 1), .015)
        self.assertLessEqual(hypot(result.guess[0] - 131, result.guess[1] - 112), 2.5)
        self.assertEqual(result.missing, ['转动太少：' + cal.TURN_MORE])
        report = explore_replay.calibrated(result, (1000, 20))
        self.assertEqual((report['center'], report['rotates'], report['record_next']), ('无法判断', '无法判断', result.missing))
        self.assertIn('没有得到核对', report['unconfirmed']['note'])
        self.assertLessEqual(hypot(report['unconfirmed']['center'][0] - 1131, report['unconfirmed']['center'][1] - 132), 3)
        self.assertNotIn('next', report)

    def test_shape_is_unknown_when_part_is_hidden_or_outside(self):
        opened = [(1 + i / 5, self.ground[200 + 6 * i:441 + 6 * i, 300 + 5 * i:541 + 5 * i].copy()) for i in range(30)]
        for name, samples in (('会转，遮住一半', recording(self.ground, covered=105)),
                              ('不转，遮住一侧', recording(self.ground, rotates=False, covered=78)),
                              ('不转，遮住一半', recording(self.ground, rotates=False, covered=105)),
                              ('超出范围', recording(self.ground, center=(50, 112))), ('一直开着大地图', opened)):
            with self.subTest(name):
                result = cal.calibrate(samples, self.ground, self.features)
                self.assertGreaterEqual(result.matched, cal.MIN_FRAMES)
                self.assertEqual((result.center, result.outer, result.inner, result.scale, result.rotates), (None,) * 5)

    def test_plain_water_is_not_taken_for_the_edge(self):
        # 小地图左侧一直是没有纹理的水面：看不出吻合，但不能把圆推向右边。
        for shift in (0, 25, 45):
            sea = self.ground.copy()
            sea[:, :350 + shift] = 90
            result = cal.calibrate(recording(sea, rotates=False, start=(420, 250)), sea)
            with self.subTest(shift=shift):
                if result.center is not None:
                    self.assertLessEqual(hypot(result.center[0] - 131, result.center[1] - 112), 3)

    def test_center_needs_the_turning_point_to_agree(self):
        with patch.object(cal, '_pivots', return_value=np.array([(140.0, 112.0)] * 6)):
            result = self.measure()
        self.assertEqual((result.center, result.outer, result.rotates), (None, None, None))
        self.assertIsNotNone(result.scale)
        self.assertIn('未得到核对', result.notes['转动'])
        self.assertIn('站着不动', result.missing[0])
        self.assertLessEqual(hypot(result.guess[0] - 131, result.guess[1] - 112), 2.5)

    def test_turning_needs_enough_turn_and_enough_pivots(self):
        with patch.object(cal, 'TURN_SEEN', 181.0):
            self.assertIsNone(self.measure().rotates)
        for good, bad, known in ((2, 0, None), (3, 0, True), (3, 3, True), (3, 4, None)):
            points = np.array([(131.0, 112.0)] * good + [(60.0, 60.0)] * bad)
            with patch.object(cal, '_pivots', return_value=points):
                self.assertIs(self.measure().rotates, known)

    def test_locator_must_agree_with_the_measured_center(self):
        class Elsewhere:
            def __init__(self, *args):
                pass

            def locate(self, crop):
                return Match('ok', (420.0 + 40, 330.0), 0.0, .9, .3, 1.0)
        with patch.object(cal, 'Matcher', Elsewhere):
            result = self.measure()
        self.assertEqual((result.center, result.outer, result.inner, result.complete), (None, None, None, False))
        self.assertIn('不一致', result.notes['定位'])
        self.assertIsNone(result.guess)
        self.assertIn('不一致', result.missing[0])

    def test_scale_must_beat_nearby_scales_and_be_steady(self):
        with patch.object(cal, '_mean_inside', side_effect=[.5, .5, .51, .5, .5]):
            self.assertIsNone(self.measure().scale)
        steady = self.features.view

        def split(stamp, crop):  # 两组画面各自一致，但比例不同
            view = steady(stamp, crop)
            return view and cal.View(stamp, crop, view.matrix * (1 + .2 * (int(stamp * 5) % 2)), view.inliers, view.points)
        with patch.object(self.features, 'view', split):
            self.assertEqual(self.measure().matched, 0)

        def odd(stamp, crop):  # 个别帧比例不对：只丢掉这些帧
            view = steady(stamp, crop)
            wrong = view is not None and int(stamp * 5) % 8 == 0
            return cal.View(stamp, crop, view.matrix * 1.5, view.inliers, view.points) if wrong else view
        with patch.object(self.features, 'view', odd):
            result = self.measure()
        self.assertTrue(cal.MIN_FRAMES <= result.matched < cal.MAX_FRAMES, result.matched)
        self.assertLess(abs(result.scale / 1.2 - 1), .015)

        def drifting(stamp, crop):
            view = steady(stamp, crop)
            if view is None:
                return None
            return cal.View(stamp, crop, view.matrix * (1 + .009 * (int(stamp * 5) % 4)), view.inliers, view.points)
        with patch.object(self.features, 'view', drifting), \
                patch.object(cal, '_shape', return_value=(131, 112, 78, 8, .9, 0, 10)), \
                patch.object(cal, '_mean_inside', side_effect=[.3, .3, .9, .3, .3]):
            result = self.measure()
        self.assertIsNone(result.scale)
        self.assertIn('吻合程度 0.90', result.notes['比例'])

    def test_equally_good_second_place_is_rejected(self):
        # 裁图左右两半来自地图上不同的地方，不能只挑其中一处。
        a, b = self.ground[200:420, 200:320], self.ground[400:620, 700:820]
        self.assertIsNone(self.features.view(1.0, np.hstack([a, b])))
        view = self.features.view(1.0, self.ground[200:420, 200:440])
        self.assertLess(hypot(*(view.at((0, 0)) - (200.5, 200.5))), .5)
        self.assertLess(angle_diff(view.rotation, 0), .5)

    def test_every_shape_rule_is_needed(self):
        samples = list(recording(self.ground))
        for name, shape, used in (('都合格', (.76, 0, 8), True), ('圆内不够吻合', (.74, 0, 8), False),
                                  ('圆外也吻合', (.9, 1, 8), False), ('边界看不清', (.9, 0, 7), False)):
            with self.subTest(name), patch.object(cal, '_shape', return_value=(131, 112, 78, 8, *shape)):
                result = cal.calibrate(samples, self.ground, self.features)
                self.assertEqual((result.center is not None, result.scale is not None), (used, used))
        good = 131, 112, 78, 8, .9, 0, 10
        for name, shapes in (('两半圆心不同', (good, good, (135, *good[1:]))), ('两半半径不同', (good, good, (131, 112, 74, *good[3:]))),
                             ('圆伸出画面', ((131, 112, 111, *good[3:]),) * 3)):
            with self.subTest(name), patch.object(cal, '_shape', side_effect=shapes):
                self.assertIsNone(cal.calibrate(samples, self.ground, self.features).center)
        views = [self.features.view(*s) for s in samples[:6]]
        self.assertIsNotNone(cal._shape(views, self.ground))
        agree, known = cal._agreement(views, self.ground)
        with patch.object(cal, '_agreement', return_value=(agree * .2, known)):
            self.assertIsNone(cal._shape(views, self.ground))

    def test_circle_ignores_places_without_texture(self):
        yy, xx = np.mgrid[:BOX, :BOX]
        inside = np.hypot(xx - 120, yy - 110) <= 70
        known = (xx > 85) | ~inside  # 圆内左侧是水面，比不出来
        x, y, radius = cal._circle(np.where(inside & known, .8, 0.0).astype(np.float32), known, .8)
        self.assertLessEqual(max(hypot(x - 120, y - 110), abs(radius - 70)), 3, (x, y, radius))

    def test_feature_seen_twice_on_the_map_is_not_used(self):
        rng = np.random.default_rng(6)
        rows = np.abs(rng.normal(0, 1, (6, 128))).astype(np.float32)
        rows[1] = rows[0] + .01  # 地图上两处几乎一样
        features = cal.FeatureMap.__new__(cal.FeatureMap)
        features.descriptors = cal._root(rows)
        nearest, clear = features._pairs(cal._root(rows[[0, 3]] + rng.uniform(0, .2, (2, 128)).astype(np.float32)))
        self.assertEqual((nearest[1], clear.tolist()), (3, [False, True]))

    def test_matches_crowded_on_one_icon_are_not_used(self):
        rng = np.random.default_rng(7)
        for width, used in ((10, False), (90, True)):
            screen = (100 + rng.uniform(0, width, (30, 2))).astype(np.float32)
            self.assertEqual(cal.FeatureMap._fit(screen, screen * 1.3 + 50) is not None, used)


class CalibrateToolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = explore_replay.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def test_values_come_back_in_frame_coordinates(self):
        ground = synthetic_map(1)
        folder = self.tmp / 'frames'
        folder.mkdir()
        for i, (_, crop) in enumerate(recording(ground, frames=30)):
            frame = np.zeros((1080, 1920, 3), np.uint8)
            frame[20:20 + BOX, 1500:1500 + BOX] = crop[..., None]
            (folder / f'{i:03}.png').write_bytes(cv2.imencode('.png', frame)[1].tobytes())
        root = write_pack(self.tmp)
        args = ('calibrate', folder, '--pack', root, '--fps', 5, '--near', 1640, 125, '--within', 130)
        with patch.object(explore_replay.packs, 'load_ground', return_value=ground):
            code, out, err = self.call(*args)
        result = json.loads(out)
        self.assertEqual((code, err, result['complete'], result['rotates']), (0, '', True, True))
        self.assertLessEqual(hypot(result['center'][0] - 1631, result['center'][1] - 132), 2.5)
        self.assertIn(f"--center {result['center'][0]}", result['next'])
        self.assertIn('--rotates', result['next'])
        self.assertFalse({'unconfirmed', 'record_next'} & set(result))
        with patch.object(explore_replay.packs, 'load_ground', return_value=synthetic_map(50)):
            code, out, _ = self.call(*args)
        result = json.loads(out)
        self.assertEqual((code, result['complete'], result['center'], result['scale']), (1, False, '无法判断', '无法判断'))
        self.assertNotIn('next', result)
        self.assertNotIn('unconfirmed', result)
        self.assertTrue(result['record_next'])
        self.assertNotIn(self.tmp.name, out)

    def test_bad_position_is_reported(self):
        frames = [(i, i / 10, np.zeros((1080, 1920, 3), np.uint8)) for i in range(5)]
        origin, samples = explore_replay.calibration_samples(iter(frames), (1900, 10), 100)
        self.assertEqual((origin, samples[0][1].shape, len(samples)), ((1719, 0), (201, 201), 3))
        for near, within in (((1920, 5), 100), ((5, 5), 20), ((5, 5), 500)):
            with self.assertRaises(explore_replay.ReplayError):
                explore_replay.calibration_samples(iter(frames), near, within)
        with patch.object(explore_replay, 'CALIBRATE_FRAMES', 2), self.assertRaises(explore_replay.ReplayError):
            explore_replay.calibration_samples(iter(frames), (300, 300), 100)


if __name__ == '__main__':
    unittest.main()
