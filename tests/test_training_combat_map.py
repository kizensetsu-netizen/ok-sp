"""只画几何图形，验证历练战斗小地图到寻敌意图的交接。"""
from itertools import product
from types import SimpleNamespace
import unittest

import cv2
import numpy as np

from src.daily_flow.modules import training_combat_nav as nav
from src.daily_flow.modules.training_combat_map import read_map


def battle(dots=(), arcs=(), heading=0, offset=0):
    # 以 4K 画出双圈、箭头和标记，再和游戏截图一样缩放。
    image = np.zeros((452, 440, 3), np.uint8)
    center = (220+offset, 226)
    cv2.circle(image, center, 172, (24, 32, 46), -1)
    for radius in (162, 170):
        cv2.circle(image, center, radius, (60, 69, 81), 2, cv2.LINE_AA)
    for angle in arcs:
        cv2.ellipse(image, center, (188, 188), angle-90, -17, 17, (105, 223, 249), 5, cv2.LINE_AA)
    for x, y in dots:
        cv2.circle(image, (center[0]+x*2, center[1]+y*2), 10, (94, 211, 254), -1, cv2.LINE_AA)
    rotation = cv2.getRotationMatrix2D((0, 0), -heading, 1)
    tip = [(0, -24), (19, 14), (13, 14), (0, -8), (-13, 14), (-19, 14)]
    tail = [(0, -2), (7, 12), (0, 22), (-7, 12)]
    for shape in (tip, tail):
        points = cv2.transform(np.array([shape], np.float32), rotation)[0]+center
        cv2.fillPoly(image, [points.round().astype(np.int32)], (165, 219, 240), cv2.LINE_AA)
    frame = np.zeros((2160, 3840, 3), np.uint8)
    frame[60:512, 160:600] = image
    return frame


def picture(*dots, arcs=()):
    return cv2.resize(battle(dots, arcs), (1920, 1080), interpolation=cv2.INTER_AREA)


class MapTests(unittest.TestCase):
    def test_bearing_follows_the_camera_not_the_arrow_at_three_sizes(self):
        for heading, size in product((0, 30, -110), ((3840, 2160), (2560, 1440), (1920, 1080))):
            with self.subTest(heading=heading, size=size):
                original = battle([(45, 0)], [-30, 150], heading=heading, offset=10)
                targets = read_map(cv2.resize(original, size, interpolation=cv2.INTER_AREA))
                dot, = [e for e in targets if e.distance is not None]
                self.assertAlmostEqual(dot.distance, 45, delta=1)
                self.assertAlmostEqual(dot.bearing, 90, delta=4)
                left, right = sorted(e.bearing for e in targets if e.distance is None)
                self.assertAlmostEqual(left, -30, delta=4)
                self.assertAlmostEqual(right, 150, delta=4)

    def test_empty_requires_dark_map_double_rim_and_arrow(self):
        self.assertEqual(read_map(picture()), ())
        for radius in (0, 16, 84):
            frame = picture((41, 0))
            if radius:
                cv2.circle(frame, (190, 143), radius, (20, 20, 20), 12 if radius == 84 else -1)
            else:
                frame[90:196, 137:243, 1] = 220
            self.assertIsNone(read_map(frame))

    def test_flares_leaves_and_orange_dot(self):
        frame = picture()
        frame[80:110, 142:208, 2] = 195
        cv2.line(frame, (154, 94), (205, 115), (60, 129, 205), 1)
        cv2.ellipse(frame, (240, 170), (8, 4), 40, 0, 360, (61, 131, 165), -1)
        cv2.ellipse(frame, (190, 143), (94, 94), 0, -22, 22, (220, 240, 255), 3)
        self.assertEqual(read_map(frame), ())
        cv2.circle(frame, (140, 143), 5, (55, 128, 201), -1)
        dot, = read_map(frame)
        self.assertAlmostEqual(dot.bearing, -90, delta=2)
        self.assertAlmostEqual(dot.distance, 50, delta=1)

    def test_touching_dots_and_partial_cover(self):
        frame = picture((20, -52), (30, -52))
        self.assertEqual(len(read_map(frame)), 2)
        frame[129:132, 191:195] = (55, 128, 201)
        self.assertIsNone(read_map(frame))

    def test_white_arc_against_glare_needs_yellow_edges(self):
        frame = picture()
        for radius in (94, 99):
            cv2.ellipse(frame, (190, 143), (radius, radius), 0, -25, 25, (250, 254, 255), 4)
        self.assertEqual(read_map(frame), ())
        for start in (-25, 10):
            cv2.ellipse(frame, (190, 143), (99, 99), 0, start, start+15, (105, 240, 254), 4)
        arc, = read_map(frame)
        self.assertIsNone(arc.distance)
        self.assertAlmostEqual(arc.bearing, 90, delta=3)


