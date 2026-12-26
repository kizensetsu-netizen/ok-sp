"""小地图外圈、观察徽记、「揭发」识别的合成测试。外圈按 12-23 街头录像量得的半径和颜色在 4K 画布上画出，再缩到各种客户区大小；

不含游戏截图，不能代替实机画面。录像上的核对结果见 street_vision 里各数值旁的说明。
"""
from math import cos, radians, sin
import unittest

import cv2
import numpy as np

from src.daily_flow.modules import street_vision as sv
from src.resolution import normalize_frame

SIZES = ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720))
CREAM, BAND = (150, 180, 190), (45, 48, 50)                             # BGR：米白细线、没上色时的暗圈
SUNSET, DUSK = (162, 182, 235), (100, 119, 152)                         # 晚霞的天，和它前面没上色的圈（圈是半透明的）
PAINT = {sv.RED: (45, 52, 185), sv.GOLD: (168, 218, 228)}               # 圈
POINTER = {sv.RED: (35, 35, 150), sv.GOLD: (90, 166, 198)}              # 圈外的尖角颜色更深
ORANGE = (84, 144, 217)                                                 # 圈右侧的活动图标
LEAF = (72, 80, 158)                                                    # 背后的红叶、樱花、砖墙：也红，绿和蓝却有红的一半


def polar(angle, radius):
    """1920×1080 里从小地图中心出发的一点 → 4K 坐标。"""
    x, y = sv.CENTER
    return round(2*(x+radius*sin(radians(angle)))), round(2*(y-radius*cos(radians(angle))))


def street(size=SIZES[0], color=None, angle=0, tall=0, wide=0, waves=0, sunset=False, leaves=False):
    """tall、wide 是尖角在圈外多高、占多少度；waves 是向外扩散的波纹有几道；leaves 是背后有一树红叶。"""
    image = np.full((2160, 3840, 3), SUNSET if sunset else 88, np.uint8)
    if not sunset:
        image[::40] = 120
    middle = polar(0, 0)
    for x, y, size_ in np.random.default_rng(5).integers((100, 0, 8), (680, 560, 26), (400, 3)).tolist() if leaves else ():
        cv2.circle(image, (x, y), size_, LEAF, -1, cv2.LINE_AA)
    cv2.circle(image, middle, 180, DUSK if sunset else BAND, -1, cv2.LINE_AA)
    cv2.circle(image, middle, 156, (70, 82, 96), -1, cv2.LINE_AA)       # 地图底色
    if color:
        cv2.circle(image, middle, 171, PAINT[color], 12, cv2.LINE_AA)
        for wave in range(waves):
            cv2.circle(image, middle, 2*(99+wave*8), PAINT[color], 4, cv2.LINE_AA)
        if tall:
            corners = [polar(angle-wide/2, 89), polar(angle, 91+tall), polar(angle+wide/2, 89), polar(angle, 86)]
            cv2.fillPoly(image, [np.array(corners, np.int32)], POINTER[color], cv2.LINE_AA)
    cv2.circle(image, middle, 162, CREAM if color != sv.GOLD else PAINT[color], 4, cv2.LINE_AA)
    cv2.circle(image, polar(108, 107), 14, ORANGE, -1, cv2.LINE_AA)
    return normalize_frame(cv2.resize(image, size, interpolation=cv2.INTER_AREA) if size != SIZES[0] else image)


