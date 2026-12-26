"""从街道小地图找路。上方是镜头前方，右转为正。坐标以玩家为原点，向右、向前为正，单位为米。"""
from dataclasses import dataclass
from heapq import heappop, heappush
from math import atan2, cos, degrees, hypot, inf, radians, sin

import cv2
import numpy as np

from src.daily_flow.modules.marker_vision import MAP_METRES as CELL
from src.daily_flow.modules.street_ground import quest_area

FREE, UNKNOWN, BLOCKED = 0, 1, 2
RADIUS = 68                     # 再往外有方位字母
Y, X = np.mgrid[-RADIUS:RADIUS+1, -RADIUS:RADIUS+1]
FAR = np.hypot(X, Y)
INSIDE = FAR <= RADIUS
EDGE = INSIDE & (FAR > RADIUS-1)
LINE, DIAGONAL = np.ones((1, 33), np.uint8), np.eye(23, dtype=np.uint8)
RADII = np.hypot(*np.ogrid[-85:86, -85:86])
ANGLES = np.radians(np.arange(0, 360, 3))
RING = tuple(np.rint(85+np.arange(74, 84)[:, None]*v).astype(int) for v in (np.sin(ANGLES), np.cos(ANGLES)))


@dataclass(frozen=True)
class Route:
    heading: float              # 先向右转多少度
    length: float               # 图内路长，图外加直线估计
    confidence: float           # 路上可辨认的比例，图外不计
    path: tuple                 # 图内经过的点，含起点


def _map(frame):
    if frame is None or frame.ndim != 3 or frame.shape[2] < 3:
        return None
    h, w = frame.shape[:2]
    if (w, h) == (420, 420):    # 4K 实录左上角 (180, 80) 起的裁图
        area = frame
    elif w*9 == h*16 and h >= 720:
        x, y, size = (round(v*h/2160) for v in (180, 80, 420))
        area = frame[y:y+size, x:x+size]
    else:
        return None
    # 实录里圆心在裁图的 (202, 205) 附近。只缩放小地图。
    return cv2.resize(area[:, :, :3], (210, 210), interpolation=cv2.INTER_AREA)[17:188, 16:187]


def _strips():
    """从各个角度看，箭头旁边有没有一条直墙。每条线两端各看 14 格屋顶。"""
    angle, offset, along = np.ogrid[0:360:5, 4:14, -28:29]
    a = np.radians(angle)
    x = offset*np.sin(a)+along*np.cos(a)
    y = along*np.sin(a)-offset*np.cos(a)
    return np.rint(85+y).astype(int), np.rint(85+x).astype(int)


STRIPS = _strips()


def _behind_arrow(wall):
    """只续上两头都看得清的墙，避免从箭头下穿过整排房子。两侧难分时不补。"""
    lines = wall[STRIPS]
    score = np.minimum(lines[:, :, :14].sum(2), lines[:, :, -14:].sum(2))
    score = cv2.blur(score.astype(np.float32), (3, 1))
    i, j = np.unravel_index(score.argmax(), score.shape)
    if score[i, j] >= 11 and score[i, j]-score[(i+36) % 72].max() >= 4:
        y, x = (line[i, j] for line in STRIPS)
        left, right = np.flatnonzero(lines[i, j])[[0, -1]]
        cv2.line(wall, (x[left], y[left]), (x[right], y[right]), 1, 2)


