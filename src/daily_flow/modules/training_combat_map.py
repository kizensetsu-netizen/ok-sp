"""只读历练战斗小地图。正上方就是镜头正前方，角度以它为零，右为正。距离用 1080p 小地图像素。

2026-12-27 实机只转镜头：箭头和敌人方向一起反向转过同样的角度。箭头是角色朝向，按 W 走的是镜头方向，所以不按箭头算。"""
from dataclasses import dataclass
from math import atan2, degrees, hypot

import cv2
import numpy as np

from src.resolution import BASE, normalize_frame


@dataclass(frozen=True)
class Enemy:
    bearing: float
    distance: float | None  # 外圈一段弧只说明远处有敌人，不能数人或测距


CONTACT = 18  # 箭头从中心到尖端约 12 像素，圆点半径约 5～7 像素
_ANGLE = np.radians(np.arange(360, dtype=np.float32))
_RADIUS = np.array([79, 81.25, 83, 85.25, 89, 93, 94, 95, 99], np.float32)[:, None]
_DX, _DY = _RADIUS*np.sin(_ANGLE), -_RADIUS*np.cos(_ANGLE)


def _arrow(image):
    # 圆心就在箭头上。箭头由浅金色的尖角和尾部菱形组成，界面会横移，先找这两块再定圆心。
    b, g, r = cv2.split(image[90:137, 85:136].astype(np.int16))
    gold = (r >= 198) & (g >= 173) & (b >= 110) & (r-g < 43) & (g-b > 24)
    _, _, stats, points = cv2.connectedComponentsWithStats(gold.astype(np.uint8))
    tips = [p for s, p in zip(stats[1:], points[1:]) if 70 <= s[4] <= 125]     # 三种分辨率的实图在 71～110
    tails = [p for s, p in zip(stats[1:], points[1:]) if 28 <= s[4] <= 48]
    if len(tips) != 1 or len(tails) != 1:
        return
    if not 5.5 <= hypot(*(tips[0]-tails[0])) <= 7.5:
        return
    x, y = .75*tips[0]+.25*tails[0]
    return x+85, y+90


def _arcs(ring):
    # 弧心会发白，沿半径看两侧的黄光和亮度差，排除透过地图的金叶和天空。
    b, g, r = cv2.split(ring)
    light = g[1:4].max(0)
    bright = (light >= 170) & (r[1:4].max(0) >= 195)
    rise = light-g[0] > 30
    ridge = rise & ((light-g[4] > 20) | (b[2]-b[4] > 40))
    # 弧外恰好是亮天时，要求弧心连续发白，内侧仍有反差，并且能看清更多黄边。
    white = rise & (g[2] > 242) & (r[2] > 245) & (b[2] > 155)
    gold = ((g-b > 55) & (r >= 180)).any(0)
    # 从暗处切开圆环，跨过正上方的弧只记一次。
    if bright.all():
        return
    start = np.argmin(bright)
    edges = np.flatnonzero(np.diff(np.roll(bright, -start), append=False))
    for left, right in edges.reshape(-1, 2):
        if 24 <= right-left <= 90:
            part = (np.arange(left+1, right+1)+start) % 360
            count = gold[part].sum()
            if (ridge[part].mean() >= .55 and count >= 12) or (white[part].mean() >= .60 and count >= 20):
                yield start+(left+right+1)/2


def _dots(image, cx, cy):
    b, g, r = cv2.split(image.astype(np.int16))
    yellow = (r >= 200) & (g >= 155) & (g-b >= 73) & (r-g >= 26) & (r-g <= 58)
    # 有的点会变橙并带细光圈。只取实心部分。
    orange = ((r >= 178) & (r <= 222) & (g >= 106) & (g <= 145) & (b >= 34) &
              (b <= 71) & (r-g >= 63) & (r-g <= 88) & (g-b >= 60))
    mask = (yellow | orange).astype(np.uint8)
    _, labels, stats, points = cv2.connectedComponentsWithStats(mask)
    dots = []
    for i, (x, y, w, h, area) in enumerate(stats[1:], 1):
        if not x or not y or area < 8 or area > 400 or max(w, h) > 36:
            continue
        u, v = points[i]
        # 紧贴箭头时点会被盖住一部分。只剩一小片时不要转向远处的敌人。
        if hypot(u-cx, v-cy) <= CONTACT and max(w, h) <= 14:
            if area < 22 or min(w, h) < 4:
                return None
            dots.append((u, v))
            continue
        if area < 28 or min(w, h) < 6:
            continue
        # 相邻的圆点可能粘在一起。只认能放下圆心的峰，细弧和火星放不下。
        patch = (labels[y-1:y+h+1, x-1:x+w+1] == i).astype(np.uint8)
        depth = cv2.distanceTransform(patch, cv2.DIST_L2, 5)
        peaks = (depth >= 3) & (depth <= 8) & (depth == cv2.dilate(depth, np.ones((9, 9), np.uint8)))
        # 同一圆心附近等高的峰只算一个点。
        peaks = cv2.dilate(peaks.astype(np.uint8), np.ones((5, 5), np.uint8))
        for px, py in cv2.connectedComponentsWithStats(peaks)[3][1:]:
            dots.append((x-1+px, y-1+py))
    return dots


def read_map(frame):
    """None 表示地图读不清，空元组表示地图上没看到敌人。战斗循环已归一，离线也可传原图。"""
    if frame.shape[1::-1] != BASE:
        frame = normalize_frame(frame)
    image = frame[30:256, 80:300, :3]
    arrow = _arrow(image)
    if arrow is None:
        return None
    cx, cy = arrow
    if image[60:166, 57:163, 1].mean() > 150:
        return None
    rings = cv2.remap(image, (cx+_DX).astype(np.float32), (cy+_DY).astype(np.float32),
                      cv2.INTER_LINEAR).astype(np.int16)
    # 战斗地图的两条细亮圈，中间有暗缝。大世界也有箭头，不能只认箭头。
    inner, first, gap, second = rings[:4, :, 1]
    if np.mean((first-inner > 3) & (first-gap > 3) & (second-gap > 6)) < .30:
        return None

    dots = _dots(image, cx, cy)
    if dots is None:
        return None
    enemies = []
    for x, y in dots:
        distance = hypot(x-cx, y-cy)
        if distance <= 94:
            enemies.append(Enemy(degrees(atan2(x-cx, cy-y)), distance))
    enemies.extend(Enemy((angle+180) % 360-180, None) for angle in _arcs(rings[4:]))
    return tuple(enemies)
