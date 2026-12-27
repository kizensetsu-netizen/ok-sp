"""#336 商店标题「桌边服务」：下面的徽记有镂空又半透明，亮房间的墙透上来，整块得分下降，字本身不变。

仅合成测试：页面由清单内模板按原坐标拼成，再把一面亮墙透进标题下面，模板匹配直接对像素计算。
玩家的公开截图（整块 .858）和 12-24 的真实 4K 录像只在本机跑，图不在仓库里。
"""
from functools import lru_cache
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow.modules import vine, vine_shop, vine_shop_goods
from src.resolution import normalize_frame
from tests.test_vine_discard import PixelFeatures, hit_on, paste, template

SIZES = ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720))
REGION, CENTRE = (342, 192, 677, 298), (508, 249)
LETTERS = ((11, 50), (49, 88), (88, 126), (126, 164))       # 标题模板里各字的列范围
FEATURES = PixelFeatures()
FEATURES.feature_dict['sp_auto_vine_shop_ledger'] = NS(mat=template('shop_ledger')[0])


@lru_cache(maxsize=None)
def title(light, order=(0, 1, 2, 3)):
    """标题搬到亮房间里：墙从徽记的镂空处直接露出，深红底上透一点。light 为墙的亮度；order 为各字取自原来的第几个字。"""
    image = template('shop')[0].astype(np.float32)
    letters = np.zeros_like(image[..., 1])
    for (a, b), source in zip(LETTERS, order):
        c, d = LETTERS[source]
        letters[:44, a:b] = cv2.resize(image[:44, c:d, 1], (b-a, 44))
    ink = np.clip((letters-30)/200, 0, 1)[..., None]
    gaps = np.full(letters.shape, .15, np.float32)
    for ends in (((56, 0), (56, 40)), ((111, 0), (111, 40)), ((0, 24), (30, 0)), ((167, 24), (138, 0)),
                 ((8, 42), (28, 6)), ((160, 42), (142, 6))):
        cv2.line(gaps, *ends, .9, 6)
    wall = np.float32([120, 150, 215])*light*cv2.GaussianBlur(gaps, (0, 0), .8)[..., None]
    ground = np.float32([22, 12, 62]) + wall
    return np.clip(ground*(1-ink) + 250*ink, 0, 255).astype(np.uint8)


def page(light=1., zoom=1., size=(1920, 1080), order=(0, 1, 2, 3), drop=(), extra=()):
    """原始截图。zoom 为标题字号；drop 去掉某些标志，extra 另贴某些模板。"""
    frame = np.full((1080, 1920, 3), 25, np.uint8)
    for key in ('refresh', 'next', 'shop_ledger', *extra):
        if key not in drop:
            paste(frame, key)
    if 'shop' not in drop:
        (_, x, y), (cx, cy) = template('shop'), CENTRE
        area = np.full_like(frame, (22, 12, 62))
        area[y:y+52, x:x+168] = title(light, order)
        area = cv2.warpAffine(area, np.float32([[zoom, 0, cx*(1-zoom)], [0, zoom, cy*(1-zoom)]]), (1920, 1080),
                              flags=cv2.INTER_AREA if zoom < 1 else cv2.INTER_CUBIC)
        frame[y-20:y+72, x-20:x+188] = area[y-20:y+72, x-20:x+188]
    return frame if size == (1920, 1080) else cv2.resize(
        frame, size, interpolation=cv2.INTER_AREA if size[0] < 1920 else cv2.INTER_CUBIC)


def whole(frame):
    x, y, r, b = REGION
    return float(cv2.matchTemplate(frame[y:b, x:r], template('shop')[0], cv2.TM_CCOEFF_NORMED).max())


def both(raw):
    """牌局循环和购物各自怎么看这一页。"""
    frame = normalize_frame(raw)
    hit = hit_on(frame, FEATURES)
    return vine.Player().step(frame, NS(), hit)['page'], bool(vine_shop._shop(frame, hit))


