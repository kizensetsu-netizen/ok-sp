"""刷狼人走过的路。传送落脚处是原点，朝巡逻点看，坐标为（右，前），单位米。"""
import json
from contextlib import suppress
from math import atan2, degrees, dist, hypot

import cv2
import numpy as np

from src.daily_flow.modules.marker_walk import wrap
from src.daily_flow.modules.street_way import SPEED, ahead

# （巡逻点，起步米数）对应去程和找人的一圈。去程省略原点，绕圈从去程终点接着走。
ROADS = {
    ('福荣区的狼人', 24): (((1, 21.5),), ((3, 27), (6.5, 29.5), (3, 27), (1, 21.5))),
    ('丰草区的蜡尸', 135.5): (((-1, 4.5), (-2, 88.5), (-5, 99), (-.5, 134.5)),
                           ((3, 155.5), (16.5, 163), (4, 156.5), (-.5, 134.5))),
    ('桥前区的女妖', 206.5): (((-3.5, 143.5), (1, 155), (.5, 165.5), (5, 167), (6.5, 171), (5, 177.5)),
                           ((6, 176.5), (6.5, 157.5), (17, 162.5), (30, 175.5), (22, 166.5), (6.5, 157.5),
                            (6.5, 171), (5, 177.5))),
    ('桥前区的狼人', 30): (((1.5, 3.5), (-1.5, 28.5)), ((1.5, 8.5), (-1.5, 28.5))),
    ('教堂北区的狼人', 98): (((1, 3), (6, 33.5), (4, 73), (15, 78), (11.5, 82)),
                         ((15, 78), (4, 73), (15, 78), (11.5, 82))),
    ('教堂北区的蜡尸', 241): (((6.5, 26.5), (6.5, 30.5), (9, 31.5), (13, 38), (12, 62), (15.5, 64), (15, 69.5), (25, 92),
                         (25, 101.5), (18, 112.5), (11, 161), (8.5, 161), (-5.5, 184), (-7.5, 186)),
                         ((-5.5, 184), (3.5, 168.5), (10.5, 166.5), (11, 163), (14.5, 163.5), (32, 174.5), (47, 190.5),
                         (43.5, 186), (28, 171.5), (12, 162.5), (10.5, 166.5), (3.5, 168.5), (-5.5, 184), (-7.5, 186))),
    ('教堂南区的蜡尸', 123): (((2, 15.5), (9.5, 51.5), (9, 68.5), (11.5, 68.5), (24, 70.5), (-10, 97)),
                          ((-40, 120), (-48, 124.5), (-40, 120), (-10, 97))),
}


def _load(path):
    try:
        data = json.loads(path.read_text(encoding='utf8'))
        if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('roads'), list):
            return []
        roads = data['roads']
        for road in roads:
            if not (isinstance(road, dict) and isinstance(road['name'], str) and type(road['start']) is int and 0 < road['start'] < 1000
                    and type(road['seconds']) in (int, float) and 0 < road['seconds'] < 3600
                    and road['failed'] in (0, 1) and isinstance(road['path'], list) and road['path']
                    and all(type(v) in (int, float) and -1000 < v < 1000 for x, y in road['path'] for v in (x, y))):
                return []
        return roads
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return []


def _save(path, roads):
    tmp = path.with_suffix('.tmp')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(dict(version=1, roads=roads), ensure_ascii=False), encoding='utf8')
        tmp.replace(path)
        return True
    except OSError:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        return False


def _clean(track):
    """走回老地方就剪掉中间那一圈，再合并近似直线的几步。"""
    kept = []
    for point in track:
        for i, old in enumerate(kept):
            if dist(point, old) <= 1.5:
                del kept[i+1:]
                break
        kept.append(point)
    corners = cv2.approxPolyDP(np.float32(kept), .6, False).reshape(-1, 2)
    return [(round(2*float(x))/2, round(2*float(y))/2) for x, y in corners[1:]]


