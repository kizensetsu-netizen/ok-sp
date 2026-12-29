"""聚集区的白边、地图角标和说明。坐标按 1920×1080，量自国服的地图和街头画面。"""
from dataclasses import dataclass
from functools import lru_cache
from math import atan2, degrees, hypot

import cv2
import numpy as np

from src.daily_flow.modules import map_travel, street_ui
from src.daily_flow.modules.marker_vision import MAP_AT, MAP_METRES, RING, Marker, _grid, _metres, _peaks, screen_bearing
from src.daily_flow.ocr import read_region_words

SMALL, WORLD, LARGE = .883, 1., 1.14


@lru_cache(maxsize=3)
def _rim(scale):
    """菱形四角各截去一小段。地图上右上角让给数字，中央头像不参与比对。"""
    n, x, y, kernel = _grid(16, scale)
    edge = np.maximum((abs(x)+abs(y)-14.1)*.707, np.maximum(abs(x), abs(y))-11.9)
    visible = (x <= 4) | (y >= -4) | (scale == WORLD)
    line = kernel((abs(edge) < {SMALL: .77, WORLD: .5, LARGE: .6}[scale]) & visible)
    outside = kernel((edge > 1.5) & (edge < 3.2) & visible)
    inside = kernel((edge < -1.6) & (edge > -3.3) & visible)
    return n, line, line-.65*outside-.35*inside


def _aligned(area, i, j, n, contrast):
    """白边只有一个半像素宽，差半个像素就会算暗。在一像素以内挪到对得最准的位置，返回反差和那一块画面。"""
    edge = 2
    piece = area[max(0, j-edge):j+2*n+1+edge, max(0, i-edge):i+2*n+1+edge].astype('float32')
    if piece.shape[:2] != (2*n+1+2*edge,)*2:
        return 0., area[j:j+2*n+1, i:i+2*n+1]
    best = None
    for dy in (-.75, -.5, -.25, 0, .25, .5, .75):
        for dx in (-.75, -.5, -.25, 0, .25, .5, .75):
            moved = cv2.warpAffine(piece, np.float32([[1, 0, dx], [0, 1, dy]]), piece.shape[1::-1],
                                   flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP)[edge:-edge, edge:-edge]
            rise = float((moved.min(axis=2)*contrast).sum())
            if best is None or rise > best[0]:
                best = rise, moved
    return best


def diamonds(frame, box, scale):
    x, y, r, b = box
    area = frame[y:b, x:r, :3]
    n, line, contrast = _rim(scale)
    gray = cv2.min(cv2.min(area[:, :, 0], area[:, :, 1]), area[:, :, 2])
    rise = cv2.matchTemplate(gray.astype('float32'), contrast, cv2.TM_CCORR)
    # 大地图的白边经 4K 缩图柔化后，对准了反差最低约 75、亮度约 145，还要核对金色角标。
    floor = 72 if scale == LARGE else 80
    for i, j in _peaks(rise, floor-12):
        sharp, patch = _aligned(area, i, j, n, contrast)
        if sharp < floor:
            continue
        white = np.tensordot(line, patch, 2)
        # 排除青色的任务标记。小地图近处会被自己的金箭头盖住下角。
        if white.min() >= (142 if scale == LARGE else 150) and np.ptp(white) <= (18 if scale == SMALL else 12):
            yield x+i+n, y+j+n


def _gold(frame, point):
    """小地图上追踪时的金圈。"""
    x, y = point
    dy, dx = np.ogrid[-39:40, -39:40]
    b, g, r = cv2.split(frame[y-38:y+41, x-39:x+40, :3].astype('float32'))
    ink = (g > 146) & (g-b > 14) & (r-b > 29) & (r-g < 45)
    return np.count_nonzero(ink & (abs(np.hypot(dx, dy)-29) < 2)) > 170