class ShopTitleTests(unittest.TestCase):
    def test_only_refresh_can_be_replaced_by_its_price_and_text(self):
        def ocr(frame, **kwargs):
            return [NS(name=w) for w in words] if frame.shape[:2] == (92, 374) else []

        task = NS(ocr=ocr)
        # 灰色按钮、红色价格和停在按钮上的指针。
        raw = page(0.)
        raw[944:990, 615:802] //= 3
        cv2.putText(raw, '5', (619, 978), cv2.FONT_HERSHEY_SIMPLEX, .8, (10, 10, 220), 2)
        cv2.fillConvexPoly(raw, np.int32([(746, 958), (746, 983), (763, 975)]), (240,)*3)
        for size in SIZES:
            frame = normalize_frame(cv2.resize(raw, size, interpolation=cv2.INTER_AREA))
            hit = hit_on(frame, FEATURES)
            self.assertFalse(hit('vine_refresh', 612, 902, 866, 1020, threshold=.80))
            for words in (('5', '更换'), ('更换', '12|')):
                with self.subTest(size=size, words=words):
                    state = vine.Player().step(frame, task, hit)
                    self.assertEqual((state['page'], state.get('click')), ('shop', (1209, 968)))
                    self.assertTrue(vine_shop._shop(frame, hit, task))
        for words in (('更换',), ('5',), ('5', '购买'), ('123', '更换'), ('5', '更换', '4')):
            with self.subTest(words=words):
                self.assertFalse(vine_shop.shop_page(frame, hit, task))
        words = ('5', '更换')
        for missing in ('shop', 'next', 'shop_ledger'):
            frame = page(drop=('refresh', missing))
            hit = hit_on(frame, FEATURES)
            self.assertEqual(bool(vine_shop.shop_page(frame, hit, task)), missing == 'shop_ledger')
            self.assertFalse(vine_shop._shop(frame, hit, task))
        frame = page(drop=('refresh',), extra=('notice',))
        self.assertFalse(vine_shop._shop(frame, hit_on(frame, FEATURES), task))

    def test_bright_wall_behind_the_title_at_every_window_size(self):
        for size in SIZES:
            for zoom in (.98, 1., 1.02):
                with self.subTest(size=size, zoom=zoom):
                    frame = normalize_frame(page(1., zoom, size))
                    self.assertLess(whole(frame), .86)          # 反馈那张为 .858
                    hit = hit_on(frame, FEATURES)
                    state = vine.Player().step(frame, NS(), hit)
                    self.assertEqual((state['page'], state.get('click')), ('shop', (1209, 968)))
                    self.assertTrue(vine_shop._shop(frame, hit))

    def test_dark_room_keeps_the_original_path(self):
        frame = page(0.)
        self.assertGreater(whole(frame), .90)
        with patch.object(vine_shop_goods, 'lettering_confirmed', new=lambda *a: self.fail('达到原门槛时不应再核对')):
            self.assertEqual(both(frame), ('shop', True))

    def test_other_words_are_refused_in_both_places(self):
        for order in ((0, 1, 2, 2), (0, 1, 3, 3), (0, 0, 2, 3), (1, 1, 2, 3), (1, 0, 2, 3), (3, 2, 1, 0)):
            with self.subTest(order=order):
                self.assertEqual(both(page(1., order=order)), ('unknown', False))
        self.assertEqual(both(page(drop=('shop',))), ('unknown', False))

    def test_title_alone_is_not_the_shop(self):
        self.assertEqual(both(page(drop=('refresh',))), ('unknown', False))
        self.assertEqual(both(page(drop=('next',))), ('unknown', False))
        self.assertEqual(both(page(drop=('shop_ledger',))), ('shop', False))
        self.assertEqual(both(page(extra=('notice',)))[1], False)


if __name__ == '__main__':
    unittest.main()