def read(frame):
    """返回每格 CELL 米的方阵，行向下、列向右。圆外未知。看不到街道小地图时返回 None。"""
    area = _map(frame)
    if area is None:
        return None
    b, g, r = cv2.split(area.astype(np.int16))
    warm = r-b
    # 同时要有亮箭头、金色圆边和地面。室内也可能显示街图，脚下大片瓦顶时不能用。
    arrow = (RADII < 16) & (r > 193) & (g > 177) & (b > 108)
    rim = g[RING]
    bright = rim[5:].max(0)-rim[:3].mean(0) > 18
    if not 65 < arrow.sum() < 420 or bright.sum() < 60:
        return None
    if ((RADII < 45) & (warm > 75) & (r-g > 36)).sum() > 700:
        return None

    # 白边、蓝底和箭头的光晕都不参加判色。
    icon = ((b > 160) & (g > 168) & (r > 165)) | ((warm < -28) & (b > 100))
    depth = quest_area(area)
    if depth is not None:
        # 任务白边往里渐淡。最亮的一带和图标一样，沿两头看得清的路补齐。
        icon |= (depth >= -1) & (depth <= 6)
    icon = cv2.dilate(icon.astype(np.uint8), np.ones((7, 7), np.uint8)) > 0
    visible = (RADII <= RADIUS) & (RADII > 14) & ~icon
    street = visible & (((r < 85) & (warm < 16)) | ((r >= 105) & (warm < 30) & (warm >= 0)))
    # 屋顶多是棕色或橄榄色的连片色块。零碎树影、浅色铺地、台阶留作未知。
    roof = visible & (r >= 78) & (warm >= 27) & (warm*4 >= r) & (r-g >= -3) & (r-g < 46)
    roof &= (g >= 60) | (r-g < 20)
    if depth is not None:
        # 叠白光后，红蓝色差和蓝色到白色的差等比缩小。灰路仍是灰路，棕屋顶也不能当路。
        inside = visible & (depth > 6)
        brown = inside & (warm >= 20) & (warm >= .22*(255-b)) & (r-g >= .25*warm) & (r-g < 46)
        roof |= brown
        street |= inside & (abs(warm) < 16) & (abs(r-g) < 16)
        street &= ~brown
    wall = cv2.blur(roof.astype(np.float32), (7, 7)) > .46
    wall = cv2.morphologyEx(wall.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8)) > 0
    share = cv2.blur(street.astype(np.float32), (5, 5))
    road = share > .55
    if depth is not None:
        # 白边旁边只在看得清的格子里数路，避免在路上留下一圈缺口。
        visible_part = cv2.blur(visible.astype(np.float32), (5, 5))
        road |= street & (abs(depth) < 14) & (share > .55*visible_part)
    if road.sum() < 350:
        return None
    nearby = cv2.boxFilter(road.astype(np.int16)-wall, -1, (33, 33), normalize=False)
    grid = np.full(r.shape, UNKNOWN, np.uint8)
    grid[road | (~visible & (nearby > 130))] = FREE
    # 补屋顶的小缺口时不能把看得清的窄巷也封上。
    wall = (wall & visible & ~(road & street)).astype(np.uint8)
    _behind_arrow(wall)
    # 图标盖在巷子上时，两旁都是房子。沿巷子看，图标两头都是路、中间没墙才接起来。
    road = road.astype(np.uint8)
    for axis in (LINE, LINE.T, DIAGONAL, DIAGONAL[::-1]):
        across = cv2.morphologyEx(road, cv2.MORPH_CLOSE, axis)
        grid[icon & (across > 0) & (cv2.dilate(wall, axis) == 0)] = FREE
    grid[wall > 0] = BLOCKED
    cut = 85-RADIUS
    grid = grid[cut:-cut, cut:-cut]
    grid[~INSIDE] = UNKNOWN
    return grid


def _search(cost, estimate, ends):
    """八方向 A*。图外目标的每个出口还要走 estimate 那么远，第一个出队的出口总价最低。"""
    # 圆的四个顶点也可以走，外面补一圈，邻居下标不会越界。
    cost = np.pad(cost, 1, constant_values=inf)
    estimate, ends = np.pad(estimate, 1), np.pad(ends, 1)
    width = len(cost)
    start = cost.size//2
    cost, estimate, ends = (a.ravel().tolist() for a in (cost, estimate, ends))
    best, parent = [inf]*len(cost), [-1]*len(cost)
    best[start] = 0.
    queue = [(estimate[start], 0., start)]
    steps = [(i*width+j, i*width, j, 2**.5 if i*j else 1.)
             for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]
    while queue:
        _, spent, at = heappop(queue)
        if spent != best[at]:
            continue
        if ends[at]:
            path = []
            while at != -1:
                y, x = divmod(at, width)
                path.append((y-1, x-1))
                at = parent[at]
            return path[::-1]
        for step, row, col, length in steps:
            other = at+step
            total = spent+cost[other]*length
            if total >= best[other] or cost[at+row] == inf or cost[at+col] == inf:
                continue
            best[other], parent[other] = total, at
            heappush(queue, (total+estimate[other], total, other))
    return None


