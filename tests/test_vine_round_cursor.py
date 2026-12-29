"""红藤点完「回合开始」及「点击空白处继续」等页面后，读手牌前先移开鼠标，避免悬停抬牌导致手牌读不全。

仅合成测试：画面用项目清单内的牌角与模板拼合，run_activity、vine.Player 与 FrameGate 为真实实现，
时钟、窗口和鼠标位置为替身。"""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import numpy as np

from src.daily_flow import activities
from src.daily_flow.actions import acquire_window_lease
from src.daily_flow.modules import vine, vine_recog as recog
from src.daily_flow.modules.vine_prompt import PROMPT_POINT
from src.daily_flow.window_retry import WindowTemporarilyBlocked
from tests import test_vine_redeal as redeal
from tests.test_vine_discard import scene
from tests.test_vine_raised import move as shift_card
from tests.test_vine_receipt import H0
from tests.test_vine_ten_cards import EIGHT, NINE, TEN, SizedTable, pick

SEVEN = ('aR', 'kG', 'qB', 'jY', 'tR', '9B', '8G')
CENTER = (960, 540)


def _card_boxes(count):
    """返回每张牌的归一化外框 (left, top, right, bottom)，含抬起与落下范围。"""
    boxes = []
    for i in range(count):
        left = recog._slot_x(count, i) - 16
        boxes.append((left, recog.RAISED_TOP, left + 110, 980))
    return boxes


def _hovered_slot(point, count):
    if point is None:
        return None
    x, y = point
    for i, (left, top, right, bottom) in enumerate(_card_boxes(count)):
        if left <= x <= right and top <= y <= bottom:
            return i
    return None


class CursorAwareTable(SizedTable):
    """记录实际鼠标位置：若指针停在某张手牌上，该牌按实机悬停效果上移 14 像素（触发牌顶与牌角偏离）。"""

    def __init__(self, hands, plan, *, start_phase='round', pile='40/52', block_parks=0,
                 always_cover=None, **kw):
        # Table.__init__ 会先取走第一手牌；从「回合开始」起步时补一个占位，让首轮点「回合开始」后正好发出 hands[0]。
        queued = [hands[0], *hands] if start_phase == 'round' else list(hands)
        super().__init__(queued, plan, **kw)
        self.phase = start_phase
        self.pile_text = pile
        self.cursor = None
        self.moves = []
        self.events = []
        self.block_parks = block_parks
        self.always_cover = always_cover
        self.native.center_cursor = self.center

    def sleep(self, seconds):
        self.events.append(('sleep', seconds))
        super().sleep(seconds)

    def current(self):
        self.events.append(('frame', self.phase))
        return super().current()

    def hand_scene(self):
        shown = super().hand_scene()
        n = len(self.cards)
        frame = shown.base.copy()
        text = dict(shown.text)
        if n < 8:
            frame[979:1048, 897:1031] = 0
            text['size'] = f'{n}/8'
        hovered = _hovered_slot(self.cursor, n)
        slot = self.always_cover if self.always_cover is not None else hovered
        if slot is not None:
            # 悬停抬起：落下牌顶 809 向上偏离 14 像素（795），与玩家实机报错一致。
            frame = shift_card(frame, slot, -14, up=False, count=n)
        return scene(frame, self.cards, **text)

    def click(self, key, point, guard):
        super().click(key, point, guard)
        self.cursor = point
        self.events.append(('click', key, point))

    def center(self, units, guard):
        guard()
        self.events.append(('center', units))
        self.moves.append((units, self.inputs[-1][0] if self.inputs else None, self.phase))
        if self.block_parks > 0:
            self.block_parks -= 1
            raise WindowTemporarilyBlocked('点击位置被遮挡')
        self.cursor = CENTER

    def run(self):
        base = redeal.text_of(self.scene_of)

        def text(frame, task, box):
            if box == vine.PILE_BOX:
                return self.pile_text
            return base(frame, task, box)

        with patch.object(redeal, 'text_of', new=lambda _: text):
            return super().run()


