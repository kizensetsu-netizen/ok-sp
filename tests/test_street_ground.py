"""从小地图上看自己走到了哪里。小地图是画出来的，不含游戏截图；实录里的核对结果写在 street_ground 开头。"""
from functools import lru_cache
from math import cos, hypot, radians, sin
import unittest

import cv2
import numpy as np

from src.daily_flow.modules.marker_vision import MAP_AT, MAP_METRES
from src.daily_flow.modules.street_ground import Ground
from src.resolution import normalize_frame

SIZES = (3840, 2160), (2560, 1440), (1920, 1080), (1280, 720)
FINE = 4                    # 画的街区每米多少像素
SIDE = 180                  # 街区多少米见方


@lru_cache(maxsize=1)
def town():
    """从上往下看的街区：灰的路，深浅不一的房顶，几棵树。北在上。"""
    rng = np.random.default_rng(7)
    image = np.full((SIDE*FINE, SIDE*FINE, 3), (96, 100, 104), np.uint8)
    for _ in range(170):
        x, y, turn = *rng.uniform(0, SIDE, 2), rng.uniform(0, 90)
        shade = rng.uniform(35, 120)
        box = cv2.boxPoints(((x*FINE, y*FINE), tuple(rng.uniform(5, 18, 2)*FINE), turn))
        cv2.fillPoly(image, [np.int32(box)], (shade*.8, shade*.9, shade))
    for x, y in rng.uniform(0, SIDE, (120, 2)):
        cv2.circle(image, (int(x*FINE), int(y*FINE)), int(rng.uniform(1, 2.5)*FINE), (45, 70, 60), -1)
    return image


def pulse(image, center, radius, light, scale):
    """任务范围：外沿最亮，往里渐淡。"""
    y, x = np.ogrid[:len(image), :image.shape[1]]
    depth = radius-np.hypot(x-center[0], y-center[1])/scale
    alpha = light*(depth >= 0)*(.18+.82*np.clip(1-depth/14, 0, 1)**2)
    image[:] = image+(np.array([227, 250, 254])-image)*alpha[..., None]


def screen(x, y, yaw, size=(3840, 2160), icons=((40, -30), (-20, 45)), circle=None):
    """站在往东 x、往北 y 米处，镜头朝着北偏东 yaw 度时的画面：除了小地图都是灰的。图标不随镜头转。"""
    scale, turn = size[0]/1920, radians(yaw)
    frame = np.full((size[1], size[0], 3), 90, np.uint8)
    (cx, cy, _), half = (round(q*scale) for q in MAP_AT), round(80*scale)
    k = MAP_METRES/scale*FINE           # 小地图上一个像素是街区图上多少像素
    at = np.float32([[k*cos(turn), -k*sin(turn), 0], [k*sin(turn), k*cos(turn), 0]])
    at[:, 2] = (SIDE/2+x)*FINE-at[0, :2].sum()*half, (SIDE/2-y)*FINE-at[1, :2].sum()*half
    disc = cv2.warpAffine(town(), at, (2*half+1, 2*half+1), flags=cv2.INTER_AREA | cv2.WARP_INVERSE_MAP)
    if circle:
        disc = cv2.convertScaleAbs(disc, alpha=.55, beta=38)
        dx, dy, radius, light = circle
        pulse(disc, (half+dx*scale, half+dy*scale), radius, light, scale)
    cv2.fillPoly(disc, [np.int32([(half+a*scale, half+b*scale) for a, b in ((0, -11), (8, 9), (0, 4), (-8, 9))])], (190, 230, 245))
    for a, b in icons:
        cv2.circle(disc, (round(half+a*scale), round(half+b*scale)), round(9*scale), (250, 250, 250), -1)
    v, u = np.mgrid[-half:half+1, -half:half+1]
    part = frame[cy-half:cy+half+1, cx-half:cx+half+1]
    part[u*u+v*v <= half*half] = disc[u*u+v*v <= half*half]
    return normalize_frame(frame)


class GroundTest(unittest.TestCase):
    def test_quest_circle_while_walking_and_standing(self):
        for size in SIZES[:3]:
            for circle in ((50, -52, 78), (-35, 22, 43), (22, 23, 32)):
                with self.subTest(size=size, circle=circle):
                    ground = Ground()
                    ground(screen(0, 0, 0, size, circle=(*circle, 0)), 0)
                    for k, light in enumerate((.95, .55, .78, .95), 1):
                        y = min(k*3, 6)
                        at = ground(screen(0, y, 0, size, circle=(*circle, light)), k*.8)
                        self.assertIsNotNone(at)
                        self.assertLess(hypot(at[0], at[1]-y), .3)
                        self.assertLess(abs(at[2]), 2)

    def walk(self, steps, size=(3840, 2160)):
        """steps：[(走几秒, 转多少度)]，每秒 4.4 米，每 .2 秒看一张。返回最远差了多少米、多少度。"""
        ground, t, x, y, yaw, worst = Ground(), 0., 0., 0., 30., (0., 0.)
        self.assertEqual(ground(screen(x, y, yaw, size), t), (0, 0, 0))
        for seconds, turn in steps:
            for k in range(round(seconds/.2)):
                t, yaw = t+.2, yaw+(turn if k == 0 else 0)
                x, y = x+.88*sin(radians(yaw)), y+.88*cos(radians(yaw))
                seen = ground(screen(x, y, yaw, size), t)
                self.assertIsNotNone(seen, (size, round(t, 1)))
                right, up = x*cos(radians(30))-y*sin(radians(30)), x*sin(radians(30))+y*cos(radians(30))    # 刚开始朝哪，哪就是上
                worst = max(worst[0], hypot(seen[0]-right, seen[1]-up)), max(worst[1], abs((seen[2]-yaw+30+180) % 360-180))
        return worst

    def test_way_and_heading_at_every_source_size(self):
        for size in SIZES:
            far, turned = self.walk([(1.6, 0), (1, 70), (1, -120), (.6, 175)], size)
            self.assertLess(far, 1, size)
            self.assertLess(turned, 3, size)

    def test_standing_still_stays_in_place(self):
        """推着墙走不动时，小地图不动；图标挪了、周围的画面在动都不影响。"""
        ground = Ground()
        ground(screen(5, 5, 0), 0.)
        for k in range(1, 6):
            x, y, _ = ground(screen(5, 5, 0, icons=((40-3*k, -30), (-20, 45+k))), k*.2)
            self.assertLess(hypot(x, y), .2)

    def test_unknown_picture_is_not_a_position_and_the_map_is_found_again(self):
        ground = Ground()
        ground(screen(0, 0, 0), 0.)
        self.assertIsNone(ground(np.full((1080, 1920, 3), 90, np.uint8), .2))
        noise = np.random.default_rng(1).integers(0, 160, (1080, 1920, 3)).astype(np.uint8)
        self.assertIsNone(ground(noise, .4))
        x, y, _ = ground(screen(0, 4, 0), .9)
        self.assertLess(hypot(x, y-4), .5)


if __name__ == '__main__':
    unittest.main()
