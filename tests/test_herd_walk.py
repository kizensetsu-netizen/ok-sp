"""传送后在大地图上认出落点，再照录好的路走。街道、定位和按键用替身。"""
from math import dist
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import numpy as np

from src.daily_flow import reconnect
from src.daily_flow.failure import known_cause
from src.daily_flow.modules import herd, herd_map, herd_walk as walk, street_ui
from src.daily_flow.modules.bounty import BountyRun
from src.daily_flow.modules.gather_routes import clean
from src.daily_flow.modules.herd_routes import filled
from src.daily_flow.window_retry import WindowTemporarilyBlocked
from tests.street_walk_sim import City, stage


class Landing(unittest.TestCase):
    """落点离图边够远就用原来那张图，太近才按 M 拼一张。"""

    def land(self, at, near=None, joined=None, seen=(True, True)):
        """at 是落点在原图上的位置；seen 是在原图、拼好的图上认不认得出。"""
        self.looked, sights = [], iter(seen)
        def look(run):
            self.looked.append('M')
            return near
        class Fake:
            def __init__(fake, image, mask, starts):
                fake.starts, fake.last = starts, None
            def find(fake, frame, now):
                if next(sights):
                    fake.last = fake.starts[0]
                    return *fake.last, 0.
        run = NS(wait=lambda look, seconds: look(None), frame=lambda: None, walkable=lambda frame: True)
        with (patch.object(herd_map, 'cover', lambda image: None), patch.object(herd_map, 'pins', lambda image: [at] if at else []),
              patch.object(herd_map, 'Locator', Fake), patch.object(herd_map, 'join', lambda *_: joined),
              patch.object(walk, 'look_around', look)):
            found = walk.land(run, np.zeros((1080, 1320, 3), np.uint8))
        return found and (found[0].last, found[1])

    def test_well_inside_the_map(self):
        self.assertEqual(self.land((600, 700)), ((600, 700), (600, 700)))
        self.assertEqual(self.looked, [])

    def test_unknown_page_after_landing_timeout_never_opens_map(self):
        keys, frames = [], []
        native = NS(activity_keys=lambda names, *_: keys.extend(names))
        run = NS(native=native, guard=None, wait=lambda check, seconds: None,
                 frame=lambda: '未知', walkable=lambda frame: frames.append(frame) or False)
        with (patch.object(herd_map, 'cover'), patch.object(herd_map, 'pins', return_value=[(50, 380)]),
              patch.object(herd_map, 'Locator'), self.assertRaises(RuntimeError) as caught):
            walk.land(run, None)
        self.assertEqual(keys, [])
        self.assertEqual(frames, ['未知'])
        self.assertIsNotNone(known_cause(str(caught.exception)))

    def test_near_the_rim_a_second_look_is_joined(self):
        wide = np.zeros((1500, 2000, 3), np.uint8), None, (0, 0), (910, 160)
        middle = street_ui.CENTRE
        self.assertEqual(self.land((50, 380), ('近', None), wide), (middle, (middle[0]-910, middle[1]-160)))
        self.assertEqual(self.looked, ['M'])

    def test_without_a_second_map_the_first_place_still_counts(self):
        self.assertEqual(self.land((50, 380)), ((50, 380), (50, 380)))
        self.assertIsNone(self.land((50, 380), seen=(False,)))
        self.assertIsNone(self.land(None))


class Walking(unittest.TestCase):
    """先沿一条绕开房子的路录下来，再从同一个落点照着走。"""

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.log = []

    def simulate(self, city, lost=lambda now: False, frame=None):
        """大地图上认出来的位置就是模拟街道里的位置。lost 说什么时候认不出。"""
        start = city.x, city.y
        k = street_ui.METRES

        class Fake:
            last = 500., 500.
            def find(fake, frame, now):
                if not lost(now):
                    x, y, yaw = frame.place
                    fake.last = 500+(x-start[0])/k, 500+(y-start[1])/k
                    return *fake.last, yaw

        house = city.houses[0]
        side = house[0]-3-start[0]      # 从房子左边绕过去
        turns = [(0, 0), (side, start[1]-house[3]-4), (side, start[1]-house[1]+4), (city.tracked.x-start[0], start[1]-city.tracked.y-3)]
        points = filled([dict(位置=[round(float(v), 2) for v in p]) for p in turns])
        road = {'怪物': '狼人', '地名': [], '落点': [-v for v in turns[-1]], '轨迹': clean(points), '原始轨迹': points}

        def search(ground, centre):
            actual = city.x-start[0], start[1]-city.y
            self.assertLess(dist(actual, turns[-1]), 2, '人物还没到终点')
            return herd.FIGHT

        task = NS(info_set=lambda _, value: self.log.append(value), sleep=city.sleep, log_info=self.log.append,
                  in_world=lambda frame, _: frame.page == 'world')
        with (stage(city) as native, patch.object(BountyRun, 'frame', frame or BountyRun.frame),
              patch.object(walk, 'land', lambda run, image: (Fake(), (500., 500.)))):
            run = herd.HerdRun(task, native, None, NS(path=self.folder/'日常.json'), herd.street.settings({}), person=city)
            spot = 500+turns[-1][0]/k, 500-turns[-1][1]/k
            run.map_image, run.destination, run.road, run.search_area = object(), ('狼人', NS(point=spot)), road, search
            try:
                return run.approach_area()
            finally:
                self.assertIsNone(city.held)

    def test_stopping_at_landing_fails_arrival_check(self):
        def stop(run, road):
            run.start(road)
            run.missed = []
        with patch.object(herd.HerdRun, 'walk', stop), self.assertRaisesRegex(AssertionError, '人物还没到终点'):
            self.simulate(City(0))

    def test_recorded_road_leads_around_the_house(self):
        city = City(0)
        self.assertEqual(self.simulate(city), herd.FIGHT)
        self.assertNotIn('space', city.log)
        self.assertNotIn('本条拾取', self.log)

    def test_a_few_unread_pictures_are_bridged_from_picture_to_picture(self):
        self.assertEqual(self.simulate(City(0), lambda now: 5 < now < 9), herd.FIGHT)

    def test_an_outage_on_the_way_lets_go_of_w_and_walks_on(self):
        city, waited = City(0), []

        def frame(run):
            run.guard()
            if city.held == 'w' and city.now > 4 and not waited:
                back = city.now+10
                waited.append(back)
                reconnect.wait(run.task, lambda: city.look() if city.now >= back else None, lambda: None,
                               clock=lambda: city.now)      # 还按着 W 就等，模拟街道会报错
            seen = city.look()
            city.pass_time(city.lag)
            return seen

        self.addCleanup(reconnect._spent.set, 0.)
        self.assertEqual(self.simulate(city, frame=frame), herd.FIGHT)
        self.assertEqual(len(waited), 1)
        self.assertGreater(city.now, waited[0])

    def test_losing_focus_interrupts_the_route(self):
        city = City(0)
        city.away = 4
        with self.assertRaises(WindowTemporarilyBlocked):
            self.simulate(city)

    def test_a_new_wall_across_the_road_is_reported(self):
        city = City(0)
        city.walls = [*city.walls, (city.x-90, city.y-25, city.x+90, city.y-24)]
        self.assertEqual(self.simulate(city), herd.MISSED)


if __name__ == '__main__':
    unittest.main()
