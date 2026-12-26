"""在同一批合成街区里去巡逻点。运行 python tests/street_walk_sim.py。

走路、读小地图、规划和超时用实际代码。定位、标记、按键、时间和碰撞用替身。
每次跳起假定有 .8 秒能穿过低栏。两种栏杆都不画在图上。"""
from math import cos, radians, sin
from pathlib import Path
from random import Random
from statistics import mean
import sys
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.daily_flow.modules import street_hunt as hunt, street_map
from src.daily_flow.modules.street_way import Way
from tests.test_street_hunt import Street, stage
from tests.test_street_map import arrow

KINDS = ('房屋', '死胡同', '低栏', '高栏')
MODES = ('直走加绕行', '再加跳跃', '小地图加跳跃')
read = street_map.read


class Block(Street):
    """一排长房子。传送后直走就进了死胡同，得从右边绕过去。"""
    road = ((88, 16), (88, 106), (0, 135), (0, 156)), ((8, 156), (0, 156))

    def __init__(self, distance=160, tracked=None):
        super().__init__(tracked=tracked)
        self.x, self.y = x, y = self.tracked.x, self.tracked.y+distance
        self.start = y
        self.walls = [(x-80, y-90, x+80, y-80), (x-80, y-80, x-15, y-30), (x+15, y-80, x+80, y-30)]
        self.noise = self.drift = 0
        self.push = self.stop = None
        self.positions = []

    def mark(self):
        mark = super().mark()
        if mark:
            mark.bearing += self.luck.choice((-self.noise, self.noise))
        return mark

    def check(self):
        super().check()
        if self.stop and self.now >= self.stop:
            raise RuntimeError('F10')

    def look(self):
        if self.push and self.now >= self.push:
            self.y += 6
            self.push = None
        frame = super().look()
        x, y, yaw = frame.place
        self.positions.append((x-self.tracked.x, self.start-y))
        frame.place = ((x-self.tracked.x)*(1+self.drift), (y-self.start)*(1+self.drift), yaw)
        return frame


class City(Street):
    def __init__(self, seed):
        super().__init__()
        random = Random(seed)
        self.lag = self.swing = .25
        self.x, self.y = self.tracked.x, self.tracked.y+random.uniform(85, 110)
        self.yaw = random.uniform(-60, 60)
        self.air = 0.
        kind = KINDS[seed % len(KINDS)]
        x, y = self.tracked.x+random.uniform(-2, 2), self.tracked.y+random.uniform(40, 55)
        width = random.uniform(7, 16)
        self.houses = []
        self.low = []
        if kind == '房屋':
            self.houses.append((x-width, y-5, x+width, y+5))
        elif kind == '死胡同':
            gap, depth = random.uniform(4, 6), random.uniform(10, 21)
            self.houses.extend([(x-width, y-4, x+width, y), (x-width, y, x-gap, y+depth),
                                (x+gap, y, x+width, y+depth)])
        for side in (-1, 1):
            for offset in (-18, 13):
                a = x+side*random.uniform(18, 30)
                self.houses.append((a-6, y+offset-6, a+6, y+offset+6))
        self.walls = self.houses.copy()
        if kind in ('低栏', '高栏'):
            rail = x-width, y, x+width, y+.5
            (self.low if kind == '低栏' else self.walls).append(rail)

    def keys(self, keys, seconds, guard, release_when=None):
        if keys == ('space',):
            self.air = self.now+.8
        super().keys(keys, seconds, guard, release_when)

    def go(self, far):
        walls = self.walls
        if self.now >= self.air:
            self.walls = walls+self.low
        super().go(far)
        self.walls = walls

    def grid(self, frame):
        """按截取画面时的位置和朝向画房顶。"""
        x, y, yaw = frame.place
        u, v = sin(radians(yaw)), cos(radians(yaw))
        scale = 2/street_map.CELL

        def pixel(a, b):
            return 202+scale*((a-x)*v+(b-y)*u), 205+scale*((b-y)*v-(a-x)*u)

        image = np.full((420, 420, 3), (49, 45, 44), np.uint8)
        for a, b, c, d in self.houses:
            box = np.int32([pixel(a, b), pixel(a, d), pixel(c, d), pixel(c, b)])
            cv2.fillConvexPoly(image, box, (68, 95, 111))
        cv2.circle(image, (202, 205), 162, (126, 164, 186), 4)
        arrow(image)
        return read(image)


def walk(seed, mode):
    city = City(seed)
    task = SimpleNamespace(info_set=lambda *_: None, sleep=city.sleep, log_info=lambda text: None,
                           in_world=lambda frame, _: frame.page == 'world')
    way = Way(read_map=city.grid if mode == MODES[2] else None)
    if mode == MODES[0]:
        def no_jump(t, at, allowed, climb):
            way.blocked(t, at)
        way.jump = no_jump
    with stage(city) as native, patch.object(hunt, 'Way', lambda read_map: way):
        run = hunt.HuntRun(task, native, None, SimpleNamespace(path=Path(__file__)), hunt.settings({}), person=city)
        result = run.approach(city.tracked.reach)
        assert city.held is None
        return result == 0, city.now, city.log.count('space')


if __name__ == '__main__':
    for mode in MODES:
        rows = [walk(seed, mode) for seed in range(200)]
        for i, kind in enumerate(KINDS):
            batch = rows[i::len(KINDS)]
            print(mode, kind, f'平均 {mean(t for _, t, _ in batch):.1f} 秒，失败 {sum(not ok for ok, _, _ in batch)}/{len(batch)}')
        print(mode, f'全部平均 {mean(t for _, t, _ in rows):.1f} 秒，失败 {sum(not ok for ok, _, _ in rows)}/{len(rows)}', flush=True)