class RingTests(unittest.TestCase):
    def test_plain_ring_and_pages_without_minimap(self):
        for size in SIZES:
            self.assertEqual(sv.read_ring(street(size)), sv.Ring(sv.PLAIN))
        self.assertIsNone(sv.read_ring(np.full((1080, 1920, 3), 60, np.uint8)))
        for paint in PAINT.values():      # 整片同色的过场和菜单
            self.assertIsNone(sv.read_ring(np.full((1080, 1920, 3), paint, np.uint8)))

    def test_pointer_direction_and_reach(self):
        for size in SIZES:
            for color in (sv.RED, sv.GOLD):
                for angle in (-179, -120, -30, 0, 12, 90, 171):
                    for reach, tall, wide in ((sv.FAR, 14, 20), (sv.NEAR, 30, 40)):
                        with self.subTest(size=size, color=color, angle=angle, reach=reach):
                            ring = sv.read_ring(street(size, color, angle, tall, wide))
                            self.assertEqual((ring.color, ring.reach), (color, reach))
                            self.assertLess(abs((ring.angle-angle+180) % 360-180), 2)

    def test_red_evening_sky_is_not_a_red_ring(self):
        """12-25 骑马经过广场时，粉红的天把没上色的圈读成了红圈，天还会盖住真红圈的尖角。"""
        for size in SIZES:
            self.assertEqual(sv.read_ring(street(size, sunset=True)), sv.Ring(sv.PLAIN))
            ring = sv.read_ring(street(size, sv.RED, 40, 14, 20, sunset=True))
            self.assertEqual((ring.color, ring.reach), (sv.RED, sv.FAR))
            self.assertLess(abs(ring.angle-40), 2)

    def test_the_pointer_is_seen_in_front_of_red_leaves(self):
        """12-26 实机：樱花、红叶、砖墙前面，远处的人读成了就在身边，人就停在七米外干找。"""
        for size in SIZES:
            for angle, reach, tall, wide in ((40, sv.FAR, 14, 20), (-150, sv.FAR, 14, 20), (100, sv.NEAR, 30, 40)):
                with self.subTest(size=size, angle=angle):
                    ring = sv.read_ring(street(size, sv.RED, angle, tall, wide, leaves=True))
                    self.assertEqual((ring.color, ring.reach), (sv.RED, reach))
                    self.assertLess(abs((ring.angle-angle+180) % 360-180), 4)
            self.assertEqual(sv.read_ring(street(size, sv.RED, leaves=True)), sv.Ring(sv.RED, sv.BESIDE))
            self.assertEqual(sv.read_ring(street(size, leaves=True)), sv.Ring(sv.PLAIN))

    def test_beside_has_no_direction(self):
        for size in SIZES:
            self.assertEqual(sv.read_ring(street(size, sv.RED)), sv.Ring(sv.RED, sv.BESIDE))

    def test_spreading_waves_give_no_direction(self):
        """刚走到身边时波纹向外扩散，圈外到处是红点，那一帧的尖角不能当方向用。"""
        ring = sv.read_ring(street(color=sv.RED, angle=40, tall=14, wide=20, waves=3))
        self.assertEqual(ring, sv.Ring(sv.RED, sv.BESIDE))


class WatchTests(unittest.TestCase):
    @staticmethod
    def screen(*names, shift=0):
        frame = np.full((1080, 1920, 3), (70, 60, 50), np.uint8)
        for name in names:
            left, top = map(int, sv.GLYPHS[name][0][:-4].split('_')[-2:])
            glyph = sv._glyph(name)
            frame[top+shift:top+shift+glyph.shape[0], left:left+glyph.shape[1]] = glyph[..., None]
        return frame

    def test_states_while_holding_the_right_button(self):
        self.assertIsNone(sv.watching(self.screen()))
        self.assertEqual(sv.watching(self.screen(sv.AIM)), sv.AIM)
        self.assertEqual(sv.watching(self.screen(sv.LOCK, shift=1)), sv.LOCK)

    def test_the_reticle_is_enough_right_after_pressing(self):
        """按下 .1 秒就有准星，顶部的徽记要 .45 秒才亮全。"""
        for size in SIZES:
            for ground in (60, 130):
                for x, y, state in ((960, 540, sv.AIM), (1100, 540, None), (0, 0, None)):
                    image = np.full((2160, 3840, 3), ground, np.uint8)
                    cv2.circle(image, (2*x-1, 2*y-1), 24, (240, 240, 240), 4, cv2.LINE_AA)
                    cv2.circle(image, (2*x-1, 2*y-1), 8, (240, 240, 240), -1, cv2.LINE_AA)
                    frame = normalize_frame(cv2.resize(image, size, interpolation=cv2.INTER_AREA))
                    self.assertEqual(sv.watching(frame), state, (size, ground, x, y))

    def test_expose_needs_its_own_prompt(self):
        self.assertFalse(sv.can_expose(self.screen(sv.LOCK)))
        self.assertTrue(sv.can_expose(self.screen(sv.LOCK, sv.EXPOSE)))

    def test_the_red_mark_must_be_on_them_in_the_middle(self):
        """揭发后红标锁在正中才打。红标没有，或同样的形状是白的、不在正中，都不打。"""
        left, top = map(int, sv.GLYPHS[sv.MARK][0][:-4].split('_')[-2:])
        glyph = sv._glyph(sv.MARK)
        height, width = glyph.shape
        for channels, right, targeted in (((2,), 0, True), ((0, 1, 2), 0, False), ((2,), 400, False)):
            frame = np.full((1080, 1920, 3), 60, np.uint8)
            place = frame[top:top+height, left+right:left+right+width]
            for channel in channels:
                place[..., channel] = np.maximum(place[..., channel], glyph)
            self.assertEqual(sv.targeted(frame), targeted, (channels, right))
        self.assertFalse(sv.targeted(self.screen()))


