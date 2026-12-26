"""在街上自己找路走到标记：知道自己在哪、哪里过不去，过不去的地方不再去撞，从旁边绕过去。

坐标是米，和 street_ground.Ground 给的一样：往右、往上，朝向顺时针。
没有小地图路线时，只绕开撞过的地方。"""
from math import atan2, cos, degrees, dist, hypot, inf, radians, sin

import numpy as np

from src.daily_flow.modules import street_map
from src.daily_flow.modules.marker_walk import LAND, SLANT, wrap

FAR = 60                    # 还不知道离标记多远时，先当作这么多米
SPEED = 4.4                 # 平地上按着 W 每秒走多少米
WATCH, SHORT = .8, .5       # 按着 W 每 WATCH 秒看一次：少走了这么大一份就是被挡住了（正着撞上少 1，斜着 30 度贴墙滑过去少 .5）
DRIFT = .3                  # 原地跑时定位会晃，露台实录里相邻两张差不到 .07 米
LONG, THICK, HARD = 3., 1., 20      # 挡住的地方往两旁各延伸、往里厚约多少米；从那里穿过去一米当作多走多少米
ROOM, NEXT = 15, 25         # 绕路时往撞过的地方外面再找多少米；一段最多直走多少米
AGAIN = 1.                  # 最多隔多少秒重新想一次往哪走
STEPS = [(i, j) for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]


def ahead(yaw, far=1.):
    return far*sin(radians(yaw)), far*cos(radians(yaw))