def _between(a, b, fraction):
    return a[0]+(b[0]-a[0])*fraction, a[1]+(b[1]-a[1])*fraction


def _foot(a, b, here):
    length = dist(a, b)
    if not length:
        return b
    along = sum((v-u)*(p-u) for u, v, p in zip(a, b, here))/length**2
    return _between(a, b, max(0, min(1, along)))


class Route:
    """只管这次传送后的路。位置由小地图连续给出，标记只用来选起点和校正。"""

    def __init__(self, name, file, say):
        self.name, self.file, self.say = name, file, say
        self.track, self.path, self.lap = [], [], ()
        self.start = self.learned = None
        self.index = 1
        self.direct = self.off = False
        self.lost, self.breaks = None, 0        # 在哪里断的；断过几次
        self.arrived = False                    # 去程走完了
        self.bumps = []                         # 照着走时撞上东西的地方
        self.seconds = 0

    def _choose(self, far):
        self.start = round(far)
        if not self.name:                       # 不是传送过来的，起点每次都不一样
            return
        self.roads = _load(self.file)

        def near(start):
            # 同一个落脚处每次量到的米数会差几米，越远差得越多。
            gap = abs(start-self.start)
            return gap if gap <= max(6, self.start*.06) else None

        known = [(near(start), start, road) for (name, start), road in ROADS.items() if name == self.name and near(start) is not None]
        _, start, (path, lap) = min(known, key=lambda k: k[0]) if known else (0, self.start, ((), ()))
        # 自带的路从录像里量出来，比游戏里显示的米数大百分之几，照这次读到的等比缩一下。
        path, lap = ([(x*self.start/start, y*self.start/start) for x, y in part] for part in (path, lap))
        self.lap = (path[-1], *lap) if lap else ()      # 走的是自己记住的路时，也从这里开始找人
        learned = [r for r in self.roads if r['name'] == self.name and near(r['start']) is not None]
        self.learned = min(learned, key=lambda r: near(r['start']), default=None)
        if self.learned:
            path, self.seconds = self.learned['path'], self.learned['seconds']
        if path:
            self.path = [(0, 0), *path]
            self.seconds = self.seconds or sum(map(dist, self.path, path))/SPEED
            self.say('照走过的路去'+self.name)

    def _local(self, point):
        u, v = ahead(self.axis)
        x, y = point[0]-self.origin[0], point[1]-self.origin[1]
        return x*v-y*u, x*u+y*v

    def locate(self, at, marker):
        """转过身才看得到米数时，扣掉已经走过的几步。离开起点后不再选路。"""
        here = at[:2]
        if not self.track:
            self.origin = here
        if not self.track or dist(here, self.track[-1]) >= .7:
            self.track.append(here)
        if not marker or not marker.metres:
            return
        dx, dy = ahead(at[2]+marker.bearing, marker.metres)
        x, y = here[0]+dx-self.origin[0], here[1]+dy-self.origin[1]
        far, angle = hypot(x, y), degrees(atan2(x, y))
        if self.start is None:
            if dist(here, self.origin) <= 12:
                self.axis = angle
                self._choose(far)
        elif abs(far-self.start) <= 5:
            # 起步时多看几次方向，走远后只缓慢修正几米内的偏差。
            if dist(here, self.origin) < 15:
                change = wrap(angle-self.axis)
                if abs(change) <= 5:
                    self.axis += change*.25
            elif self.path:
                a, b = ahead(self.axis, self.start)
                if hypot(x-a, y-b) <= 5:
                    self.origin = self.origin[0]+(x-a)*.12, self.origin[1]+(y-b)*.12

    def remember(self, seconds, reach):
        if self.start is None or not self.name or seconds <= 0:
            return
        # 进范围或标记消失时可能还剩一段。提前开始找人，不能算抄了近路。
        remaining = self.path[self.index:]
        rest = [self._local(self.track[-1]), *remaining]
        if self.seconds and not self.bumps and seconds+sum(map(dist, rest, remaining))/SPEED >= self.seconds*.75:
            return
        points = [self._local(p) for p in self.track]
        if dist(points[-1], (0, self.start)) > max(16, reach) or any(dist(a, b) > 5 for a, b in zip(points, points[1:])):
            return
        # 撞上东西的前后几步不记，下次提前从旁边走
        path = _clean([p for i, p in enumerate(points) if i in (0, len(points)-1) or all(dist(p, bump) > 3 for bump in self.bumps)])
        if not path or dist((0, 0), path[-1]) < 5:
            return
        roads = [r for r in self.roads if r is not self.learned]
        roads.append(dict(name=self.name, start=self.start, seconds=seconds, path=path, failed=0))
        if _save(self.file, roads):
            self.say('记住了这条路')

    def circle(self):
        """开始找人：去程剩下的几步走完，接着绕一圈。"""
        self.path, self.lap, self.arrived = [*self.path, *self.lap], (), False

    def fail(self):
        """这条路断了：自己绕，绕过去以后碰到后面的路再接着走。断了三次就不再走它。"""
        self.breaks += 1
        self.direct, self.lost = False, self.track[-1]
        if self.breaks < 3 and len(self.path)-self.index > 1:
            self.say('这里走不通，自己绕过去')
            return
        self.path, self.lap = [], ()
        self.say('这条路走不通，自己找')
        if self.learned:
            self.learned['failed'] += 1
            if self.learned['failed'] == 2:
                self.roads.remove(self.learned)
            _save(self.file, self.roads)

    def _rejoin(self, at, here):
        """绕开断的地方以后，离后面哪一段路不到两米半，就从那里接上。"""
        if dist(at[:2], self.lost) < 6:
            return False
        for i in range(self.index, len(self.path)):
            if dist(here, _foot(self.path[i-1], self.path[i], here)) < 2.5:
                self.index, self.lost = i, None
                self.say('绕过去了，接着走原来的路')
                return True
        return False

    def turn(self, at, blocked=False, nearby=True):
        """沿路看前面八米。急弯先走到拐角，偏离时先回到还没走完的路段。自己绕的时候返回 None。"""
        here = self._local(at)
        if self.lost and not self._rejoin(at, here):
            return None
        if blocked:
            again = self.direct and self.bumps and dist(here, self.bumps[-1]) < 8
            self.bumps.append(here)
            if again:
                self.fail()
                return None
            self.direct = True
        elif self.direct and self.bumps and dist(here, self.bumps[-1]) > 8:
            self.direct = False                 # 已经从旁边过去了
        while dist(here, self.path[self.index]) < 2:
            self.index += 1
            self.direct = False
            if self.index == len(self.path):
                if not nearby:
                    self.fail()
                    return None
                if not self.lap:
                    self.path = []
                    return None
                self.index, self.arrived = self.index-1, True
                break
        goal = self.path[self.index]
        if not self.direct:
            foot = _foot(self.path[self.index-1], goal, here)
            if dist(here, foot) > 4:
                # 被挤到弯道另一边时，往前找最近的一段。
                for i in range(self.index+1, len(self.path)):
                    point = _foot(self.path[i-1], self.path[i], here)
                    if dist(here, point) < dist(here, foot):
                        self.index, foot = i, point
                if not self.off:
                    self.say('偏离了，走回路上')
                self.off = True
                goal = foot
            else:
                self.off = False
                left = 8-dist(foot, goal)
                for corner in self.path[self.index+1:]:
                    if left <= 0:
                        break
                    span = dist(goal, corner)
                    step = _between(goal, corner, min(1, left/span)) if span else corner
                    if dist(goal, _foot(foot, step, goal)) > 1:
                        break
                    goal, left = step, left-span
        return wrap(degrees(atan2(goal[0]-here[0], goal[1]-here[1]))+self.axis-at[2])
