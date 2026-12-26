"""用画出来的街区检查小地图和路线。"""
import math
import unittest

import cv2
import numpy as np

from src.daily_flow.modules import street_vision as sv
from src.daily_flow.modules.marker_vision import MAP_METRES
from src.daily_flow.modules.street_map import BLOCKED, CELL, FREE, RADIUS, UNKNOWN, plan, read
from tests.test_street_ground import pulse
from tests.test_street_vision import street as ring_screen


def street():
    image = np.zeros((420, 420, 3), np.uint8)
    cv2.circle(image, (202, 205), 162, (49, 45, 44), -1)
    cv2.circle(image, (202, 205), 162, (126, 164, 186), 4)
    for x in (90, 246):
        cv2.rectangle(image, (x, 110), (x+68, 300), (68, 95, 111), -1)
        cv2.rectangle(image, (x, 110), (x+68, 300), (136, 169, 180), 3)
    arrow(image)
    return image


def arrow(image):
    cv2.fillPoly(image, [np.int32([(202, 176), (223, 221), (202, 209), (181, 221)])], (177, 239, 252))


def blank():
    return np.full((2*RADIUS+1,)*2, FREE, np.uint8)


class ReadTest(unittest.TestCase):
    def test_white_tint_does_not_turn_a_roof_into_a_road(self):
        for light in (.3, .4):
            image = street()
            y, x = np.ogrid[:420, :420]
            inside = np.hypot(x-105, y-180) <= 136
            image[inside] = image[inside]+(255-image[inside])*light
            cv2.circle(image, (105, 180), 136, (245,)*3, 4)
            arrow(image)
            grid = read(image)
            self.assertEqual(grid[RADIUS, RADIUS-35], BLOCKED)
            self.assertEqual(grid[RADIUS-35, RADIUS], FREE)

    def test_quest_circle_across_the_road_and_a_roof(self):
        for light in (.55, .95):
            image = street()
            pulse(image, (246, 179), 38, light, 2)
            arrow(image)
            for h in (2160, 1440, 1080):
                with self.subTest(light=light, h=h):
                    frame = ring_screen((h*16//9, h), sv.RED, 40, 14, 20)
                    disc = frame[40:250, 90:300]
                    size = round(420*h/2160)
                    small = cv2.resize(image, (size, size), interpolation=cv2.INTER_AREA)
                    small = cv2.resize(small, (210, 210), interpolation=cv2.INTER_AREA)
                    y, x = np.ogrid[:210, :210]
                    inside = np.hypot(x-101, y-102) < 75
                    disc[inside] = small[inside]
                    grid = read(frame)
                    self.assertIsNotNone(grid)
                    self.assertEqual(grid[RADIUS-20, RADIUS+36], BLOCKED)
                    self.assertTrue((grid[RADIUS-52:RADIUS-15, RADIUS] == FREE).all())
                    self.assertAlmostEqual(plan(grid, 0, 26).heading, 0, delta=3)
                    self.assertEqual(sv.read_ring(frame).color, sv.RED)

    def test_street_at_each_size(self):
        for h in (2160, 1440, 1080, 720):
            for light in (1., .82):
                with self.subTest(h=h, light=light):
                    image = cv2.convertScaleAbs(street(), alpha=light)
                    frame = np.zeros((h, h*16//9, 3), np.uint8)
                    x, y, w = (round(v*h/2160) for v in (180, 80, 420))
                    frame[y:y+w, x:x+w] = cv2.resize(image, (w, w), interpolation=cv2.INTER_AREA)
                    grid = read(frame)
                    self.assertIsNotNone(grid)
                    self.assertEqual(grid[RADIUS, RADIUS-40], BLOCKED)
                    self.assertEqual(grid[RADIUS-40, RADIUS], FREE)
                    self.assertEqual(grid[0, 0], UNKNOWN)
                    self.assertAlmostEqual(plan(grid, 0, 26).heading, 0, delta=3)

    def test_icons_on_street(self):
        image = street()
        cv2.circle(image, (202, 115), 20, (240, 125, 90), -1)
        cv2.polylines(image, [np.int32([(202, 90), (227, 115), (202, 140), (177, 115)])], True, (255,)*3, 5)
        grid = read(image)
        self.assertFalse((grid[:, RADIUS] == BLOCKED).any())
        self.assertEqual(grid[RADIUS-45, RADIUS], FREE)
        self.assertEqual(plan(grid, 0, 25).heading, 0)

    def test_alley_between_roofs_stays_open_with_or_without_an_icon(self):
        for width, icon in ((8, False), (16, True)):
            image = street()
            for left, right in ((100, 202-width//2), (202+width//2, 300)):
                cv2.rectangle(image, (left, 85), (right, 153), (68, 95, 111), -1)
            if icon:
                cv2.circle(image, (202, 119), 17, (240, 125, 90), -1)
            grid = read(image)
            with self.subTest(width=width):
                self.assertEqual(grid[RADIUS-43, RADIUS], FREE)
                route = plan(grid, 0, 32)
                self.assertAlmostEqual(route.heading, 0, delta=5)
                self.assertGreater(route.confidence, .8)

    def test_roof_continues_behind_arrow(self):
        image = street()
        cv2.rectangle(image, (115, 155), (295, 193), (68, 95, 111), -1)
        arrow(image)
        grid = read(image)
        self.assertIn(BLOCKED, grid[RADIUS-14:RADIUS, RADIUS])
        self.assertNotEqual(grid[RADIUS, RADIUS], BLOCKED)

    def test_garden_and_steps_are_uncertain(self):
        image = street()
        cv2.circle(image, (202, 115), 24, (48, 98, 83), -1)
        cv2.rectangle(image, (182, 265), (222, 299), (101, 123, 134), -1)
        grid = read(image)
        self.assertEqual(grid[RADIUS-45, RADIUS], UNKNOWN)
        self.assertEqual(grid[RADIUS+40, RADIUS], UNKNOWN)

    def test_unreadable(self):
        indoor = street()
        cv2.rectangle(indoor, (140, 125), (255, 267), (56, 117, 180), -1)
        arrow(indoor)
        menu = street()
        cv2.circle(menu, (202, 205), 162, (50,)*3, 14)
        fog = cv2.addWeighted(street(), .15, np.full_like(menu, 238), .85, 0)
        snow = np.random.default_rng(1).integers(178, 255, menu.shape, dtype=np.uint8)
        for frame in (None, np.zeros((10, 10, 3), np.uint8), np.zeros_like(menu), indoor, menu, fog, snow):
            self.assertIsNone(read(frame))
        self.assertIsNone(plan(None, 0, 12))
        self.assertIsNone(plan(np.full_like(blank(), UNKNOWN), 0, 12))


class PlanTest(unittest.TestCase):
    def test_clear_streets_far_away_do_not_make_the_first_few_metres_safe(self):
        grid = blank()
        c = RADIUS
        grid[c-15:c+16, c-15:c+16] = UNKNOWN
        self.assertIsNone(plan(grid, 0, 80))

    def test_patrol_marker_and_route_use_the_same_map_scale(self):
        grid = blank()
        grid[RADIUS-57, RADIUS] = BLOCKED
        self.assertIsNone(plan(grid, 0, 57*MAP_METRES))

    def test_open_road(self):
        for bearing in (-115, -15, 28, 172):
            for distance in (17, 100, None):
                route = plan(blank(), bearing, distance)
                self.assertAlmostEqual(route.heading, bearing, delta=2)
                self.assertAlmostEqual(route.length, distance or RADIUS*CELL, delta=CELL)
                self.assertEqual(route.confidence, 1.)
                self.assertAlmostEqual(math.hypot(*route.path[-1]), min(distance or 100, RADIUS*CELL), delta=CELL)

    def test_target_rounded_just_outside_the_circle(self):
        route = plan(blank(), 5, RADIUS*CELL)
        self.assertAlmostEqual(route.heading, 5, delta=2)
        self.assertLessEqual(math.hypot(*route.path[-1]), RADIUS*CELL)

    def test_dead_end_before_edge(self):
        grid = blank()
        c = RADIUS
        grid[c-45:c+10, c-11] = BLOCKED
        grid[c-45:c-44, c-11:c+12] = BLOCKED
        grid[c-45:c+10, c+11] = BLOCKED
        route = plan(grid, 0, 102)
        self.assertGreater(abs(route.heading), 100)
        self.assertGreater(route.length, 102)
        self.assertGreater(route.path[-1][1], 30)

    def test_courtyard_has_one_gate(self):
        grid = blank()
        c = RADIUS
        cv2.rectangle(grid, (c-16, c-46), (c+16, c-12), BLOCKED, 2)
        self.assertIsNone(plan(grid, 0, 16))
        grid[c-34:c-23, c+13:c+19] = FREE
        route = plan(grid, 0, 16)
        self.assertGreater(route.heading, 35)
        self.assertAlmostEqual(route.path[-1][1], 16, delta=CELL)
        self.assertTrue(any(x > 9 for x, y in route.path))

    def test_avoid_stuck_spot(self):
        grid = blank()
        route = plan(grid, 0, 21, [(0, 6)])
        self.assertGreater(abs(route.heading), 20)
        self.assertGreater(min(math.hypot(x, y-6) for x, y in route.path), 2.5)
        self.assertEqual(plan(grid, 0, 21).heading, 0)
        self.assertIsNone(plan(grid, 0, 21, [(0, 21)]))

    def test_prefers_room_and_known_streets(self):
        grid = blank()
        c = RADIUS
        grid[c-29:c-5, c+1:] = BLOCKED
        route = plan(grid, 0, 22)
        self.assertLess(route.heading, -9)
        self.assertLess(max(x for x, y in route.path if 5 < y < 14), -1)
        grid[:] = FREE
        grid[c-24:c-6, c-2:c+12] = UNKNOWN
        self.assertLess(plan(grid, 0, 20).heading, -5)
        grid[c-24:c-6] = UNKNOWN
        self.assertLess(plan(grid, 0, 20).confidence, .8)

    def test_no_cutting_across_corners(self):
        grid = blank()
        c = RADIUS
        grid[c-1, c] = grid[c+1, c] = grid[c, c-1] = grid[c, c+1] = BLOCKED
        self.assertIsNone(plan(grid, 45, 21))
        self.assertIsNone(plan(blank(), 45, 0))