class ClueTests(unittest.TestCase):
    """对上人以后画面压暗、发糊，准星左边三处轮流冒出线索：一条暗底，上面是白字或红字。"""
    WHITE, BLOOD = (225, 228, 230), (70, 75, 215)

    def screen(self, size, *tags, ground=45):
        image = np.full((2160, 3840, 3), ground, np.uint8)
        for (x, y), colour in zip(sv.SLOTS, tags):
            if colour:
                cv2.rectangle(image, (2*x-130, 2*y-34), (2*x+130, 2*y+34), (30, 30, 34), -1)
                for left in range(2*x-104, 2*x+100, 52):        # 四个字，每个三横两竖
                    for k in range(3):
                        cv2.line(image, (left, 2*y-20+20*k), (left+42, 2*y-20+20*k), colour, 6, cv2.LINE_AA)
                    for k in range(2):
                        cv2.line(image, (left+10+22*k, 2*y-22), (left+10+22*k, 2*y+22), colour, 6, cv2.LINE_AA)
        return image, lambda: normalize_frame(cv2.resize(image, size, interpolation=cv2.INTER_AREA))

    def test_white_and_red_words_are_told_apart(self):
        W, R, no = self.WHITE, self.BLOOD, None
        name = {W: sv.PLAIN, R: sv.RED, no: None}
        for size in SIZES:
            for tags in ((no, no, no), (W, no, no), (R, no, no), (W, R, no), (R, W, W), (W, W, W)):
                self.assertEqual(sv.clues(self.screen(size, *tags)[1]()), tuple(name[tag] for tag in tags), (size, tags))

    def test_bright_or_red_things_behind_are_no_words(self):
        for size in SIZES:
            for colour in ((235, 235, 235), (40, 40, 200)):         # 发糊的白墙、红布，边缘正好从中间过
                for sigma in (0, 12):
                    image, frame = self.screen(size)
                    for x, y in sv.SLOTS:
                        cv2.rectangle(image, (2*x, 2*y-200), (2*x+300, 2*y+200), colour, -1)
                    image[:] = cv2.GaussianBlur(image, (0, 0), sigma) if sigma else image
                    self.assertEqual(sv.clues(frame()), (None, None, None), (size, colour, sigma))

    def test_the_job_card_shows_a_passer_by(self):
        x, y, right, bottom = sv.DRAWN[sv.CARD]
        for size in SIZES:
            image, frame = self.screen(size)
            self.assertFalse(sv.cleared(frame()))
            cv2.circle(image, (x+right, y+bottom), 190, (24, 22, 20), -1, cv2.LINE_AA)
            self.assertFalse(sv.cleared(frame()))
            emblem = cv2.resize(sv._drawing(sv.CARD), None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            high, wide = emblem.shape
            place = image[y+bottom-high//2:y+bottom+high//2, x+right-wide//2:x+right+wide//2]
            place[:] = np.maximum(place, emblem[..., None])
            self.assertTrue(sv.cleared(frame()), size)


if __name__ == '__main__':
    unittest.main()