class GeometryTests(unittest.TestCase):
    """7、8、9、10 张手牌及桌边按钮的坐标核对。"""

    def test_prompt_point_hits_hand_and_center_clears_all_cards_and_buttons(self):
        table_buttons = {
            '弃牌': (570, 653, 760, 726),
            '出牌': (1099, 653, 1310, 726),
            '排序': (282, 853, 431, 946),
            '倍速': (194, 45, 220, 70),
            '牌堆': vine.PILE_BOX,
        }
        for count in (7, 8, 9, 10):
            with self.subTest(count=count):
                # 点击「回合开始」留在 (962, 972)，在 7/8/9/10 张手牌下都会压到牌。
                self.assertIsNotNone(_hovered_slot(PROMPT_POINT, count))
                # center_cursor(0, guard) 移到窗口正中，在四种 16:9 分辨率下归一化均为 (960, 540)。
                for w, h in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
                    norm = (round((w // 2) * 1920 / w), round((h // 2) * 1080 / h))
                    self.assertEqual(norm, CENTER)
                    self.assertIsNone(_hovered_slot(norm, count))
                    for left, top, right, bottom in _card_boxes(count):
                        self.assertLess(norm[1], top - 150)
                        self.assertFalse(left <= norm[0] <= right and top <= norm[1] <= bottom)
                    for name, (l, t, r, b) in table_buttons.items():
                        self.assertFalse(l <= norm[0] <= r and t <= norm[1] <= b, name)


class RoundCursorTests(unittest.TestCase):
    def test_multi_round_parks_cursor_after_round_win_shop_and_round_before_reading_hand(self):
        # 第一回合由「回合开始」进入 → 出牌赢下回合 → 「回合胜利继续」→ 商店「下一回合」→ 第二回合「回合开始」→ 读新手牌选牌。
        t = CursorAwareTable(
            [EIGHT, H0],
            {EIGHT: ('play', (0,), '散证', 30), H0: ('play', (0,), '散证', 30)},
            start_phase='round', gain=9000, max_inputs=7,
        )
        result = t.run()
        self.assertIn('确认提示', result)
        self.assertEqual(
            [k for k, _ in t.inputs],
            ['activity_round', 'activity_hand', 'activity_hand', 'activity_round_win',
             'activity_shop', 'activity_round', 'activity_hand'],
        )
        # 每次点完「回合开始」「回合胜利继续」「下一回合」后，都在读下一帧前经短暂延迟移到桌面中央。
        self.assertEqual(
            [(u, k) for u, k, _ in t.moves],
            [(0, 'activity_round'), (0, 'activity_round_win'), (0, 'activity_shop'), (0, 'activity_round')],
        )
        for i, ev in enumerate(t.events):
            if ev[0] == 'click' and ev[1] in ('activity_round', 'activity_round_win', 'activity_shop'):
                self.assertEqual(t.events[i + 1:i + 3], [('sleep', activities.VINE_PARK_DELAY), ('center', 0)])

    def test_seven_eight_nine_and_ten_cards_read_cleanly_after_round_start(self):
        cases = (
            (SEVEN, '0/52'),
            (EIGHT, '40/52'),
            (NINE, '40/52'),
            (TEN, '40/52'),
        )
        for cards, pile in cases:
            with self.subTest(count=len(cards)):
                t = CursorAwareTable(
                    [cards], {cards: ('play', (0,), '散证', 30)},
                    start_phase='round', pile=pile, max_inputs=2,
                )
                result = t.run()
                self.assertIn('确认提示', result)
                self.assertEqual(t.inputs, [('activity_round', PROMPT_POINT), pick(len(cards), 0)])
                self.assertEqual([(u, k) for u, k, _ in t.moves], [(0, 'activity_round')])
                self.assertEqual(t.cursor, pick(len(cards), 0)[1])

    def test_blocked_park_after_round_recovers_immediately_on_first_unread_hand(self):
        # 点完「回合开始」瞬间窗口被短暂遮挡，移开鼠标失败；手牌出现并报「手牌未读全」时立刻补移一次，不等 18 秒。
        t = CursorAwareTable(
            [EIGHT], {EIGHT: ('play', (0,), '散证', 30)},
            start_phase='round', block_parks=1, max_inputs=2,
        )
        result = t.run()
        self.assertIn('确认提示', result)
        self.assertEqual(t.inputs, [('activity_round', PROMPT_POINT), pick(8, 0)])
        self.assertEqual([(u, k) for u, k, _ in t.moves], [(0, 'activity_round'), (0, 'activity_round')])
        self.assertLess(t.clock.now, 5)

    def test_non_cursor_unreadable_hand_keeps_rereads_and_stop_unchanged(self):
        # 鼠标已移到桌面中央，但第 4 张牌因其他原因仍偏离：不再次移动鼠标，按原 18 秒等待 + 3 次重新识别后停止。
        t = CursorAwareTable(
            [EIGHT], {EIGHT: ('play', (0,), '散证', 30)},
            start_phase='round', always_cover=3,
        )
        result = t.run()
        self.assertEqual(t.inputs, [('activity_round', PROMPT_POINT)])
        self.assertEqual([(u, k) for u, k, _ in t.moves], [(0, 'activity_round')])
        self.assertIn('已重新识别 3 次，手牌未读全', result)
        self.assertIn('第 4 张：牌顶偏离，牌角也不在停稳位置', result)
        self.assertGreaterEqual(t.clock.now, activities.VINE_WAIT_SECONDS)


class PromptParkAndGuardTests(unittest.TestCase):
    """覆盖其余留在手牌/底栏上方的红藤点击，以及不该移开鼠标的点击和护栏检查。"""

    def simulate(self, states, *, mode='vine', on_check=None, on_center=None, clock=None, config=None):
        seq = iter(states)
        clock = clock or NS(now=0.)
        events = []

        class StubPlayer:
            def step(self, frame, task, hit):
                events.append(('step',))
                return next(seq, {'page': 'stuck', 'label': '完成'})

        window = NS(hwnd=7)
        features = NS(check_size=lambda frame: True, feature_exists=lambda key: True)
        executor = NS(feature_set=features, method=NS(hwnd_window=window), _last_frame_time=0)

        def capture():
            executor._last_frame_time += 1
            return np.zeros((1080, 1920, 3), dtype=np.uint8)

        def check():
            if on_check:
                on_check(events)

        def click_client(key, point, guard):
            guard()
            events.append(('click', key, point))

        def center_cursor(units, guard):
            guard()
            events.append(('center', units))
            if on_center:
                on_center(events)

        def sleep(seconds):
            clock.now += seconds
            events.append(('sleep', seconds))

        native = NS(
            hwnd_window=window, target=7, size=(1920, 1080), point=None,
            check=check, click_client=click_client, center_cursor=center_cursor,
        )
        cfg = {'领取次数': 0, '通关后进入下一关': False, '当前关为末关': False,
               '末关额外次数': 0, '总超时（秒）': 900, **(config or {})}
        task = NS(executor=executor, next_frame=capture, config=cfg, sleep=sleep,
                  info_set=Mock(), ocr=Mock(return_value=[NS(name='重新挑战')]), vine_retry={})
        with patch('src.daily_flow.activities.monotonic', side_effect=lambda: clock.now), \
                acquire_window_lease() as lease:
            result = activities.run_activity(task, native, lease, NS(assert_clear=lambda: None),
                                             mode, StubPlayer, ())
        return events, result

    def test_all_blank_continue_and_hand_overlapping_vine_pages_park_cursor(self):
        pages = (
            dict(page='round', label='回合开始', click=PROMPT_POINT),
            dict(page='round_win', label='回合胜利继续', click=PROMPT_POINT),
            dict(page='tutorial', label='红藤秘弈 · 确定', click=(960, 1010)),
            dict(page='shop', label='下一回合', click=(1209, 968)),
            dict(page='win_summary', label='竞秘成功 · 点击空白继续', click=(960, 1004)),
            dict(page='loss_summary', label='竞秘失败 · 点击空白继续', click=(960, 1002)),
        )
        for state in pages:
            with self.subTest(page=state['page']):
                events, result = self.simulate([state, state, {'page': 'stuck', 'label': '完成'}])
                self.assertEqual(result, '完成')
                key = 'activity_' + state['page']
                click_at = events.index(('click', key, state['click']))
                self.assertEqual(
                    events[click_at:click_at + 3],
                    [('click', key, state['click']), ('sleep', activities.VINE_PARK_DELAY), ('center', 0)],
                )
                # 只移动、不额外点击。
                self.assertEqual(sum(ev[0] == 'click' for ev in events), 1)
        # 失败结算页免费「重新挑战」（974, 988）落在手牌上方，点完同样移开鼠标。
        retry = dict(page='result', won=False, again=(974, 988))
        events, result = self.simulate(
            [dict(page='hand', label='出牌', click=(1117, 692), action='play', plays=1),
             retry, retry, {'page': 'stuck', 'label': '完成'}],
            config={vine.RETRY_OPTION: 1},
        )
        self.assertEqual(result, '完成')
        click_at = events.index(('click', 'activity_result', (974, 988)))
        self.assertEqual(
            events[click_at:click_at + 3],
            [('click', 'activity_result', (974, 988)), ('sleep', activities.VINE_PARK_DELAY), ('center', 0)],
        )

    def test_entry_pages_and_coffee_do_not_park_cursor(self):
        for mode, state in (
            ('vine', dict(page='challenge', label='挑战红蔷薇', click=(1680, 940))),
            ('vine', dict(page='stage', label='开始竞秘', click=(1668, 988))),
            ('coffee', dict(page='stage', label='日常营业', click=(178, 123))),
        ):
            with self.subTest(mode=mode, page=state['page']):
                events, result = self.simulate([state, state, {'page': 'stuck', 'label': '完成'}], mode=mode)
                self.assertEqual(result, '完成')
                self.assertFalse(any(ev[0] == 'center' for ev in events))

    def test_hard_stop_during_park_propagates_and_skips_center(self):
        round_state = dict(page='round', label='回合开始', click=PROMPT_POINT)
        for when, msg in (('before_delay', '按下 F10，停止本次前台操作'),
                          ('after_delay', '检测到玩家移动鼠标，停止输入'),
                          ('in_center', '窗口已不在前台')):
            with self.subTest(when=when):
                def on_check(events, target=when, text=msg):
                    if target == 'before_delay' and any(e[0] == 'click' for e in events):
                        raise RuntimeError(text)
                    if target == 'after_delay' and ('sleep', activities.VINE_PARK_DELAY) in events:
                        raise RuntimeError(text)

                def on_center(events, target=when, text=msg):
                    if target == 'in_center':
                        raise RuntimeError(text)

                with self.assertRaisesRegex(RuntimeError, msg):
                    self.simulate([round_state, round_state, {'page': 'stuck', 'label': '完成'}],
                                  on_check=on_check, on_center=on_center)


if __name__ == '__main__':
    unittest.main()