@lru_cache(maxsize=1)
def _arcs():
    """选中时是上下左右四段圆弧，之间断开。圆周每四度算一格，返回四段各自的格子和断开处的格子。"""
    n = 45
    dy, dx = np.ogrid[-n:n+1, -n:n+1]
    turn = np.degrees(np.arctan2(dx, -dy)) % 360
    away = np.minimum(turn % 90, 90 - turn % 90)      # 离最近一段弧的正中多少度
    ring = abs(np.hypot(dx, dy)-36) < 2.6
    side, cell = ((turn+45) % 360 // 90).astype(int), (turn//4).astype(int)

    def cells(part):
        return [part & (cell == c) for c in np.unique(cell[part])]
    return n, [cells(ring & (away <= 20) & (side == q)) for q in range(4)], cells(ring & (away >= 29) & (away <= 34))


def selected(frame, point):
    """这一处有没有点中。认圆弧的淡金色，不看多亮：地图上方压暗时圈也跟着暗，沙地和追踪时放大的光圈都偏黄。

    任务标记可能盖住其中一段。光圈盖过圆弧的一瞬间认不出。"""
    n, arcs, gaps = _arcs()
    x, y = point
    area = frame[max(0, y+3-n):y+4+n, max(0, x-n):x+n+1, :3].astype('float32')
    if area.shape[:2] != (2*n+1, 2*n+1):
        return False
    b, g, r = cv2.split(area)
    gold = (r >= 140) & (g >= .925*r) & (b >= .72*r) & (b <= .875*r)

    def share(cells):
        return np.mean([gold[c].any() for c in cells])
    return sum(share(arc) >= .95 for arc in arcs) >= 3 and bool(share(gaps) < .5)


def marker(frame, task=None):
    """先看世界标记。贴边时箭头可能叠在任务标记下，这时锁定小地图上带金圈的那一处。"""
    cx, cy, rim = MAP_AT
    spots = [(x, y) for x, y in diamonds(frame, (102, 52, 280, 230), SMALL)
             if hypot(x-cx, y-cy) <= rim+5]
    world = list(diamonds(frame, (236, 147, 1685, 850), WORLD))
    if len(world) > 1:
        return None
    if world:
        x, y = world[0]
        edge = hypot((x-RING[0])/RING[2], (y-RING[1])/RING[3]) >= .985
        angle = screen_bearing(x, y, edge)
        metres = _metres(frame, task, (x-48, y+18, x+49, y+49)) if task and not edge else None
        if edge:
            spots = [p for p in spots if _gold(frame, p)]
        else:
            spots = [(a, b) for a, b in spots if abs(degrees(atan2(a-cx, cy-b))-angle) < 16]
        if len(spots) > 1:
            return None
        if not spots:
            return Marker(x, y, edge, angle, edge, metres, 1.)
    else:
        # 标记压在亮墙上认不出时看小地图。追踪的那处一直都在，远了贴着外圈，所以只剩一处就是它。金圈时大时小，有几处时才靠它分。
        if len(spots) > 1:
            spots = [p for p in spots if _gold(frame, p)]
        if len(spots) != 1:
            return None
        (x, y), edge, metres = spots[0], True, None
    a, b = spots[0]
    far = hypot(a-cx, b-cy)
    if metres is None and far < rim-4:
        metres = round(far*MAP_METRES)
    return Marker(x, y, edge, degrees(atan2(a-cx, cy-b)), False, metres, 1.)


def number(frame, x, y):
    """大地图角标是深底金字。实录有 2、3，下半截分别斜向左下和弯向右下，比哪边的笔画多。"""
    b, g, r = cv2.split(frame[y-21:y-6, x+8:x+20, :3].astype('float32'))
    ink = (r > 120) & (r-b > 23) & (r-g < 30)
    if not 20 <= ink.sum() <= 70 or np.median(g) > 105:
        return None
    if ink[:4].sum() < 4 or ink[12:].sum() < 4 or ink[3:6, 6:].sum() < 3:
        return None
    left, right = (int(ink[9:12, part].sum()) for part in (slice(2, 7), slice(7, None)))
    if right-left >= 2 and ink[6:9, 3:7].sum() >= 2:
        return 3
    if left-right >= 2:
        return 2


@dataclass(frozen=True)
class Area:
    point: tuple
    count: int
    selected: bool


def covered(frame, x, y):
    # 玩家箭头只挡一角时，白框仍能认出。实录中箭头附近有 150 多个亮金色像素，只有角标时最多 53 个。
    b, g, r = cv2.split(frame[y-25:y+26, x-25:x+26, :3].astype(np.int16))
    return np.count_nonzero((r > 219) & (g > 200) & (b >= 106) & (g-b > 32) & (r-g < 39)) >= 100


def areas(frame):
    right = 1320 if map_travel.panel_open(frame) else 1920
    return tuple(sorted((Area(p, n, selected(frame, p)) for p in diamonds(frame, (20, 90, right, 1040), LARGE)
                         if (n := number(frame, *p)) and not covered(frame, *p)), key=lambda a: a.point))


def named(frame, task, kind):
    if not map_travel.panel_open(frame) or not street_ui.lit(frame, street_ui.PANEL_WORD):
        return False
    title = ''.join(read_region_words(frame, task, 1410, 35, 1770, 90))
    return title == kind+'聚集区'


def panel(frame, task, kind):
    if not named(frame, task, kind):
        return None
    button = map_travel.panel_button(frame)
    if button and button[0] == map_travel.GOTO and street_ui.tracked(frame, task) is not None:
        return button
