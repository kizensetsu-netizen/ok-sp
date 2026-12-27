"""买到以后那一格变成「暂无道具」：底板半透明，背后的亮金属臂透上来，整块得分下降（v0.0.37 反馈，1 人）。

仅合成测试：页面由清单内模板按原坐标拼成，反光画在图案后面，模板匹配直接对像素计算。两张现场原图整块 .877 和 .878，
缩成 1280x720 只有 .786（v0.0.37 的门槛是 .90，#332 起是 .78），只在本机跑，图不在仓库里。
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import vine_shop
from src.resolution import normalize_frame
from tests.test_vine_discard import PixelFeatures, hit_on, paste, template
from tests.test_vine_shop_title import SIZES, page

SLOT = (0, 222)         # 左下格，两张原图都是这一格
MARKS = PixelFeatures()
for key in ('shop_ledger', 'shop_empty', 'shop_buy'):
    MARKS.feature_dict[f'sp_auto_vine_{key}'] = NS(mat=template(key)[0])


def shop(shine, size, *, sign=True):
    """刚买完的商店页。shine 为金属臂透上来的亮度；sign=False 时那一格没有「暂无道具」。"""
    frame = page(0.)
    image, x, y = template('shop_empty')
    metal = np.zeros(image.shape[:2], np.float32)
    for radius, width in ((14, 5), (27, 4), (41, 7)):
        cv2.ellipse(metal, (18, 80), (radius, round(radius*1.4)), 0, 180, 420, 1., width)
    metal = cv2.GaussianBlur(metal, (0, 0), 1.2)[..., None]*shine
    ink = np.clip((image.max(2, keepdims=True)-20.)/40, 0, 1) if sign else 0
    x, y = x+SLOT[0], y+SLOT[1]
    frame[y:y+image.shape[0], x:x+image.shape[1]] = np.clip((image if sign else 8) + metal*(1-ink), 0, 255)
    return normalize_frame(frame if size == (1920, 1080) else cv2.resize(
        frame, size, interpolation=cv2.INTER_AREA if size[0] < 1920 else cv2.INTER_CUBIC))


def whole(frame):
    x, y = SLOT
    area = frame[300+y:491+y, 592+x:808+x]
    return float(cv2.matchTemplate(area, template('shop_empty')[0], cv2.TM_CCOEFF_NORMED).max())


class EmptySlotTests(unittest.TestCase):
    def test_small_window_keeps_the_ledger_and_unaffordable_goods_on_the_shelf(self):
        frame = page(0., drop=('refresh',))
        for x, y in vine_shop.SLOTS:
            paste(frame, 'shop_buy', (865+x, 460+y))
        for x, y, r, b, sigma in ((279, 15, 355, 104, 1.35), (810, 440, 1500, 730, 1.1)):
            frame[y:b, x:r] = cv2.GaussianBlur(frame[y:b, x:r], (0, 0), sigma)
        frame = normalize_frame(cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_AREA))
        hit = hit_on(frame, MARKS)
        self.assertFalse(hit('vine_shop_ledger', 279, 15, 355, 104))
        self.assertFalse(hit('vine_shop_buy', 851, 450, 938, 500))
        frame[290:470, 449:463] = (30, 140, 170)
        labels = {(92, 374): ('5', '更换'), (86, 406): ('烟熏拉格',), (72, 232): ('3', '购买'),
                  (290, 712): ('烟熏拉格', '提升三二互证等级,+25传闻+3可信度')}
        task = NS(ocr=lambda frame, **kw: [NS(name=w) for w in labels.get(frame.shape[:2], ())])
        self.assertTrue(vine_shop._shop(frame, hit, task))
        self.assertEqual(vine_shop._shelf(frame, task, hit), ('烟熏拉格',)*4)
        self.assertFalse(vine_shop._extra_offers(frame, task, hit, 2))
        offer, = vine_shop._extra_offers(frame, task, hit, 3)
        self.assertEqual((offer.name, offer.point), ('烟熏拉格', (894, 475)))
        frame[450:500, 851:938] = 0
        self.assertIsNone(vine_shop._shelf(frame, task, hit))
        frame[15:104, 279:355] = 0
        self.assertFalse(vine_shop._shop(frame, hit, task))

    def buy(self, frame):
        """买左下格的升级，8 条线索买完剩 5 条。返回 (成交与分值, 记录是否还在, 点击次数)。"""
        native = Mock()
        with TemporaryDirectory() as folder, \
                patch.object(vine_shop, '_read', new=lambda frame, task, *box: ('5',) if box[0] == 331 else ()):
            journal = ActionJournal(Path(folder)/'daily-pending.json', Path(folder)/'estate-pending.txt').vine_shop()
            task = NS(config={vine_shop.OPTION: True}, sleep=lambda seconds: None, ocr=lambda **kwargs: [])
            offer = vine_shop.Offer('同族', (15, 3), 8, SLOT, (894, 697), name='同心拉格')
            try:
                result = vine_shop._buy_one(task, native, NS(assert_valid=lambda: None), journal,
                                            lambda: (frame, hit_on(frame, MARKS)), lambda: None, offer, set())
            except vine_shop.VineShopUncertain as error:
                result = str(error)
            return result, journal.has_pending(), native.click_client.call_count

    def test_purchase_is_verified_with_the_arm_behind_the_sign(self):
        for size in SIZES:
            with self.subTest(size=size):
                frame = shop(33, size)
                self.assertLess(whole(frame), .90)
                self.assertEqual(self.buy(frame), ((True, {'同族': (65, 9)}), False, 1))

    def test_arm_without_the_sign_is_not_an_empty_slot(self):
        for size in SIZES:
            with self.subTest(size=size):
                self.assertEqual(self.buy(shop(33, size, sign=False)), ('红藤升级结果不明，已停止并保留记录，不重试', True, 1))


if __name__ == '__main__':
    unittest.main()
