"""传送落点、沿路转弯、附近找人和记路。只用合成街道。"""
from contextlib import contextmanager
import json
from math import dist
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src.daily_flow.modules import street_hunt as hunt, street_routes as routes
from src.daily_flow.modules.street_ui import SPOTS
from src.daily_flow.window_retry import WindowTemporarilyBlocked
from tests.street_walk_sim import Block, stage


class Roads(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name)/'street-routes.json'
        self.notes = []
        self.name = str(SPOTS[0])
        self.roads = {(self.name, 160): Block.road}

    @contextmanager
    def visit(self, city, travel=True):
        task = NS(info_set=lambda key, text: self.notes.append(text), log_info=self.notes.append, sleep=city.sleep,
                  in_world=lambda frame, _: frame.page == 'world')
        with (stage(city) as native, patch.object(routes, 'ROADS', self.roads),
              patch.object(hunt.street_ui, 'can_climb', lambda *_: False)):
            run = hunt.HuntRun(task, native, None, NS(path=self.file), hunt.settings({}), person=city)
            if travel:
                run.departure = city.tracked
            try:
                yield run
            finally:
                self.assertIsNone(city.held)

    def test_long_block(self):
        for travel, distance in ((False, 160), (True, 172), (True, 160)):
            city = Block(distance)
            with self.subTest(travel=travel, distance=distance), self.visit(city, travel) as run:
                arrived = run.approach(12)
                if travel and distance == 160:
                    self.assertEqual(arrived, 0)
                    self.assertLess(city.now, 85)
                    self.assertGreater(max(x for x, y in city.positions), 80)
                    self.assertIn('照走过的路去'+self.name, self.notes)
                else:
                    self.assertIsNone(arrived)
                    self.assertNotIn('照走过的路去'+self.name, self.notes)
            self.assertFalse(self.file.exists())

    def test_only_a_completed_transfer_can_start_a_route(self):
        self.learn(80, 20)
        for cancel in (False, True):
            self.notes.clear()
            city = Block(80)
            city.walls, city.land, city.near_already = [], (0, 80), cancel
            with self.subTest(cancel=cancel), self.visit(city, travel=False) as run:
                run.task.main_page = lambda frame, _: {'world': hunt.HOME, 'menu': hunt.MENU}.get(frame.page)
                run.plan = hunt.settings({hunt.WHERE: [self.name]})
                run.visit = lambda spot: run.approach(spot.reach)
                run.run()
                self.assertIsNone(run.departure)
            self.assertEqual('cancel' in city.log, cancel)
            self.assertEqual('照走过的路去'+self.name in self.notes, not cancel)

    def test_noise_drift_and_push(self):
        city = Block()
        city.noise, city.drift, city.push = 2, .01, 10
        with self.visit(city) as run:
            self.assertEqual(run.approach(12), 0)
        self.assertIn('偏离了，走回路上', self.notes)
        self.assertNotIn('这条路走不通，自己找', self.notes)

    def test_a_cart_is_passed_and_avoided_the_next_time(self):
        """路上多了辆小车：撞一次就从旁边让过去，下次提前绕开。"""
        for jumps in (2, 0):
            city = Block()
            x, y = city.x, city.y
            city.walls = [(x+30, y-10, x+32, y)]
            self.notes.clear()
            with self.subTest(jumps=jumps), self.visit(city) as run:
                self.assertEqual(run.approach(12), 0)
            self.assertEqual(city.log.count('space'), jumps)
            self.assertFalse([note for note in self.notes if '走不通' in note], self.notes)
            self.assertTrue(self.file.exists())

    def test_a_long_fence_is_walked_around_before_the_road_goes_on(self):
        city = Block()
        x, y = city.x, city.y
        city.walls = [(x+30, y-16, x+32, y+16)]
        with self.visit(city) as run:
            self.assertEqual(run.approach(12), 0)
        at = [self.notes.index(note) for note in ('这里走不通，自己绕过去', '绕过去了，接着走原来的路')]
        self.assertLess(*at)
        self.assertNotIn('这条路走不通，自己找', self.notes)

    def test_the_walk_goes_on_when_the_marker_is_replaced_by_something_else(self):
        """路上冒出小事件，巡逻点的标记就没了：位置还认得出，照记着的地方走到。"""
        city = Block()
        real = city.mark
        city.mark = lambda: real() if city.now < 20 else None
        with self.visit(city) as run:
            self.assertEqual(run.approach(12), 0)
        self.assertLess(dist(city.positions[-1], (0, 160)), 12)
        self.assertNotIn('这条路走不通，自己找', self.notes)

    def test_a_short_gap_in_the_map_after_the_marker_is_gone_does_not_end_the_walk(self):
        """12-26 实机：标记被路上的小事件换掉以后，小地图有一张对不上，就当成走不到了。"""
        for seconds, reached in ((1, 0), (60, None)):
            city = Block()
            look, real, held = city.look, city.mark, []

            def seen():
                city.unmapped = 25 <= city.now < 25+seconds
                if city.unmapped:
                    held.append(city.held)
                return look()
            city.look, city.mark = seen, lambda: real() if city.now < 20 else None
            with self.subTest(seconds=seconds), self.visit(city) as run:
                self.assertEqual(run.approach(12), reached)
                self.assertEqual(set(held[1:]), {None})         # 对不上时先松开 W
                self.assertLess(city.now, 90)

    def test_release_on_stop_focus_or_unknown_picture(self):
        for cause, error in (('stop', RuntimeError), ('away', WindowTemporarilyBlocked), ('menu', RuntimeError)):
            city = Block()
            if cause == 'menu':
                city.due = (7, 'menu')
            else:
                setattr(city, cause, 7)
            with self.subTest(cause=cause), self.visit(city) as run, self.assertRaises(error):
                run.approach(12)
            self.assertIn('照走过的路去'+self.name, self.notes)
            self.assertFalse(self.file.exists())

    def test_no_detour_message_when_the_walk_ends(self):
        city = Block()
        city.walls = []
        self.roads = {(self.name, 160): (((0, 156),), ())}
        look, real = city.look, city.mark

        def seen():
            city.unmapped = city.now >= 25
            return look()
        city.look, city.mark = seen, lambda: real() if city.now < 20 else None
        with self.visit(city) as run:
            self.assertFalse(run.search(city.tracked))
        self.assertEqual(self.notes[-2:], ['照走过的路去'+self.name, '没走到'+self.name])

    def test_resume_after_red_and_end_on_time(self):
        city = Block()
        with self.visit(city) as run:
            self.assertEqual(run.approach(12), 0)
            route, _ = run.patrol
            end = city.now+15
            city.ring = lambda: hunt.Ring(hunt.RED if city.now >= end-13 else hunt.PLAIN)
            self.assertTrue(run.stroll(city.tracked, end, False))
            self.assertIs(run.patrol[0], route)
            self.assertLess(city.now, end-8)
            city.ring = lambda: hunt.Ring(hunt.PLAIN)
            self.assertFalse(run.stroll(city.tracked, end, False))
            self.assertLessEqual(end-hunt.PACE-hunt.turn_rate.SETTLE, city.now)
            self.assertLess(city.now, end+1)
            self.assertGreater(max(x for x, y in city.positions if y > 150), 5)
            city.unmapped = True
            run.wait = lambda *_: True
            self.assertTrue(run.stroll(city.tracked, end+5, False))
            self.assertIsNone(run.patrol)

    def test_lost_ring_stops_the_round(self):
        city = Block()
        with self.visit(city) as run:
            self.assertEqual(run.approach(12), 0)
            held = []

            def ring():
                held.append(city.held)
                return None if city.held else hunt.Ring(hunt.PLAIN)

            city.ring = ring
            end = city.now+3
            self.assertFalse(run.stroll(city.tracked, end, False))
            self.assertIn('w', held)
            self.assertIsNone(held[held.index('w')+1])
            self.assertLess(city.now, end+1)

    def test_remember_only_after_travel_and_use_next_time(self):
        for travel in (False, True, True):
            city = Block(80)
            city.walls = []
            with self.visit(city, travel) as run:
                self.assertEqual(run.approach(12), 0)
            self.assertEqual(self.file.exists(), travel)
        self.assertEqual(self.notes.count('记住了这条路'), 1)
        self.assertEqual(self.notes.count('照走过的路去'+self.name), 1)

    def test_start_after_turn_and_ignore_an_unrelated_marker(self):
        with patch.object(routes, 'ROADS', self.roads):
            route = self.route(None)
            route.locate((0, 2, 60), NS(bearing=-60, metres=158))
            self.assertEqual(route.start, 160)
            self.assertEqual(route.path[1], Block.road[0][0])
            route.locate((0, 20, 0), NS(bearing=85, metres=31))
            self.assertEqual(route.origin, (0, 0))
            route.locate((0, 21, 0), NS(bearing=0, metres=140))
            self.assertGreater(route.origin[1], 0)
            self.assertLess(route.origin[1], 1)

    def test_write_failure_leaves_the_old_file(self):
        self.learn(80, 40)
        old = self.file.read_bytes()
        with patch.object(Path, 'replace', side_effect=OSError):
            self.learn(100, 45)
        self.assertEqual(self.file.read_bytes(), old)
        self.assertFalse(self.file.with_suffix('.tmp').exists())
        self.assertEqual(self.notes.count('记住了这条路'), 1)

    def route(self, far, name=None):
        route = routes.Route(name or self.name, self.file, self.notes.append)
        route.locate((0, 0, 0), NS(metres=far, bearing=0))
        return route

    def test_bad_or_old_file(self):
        for text in ('[', '{}', '{"version":1,"roads":[{}]}', '{"version":1,"roads":{}}',
                     '{"version":1,"roads":[{"name":"甲","start":50,"path":[[]],"seconds":12,"failed":0}]}'):
            self.file.write_text(text, encoding='utf8')
            self.assertFalse(self.route(80).path)
        self.learn(80, 30)
        data = json.loads(self.file.read_text(encoding='utf8'))
        data['version'] = 2
        self.file.write_text(json.dumps(data), encoding='utf8')
        self.assertFalse(self.route(80).path)

    def learn(self, far, seconds):
        route = self.route(far)
        for y in range(1, far):
            if y == 16:
                for x in (*range(20), *reversed(range(20))):
                    route.locate((x, y, 0), None)
            route.locate((0, y, 0), None)
        route.remember(seconds, 12)

    def test_two_starts_clean_shorter_and_drop_after_two_failures(self):
        self.learn(80, 40)
        self.learn(100, 50)
        self.learn(81, 38)
        self.assertEqual(self.route(83).seconds, 40)
        self.learn(81, 25)
        self.assertEqual(self.route(80).seconds, 25)
        self.assertEqual(len(routes._load(self.file)), 2)
        self.assertFalse(self.route(80, '另一个点').path)
        for _ in range(2):
            route = self.route(80)
            self.assertEqual(len(route.path), 2)
            self.assertIsNotNone(route.turn((6, 12, 0), blocked=True))
            self.assertIsNone(route.turn((6, 13, 0), blocked=True))
            self.assertEqual(self.notes[-1], '这条路走不通，自己找')
        self.assertFalse(self.route(80).path)
        self.assertTrue(self.route(100).path)

    def test_no_late_selection_and_no_record_across_a_gap(self):
        route = self.route(None)
        for y in range(10):
            route.locate((0, y, 0), None)
        route.locate((0, 10, 0), NS(bearing=0, metres=150))
        self.assertFalse(route.path)
        route = self.route(80)
        route.locate((0, 78, 0), None)
        route.remember(10, 12)
        self.assertFalse(self.file.exists())

    def test_shipped_roads(self):
        self.roads = routes.ROADS
        spots = {str(s): s for s in SPOTS}
        self.assertEqual(len({name for name, _ in routes.ROADS}), 7)
        for (name, far), (path, lap) in routes.ROADS.items():
            with self.subTest(name=name, far=far):
                route = self.route(round(far), name)
                k = round(far)/far
                self.assertEqual(len(route.path), len(path)+1)
                self.assertTrue(all(dist(a, (x*k, y*k)) < .01 for a, (x, y) in zip(route.path[1:], path)))
                self.assertEqual(lap[-1], path[-1])
                self.assertTrue(all(v*2 == round(v*2) for point in path+lap for v in point))
                city = Block(far, spots[name])
                city.lag = city.swing = .25
                city.noise, city.drift = 2, .01
                city.walls = []
                with self.visit(city) as run:
                    self.assertIsNotNone(run.approach(city.tracked.reach))
                    self.assertFalse(self.file.exists())
                    self.assertIsNotNone(run.patrol)
                    self.assertFalse(run.stroll(city.tracked, city.now+45, True))
                self.assertLess(min(dist(p, path[-1]) for p in city.positions), 3)