class Way:
    def __init__(self, read_map=None):
        self.read_map = read_map
        self.anchor, self.stops = None, []      # 第一次受阻时的巡逻点坐标；相对它过不去的地方
        self.note = ''
        self.slant = None                       # 有路线时，第二跳朝标记那侧偏
        self.bend = self.unsure = None         # 上次掉头的位置；路线反复或仍被挡住的地方
        self.goal = self.far = None             # 标记在哪；离它多少米，没读到过为 None
        self.odd = 0                            # 连着几次读到的距离和记着的对不上
        self.walls, self.track = [], []         # 过不去的地方：(x, z, 哪个方向过不去)；走过的地方
        self.path = []                          # 刚才一直按着 W 走过的几处：什么时候、在哪、朝哪
        self.next, self.planned = None, -inf    # 现在往哪一处走；什么时候想的
        self.checked, self.landing = [], None   # 已经判断过能否试跳的地点；何时再看走没走动
        self.detouring = False

    def mark(self, at, side=None, metres=None):
        """标记在镜头右边 side 度、离这里 metres 米。看不到标记时照记着的地方算；看得到、读不到距离时只改方向。"""
        x, z, yaw = at
        if self.far is not None:
            self.far = dist(self.goal, (x, z))
        if metres is not None:
            self.odd = self.odd+1 if self.far is not None and abs(metres-self.far) > 15 else 0
            if self.odd % 3 == 0:               # 偶尔会读错一两张
                self.far = metres
        if side is not None:
            dx, dz = ahead(yaw+side, self.far or FAR)
            self.goal = x+dx, z+dz

    def side(self, at):
        """标记快到跟前时会消失，照记着的地方算它在镜头右边多少度。"""
        return wrap(degrees(atan2(self.goal[0]-at[0], self.goal[1]-at[1]))-at[2])

    def aside(self, at, heading, far=8.):
        """照记下的路往 heading 走，前面有撞过的东西就从旁边让过去。返回该往右转多少度。"""
        if not self.walls:
            return heading
        dx, dz = ahead(at[2]+heading, far)
        goal, self.goal = self.goal, (at[0]+dx, at[1]+dz)
        try:
            spot = self.plan(at[:2])
        finally:
            self.goal = goal
        return wrap(degrees(atan2(spot[0]-at[0], spot[1]-at[1]))-at[2])

    def rest(self):
        """松开过 W，或刚转过一个大弯：从头看走没走动。"""
        self.path = []

    def blocked(self, t, at):
        """按着 W 时每张新画面问一次。该走的和真走了的差出来的那一份，就是被挡住的方向：正着撞上是正前方，贴着墙滑是墙那边。"""
        x, z, yaw = at
        if not self.track or dist(self.track[-1], (x, z)) >= 1:
            self.track.append((x, z))
        self.path.append((t, x, z, yaw))
        old = next((k for k in reversed(range(len(self.path))) if t-self.path[k][0] >= WATCH), None)
        if old is None:
            return False
        self.path = path = self.path[old:]     # 隔几张才对得上时也保留上一处
        span = t-path[0][0]
        want = [ahead(b[3], (b[0]-a[0])/span) for a, b in zip(path, path[1:])]      # 中间转过视角，就一段一段照当时的朝向算
        right, forward = sum(dx for dx, _ in want), sum(dz for _, dz in want)
        dx, dz = x-path[0][1], z-path[0][2]
        travel = hypot(dx, dz)
        # 慢慢上坡时后半段也在往前走。刚撞停时只有前半段走得快，贴墙横滑则方向不对。
        middle = path[(len(path)-1)//2]
        if travel > DRIFT and dx*right+dz*forward > .85*travel and hypot(x-middle[1], z-middle[2]) >= travel/3:
            return False
        u, v = right-dx/(SPEED*span), forward-dz/(SPEED*span)
        if hypot(u, v) < SHORT:
            return False
        self.walls.append((x, z, u/hypot(u, v), v/hypot(u, v)))
        self.stalled = travel < SPEED*span*SHORT
        self.path, self.planned = [], -inf
        return True

    def jump(self, t, at, allowed, climb=None):
        """返回跳前转角，直跳是 0。等落地时不改方向，跳不过去才记下墙。"""
        here = at[:2]
        if self.landing is None:
            if not self.blocked(t, at) or not allowed:
                return None
            # 图上看不出栏杆有多长。在同一面墙旁又撞上，沿用绕行，直到走出这一带。
            _, _, u, v = self.walls[-1]
            if any(dist(here, spot) < 5 for spot in self.checked):
                self.unsure = here
                return None
            # 旁边碰过墙，这里却有「翻越」，先从这里直跳一次。
            if self.stalled:
                self.checked.append(here)
            over = self.stalled and climb and climb()
            if not over and any(dist(here, (x, z)) < 2*LONG and u*a+v*b > .9 for x, z, a, b in self.walls[:-1]):
                self.unsure = here
                return None
            if not self.stalled:
                return None
            self.hit = self.walls.pop()
            self.attempt = 1
            angle = 0
        else:
            if t < self.landing:
                return None
            self.landing = None
            x, z, u, v = self.hit
            if (here[0]-x)*u+(here[1]-z)*v >= 2:   # 贴着墙滑出去不算跳过了墙
                return None
            if not allowed:
                return None
            self.planned = -inf
            if self.attempt == 2 or self.slant is None and self.detouring:
                self.walls.append(self.hit)
                if self.attempt == 2 and self.read_map:
                    self.bend = self.unsure = None
                    self.anchor = self.anchor or self.goal
                    self.stops.append((x+2*u-self.anchor[0], z+2*v-self.anchor[1]))
                return None
            self.attempt = 2
            angle = self.slant
            if angle is None:                   # 没有小地图路线，照原来的绕行方向斜跳
                self.walls.append(self.hit)
                angle = SLANT if self.turn(t, at) > 0 else -SLANT
                self.walls.pop()
                self.planned = -inf
        self.landing = t+LAND
        return angle

    def obstacles(self, at):
        """巡逻点不随距离读数的抖动挪动。把记下的地方转到当前小地图上，向右、向前为正。"""
        x, z, yaw = at
        u, v = ahead(yaw)
        points = []
        for a, b in self.stops:
            dx, dz = self.anchor[0]+a-x, self.anchor[1]+b-z
            points.append((dx*v-dz*u, dx*u+dz*v))
        return points

    def _route(self, frame, at, bearing):
        here = at[:2]
        if self.unsure and dist(here, self.unsure) <= ROOM:
            return None
        route = street_map.plan(self.read_map(frame), bearing, self.far, self.obstacles(at))
        if not route or route.confidence < .65:
            return None
        # 刚掉过头又要掉回去，先按老办法走出这一带。
        if abs(route.heading) > 90:
            if self.bend and dist(here, self.bend) < 8:
                self.unsure = here
                return None
            self.bend = here
        return route

    def turn(self, t, at, frame=None, bearing=None):
        """现在该往右转多少度。"""
        here = at[:2]
        if self.read_map and bearing is not None:
            route = self._route(frame, at, bearing)
            if route:
                self.slant = SLANT if wrap(bearing-route.heading) > 0 else -SLANT
                self.note = '照小地图绕开房子' if abs(wrap(route.heading-bearing)) >= 4 else ''
                return route.heading
            self.slant = None
            self.note = '小地图看不清，直接朝目标走'
        if t-self.planned >= AGAIN or dist(self.next, here) < 1.5:
            self.next, self.planned = self.plan(here), t
            self.detouring = self.next != self.goal
        if self.detouring:
            self.note = '这里过不去，换条路'
        return wrap(degrees(atan2(self.next[0]-here[0], self.next[1]-here[1]))-at[2])

    def plan(self, here):
        """避开过不去的地方往标记走，返回第一段直走到哪里。只是不划算，不算走不通：四面都撞过时，走最像有路的一边。"""
        if not self.walls:
            return self.goal
        # 撞过的地方全都算上，不只看近处的：不然走远几步就忘了，又会走回去
        xs, zs = zip(here, *(wall[:2] for wall in self.walls))
        left, low = min(xs)-ROOM, min(zs)-ROOM
        x, z = left+np.arange(max(xs)+ROOM-left)[:, None], low+np.arange(max(zs)+ROOM-low)

        def cell(spot):
            return round(spot[0]-left), round(spot[1]-low)

        def line(a, b):
            """从一格直着走到另一格，路上每一格的代价；出了这块地方的不算。"""
            i, j = (np.linspace(p, q, max(abs(b[0]-a[0]), abs(b[1]-a[1]))+1).round().astype(int)[:-1] for p, q in zip(a, b))
            inside = (i >= 0) & (i < n) & (j >= 0) & (j < m)
            return toll[i[inside], j[inside]]
        toll = np.ones(np.broadcast_shapes(x.shape, z.shape))
        for a, b, u, v in self.walls:
            deep, along = (x-a)*u+(z-b)*v-1.2, (x-a)*v-(z-b)*u
            toll += HARD*np.exp(-(deep/THICK)**2-(along/LONG)**2)
        n, m = toll.shape
        for i, j in map(cell, self.track):
            if 0 <= i < n and 0 <= j < m:
                toll[i, j] = 1              # 走过的地方是空的
        start = cell(here)
        if line(start, cell(self.goal)).max(initial=1) < 1.5:
            return self.goal
        # 从标记往回，算每一格离它还要多少。标记在这块地方外面时，从朝着它的那几边算起，外面都当作走得通
        away = np.hypot(x-self.goal[0], z-self.goal[1])
        cost = np.full((n+2, m+2), inf)
        inner = cost[1:-1, 1:-1]
        i, j = cell(self.goal)
        if 0 <= i < n and 0 <= j < m:
            inner[i, j] = 0
        for edge, outside in ((np.s_[0], i < 0), (np.s_[-1], i >= n), (np.s_[:, 0], j < 0), (np.s_[:, -1], j >= m)):
            if outside:
                inner[edge] = away[edge]
        ends = np.isfinite(inner)
        less, before = np.minimum, None
        while not np.array_equal(before, inner):
            before = inner.copy()
            straight = less(less(cost[:-2, 1:-1], cost[2:, 1:-1]), less(cost[1:-1, :-2], cost[1:-1, 2:]))+toll
            slanting = less(less(cost[:-2, :-2], cost[2:, 2:]), less(cost[:-2, 2:], cost[2:, :-2]))+2**.5*toll
            less(inner, less(straight, slanting), out=inner)
        path = [start]
        while not ends[path[-1]] and len(path) < NEXT:
            i, j = path[-1]
            path.append(min(((i+di, j+dj) for di, dj in STEPS), key=lambda at: cost[at[0]+1, at[1]+1]))
        for spot in reversed(path[1:]):     # 直着走过去和照格子走差不多，就直着走
            if line(start, spot).mean()*dist(start, spot) < inner[start]-inner[spot]+3:
                break
        return left+spot[0], low+spot[1]