class MapReplayTests(unittest.TestCase):
    def test_search_contact_gap_loss_and_return_with_mirror(self):
        empty, left, close = picture(), picture((-50, 0)), picture((15, 0), (-45, 0))
        far, both = picture(arcs=[90]), picture((55, 0), (-55, 0))
        blank = np.zeros_like(empty)
        sequence = [empty, left, left, blank, left, left, left, close, blank, close,
                    empty, both, far, far, far, close, left]
        for flip in (False, True):
            notes = []
            shadow = nav.ShadowRecorder(SimpleNamespace(info_set=lambda _, text: notes.append(text)))
            observations = []
            for i, frame in enumerate(sequence):
                if flip:
                    frame = frame.copy()
                    frame[30:256, 80:300] = cv2.flip(frame[30:256, 80:300], 1)
                page = 'settlement' if i == len(sequence)-1 else 'combat'
                shadow.record(dict(page=page, frame=frame), i*.1)
                observations.append(shadow.seeker.last)
            result = nav.replay(observations)
            turn, back = (nav.TURN_RIGHT, nav.TURN_LEFT) if flip else (nav.TURN_LEFT, nav.TURN_RIGHT)
            wait, near = nav.REOBSERVE, nav.HAND_BACK
            self.assertEqual(result['intents'], [wait]*6+[turn, near, wait, near]+[wait]*4+
                             [back, near, nav.BATTLE_OVER])
            self.assertEqual(result['found'], 2)
            self.assertEqual(result['longest_no_progress'], 0)
            self.assertEqual(result['actions'], [(7, turn), (15, back)])
            self.assertEqual([t for t in notes if t.startswith('计划')],
                             ['计划右转', '计划左转'] if flip else ['计划左转', '计划右转'])
            self.assertIn('入场', result['reasons'][0])
            self.assertIn('读不清', result['reasons'][8])
            self.assertIn('换波', result['reasons'][10])
            self.assertIn('冲突', result['reasons'][11])
            self.assertEqual(nav.mirror(observations[8]), observations[8])

    def test_unreadable_frame_does_not_extend_search_or_confirm_progress(self):
        observations = [nav.Observation(i*.1, i+1, 'combat', enemies=(.5,)) for i in range(3)]
        observations.extend([nav.Observation(1.2, 4, 'combat', enemies=None),
                             nav.Observation(2., 5, 'combat', enemies=None)])
        result = nav.replay(observations, nav.Limits(search_seconds=2))
        self.assertEqual(result['longest_no_progress'], 1)
        self.assertEqual(result['final'].action, nav.STOP)
        self.assertIn('寻敌超时', result['final'].reason)

    def test_dot_precedes_arc_and_defence_interrupts(self):
        frame = picture((-45, 0), arcs=[90])
        shadow = nav.ShadowRecorder(SimpleNamespace(info_set=lambda *_: None))
        states = [{}, {}, dict(parry=True), {}, {}, dict(dodge=True), {}, {}, {}]
        actions = [shadow.record(dict(page='combat', frame=frame, **state), i*.1).action
                   for i, state in enumerate(states)]
        self.assertEqual(actions, [nav.REOBSERVE, nav.REOBSERVE, nav.YIELD]*2+
                         [nav.REOBSERVE, nav.REOBSERVE, nav.TURN_LEFT])

    def test_front_arc_is_never_contact_and_unknown_page_breaks_confirmation(self):
        notes = []
        shadow = nav.ShadowRecorder(SimpleNamespace(info_set=lambda _, text: notes.append(text)))
        frame = picture(arcs=[0])
        pages = ['combat', 'combat', 'unknown', 'combat', 'combat', 'combat']
        actions = [shadow.record(dict(page=page, frame=frame), i*.1).action for i, page in enumerate(pages)]
        self.assertEqual(actions, [nav.REOBSERVE]*5+[nav.STEP])
        self.assertEqual(notes[-1], '计划短走')
