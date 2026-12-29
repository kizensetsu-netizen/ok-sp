"""用画出来的街巷和方位圈核对大图定位。"""
from math import dist
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow.modules import herd_goal, herd_map as view, herd_routes, herd_vision
from src.resolution import normalize_frame


def streets():
    image = np.full((360, 400, 3), (105, 115, 125), np.uint8)
    for x, y in ((112, 115), (190, 111), (125, 194), (240, 155), (195, 219), (260, 229)):
        cv2.rectangle(image, (x, y), (x+38, y+48), (43, 54, 66), -1)
        cv2.rectangle(image, (x-3, y-4), (x+31, y+41), (59, 95, 142), -1)
    cv2.line(image, (90, 242), (311, 85), (150, 155, 159), 6)
    return image


def mini(image, point, yaw):
    turn = cv2.getRotationMatrix2D(point, yaw, view.SCALE)
    turn[:, 2] += 101-point[0], 102-point[1]
    small = cv2.warpAffine(image, turn, (210, 210))
    for a in range(0, 360, 90):
        angle = np.radians(a-yaw)
        at = round(101+79*np.sin(angle)), round(102-79*np.cos(angle))
        cv2.circle(small, at, 9, (25,)*3, -1)
        cv2.circle(small, at, 4, (155,)*3, -1)
    cv2.circle(small, (101, 102), 11, (133, 232, 253), -1)
    cv2.rectangle(small, (115, 62), (129, 78), (220, 130, 35), -1)
    return cv2.resize(small, (420, 420))


def star(image, x, y):
    for w, h in ((14, 18), (7, 9)):
        shape = [(0, -h), (4, -6), (w, 0), (4, 6), (0, h), (-4, 6), (-w, 0), (-4, -6)]
        cv2.polylines(image, [np.int32(shape)+(x, y)], True, (238,)*3, 2)
    cv2.polylines(image, [np.int32([(-8, 4), (0, 24), (8, 4)])+(x, y)], False, (235,)*3, 2)
    cv2.circle(image, (x, y), 3, (241, 159, 54), -1)


class MapTests(unittest.TestCase):
    def test_panel_captured_after_selection_before_departure(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        here = herd_vision.Area((810, 548), 2, True)
        calls = []

        def offered(f):
            calls.append('核对面板')
            f[540, 960] = 82
            return '前往', (1492, 987)

        def depart(*args):
            calls.append(args)
            frame[:] = 0
            self.assertEqual(run.map_image.shape, (1080, 1320, 3))
            self.assertEqual(run.map_image[540, 960, 0], 82)

        def wait(read, *_):
            return next(found for _ in range(3) if (found := read(frame)) is not None)

        run = NS(wait=wait, task=None, offered=offered, depart=depart, wanted=lambda kind, names: (kind, names), missed_roads=[])
        with (patch.object(herd_vision, 'panel', lambda *_: True), patch.object(herd_vision, 'areas', lambda f: (here,)),
              patch.object(herd_routes, 'words', lambda *_: [('临河区', (800, 500))])):
            self.assertTrue(herd_goal.pick(run, '狼人'))
        self.assertEqual((run.road, run.destination), (('狼人', [['临河区', -10, -48]]), ('狼人', here)))
        self.assertEqual(calls, ['核对面板', ('前往', (1492, 987))])

    def test_pin_and_overlays_at_three_sizes(self):
        image = np.full((1080, 1920, 3), (103, 116, 125), np.uint8)
        cv2.line(image, (625, 280), (662, 280), (210, 225, 244), 3)
        star(image, 722, 414)
        for size in ((3840, 2160), (2560, 1440), (1920, 1080)):
            with self.subTest(size=size):
                pic = view.capture(normalize_frame(cv2.resize(image, size)))
                self.assertEqual(view.pins(pic), [(722, 414)])
                mask = view.cover(pic)
                self.assertTrue(mask[280, 640] and mask[414, 722] and mask[500:705, :605].all())
                self.assertFalse(mask[350, 700] or mask[800, 900])

    def test_north_up_registration_turns_and_stays_local(self):
        image = streets()
        shots = [mini(image, p, yaw) for p, yaw in [((200, 180), -35), ((208, 184), 102), ((252, 179), 0)]]
        cv2.circle(image, (172, 162), 10, (254,)*3, -1)
        locator = view.Locator(image, view.icons(image), [(192, 174)])
        for i, (x, y, yaw) in enumerate(((200, 180, -35), (208, 184, 102))):
            at = locator.find(shots[i], i*.8)
            self.assertIsNotNone(at)
            self.assertLess(dist(at[:2], (x, y)), 2)
            self.assertAlmostEqual(at[2], yaw, delta=2)
        previous = locator.last
        self.assertIsNone(locator.find(shots[2], 1.6))
        self.assertEqual(locator.last, previous)

    def test_last_position_outside_padded_map(self):
        image = streets()
        locator = view.Locator(image, view.icons(image), [])
        shot = mini(image, (200, 180), 0)
        high, wide = image.shape[:2]
        for point in ((-100, 180), (200, -100), (wide+400, 180), (200, high+400)):
            with self.subTest(point=point):
                locator.last = point
                self.assertIsNone(locator.find(shot, 3))
                self.assertEqual(locator.last, point)

    def test_no_fix_on_blank_or_two_identical_streets(self):
        image = streets()
        pair = np.hstack([image, image])
        shot = mini(image, (200, 180), 0)
        mask = view.icons(pair)
        self.assertIsNotNone(view.Locator(pair, mask, [(200, 180)]).find(shot, 0))
        locator = view.Locator(pair, mask, [(200, 180), (600, 180)])
        self.assertIsNone(locator.find(shot, 0))
        self.assertIsNone(locator.find(np.zeros((420, 420, 3), np.uint8), 1))
        self.assertIsNone(locator.last)