def _heading(path, cost):
    """看前面约八米。转弯时缩到能直走的地方，斜走也不能切墙角。"""
    travel, limit = 0., 1
    for limit, ((y, x), (v, u)) in enumerate(zip(path, path[1:]), 1):
        travel += hypot(v-y, u-x)*CELL
        if travel >= 8:
            break
    for y, x in reversed(path[1:limit+1]):
        dy, dx = y-RADIUS, x-RADIUS
        n = max(abs(dx), abs(dy))
        v = u = RADIUS
        for i in range(1, n+1):
            r, c = RADIUS+round(dy*i/n), RADIUS+round(dx*i/n)
            if max(cost[r, c], cost[r, u], cost[v, c]) == inf:
                break
            v, u = r, c
        else:
            return degrees(atan2(dx, -dy))


def plan(grid, bearing, distance, blocked=()):
    """bearing 是目标偏右的度数，distance 是米数，None 时只找出口并计图内路长。
    blocked 为障碍中心 (右, 前)，周围 1.5 米不走。认不清或走不通返回 None。
    """
    if grid is None or not np.any(grid == FREE):
        return None
    far = distance/CELL if distance is not None else 2*RADIUS
    dx, dy = far*sin(radians(bearing)), -far*cos(radians(bearing))
    wall = grid == BLOCKED
    for x, y in blocked:
        wall |= (X*CELL-x)**2+(Y*CELL+y)**2 <= 1.5**2
    if wall[RADIUS, RADIUS] or far <= 0:
        return None
    if far > RADIUS or hypot(round(dx), round(dy)) > RADIUS:
        ends = EDGE
    else:
        dx, dy = round(dx), round(dy)
        if not (dx or dy):
            return None
        ends = (X == dx) & (Y == dy)
    estimate = np.hypot(X-dx, Y-dy)
    if not (ends & ~wall).any():
        return None
    room = cv2.distanceTransform((~wall).astype(np.uint8), cv2.DIST_L2, 5)*CELL
    cost = 1 + .8*(grid == UNKNOWN) + 2*np.maximum(0, 1.5-room) + .08*np.maximum(0, 4-room)
    cost[wall | ~INSIDE] = inf
    # 一路空旷就直接对准标记，避免八方向格子把斜路拧成先直走再斜走。
    y, x = divmod(int(np.where(ends, estimate, inf).argmin()), len(grid))
    n = max(abs(x-RADIUS), abs(y-RADIUS))+1
    ix = np.rint(np.linspace(RADIUS, x, n)).astype(int)
    iy = np.rint(np.linspace(RADIUS, y, n)).astype(int)
    if cost[iy, ix].max() == 1:
        end = (x-RADIUS)*CELL, (RADIUS-y)*CELL
        return Route(bearing, distance if distance is not None else hypot(*end), 1., ((0., 0.), end))
    path = _search(cost, estimate, ends)
    if not path or not any(grid[p] == FREE for p in path[1:1+round(8/CELL)]):
        return None
    points = tuple(((x-RADIUS)*CELL, (RADIUS-y)*CELL) for y, x in path)
    length = sum(hypot(x-u, y-v) for (x, y), (u, v) in zip(points, points[1:]))
    if distance is not None:
        length += float(estimate[path[-1]])*CELL
    confidence = sum(1 for p in path if grid[p] == FREE)/len(path)
    return Route(_heading(path, cost), length, confidence, points)
