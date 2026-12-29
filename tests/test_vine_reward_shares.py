"""#230 胜利结算的奖励预览：区分选中份数、总份数和标价，按「领取次数」决定跳过、领取、减少份数或停手。

真实 run_activity、FrameGate、vine.Player、result_action、read_reward、claim_once 和待核记录；画面、OCR 读数、
时钟和点击是替身，读数按 tests.test_vine_skip.Page 的坐标给出。不证明实机份数、跳过或到账。
按钮形状用合成图测试，调整流程单独模拟读数。
"""
import gc
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import numpy as np

from src.daily_flow import failure, reward_budget
from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import vine, vine_reward, vine_skip
from src.daily_flow.modules.vine_skip import Preview, parse_preview
from src.daily_flow.window_retry import WindowTemporarilyBlocked
from tests.test_vine_redeal import Scene
from tests.test_vine_shop_newgame import Game
from tests.test_vine_skip import PAID, SENTENCE, Page, draw_button, row

CLAIM = vine_reward.claim_once
NEXT = {'领取次数': 0, '通关后进入下一关': True}
ONLY = {'领取次数': 0, '通关后进入下一关': False}
LAST = {'领取次数': 0, '通关后进入下一关': True, '当前关为末关': True}
PAY = {'领取次数': 1, '通关后进入下一关': False}
PAY_NEXT = {'领取次数': 2, '通关后进入下一关': True, vine.PAID_ADVANCE_OPTION: True}
START = ['challenge', 'stage', 'round', 'win_summary']
CLAIM_POINT = (1330, 989)


def preview(quantity, fee, *, energy=240, **kw):
    words = [SENTENCE] + [(t, x, y) for t, x, y in ((quantity, 962, 601), (fee, 1217, 932)) if t]
    page = Page(*words, **{**PAID, **kw})
    page.energy = energy
    return page


def received(energy, amount='5000', *, marks=None, words=(), **kw):
    """领取到账后的免费退出页。marks 改动个别模板得分，words 为额外文字。"""
    page = Page(*row(amount), *words, **kw)
    page.energy, page.marks = energy, {'items': .9, 'reward_coin': .95, 'exit_free': .95, **(marks or {})}
    return page


# 到账页各缺一项证据，其余都在。完整识别会在这一项上提前返回。
LACKING = {
    '行程余额': dict(energy=None), '标题': dict(title=''), '标题多读一个字': dict(title='D竞秘成功'),
    '获得道具模板': dict(marks={'items': 0}), '获得道具文字': dict(heading=''),
    '失败标志误认': dict(marks={'failed': .95}), '金币图标': dict(marks={'reward_coin': 0}),
    '退出按钮模板': dict(marks={'exit_free': 0}), '退出文字': dict(left=''), '重新挑战文字': dict(right=''),
    '领取按钮误认': dict(marks={'reward_claim': .95}), '费用图标误认': dict(marks={'cost': .95}),
    '预览图标误认': dict(marks={'reward_preview': .95}),
}


def lacking(name, energy, amount):
    return received(**{'energy': energy, 'amount': amount, **LACKING[name]})


class Misread(Page):
    """局部放大读数与整页读数不同的预览：page 是整页读到的内容，local 只替换局部读到的份数和标价。"""

    def __init__(self, page, quantity, fee):
        self.__dict__.update(page.__dict__)
        self.local = {vine_skip.QUANTITY: quantity, vine_skip.FEE: fee, (889, 573, 1035, 628): quantity}

    def read(self, frame, task, *box):
        return (self.local[box],) if box in self.local else super().read(frame, task, *box)


class Dial:
    """可减少份数的预览。step(剩余份数) 给出点一次「－」后的份数；lag 为读数更新前的旧画面数。"""

    def __init__(self, selected, total, *, energy=240, step=lambda n: n-1, lag=0, show=None):
        self.selected, self.total, self.energy, self.step, self.lag = selected, total, energy, step, lag
        self.show = show or (lambda dial: (f'{dial.selected}/{dial.total}', f'消耗:{dial.selected*5}'))
        self.presses, self.old, self.wait = 0, None, 0

    def page(self):
        if self.wait:
            self.wait -= 1
            return self.old
        return preview(*self.show(self), energy=self.energy)

    def press(self):
        self.old, self.wait = preview(*self.show(self), energy=self.energy), self.lag
        self.presses += 1
        self.selected = self.step(self.selected)


MINUS = (795, 524)


class Settlement(Game):
    """脚本里的 Page 是结算页；列表项逐帧交替。领奖用真实 claim_once。"""

    hover = None

    def page_of(self, frame):
        return getattr(self.frames[id(frame)][1], 'page', None)

    def read(self, frame, task, *box):
        for base, scene in self.frames.values():
            if np.may_share_memory(base, frame):
                return scene.page.read(scene.page.base, task, *box) if hasattr(scene, 'page') else ()
        return ()

    def capture(self):
        page = self.screen
        if isinstance(page, list):
            page = page[self.reads % len(page)]
        if isinstance(page, Dial):
            page = page.page()
        if self.native.point is not None and self.hover:
            page = self.hover       # 指针已落位、点击发送前取到的画面，列表为逐帧依次给出
            if isinstance(page, list):
                page = page.pop(0) if len(page) > 1 else page[0]
        if page == 'win_summary':           # 整局胜利后的统计页，点击空白进入结算
            page = Page()
            page.marks = dict.fromkeys(('summary_score', 'summary_type', 'summary_blank'), .9)
        if not isinstance(page, Page):
            return super().capture()
        self.executor._last_frame_time += 1
        self.reads += 1
        scene = Scene(marks=getattr(page, 'marks', {'items': .9}))
        scene.page, scene.base = page, page.base.copy()
        self.frames = {**dict(list(self.frames.items())[-3:]), id(scene.base): (scene.base, scene)}
        return scene.base

    def text(self, frame, task, box):
        page = self.page_of(frame)
        return ''.join(page.read(page.base, task, *box)) if page else super().text(frame, task, box)

    def ocr(self, frame=None, **kwargs):
        for base, scene in self.frames.values():
            if hasattr(scene, 'page') and np.may_share_memory(base, frame):
                return scene.page.ocr(frame, **kwargs)
        return super().ocr(frame, **kwargs)

    def energy(self, frame, task):
        value = getattr(self.page_of(frame), 'energy', None)
        return (value, 300) if value is not None else None

    def claim(self, *args, **kwargs):
        self.claims.append('claim')
        return CLAIM(*args, **kwargs)

    def click(self, key, point, guard):
        if key == 'vine_minus':
            guard()
            self.native.point = point
            try:
                guard()
            finally:
                self.native.point = None
            self.screen.press()
        else:
            super().click(key, point, guard)
        self.points.append((key, point))

    def play(self):
        self.points = []
        with patch.object(vine_reward, 'monotonic', new=lambda: self.now), \
                patch.object(vine_skip, 'result_action', new=vine_skip.result_action), \
                patch.object(vine_skip, '_read', new=self.read), \
                patch('src.daily_flow.ocr.read_region_words', new=self.read), \
                patch.object(vine_reward, '_energy', new=self.energy):
            try:
                self.result = self.run()
            except RuntimeError as error:
                self.result = str(error)
        self.keys = [key.removeprefix('activity_') for key, _ in self.points]
        return self

    action = staticmethod(vine_skip.result_action)


class SharesCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.journal = ActionJournal(root/'pending.json', root/'estate.txt').for_module('vine')

    def game(self, settings, *pages, after=()):
        gc.collect()        # 替身之间互相引用，不及时回收会留下大量整帧画面
        game = Settlement(self.journal, [*START, *pages, *after], **{vine.RETRY_OPTION: 0, **settings}).play()
        self.assertEqual(game.keys[:4], START)
        game.keys = game.keys[4:]
        return game

    def assert_nothing_spent(self, game):
        self.assertNotIn('vine_claim', game.keys)
        self.assertNotIn(CLAIM_POINT, [p for _, p in game.points])
        self.assertFalse(self.journal.has_pending())


AGREE = (('1/8', '消耗:5'), ('1/15', '消耗:5'), ('8/8', '消耗:40'), ('15/15', '消耗:75'), ('3/15', '消耗:15'), ('36/36', '消耗:180'))
WRONG = (('1/15', '消耗:75'), ('15/15', '消耗:5'), ('8/8', '消耗:75'), ('3/15', '消耗:5'), ('15/8', '消耗:75'))
MISSING = (('15/15', None), (None, '消耗:75'), ('1/15', None), (None, None), ('15/1S', '消耗:75'), ('15/15', '消耗:O5'))


class PreviewTests(unittest.TestCase):
    def test_numerator_is_the_selection_and_cost_must_match_it(self):
        for quantity, fee in AGREE:
            seen = parse_preview(quantity, fee)
            self.assertEqual((f'{seen.selected}/{seen.total}', f'消耗:{seen.cost}'), (quantity, fee))
            self.assertTrue(seen.agrees)
        for quantity, fee in WRONG:
            self.assertFalse(parse_preview(quantity, fee).agrees)
        for quantity, fee in (*((q or '', f or '') for q, f in MISSING), ('0/15', '消耗:0'), ('15', '消耗:75'),
                              ('15/15/15', '消耗:75'), ('15/15', '消耗:075'), ('15/15', '75')):
            self.assertFalse(parse_preview(quantity, fee).agrees, (quantity, fee))

    def test_text_carries_both_numbers_the_cost_and_any_disagreement(self):
        for seen, text in ((Preview(15, 15, 75), '已选 15/15 份、标价 75 点空闲行程'),
                           (Preview(1, 15, 75), '已选 1/15 份、标价 75 点空闲行程，与份数不一致，应为 5 点'),
                           (Preview(15, 8, 75), '已选 15/8 份、标价 75 点空闲行程，选中份数超过总份数，读数有误'),
                           (Preview(15, 15, None), '已选 15/15 份、标价未读出'),
                           (Preview(None, None, 75), '份数未读出、标价 75 点空闲行程')):
            self.assertEqual(str(seen), text)


def replay_win(selected=9, *, fee=None, labels=('跳过并退出', '重新挑战', '领取奖励'), sentence=SENTENCE, title='竞秘成功'):
    page = Page((f'{selected}/16', 959, 600), sentence, (str(selected*5000), 960, 736),
                (f'消耗:{fee if fee is not None else selected*5}', 1298, 936),
                *((text, x, 988) for text, x in zip(labels, (618, 960, 1297)) if text), left='', right='', title=title)
    page.base[959:1019] = 0
    for x in (462, 801, 1139):
        draw_button(page.base, x, x == 1139)
    page.energy = 48
    page.marks = dict.fromkeys(('items', 'exit', 'again', 'reward_claim', 'reward_preview', 'cost'), .95)
    return page


def lost(selected=4, **more):
    """竞秘失败也可能有能选份数的奖励：左边是「退出」，不是「跳过并退出」。"""
    page = replay_win(selected, title='竞秘失败', **{'labels': ('退出', '重新挑战', '领取奖励'), **more})
    page.marks['failed'], page.energy = .95, 22
    return page


class ReplayWinTests(SharesCase):
    def read_page(self, page):
        why = []
        def hit(name, *args, **kwargs):
            return (1306, 988) if name.removeprefix('vine_') in page.marks else None
        with patch.object(vine_skip, '_read', new=page.read), \
                patch('src.daily_flow.ocr.read_region_words', new=page.read), \
                patch.object(vine_reward, '_energy', return_value=(page.energy, 300) if page.energy is not None else None):
            value = vine_reward.read_reward(page.base, NS(ocr=page.ocr), hit, why=why, many=True)
        return value, why

    def test_three_buttons_use_the_price_on_the_right(self):
        for n in (9, 1, 16):
            with self.subTest(n=n):
                page = replay_win(n)
                value, why = self.read_page(page)
                self.assertEqual(why, [])
                self.assertEqual((value.shares, value.total, value.cost, value.energy), (n, 16, n*5, 48))
                self.assertTrue(1139 <= value.point[0] < 1458 and 959 <= value.point[1] < 1019)
                self.assertEqual(page.action(), 'skip_exit')

    def test_shares_after_a_lost_game_are_read_like_a_win(self):
        for n in (4, 1, 16):
            with self.subTest(n=n):
                value, why = self.read_page(page := lost(n))
                self.assertEqual(why, [])
                self.assertEqual((value.state, value.outcome, value.shares, value.total, value.cost),
                                 ('ready', '竞秘失败', n, 16, n*5))
                self.assertTrue(1139 <= value.point[0] < 1458 and 959 <= value.point[1] < 1019)
                self.assertIsNone(page.action())        # 不当成能跳过的胜利页
        self.assertEqual(self.read_page(lost(fee=40)), (None, ['price']))
        for more in (dict(labels=('跳过并退出', '重新挑战', '领取奖励')), dict(labels=('退出', '重新挑战', '退出')),
                     dict(sentence=('可能获得', 960, 645))):
            self.assertIsNone(self.read_page(lost(**more))[0])

    def test_one_allowed_after_a_lost_game_reduces_four_then_claims_once(self):
        dial = Dial(4, 16, energy=22)
        dial.page = lambda: lost(dial.selected)
        paid = received(17, title='竞秘失败', marks={'failed': .95})
        with patch.object(vine_reward, 'share_minus', new=lambda frame: MINUS):
            game = self.game(PAY, dial, paid)
        self.assertEqual(game.keys[:4], ['vine_minus']*3 + ['vine_claim'])
        self.assertIn('1/1', [v for k, v in game.infos if k == '已核验领取'])
        self.assertFalse(self.journal.has_pending())

    def stalled(self, when, change=None):
        """竞秘失败、选中 4 份、只许领 1 份。第一次满足 when 时取到的画面时间没往前走，恢复时先做 change。"""
        dial = Dial(4, 16, energy=22)
        dial.page = lambda: lost(dial.selected)
        paid = received(17, title='竞秘失败', marks={'failed': .95})
        game = Settlement(self.journal, [*START, dial, paid], **{vine.RETRY_OPTION: 0, **PAY})
        game.points, stalls = [], []

        def next_frame():
            frame = game.capture()
            if not stalls and when(game, dial):
                stalls.append(game.reads)
                game.executor._last_frame_time -= 1
                if change:
                    change(dial)
            return frame
        game.task.next_frame = next_frame
        with patch.object(vine_reward, 'share_minus', new=lambda frame: MINUS):
            game.play()
        self.assertEqual(len(stalls), 1)
        return game, dial

    def test_a_pause_while_reducing_or_before_the_claim_still_claims_once(self):
        """画面停一下再恢复：重新确认后接着减，不多减，也不重复提交。"""
        over = lambda game, key: (game.native.point or (0, 0))[0] in range(*key)
        for name, when in {
                '减份前确认画面': lambda game, dial: game.screen is dial and dial.presses == 0 and game.reads == 2,
                '光标落在减号上': lambda game, dial: dial.presses == 1 and game.native.point == MINUS,
                '按完一次减号': lambda game, dial: dial.presses == 2 and not game.native.point,
                '减到位以后': lambda game, dial: dial.presses == 3 and not game.native.point and game.screen is dial,
                '光标落在领取上': lambda game, dial: over(game, (1280, 1333)) and game.native.point[1] > 900,
                '等到账画面': lambda game, dial: isinstance(game.screen, Page) and game.reads == 1}.items():
            with self.subTest(name):
                self.setUp()
                game, dial = self.stalled(when)
                self.assertEqual(game.keys[4:8], ['vine_minus']*3 + ['vine_claim'])
                self.assertEqual((dial.presses, game.keys.count('vine_claim')), (3, 1))
                self.assertIn('1/1', [v for k, v in game.infos if k == '已核验领取'])
                self.assertFalse(self.journal.has_pending())

    def test_shares_changed_during_a_pause_are_not_claimed_on_the_old_reading(self):
        """光标已经落在领取上时停顿，恢复后选中的份数变了：不提交，留下记录等人核对。"""
        def more(dial):
            dial.selected = 2
        game, dial = self.stalled(lambda game, dial: dial.presses == 3 and (game.native.point or (0, 0))[1] > 900, more)
        self.assertNotIn('vine_claim', game.keys)
        self.assertEqual(dial.presses, 3)
        self.assertIn('点击前复核画面变化', str(game.result))
        self.assertTrue(self.journal.has_pending())

    def test_wrong_fee_or_whole_page_conflict(self):
        page = replay_win(fee=40)
        self.assertIsNone(page.action())
        self.assertEqual(self.read_page(page), (None, ['price']))
        page = replay_win()
        page.ocr = replay_win(8).ocr
        self.assertEqual(self.read_page(page), (None, ['page']))

    def test_every_label_and_the_sentence_are_required_even_for_one_share(self):
        good = ('跳过并退出', '重新挑战', '领取奖励')
        for i in range(3):
            for replacement in ('', good[(i+1) % 3]):
                labels = list(good)
                labels[i] = replacement
                with self.subTest(labels=labels):
                    page = replay_win(1, labels=labels)
                    self.assertIsNone(page.action())
                    self.assertIsNone(self.read_page(page)[0])
        page = replay_win(1, sentence=('可能获得', 960, 645))
        self.assertIsNone(self.read_page(page)[0])

    def test_dialog_blocks_claim_and_skip(self):
        page = replay_win()
        self.assertEqual(page.action(), 'skip_exit')
        page.marks['notice'] = .95
        self.assertEqual(self.read_page(page), (None, ['notice']))
        self.assertEqual(self.game(NEXT, page).keys, [])

    def test_zero_skips_and_exits_once_then_checks_the_next_page(self):
        for after in (['challenge', 'stage'], ['stage'], ['challenge_afu']):
            with self.subTest(after=after):
                game = self.game(NEXT, replay_win(), after=after)
                self.assertEqual(game.keys, ['exit_win'] + ([] if 'challenge_afu' in after else after))
                x, y = game.points[4][1]
                self.assertTrue(462 <= x < 781 and 959 <= y < 1019)
                self.assertEqual(game.claims, [])
                self.assert_nothing_spent(game)

    def test_two_allowed_reduces_nine_then_claims_once(self):
        dial = Dial(9, 16, energy=48)
        dial.page = lambda: replay_win(dial.selected)
        with patch.object(vine_reward, 'share_minus', new=lambda frame: MINUS):
            game = self.game(PAY_NEXT, dial, received(38, '10000'))
        self.assertEqual(game.keys, ['vine_minus']*7 + ['vine_claim'])
        x, y = game.points[-1][1]
        self.assertTrue(1139 <= x < 1458 and 959 <= y < 1019)
        self.assertIn('2/2', [v for k, v in game.infos if k == '已核验领取'])
        self.assertFalse(self.journal.has_pending())


class NoClaimTests(SharesCase):
    def test_any_consistent_preview_is_skipped_then_next_stage_starts(self):
        for quantity, fee in AGREE:
            with self.subTest(quantity=quantity):
                game = self.game(NEXT, preview(quantity, fee), Page(*row('30', '15')), after=['challenge', 'stage'])
                self.assertEqual(game.keys, ['skip_reward', 'exit_win', 'challenge', 'stage'])
                self.assertEqual([p for k, p in game.points if 'skip' in k or 'exit' in k], [(799, 989)]*2)
                self.assertEqual(game.claims, [])
                self.assert_nothing_spent(game)
                note, = [v for k, v in game.infos if k == '红藤结算']
                self.assertEqual(note, f'奖励预览已选 {quantity} 份、标价 {fee[3:]} 点空闲行程，领取次数为 0，已点跳过，未领取')
                self.assertFalse([v for k, v in game.infos if k == '已核验领取'])

    def test_inconsistent_or_unread_preview_is_not_skipped_and_says_why(self):
        for quantity, fee in (*WRONG, *MISSING):
            with self.subTest(quantity=quantity, fee=fee):
                game = self.game(NEXT, preview(quantity, fee), Page(), after=['challenge'])
                self.assertEqual(game.keys, [])
                self.assert_nothing_spent(game)
                self.assertIn('结算页未退出：奖励预览', game.result)
                self.assertIn(str(parse_preview(quantity or '', fee or '')), game.result)
                self.assertIn('奖励预览', failure.known_cause(game.result).reason)

    def test_other_page_evidence_is_still_required(self):
        for change in (dict(light=False), dict(title='竞秘失败'), dict(left='退出'), dict(right='重新挑战'), dict(heading='')):
            with self.subTest(change):
                game = self.game(NEXT, preview('15/15', '消耗:75', **change), after=['challenge'])
                self.assertEqual(game.keys, [])
                self.assert_nothing_spent(game)

    def test_last_stage_skips_then_retries_only_the_requested_number(self):
        settings = {**LAST, '末关额外次数': 1}
        free = Page(*row('30'))
        free.marks = dict(items=.95, exit_free=.95, again2=.95)
        offer = preview('15/15', '消耗:75')
        game = self.game(settings, offer, free, 'round', 'win_summary', offer, after=['challenge'])
        self.assertEqual(game.keys, ['skip_reward', 'result', 'round', 'win_summary'], game.result)
        self.assert_nothing_spent(game)
        blocked = Page(('消耗:75', 1217, 932))
        blocked.marks = free.marks
        game = self.game(settings, blocked, after=['challenge'])
        self.assertEqual(game.keys, [])
        self.assert_nothing_spent(game)
        game = self.game(settings, offer, blocked, after=['challenge'])
        self.assertEqual(game.keys, ['skip_reward'])
        self.assert_nothing_spent(game)

    def test_repeat_limits_and_changes_before_direct_free_retry(self):
        for invalid in (31, -1, True, '1'):
            game = Settlement(self.journal, START, **LAST, 末关额外次数=invalid).play()
            self.assertEqual(game.keys, [])
            self.assertIn('末关额外次数', game.result)
        free = Page(*row('30'))
        free.marks = dict(items=.95, exit_free=.95, again2=.95)
        game = Settlement(self.journal, [*START, free, 'challenge'], **LAST, 末关额外次数=1)
        click = game.native.click_client

        def change(key, point, guard):
            if key == 'activity_result':
                game.config['末关额外次数'] = 0
            click(key, point, guard)

        game.native.click_client = change
        game.play()
        self.assertEqual(game.keys, START)
        self.assertIn('设置已变更', game.result)

    def test_last_stage_or_no_advance_stops_with_the_reading(self):
        for settings, why in ((ONLY, '未开启「通关后进入下一关」'), (LAST, '已标记末关')):
            for quantity, fee in (('15/15', '消耗:75'), ('8/8', '消耗:40'), ('3/15', '消耗:5'), ('15/15', None)):
                with self.subTest(settings=settings, quantity=quantity, fee=fee):
                    game = self.game(settings, preview(quantity, fee), after=['challenge'])
                    self.assertEqual((game.keys, game.claims), ([], []))
                    self.assert_nothing_spent(game)
                    self.assertIn(str(parse_preview(quantity, fee or '')), game.result)
                    self.assertIn(why, game.result)
                    cause = failure.known_cause(game.result)
                    self.assertEqual(cause.kind, failure.Kind.FINISHED)
                    self.assertIn(f'已选 {quantity} 份', cause.reason)
            game = self.game(settings, preview('1/15', '消耗:5'), after=['challenge'])
            self.assertEqual((game.keys, game.result), ([], '到达结算页，未领取。本轮核验消耗 0 点空闲行程'))

    def test_one_misread_frame_does_not_stop(self):
        # 只有一帧读成多份，其余是单份：按单份的原有结果停下。
        page = [preview('1/15', '消耗:5')]*40
        page[0] = preview('15/15', '消耗:75')
        game = self.game(ONLY, page, after=['challenge'])
        self.assertEqual(game.result, '到达结算页，未领取。本轮核验消耗 0 点空闲行程')


class RetryTests(SharesCase):
    @staticmethod
    def early_parks(game):
        """到账核对之前移开鼠标的记录。旧程序不会在这里移开，所以这份断言在旧代码上失败。"""
        return [(u, k) for u, k, at in game.parks if at < 5]

    def finish(self, page, *, lost=False, reveal=None, blocked=False, hover=None, limit=50, count=10):
        gc.collect()
        summary, ready = 'win_summary', preview('1/10', '消耗:5')
        if lost:
            summary = Page(title='竞秘失败')
            summary.marks = dict.fromkeys(('failed', 'summary_score', 'summary_type', 'summary_blank'), .95)
            ready = Page(('5000', 960, 740), ('消耗:5', 1306, 930), ('领取奖励', 1306, 988),
                         title='竞秘失败', right='', light=True)
            ready.energy = 240
            ready.marks = dict.fromkeys(('items', 'failed', 'exit', 'again', 'cost', 'reward_claim', 'reward_preview'), .95)
        receipt = received(235, title='竞秘失败', marks={'failed': .95}) if lost else received(235)
        game = Settlement(self.journal, [*START[:3], summary, ready, receipt], 领取次数=count)
        game.config.update({reward_budget.ENABLED: True, reward_budget.TRIP_LIMIT: limit})
        game.task.shared_budget = reward_budget.SharedBudget(game.config)
        game.moves, game.parks, game.saved, game.samples = [], [], [], []

        def centre(units, guard):
            guard()
            # 收据画面才是原来的到账核对。更早的移开（回合开始、点击空白）另记，
            # 不能提前放进 moves：capture 一看到 moves 就会露出模板，等待时间就对不上。
            game.parks.append((units, game.points[-1][0], game.at))
            if game.at == 5:
                game.moves.append((units, game.points[-1][0]))
            if blocked:
                raise WindowTemporarilyBlocked('点击位置被遮挡')

        def capture():
            # 真正核验两帧到账后才开始模拟按钮变化。每张画面耗时 0.4 秒。
            if game.at == 5 and game.reads >= 2:
                game.sleep(.4)
                game.samples.append((game.now, game.native.point))
                game.script[5] = reveal if reveal and game.moves and len(game.samples) >= 13 else page
                game.hover = hover
            return game.capture()

        game.task.next_frame = capture
        game.native.center_cursor = centre
        game.task.screenshot = lambda name, frame: game.saved.append((name, id(frame)))
        game.play()
        self.assertEqual(game.claims, ['claim'], game.result)
        self.assertEqual(game.keys[:5], [*START[:3], 'loss_summary' if lost else 'win_summary', 'vine_claim'])
        self.assertFalse(self.journal.has_pending(), game.result)
        budget = game.task.shared_budget.idle_trip
        self.assertEqual((budget.spent, budget.balance, budget.pending), (5, 235, None))
        return game

    def test_loss_moves_once_then_waits_past_five_seconds_for_the_template(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                hidden = received(235, title='竞秘失败', marks={'failed': .95}, right='')
                shown = received(235, title='竞秘失败', marks={'failed': .95, 'again2': .9})
                game = self.finish(hidden, lost=True, reveal=shown, blocked=blocked)
                self.assertEqual(game.moves, [(0, 'vine_claim')])
                self.assertEqual(self.early_parks(game),
                                 [(0, 'activity_round'), (0, 'activity_loss_summary')])
                self.assertEqual(game.keys[5:], ['result'], game.result)
                self.assertGreater(game.samples[-1][0] - game.samples[0][0], 5)
                self.assertFalse(game.saved)

    def test_text_after_win_and_loss_needs_two_frames_and_hover(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                page = received(235, marks={'again2': .83, 'failed': .95 if lost else 0},
                                title='竞秘失败' if lost else '竞秘成功', words=[('已领取', 960, 700)])
                game = self.finish(page, lost=lost)
                self.assertEqual(game.keys[5:], ['result'], game.result)
                x, y = game.points[-1][1]
                self.assertTrue(1150 <= x <= 1260 and 955 <= y <= 1020)
                self.assertEqual([p for _, p in game.samples[-3:]], [None, None, (x, y)])

    def test_template_alone_cannot_replace_the_last_text_check(self):
        hidden = received(235, right='', marks={'again2': .9})
        game = self.finish(hidden, reveal=received(235, marks={'again2': .9}))
        self.assertEqual(game.moves, [(0, 'vine_claim')])
        self.assertEqual(self.early_parks(game),
                         [(0, 'activity_round'), (0, 'activity_win_summary')])
        self.assertEqual(game.keys[5:], ['result'], game.result)
        self.assertGreaterEqual(len(game.samples), 15)

    def test_price_other_buttons_dialog_and_preview_never_retry(self):
        for change in (dict(left='跳过'), dict(right='领取奖励'), dict(words=[('消耗:5', 1217, 932)]),
                       dict(words=[('确认', 960, 550)]), dict(marks={'notice': .95}),
                       dict(marks={'reward_preview': .95}), dict(marks={'reward_claim': .95}),
                       dict(heading=''), dict(marks={'reward_coin': 0}), dict(marks={'cost': .95}),
                       dict(marks={'items': 0}), dict(title='竞秘失败', marks={'failed': .95})):
            with self.subTest(change=change):
                game = self.finish(received(235, **change))
                self.assertEqual(game.keys[5:], [])
        game = self.finish(preview('1/10', '消耗:5'))
        self.assertEqual(game.keys[5:], [])

    def test_preview_returns_under_pointer(self):
        game = self.finish(received(235), hover=preview('1/10', '消耗:5'))
        self.assertEqual(game.keys[5:], [])
        self.assertIn('红藤结算按钮变化', game.result)

    def test_timeout_keeps_receipt_and_saves_last_frame_with_button_status(self):
        for left, right, status in (('退出', '', '只认出「退出」'), ('', '重新挑战', '只认出「重新挑战」'),
                                    ('', '', '两个按钮都没认出')):
            with self.subTest(status=status):
                game = self.finish(received(235, left=left, right=right, marks={'exit_free': .95 if left else 0}))
                self.assertEqual(game.keys[5:], [])
                self.assertEqual(game.moves, [(0, 'vine_claim')])
                self.assertEqual(self.early_parks(game),
                                 [(0, 'activity_round'), (0, 'activity_win_summary')])
                self.assertEqual(game.saved, [('红藤未识别', next(reversed(game.frames)))])
                self.assertTrue(10 <= game.samples[-1][0] - game.samples[0][0] + .4 < 10.6)
                self.assertIn('已核验领取 1/10', game.result)
                cause = failure.known_cause(game.result)
                self.assertEqual(cause.kind, failure.Kind.UNRECOGNIZED)
                self.assertIn(status, cause.reason)

    def test_last_claim_and_exhausted_budget_end_without_moving(self):
        for count, limit in ((1, 50), (10, 5)):
            game = self.finish(received(235), count=count, limit=limit)
            self.assertEqual((game.keys[5:], game.moves, game.samples), ([], [], []))
            self.assertEqual(self.early_parks(game),
                             [(0, 'activity_round'), (0, 'activity_win_summary')])
            self.assertIn(f'已核验领取 1/{count}，消耗 5 点', game.result)


class ClaimTests(SharesCase):
    def claims(self, count, **more):
        return {**PAY, '领取次数': count, **more}

    def test_single_share_is_claimed_once_with_receipt(self):
        for total in ('1/8', '1/15'):
            with self.subTest(total):
                game = self.game(PAY, preview(total, '消耗:5'), received(235), after=['challenge'])
                self.assertEqual(game.points[4:], [('vine_claim', CLAIM_POINT)])
                self.assertIn('已核验领取 1/1，消耗 5 点空闲行程，末笔道具 5000', game.result)
                self.assertFalse(self.journal.has_pending())

    def test_paid_advance_is_unchanged_for_a_single_share(self):
        game = self.game(PAY_NEXT, preview('1/15', '消耗:5'), received(235), after=['challenge', 'stage'])
        self.assertEqual(game.keys, ['vine_claim', 'exit_win', 'challenge', 'stage'])

    def test_preselected_shares_within_the_allowance_are_claimed_together(self):
        # 任务卡第一次停手：选中 8 份 40 点，本轮 10 份 50 点。
        for quantity, fee, count, left in (('8/8', '消耗:40', 10, 200), ('8/8', '消耗:40', 8, 200), ('10/15', '消耗:50', 10, 190),
                                           ('3/15', '消耗:15', 10, 225)):
            shares = int(quantity.split('/')[0])
            for amount in (str(shares*5000), f'{shares*5000:,}', f'{shares*0.5:g}万', '×'+str(shares*5000), '金币', ''):
                with self.subTest(quantity=quantity, count=count, amount=amount):
                    game = self.game(self.claims(count), preview(quantity, fee), received(left, amount), after=['challenge'])
                    self.assertEqual([k for k in game.keys if k.startswith('vine_')], ['vine_claim'])
                    self.assertFalse(self.journal.has_pending())
                    self.assertEqual([v for k, v in game.infos if k in ('已核验领取', '本轮已核验行程消耗')],
                                     [f'{shares}/{count}'+('' if amount not in ('金币', '') else '，其中 1 笔道具数量未读清'), shares*5])
                    if shares == count:
                        self.assertEqual(game.result, f'已核验领取 {count}/{count}，消耗 {count*5} 点空闲行程，末笔道具 {count*5000}'
                                         if amount not in ('金币', '') else
                                         f'已核验消耗 {count*5} 点空闲行程（{count}/{count} 份），其中 1 笔道具数量未读清')

    def test_allowance_is_reduced_by_verified_shares_across_games(self):
        settings = {**PAY_NEXT, '领取次数': 10}
        game = self.game(settings, preview('8/8', '消耗:40'), received(200, '40000'),
                         after=[*START, preview('2/15', '消耗:10', energy=200), received(190, '10000')])
        self.assertEqual(game.keys, ['vine_claim', 'exit_win', *START, 'vine_claim'])
        self.assertIn('已核验领取 10/10，消耗 50 点空闲行程，末笔道具 10000', game.result)
        # 第二局选中 3 份，只剩 2 份：不领取，读数和余量写清楚。
        game = self.game(settings, preview('8/8', '消耗:40'), received(200, '40000'),
                         after=[*START, preview('3/15', '消耗:15', energy=200), 'challenge'])
        self.assertEqual(game.keys, ['vine_claim', 'exit_win', *START])
        self.assertIn('已选 3/15 份、标价 15 点，本轮剩余授权 2 份（10 点），空闲行程 200 点，应减到 2 份', game.result)
        self.assertIn('已核验领取 8/10，已核验消耗 40 点', game.result)
        self.assertFalse(self.journal.has_pending())

    def test_more_than_the_allowance_or_balance_is_never_claimed_without_the_control(self):
        for quantity, fee, count, energy, goal in (('15/15', '消耗:75', 10, 240, 10), ('15/15', '消耗:75', 1, 240, 1),
                                                   ('8/8', '消耗:40', 7, 240, 7), ('8/8', '消耗:40', 10, 30, 6),
                                                   ('2/15', '消耗:10', 1, 240, 1), ('36/36', '消耗:180', 10, 240, 10)):
            for settings in (PAY, PAY_NEXT):
                with self.subTest(quantity=quantity, count=count, energy=energy):
                    game = self.game({**settings, '领取次数': count}, preview(quantity, fee, energy=energy), received(200),
                                     after=['challenge'])
                    self.assertEqual(game.keys, [])
                    self.assert_nothing_spent(game)
                    for text in (f'已选 {quantity} 份、标价 {fee[3:]} 点', f'剩余授权 {count} 份（{count*5} 点）',
                                 f'空闲行程 {energy} 点', f'应减到 {goal} 份', '未确认减号按钮'):
                        self.assertIn(text, game.result)
                    cause = failure.known_cause(game.result)
                    self.assertEqual(cause.kind, failure.Kind.NOT_SUBMITTED)
                    self.assertIn(f'应减到 {goal} 份', cause.reason)

    def test_unproven_reading_is_not_claimed(self):
        for page, text in ((preview('1/15', '消耗:75'), '已选 1/15 份、标价 75 点空闲行程，与份数不一致，应为 5 点'),
                           (preview('15/15', '消耗:5'), '已选 15/15 份、标价 5 点空闲行程，与份数不一致，应为 75 点'),
                           (preview('15/15', '消耗:15'), '应为 75 点'),
                           (preview('8/8', '消耗:4'), '应为 40 点'), (preview('15/8', '消耗:75'), '选中份数超过总份数'),
                           (preview('1/15', '消耗:5', energy=4), '空闲行程不足 5 点'),
                           (preview('1/15', None), '已选 1/15 份、标价未读出'), (preview('8/8', None), '已选 8/8 份、标价未读出'),
                           (preview(None, '消耗:5'), '份数未读出、标价 5 点空闲行程'),
                           (preview('8/8', '消耗:40', energy=None), '空闲行程读数缺失')):
            with self.subTest(text):
                game = self.game(self.claims(10), page, received(235), after=['challenge'])
                self.assertEqual(game.keys, [])
                self.assert_nothing_spent(game)
                self.assertIn('红藤领奖未提交', game.result)
                self.assertIn(text, game.result)
                self.assertIn('已核验领取 0/10', game.result)

    def test_wrong_digits_in_the_close_up_cannot_pay_more_than_allowed(self):
        # 真实画面是 15 份 75 点，局部读数同时漏掉或看错数字，份数和标价仍自洽：整页复读不符，不领取。
        for true, seen in ((('15/15', '消耗:75'), ('1/15', '消耗:5')), (('15/15', '消耗:75'), ('5/15', '消耗:25')),
                           (('15/15', '消耗:75'), ('10/15', '消耗:50')), (('10/15', '消耗:50'), ('1/15', '消耗:5')),
                           (('18/36', '消耗:90'), ('8/36', '消耗:40')), (('15/15', '消耗:75'), ('1/15', '消耗:75')),
                           (('15/15', '消耗:75'), ('15/15', '消耗:15')), (('15/15', '消耗:75'), ('15/15', '消耗:5')),
                           (('15/15', None), ('1/15', '消耗:5')), ((None, '消耗:75'), ('1/15', '消耗:5')),
                           ((None, None), ('8/15', '消耗:40')), (('8/15', None), ('8/15', '消耗:40')),
                           # 局部两个数都少一位、整页又什么都没读出：单份也不领取。
                           ((None, None), ('1/15', '消耗:5'))):
            for count in (1, 10):
                with self.subTest(true=true, seen=seen, count=count):
                    game = self.game(self.claims(count), Misread(preview(*true), *seen), received(200), after=['challenge'])
                    self.assertEqual(game.keys, [])
                    self.assert_nothing_spent(game)

    def test_disagreement_and_missing_second_reading_are_explained(self):
        for page, seen, code, text in (
                (('15/15', '消耗:75'), ('1/15', '消耗:5'), '整页复读与局部读数不一致',
                 '局部已选 1/15 份、标价 5 点空闲行程；整页已选 15/15 份、标价 75 点空闲行程'),
                (('8/15', '消耗:45'), ('8/15', '消耗:40'), '整页复读与局部读数不一致', '整页已选 8/15 份、标价 45 点'),
                ((None, None), ('1/15', '消耗:5'), '整页复读没有读清份数和标价', '已等待 5 秒'),
                (('8/15', None), ('8/15', '消耗:40'), '整页复读没有读清份数和标价', '整页已选 8/15 份、标价未读出')):
            with self.subTest(page=page, seen=seen):
                game = self.game(self.claims(10), Misread(preview(*page), *seen), after=['challenge'])
                self.assertEqual(game.keys, [])
                self.assertIn(code, game.result)
                self.assertIn(text, game.result)
                self.assertEqual(failure.known_cause(game.result).kind, failure.Kind.NOT_SUBMITTED)

    def test_one_confirmed_number_is_enough_for_a_single_share_and_gaps_are_retried(self):
        single = ('1/15', '消耗:5')
        for page in (('1/15', None), (None, '消耗:5'), single):
            with self.subTest(page=page):
                game = self.game(PAY, Misread(preview(*page), *single), received(235), after=['challenge'])
                self.assertEqual(game.keys, ['vine_claim'])
        # 整页有几帧读不出，之后恢复：只取新帧，仍只领取一次。
        gap, clear = Misread(preview(None, None), *single), preview(*single)
        for quantity, fee, left, amount in ((*single, 235, '5000'), ('8/8', '消耗:40', 200, '40000')):
            missing, whole = Misread(preview(None, None), quantity, fee), preview(quantity, fee)
            with self.subTest(quantity=quantity):
                game = self.game(self.claims(10), [missing]*2+[whole]*60, received(left, amount), after=['challenge'])
                self.assertEqual([k for k in game.keys if k == 'vine_claim'], ['vine_claim'])
                self.assertFalse(self.journal.has_pending())
        # 点击前复核时恰好有一帧读不出，也只是再取新帧。
        game = Settlement(self.journal, [*START, clear, received(235)], **PAY)
        step = game.advance
        game.advance = lambda: (step(), setattr(game, 'hover', [gap, clear] if game.at == 4 else None))
        game.play()
        self.assertEqual(game.keys[4:], ['vine_claim'])

    def test_garbled_page_text_or_another_total_is_not_ignored_for_a_single_share(self):
        # 标价读对了，但整页份数残缺或总数不同：可能正是 15/15 读坏的样子，不能只凭标价领取。
        single = ('1/15', '消耗:5')
        for page, text in ((('/15', '消耗:5'), '没有读清'), (('515', '消耗:5'), '没有读清'), (('5/05', '消耗:5'), '没有读清'),
                           (('1/15', '消耗:S'), '没有读清'), (('1/15', '耗:75'), '没有读清'), ((None, '75'), '没有读清'),
                           (('1/1', '消耗:5'), '不一致'), (('1/8', None), '不一致')):
            for count in (1, 10):
                with self.subTest(page=page, count=count):
                    game = self.game(self.claims(count), Misread(preview(*page), *single), received(235), after=['challenge'])
                    self.assertEqual(game.keys, [])
                    self.assert_nothing_spent(game)
                    self.assertIn('整页复读', game.result)
                    self.assertIn(text, game.result)
        # 残缺只出现几帧，之后读清：仍可领取一次。
        game = self.game(PAY, [Misread(preview('/15', '消耗:5'), *single)]*2+[preview(*single)]*60, received(235), after=['challenge'])
        self.assertEqual(game.keys, ['vine_claim'])
        # 只有分开的按钮或图标字符时，仍算没有文字。
        page = preview(None, '消耗:5')
        page.words += [('－', 895, 601, 26), ('＋', 1030, 601, 26)]
        game = self.game(PAY, Misread(page, *single), received(235), after=['challenge'])
        self.assertEqual(game.keys, ['vine_claim'])

    def test_button_and_icon_characters_beside_the_numbers_are_ignored(self):
        fee_icon, minus, plus = ('C', 1130, 932, 26), ('－', 895, 601, 26), ('＋', 1030, 601, 26)
        for quantity, fee, left, amount in (('8/8', '消耗:40', 200, '40000'), ('1/15', '消耗:5', 235, '5000')):
            for extra in ((minus, plus), (fee_icon,), (minus, plus, fee_icon)):
                with self.subTest(quantity=quantity, extra=extra):
                    page = preview(quantity, fee)
                    page.words += list(extra)
                    page = Misread(page, quantity, fee)
                    game = self.game(self.claims(10), page, received(left, amount), after=['challenge'])
                    self.assertIn('vine_claim', game.keys, game.result)
        # 数字、像数字的字母和紧挨着的字符都不能忽略。
        for char, x in (('1', 905), ('O', 905), ('l', 905), ('|', 905), ('5', 1019), ('-', 925), ('C', 996)):
            with self.subTest(char=char, x=x):
                page = preview('8/8', '消耗:40')
                page.words.append((char, x, 601, 26))
                game = self.game(self.claims(10), Misread(page, '8/8', '消耗:40'), received(200, '40000'), after=['challenge'])
                self.assertEqual(game.keys, [])

    def test_natural_energy_recovery_of_one_point(self):
        # 核验回执时多出 1 点：道具数量恰好相符才算到账。
        for quantity, fee, cost, amount, paid in (('1/15', '消耗:5', 5, '5000', True), ('8/8', '消耗:40', 40, '40000', True),
                                                  ('8/8', '消耗:40', 40, '', False), ('8/8', '消耗:40', 40, '45000', False),
                                                  ('1/15', '消耗:5', 5, '30', False)):
            for rise in (1, 2, -1):
                with self.subTest(quantity=quantity, amount=amount, rise=rise):
                    self.setUp()
                    game = self.game(self.claims(10), preview(quantity, fee), received(240-cost+rise, amount), after=['challenge'])
                    self.assertEqual(game.keys[0], 'vine_claim')
                    self.assertEqual(self.journal.has_pending(), not (paid and rise == 1))

    def test_recovery_seen_just_before_the_click_is_used_for_the_receipt(self):
        for left, amount, paid in ((201, '40000', True), (201, '', False), (200, '40000', False), (202, '40000', False)):
            with self.subTest(left=left, amount=amount):
                self.setUp()
                game = Settlement(self.journal, [*START, preview('8/8', '消耗:40'), received(left, amount)], **self.claims(10))
                step = game.advance
                game.advance = lambda: (step(), setattr(game, 'hover', preview('8/8', '消耗:40', energy=241) if game.at == 4 else None))
                game.play()
                self.assertIn('vine_claim', game.keys)
                self.assertEqual(self.journal.has_pending(), not paid)

        # 点击前行程变了别的数值：不是自然恢复，不点击。
        for energy in (239, 242, 245):
            with self.subTest(hover=energy):
                self.setUp()
                game = Settlement(self.journal, [*START, preview('8/8', '消耗:40'), received(200, '40000')], **self.claims(10))
                step = game.advance
                game.advance = lambda: (step(), setattr(game, 'hover', preview('8/8', '消耗:40', energy=energy) if game.at == 4 else None))
                game.play()
                self.assertNotIn('vine_claim', game.keys)

    def test_energy_rising_and_falling_back_before_the_click_is_not_clicked(self):
        # 驱动在按下前会多次复核：先看到恢复 1 点，再看到又变回去，读数不可信。
        task, native = NS(config={'领取次数': 10}, sleep=Mock()), NS(point=None)
        before = vine_reward.Reward('ready', '竞秘成功', 240, 300, CLAIM_POINT, 8, 15)
        up = vine_reward.replace(before, energy=241)
        for hovered, clicked in (([before, before], True), ([before, up], True), ([up, up], True), ([up, before], False)):
            with self.subTest(hovered=[v.energy for v in hovered]):
                self.setUp()
                samples, sent = [before]*3+list(hovered), []

                def click(key, point, guard, sent=sent):
                    guard()
                    native.point = point
                    try:
                        for _ in hovered:
                            guard()
                    finally:
                        native.point = None
                    sent.append(key)
                native.click_client = click
                with self.assertRaises(vine_reward.RewardUncertain):       # 之后没有回执画面
                    CLAIM(task, native, NS(assert_valid=Mock()), self.journal,
                          lambda why=None, **k: samples.pop(0) if samples else None, Mock(), 50)
                self.assertEqual(sent, ['vine_claim'] if clicked else [])

    def test_receipt_needs_two_frames_and_waits_for_the_item_count(self):
        blank = Page()
        blank.energy = None
        for pages, paid in (([received(201, '')]*3+[received(201, '40000')]*60, True),
                            ([received(200, '40000')]+[blank]*200, False)):
            with self.subTest(paid=paid):
                self.setUp()
                game = self.game(self.claims(10), preview('8/8', '消耗:40'), pages, after=['challenge'])
                self.assertEqual(game.keys[0], 'vine_claim')
                self.assertEqual(self.journal.has_pending(), not paid)

    def test_remaining_shares_are_announced_after_a_claim(self):
        game = self.game({**PAY_NEXT, '领取次数': 10}, preview('8/8', '消耗:40'), received(200, '40000'),
                         after=[*START, preview('8/8', '消耗:40', energy=200), 'challenge'])
        self.assertIn(('红藤结算', '已核验领取 8 份，剩余 2 份'), game.infos)
        cause = failure.known_cause(game.result)
        self.assertIn('应减到 2 份', cause.reason)
        self.assertIn('在结算页手动减到上述份数后领取', cause.action)

    def test_alternating_selections_never_reach_the_click(self):
        pages = [preview('8/15', '消耗:40'), preview('9/15', '消耗:45')]
        game = self.game(self.claims(10), pages)
        self.assert_nothing_spent(game)
        self.assertIn('整局结算未稳定，已等待 5 秒', game.result)
        self.assertEqual(failure.known_cause(game.result).kind, failure.Kind.NOT_SUBMITTED)

    def test_page_changing_under_the_pointer_is_not_clicked(self):
        for first, later in ((('1/15', '消耗:5'), ('15/15', '消耗:75')), (('8/15', '消耗:40'), ('9/15', '消耗:45')),
                             (('8/15', '消耗:40'), ('15/15', '消耗:75'))):
            with self.subTest(first=first):
                self.setUp()
                game = Settlement(self.journal, [*START, preview(*first), received(200, '40000')], **self.claims(10))
                step = game.advance
                game.advance = lambda: (step(), setattr(game, 'hover', preview(*later) if game.at == 4 else None))
                game.play()
                self.assertNotIn('vine_claim', [k for _, k in game.inputs])
                self.assertTrue(self.journal.has_pending())     # 已写记录，按结果不明保留，不重发
                self.assertIn('点击前复核画面变化', game.result)

    def test_other_page_evidence_is_required_for_several_shares(self):
        for change in (dict(light=False), dict(title='竞秘失败'), dict(left='退出'), dict(right='重新挑战'), dict(heading='')):
            with self.subTest(change):
                game = self.game(self.claims(10), preview('8/8', '消耗:40', **change), received(200, '40000'), after=['challenge'])
                self.assertEqual(game.keys, [])
                self.assert_nothing_spent(game)

    def test_fee_used_for_the_claim_must_itself_match(self):
        page = preview('8/8', '消耗:5')
        with patch.object(vine_skip, 'result_action', return_value='skip'), \
                patch('src.daily_flow.ocr.read_region_words', new=page.read), \
                patch.object(vine_reward, '_page_doubt', return_value=None), \
                patch.object(vine_reward, '_energy', return_value=(240, 300)):
            hit = lambda name, *a, **k: (1, 1) if name == 'vine_items' else None
            self.assertIsNone(vine_reward.read_reward(page.base, None, hit))

    def test_wrong_receipt_is_kept_pending_and_not_counted(self):
        for quantity, fee, energy, amount in (('1/15', '消耗:5', 165, '5000'), ('1/15', '消耗:5', 240, '5000'),
                                              ('1/15', '消耗:5', 235, '75000'), ('8/8', '消耗:40', 235, '40000'),
                                              ('8/8', '消耗:40', 235, ''), ('8/8', '消耗:40', 240, '40000'),
                                              ('8/8', '消耗:40', 200, '5000'), ('8/8', '消耗:40', 200, '75000'),
                                              ('8/8', '消耗:40', 165, '40000'), ('8/8', '消耗:40', None, '40000')):
            with self.subTest(quantity=quantity, energy=energy, amount=amount):
                self.setUp()
                game = self.game(self.claims(10), preview(quantity, fee), received(energy, amount), after=['challenge'])
                self.assertEqual(game.keys, ['vine_claim'])
                self.assertTrue(self.journal.has_pending())
                self.assertIn('结果不明', game.result)
                self.assertFalse([v for k, v in game.infos if k == '已核验领取'])

    def test_item_amount_and_energy_decide_what_may_be_said(self):
        exact, unread, bad = '到账', '只知消耗', '待核'
        # 单份沿用原规则：只认 5000，没读到也保留待核；只多了自然恢复 1 点。
        amounts = {1: {'5000': exact, '5,000': bad, '×5000': bad, 'x5000': bad, '30': bad, '4999': bad, '40000': bad,
                       '500O': bad, '50': bad, '': bad, '×': bad},
                   8: {'40000': exact, '40,000': exact, '4万': exact, '×40000': exact, 'x40000': exact, '30': bad, '39999': bad,
                       '5000': bad, '4000O': bad, '4000': bad, 'OOOO': bad, '': unread, '×': unread}}
        for shares, cases in amounts.items():
            cost = shares*5
            for amount, wanted in cases.items():
                for change, energy in (('恰好', 240-cost), ('恢复 1 点', 241-cost), ('不符', 238-cost), ('没扣', 240)):
                    # 恢复 1 点时须读清数量；行程不符或没扣时一律待核。
                    outcome = wanted if change == '恰好' else exact if change == '恢复 1 点' and wanted == exact else bad
                    with self.subTest(shares=shares, amount=amount, energy=change):
                        self.setUp()
                        game = self.game(self.claims(shares), preview(f'{shares}/15', f'消耗:{cost}'), received(energy, amount),
                                         after=['challenge'])
                        self.assertEqual(game.keys, ['vine_claim'])
                        self.assertEqual(self.journal.has_pending(), outcome == bad)
                        verified = [v for k, v in game.infos if k in ('已核验领取', '本轮已核验行程消耗')]
                        self.assertEqual(verified, [] if outcome == bad else [
                            f'{shares}/{shares}'+('，其中 1 笔道具数量未读清' if outcome == unread else ''), cost])
                        if outcome == bad:
                            self.assertIn('结果不明', game.result)
                            self.assertNotIn(f'道具 {shares*5000}', game.result)
                            continue
                        cause = failure.known_cause(game.result)
                        self.assertEqual(cause.kind, failure.Kind.VERIFIED)
                        if outcome == exact:
                            self.assertEqual(game.result, f'已核验领取 {shares}/{shares}，消耗 {cost} 点空闲行程，末笔道具 {shares*5000}')
                            self.assertIn('到账画面已核验', cause.reason)
                        else:
                            self.assertEqual(game.result, f'已核验消耗 {cost} 点空闲行程（{shares}/{shares} 份），其中 1 笔道具数量未读清')
                            self.assertEqual(cause.reason, game.result)
                            self.assertEqual(cause.action, '在背包里核对道具是否到账')
                            self.assertNotIn(str(shares*5000), str(game.infos)+game.result)

    def test_unread_amount_still_reduces_the_allowance_but_is_not_called_received(self):
        game = self.game({**PAY_NEXT, '领取次数': 10}, preview('8/8', '消耗:40'), received(200, ''),
                         after=[*START, preview('2/15', '消耗:10', energy=200), received(190, '10000')])
        self.assertIn(('红藤结算', '已核验消耗 40 点（8 份）；道具数量未读清，剩余 2 份'), game.infos)
        self.assertEqual(game.result, '已核验领取 10/10，消耗 50 点空闲行程，末笔道具 10000，其中 1 笔道具数量未读清')
        cause = failure.known_cause(game.result)
        self.assertEqual((cause.kind, cause.reason, cause.action), (failure.Kind.VERIFIED, game.result, '在背包里核对道具是否到账'))
        # 两笔都没读到。
        game = self.game({**PAY_NEXT, '领取次数': 10}, preview('8/8', '消耗:40'), received(200, ''),
                         after=[*START, preview('2/15', '消耗:10', energy=200), received(190, '')])
        self.assertEqual(game.result, '已核验消耗 50 点空闲行程（10/10 份），其中 2 笔道具数量未读清')

    def test_wrong_amount_counts_whatever_else_is_missing(self):
        """到账页任何一项证据没读到，都不能把已读到的矛盾数量藏起来（#236）。"""
        blank, right = received(200, ''), received(200, '40000')
        def play(*pages):
            self.setUp()
            script = list(pages)
            game = self.game({**PAY, '领取次数': 8}, preview('8/8', '消耗:40'), script+[pages[-1]]*60)
            self.assertEqual([k for k in game.keys if k.startswith('vine_')], ['vine_claim'])
            return game
        for name in LACKING:
            for energy in (240, 241, 200):
                for amount in ('39999', '30', 'OOOO'):
                    with self.subTest(name, energy=energy, amount=amount):
                        game = play(lacking(name, energy, amount), blank)
                        self.assertTrue(self.journal.has_pending())
                        self.assertIn('道具数量与份数不符', game.result)
            with self.subTest(name, then='exact'):
                game = play(lacking(name, 200, '39999'), right)
                self.assertFalse(self.journal.has_pending())
                self.assertIn('末笔道具 40000', game.result)
            for amount in ('40000', ''):        # 相符或没读到的数量不算矛盾，但证据不全也不能据此核验
                with self.subTest(name, amount=amount):
                    game = play(lacking(name, 200, amount), blank)
                    self.assertFalse(self.journal.has_pending())
                    self.assertIn('1 笔道具数量未读清', game.result)
        none = dict(energy=None, amount='39999', title='', heading='', left='', right='')
        off = {'items': 0, 'reward_coin': 0, 'exit_free': 0}
        for only in (dict(marks={**off, 'reward_coin': .95}), dict(marks={**off, 'exit_free': .95}),
                     dict(marks=off, left='退出'), dict(marks=off, right='重新挑战')):
            with self.subTest('只剩一项到账页证据', **only):
                play(received(**{**none, **only}), blank)
                self.assertTrue(self.journal.has_pending())
        with self.subTest('只有相符数量、一直缺行程'):
            play(lacking('行程余额', 200, '40000'))
            self.assertTrue(self.journal.has_pending())

    def test_long_wrong_number_counts_even_with_preview_remnants_or_without_any_sign(self):
        """四位以上的数字不可能是份数：预览的标价、按钮还没消失，或没有任何到账页证据时也算矛盾。"""
        blank, off = received(200, ''), {'items': 0, 'reward_coin': 0, 'exit_free': 0}
        cases = {
            '标价未消失': dict(energy=None, words=[('消耗:40', 1217, 932)]),
            '右按钮未消失': dict(energy=None, right='领取奖励'),
            '左按钮未消失': dict(energy=200, title='', left='跳过'),
            '没有到账页证据': dict(energy=None, marks=off, left='', right=''),
            '只剩数字': dict(energy=None, marks=off, title='', heading='', left='', right=''),
        }
        for name, page in cases.items():
            for amount, pending in (('39999', True), ('4OOO0O', True), ('3万', True), ('10/15', False), ('40000', False)):
                with self.subTest(name, amount=amount):
                    self.setUp()
                    game = self.game({**PAY, '领取次数': 8}, preview('8/8', '消耗:40'),
                                     [received(**page, amount=amount)]*3+[blank]*60)
                    self.assertEqual([k for k in game.keys if k.startswith('vine_')], ['vine_claim'])
                    self.assertEqual(self.journal.has_pending(), pending, game.result)

    def test_numbers_from_the_preview_or_a_transition_do_not_spoil_a_good_claim(self):
        blank = received(200, '')
        fading = dict(title='', heading='', light=False)
        old = {
            '预览还在': preview('8/8', '消耗:40'), '预览缺行程': preview('8/8', '消耗:40', energy=None),
            '份数漏读斜杠': preview('88', '消耗:40'), '份数剩一半': preview('8', '消耗:40'),
            '标价已消失': preview('88', None), '按钮已消失': preview('88', '消耗:40', left='', right=''),
            '只剩数字': preview('88', None, left='', right='', **fading),
            '只剩份数和标题': preview('8', None, left='', right=''),
            '新旧画面重叠': received(None, '8/8', marks={'exit_free': 0}, left='跳过', right='领取奖励'),
            '只剩份数写法': received(None, '8/8', marks={'exit_free': 0}, left='', right=''),
            '重叠且漏读斜杠': received(None, '88', marks={'exit_free': 0}, left='', right='', words=[('消耗:40', 1217, 932)]),
        }
        for name, page in old.items():
            for energy in (240, None, 200):
                with self.subTest(name, energy=energy):
                    self.setUp()
                    page.energy = energy
                    game = self.game({**PAY, '领取次数': 8}, preview('8/8', '消耗:40'), [page]*3+[blank]*60)
                    self.assertFalse(self.journal.has_pending(), game.result)
                    self.assertIn('1 笔道具数量未读清', game.result)

    def test_every_later_line_mentions_the_unread_amount(self):
        settings, note = {**PAY_NEXT, '领取次数': 10}, '已核验领取 8/10，其中 1 笔道具数量未读清'
        first = (preview('8/8', '消耗:40'), received(200, ''))
        # 下一局需要减少份数而停手。
        game = self.game(settings, *first, after=[*START, preview('3/15', '消耗:15', energy=200), 'challenge'])
        self.assertIn(note, game.result)
        self.assertIn(('已核验领取', '8/10，其中 1 笔道具数量未读清'), game.infos)
        cause = failure.known_cause(game.result)
        self.assertEqual(cause.kind, failure.Kind.NOT_SUBMITTED)
        self.assertIn(note, cause.reason)
        self.assertIn('手动减到', cause.action)
        # 下一局标价不符而停手。
        game = self.game(settings, *first, after=[*START, preview('2/15', '消耗:15', energy=200), 'challenge'])
        self.assertIn(note, failure.known_cause(game.result).reason)
        # 第二笔结果不明。
        game = self.game(settings, *first, after=[*START, preview('2/15', '消耗:10', energy=200), received(195, '10000')])
        self.assertIn('此前'+note, game.result)
        self.assertTrue(self.journal.has_pending())
        # 领取后没有「重新挑战」。
        self.setUp()
        game = self.game({**PAY, '领取次数': 10}, first[0], received(200, '', right=''))
        self.assertEqual(game.result, note+'，只认出「退出」，未确认可以重新挑战，停止')
        self.assertIn(note, failure.known_cause(game.result).reason)

    def test_amount_appearing_late_or_changing(self):
        blank, right, wrong = received(200, ''), received(200, '40000'), received(200, '39999')
        gone = Page()               # 到账画面消失（过场、弹窗）
        gone.energy = None
        for name, pages, pending, text in (
                ('稍后读清', [blank]*4+[right]*60, False, '末笔道具 40000'), ('数字滚动后读清', [wrong]*4+[right]*60, False, '末笔道具 40000'),
                ('先矛盾后读不到', [wrong]*2+[blank]*60, True, '结果不明'), ('先读不到后矛盾', [blank]*4+[wrong]*60, True, '结果不明'),
                ('只读清一帧', [right]+[blank]*3+[wrong]*60, True, '结果不明'),
                ('行程数字稍后才更新', [received(240, '40000')]*3+[right]*60, False, '末笔道具 40000'),
                ('出现过不符的行程', [received(165, '40000')]+[right]*60, True, '行程扣减'),
                ('没读到数量且行程来回变', [blank, received(201, '')]*30, True, '结果不明'),
                ('行程更新前数量已不符，之后读不到', [received(240, '30')]*3+[blank]*60, True, '道具数量与份数不符'),
                ('恢复 1 点、更新前数量已不符', [received(241, '30')]*3+[blank]*60, True, '道具数量与份数不符'),
                ('更新前数量不符，之后读清', [received(240, '30')]*3+[right]*60, False, '末笔道具 40000'),
                ('更新前没读到，之后仍没读到', [received(240, '')]*3+[blank]*60, False, '1 笔道具数量未读清'),
                ('只有 7 帧没读到', [blank]*7+[gone]*60, True, '结果不明'),
                ('8 帧没读到', [blank]*8+[gone]*60, False, '1 笔道具数量未读清'),
                ('画面消失后重新计帧', [blank]*7+[gone]+[blank]*7+[gone]*60, True, '结果不明'),
                ('画面消失后重新两帧核对', [right, gone]*30, True, '结果不明'),
                # 已知限制：到账画面出现太晚，或读数一帧有一帧无，都保留待核。
                ('第 13 帧起才没读到', [gone]*13+[blank]*60, True, '结果不明'),
                ('读清和读不到交替', [right, blank]*30, True, '结果不明')):
            with self.subTest(name):
                self.setUp()
                game = self.game(self.claims(8), preview('8/8', '消耗:40'), pages, after=['challenge'])
                self.assertEqual(self.journal.has_pending(), pending)
                self.assertIn(text, game.result)
                self.assertEqual(any(k == '已核验领取' for k, _ in game.infos), not pending)

    def test_single_share_receipt_never_waits_for_a_late_energy_number(self):
        # 与原规则相同：数量已是 5000 而行程还没扣减，立即按不符保留待核。
        game = self.game(PAY, preview('1/15', '消耗:5'), [received(240)]+[received(235)]*60, after=['challenge'])
        self.assertTrue(self.journal.has_pending())
        self.assertIn('行程扣减', game.result)

    def test_pending_record_blocks_a_new_claim(self):
        self.game(self.claims(10), preview('8/8', '消耗:40'), received(240, '40000'), after=['challenge'])
        record = self.journal.path.read_bytes()
        self.assertIn('领取 8 份', record.decode('utf8'))
        game = Settlement(self.journal, [*START, preview('1/15', '消耗:5'), received(235)], **self.claims(10)).play()
        self.assertNotIn('vine_claim', game.keys)
        self.assertEqual(self.journal.path.read_bytes(), record)


class SafetyNetTests(unittest.TestCase):
    """逐层核对：前一层算错时，后一层单独也要挡住。"""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.journal = ActionJournal(root/'pending.json', root/'estate.txt').for_module('vine')
        self.task = NS(config={'领取次数': 10}, sleep=Mock())
        self.native = Mock()
        self.reads = 0

    def claim(self, *samples, budget=50):
        samples = list(samples)

        def read(why=None, **kwargs):
            self.reads += 1
            return samples.pop(0) if len(samples) > 1 else samples[0]
        return CLAIM(self.task, self.native, NS(assert_valid=Mock()), self.journal, read, Mock(), budget)

    def ready(self, shares, energy=240):
        return vine_reward.Reward('ready', '竞秘成功', energy, 300, CLAIM_POINT, shares, 15)

    def test_cost_limit_holds_even_if_the_goal_is_wrong(self):
        for shares, budget, energy in ((15, 50, 240), (11, 50, 240), (3, 10, 240)):
            with self.subTest(shares=shares, budget=budget), patch.object(vine_reward, '_goal', return_value=shares):
                self.assertEqual(self.claim(self.ready(shares, energy), budget=budget), 0)
        with patch.object(vine_reward, '_goal', return_value=8):
            self.assertEqual(self.claim(self.ready(8, 39)), 0)
        self.native.click_client.assert_not_called()
        self.assertFalse(self.journal.has_pending())

    def test_receipt_must_prove_energy_and_shares(self):
        expected = vine_reward.Reward('paid', '竞秘成功', 200, 300, shares=8)
        for energy, shares, risen, proof in (
                (200, 8, 0, 'exact'), (201, 8, 0, 'exact'), (200, 0, 0, 'unread'), (201, 0, 0, 'wait'), (202, 8, 0, 'energy'),
                (199, 8, 0, 'energy'), (165, 8, 0, 'energy'), (165, 0, 0, 'energy'), (200, 7, 0, 'amount'), (200, 9, 0, 'amount'),
                (200, vine_reward.MISMATCH, 0, 'amount'), (201, vine_reward.MISMATCH, 0, 'amount'), (201, 8, 1, 'exact'),
                (201, 0, 1, 'wait'), (200, 8, 1, 'energy'), (202, 8, 1, 'energy'), (200, 0, 1, 'energy')):
            with self.subTest(energy=energy, shares=shares, risen=risen):
                after = vine_reward.Reward('paid', '竞秘成功', energy, 300, shares=shares)
                self.assertEqual(vine_reward._receipt(after, expected, risen), proof)

    def test_item_amount_is_exact_unread_or_a_contradiction(self):
        for text, shares in (('40000', 8), ('40,000', 8), ('4万', 8), ('4.0万', 8), ('×40000', 8), ('x40000', 8), ('X40,000', 8),
                             ('5000', 1), ('5,000', 1), ('0.5万', vine_reward.MISMATCH), ('75000', 15), ('7.5万', 15),
                             ('', 0), ('×', 0), ('金币', 0), ('万', 0), ('K', 0)):
            with self.subTest(text):
                self.assertEqual(vine_reward._paid_shares((text,)), shares)
        for text in ('30', '39999', '4000', '400O0', '40000O', '4OOOO', '40.000', '4,0000', '04万', '3.9999万', '4万1', '40000/40000',
                     '-40000', '+40000', '40000金币',
                     'O', 'OOOO', '×OOO', 'lO', 'SOOO', 'BZ', 'IO,OOO', 'O万'):
            with self.subTest(text):
                self.assertEqual(vine_reward._paid_shares((text,)), vine_reward.MISMATCH)
        self.assertEqual(vine_reward._paid_shares(('40', '000')), 8)        # 同一数量被分成两段

    def test_pending_record_is_checked_before_reading_anything(self):
        from src.daily_flow.contracts import ActionPlan
        from src.daily_flow.journal import PendingOperationError
        self.journal.begin(ActionPlan('vine', 'vine_reward', 'result', 'vine_claim', '上一笔', mutating=True))
        with self.assertRaises(PendingOperationError):
            self.claim(self.ready(1))
        self.assertEqual(self.reads, 0)
        self.native.click_client.assert_not_called()

    def test_without_page_text_nothing_is_confirmed(self):
        for shares in (1, 8):
            doubt = vine_reward._page_doubt(None, NS(), Preview(shares, 15, shares*5))
            self.assertEqual(doubt, 'page_missing')


class LoopCapTests(SharesCase):
    def test_a_claim_larger_than_what_is_left_is_not_counted(self):
        class Overpaid(Settlement):
            def claim(self, *args, **kwargs):
                return 50
        game = Overpaid(self.journal, [*START, preview('1/15', '消耗:5')], **{**PAY, '领取次数': 5}).play()
        self.assertIn('奖励或行程未确认', game.result)
        self.assertFalse([v for k, v in game.infos if k == '已核验领取'])


class MinusTests(unittest.TestCase):
    def test_softened_ring_still_needs_a_complete_minus(self):
        import cv2
        frame = np.zeros((1080, 1920, 3), np.uint8)
        patch = frame[497:552, 768:823]
        patch[:] = 16
        cv2.circle(patch, (27, 27), 22, (130, 160, 190), 1)
        cv2.rectangle(patch, (17, 26), (37, 29), (173, 200, 210), -1)
        patch[:] = cv2.GaussianBlur(patch, (3, 3), .5)
        self.assertEqual(vine_reward.share_minus(frame), MINUS)
        patch[:25, :25] = 16
        self.assertIsNone(vine_reward.share_minus(frame))

    def test_only_active_ring_with_one_horizontal_bar(self):
        import cv2
        frame = np.zeros((1080, 1920, 3), np.uint8)
        color = (180, 225, 234)
        def locate():
            return vine_reward.share_minus(frame)
        cv2.rectangle(frame, (785, 523), (805, 526), color, -1)
        self.assertIsNone(locate())
        cv2.circle(frame, MINUS, 22, color, 1)
        self.assertEqual(locate(), MINUS)
        self.assertIsNone(vine_reward.share_minus(frame // 2))
        cv2.rectangle(frame, (794, 514), (797, 534), color, -1)
        self.assertIsNone(locate())


class ReduceTests(SharesCase):
    """单独验证逐次减少份数的流程，模拟按钮识别结果。"""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(vine_reward, 'share_minus', new=lambda *a: MINUS))

    def reduce(self, dial, count=10, after=received(190, '50000')):
        return self.game({**PAY, '领取次数': count}, dial, after, after=['challenge'])

    def test_reduces_to_the_allowance_then_claims_once(self):
        for selected, count, energy, goal in ((15, 10, 240, 10), (12, 9, 240, 9), (3, 1, 240, 1), (8, 10, 30, 6), (36, 10, 240, 10)):
            for lag in (0, 3):
                with self.subTest(selected=selected, count=count, energy=energy, lag=lag):
                    dial = Dial(selected, 36, energy=energy, lag=lag)
                    game = self.reduce(dial, count, received(energy-goal*5, str(goal*5000)))
                    self.assertEqual(game.points[4:4+selected-goal+1], [('vine_minus', MINUS)]*(selected-goal)+[('vine_claim', CLAIM_POINT)])
                    self.assertEqual((dial.presses, game.keys.count('vine_claim')), (selected-goal, 1))
                    self.assertFalse(self.journal.has_pending())
                    self.assertIn(f'{goal}/{count}', [v for k, v in game.infos if k == '已核验领取'])

    def test_total_must_still_match_when_reducing_to_one(self):
        dial = Dial(2, 15, show=lambda d: (f'{d.selected}/{d.total-d.presses}', f'消耗:{d.selected*5}'))
        game = self.reduce(dial, count=1)
        self.assertEqual(game.keys, ['vine_minus'])
        self.assert_nothing_spent(game)

    def test_fading_selection_is_rechecked_before_reducing(self):
        dial = Dial(9, 16, energy=48)
        game = Settlement(self.journal, [*START, dial, received(38, '10000')], **{**PAY, '领取次数': 2})
        first = True

        def show(d):
            nonlocal first
            if game.claims and first:
                first = False
                return '1/16', '消耗:5'
            return f'{d.selected}/16', f'消耗:{d.selected*5}'
        dial.show = show
        game.play()
        self.assertEqual(game.keys, START + ['vine_minus']*7 + ['vine_claim'])
        self.assertIn('已核验领取 2/2', game.result)
        self.assertFalse(self.journal.has_pending())

    def test_any_unexpected_change_stops_without_claiming(self):
        cases = {'一次减两份': dict(step=lambda n: n-2), '反而增加': dict(step=lambda n: n+1), '没有反应': dict(step=lambda n: n),
                 '跳到一份': dict(step=lambda n: 1), '更新太慢': dict(lag=60),
                 '标价没变': dict(show=lambda d: (f'{d.selected}/{d.total}', '消耗:75')),
                 '标价读不出': dict(show=lambda d: (f'{d.selected}/{d.total}', '消耗:75' if d.selected == 15 else None)),
                 '总数变化': dict(show=lambda d: (f'{d.selected}/{d.total-d.presses}', f'消耗:{d.selected*5}'))}
        for name, how in cases.items():
            with self.subTest(name):
                dial = Dial(15, 20 if name == '总数变化' else 15, **how)
                game = self.reduce(dial)
                self.assertEqual(game.keys, ['vine_minus'])
                self.assert_nothing_spent(game)
                self.assertIn('调整份数后读数不符', game.result)
                self.assertIn('应减到 10 份', game.result)

    def test_a_brief_wrong_reading_after_a_press_stops(self):
        # 点一次后先闪过别的份数，或只有一帧像是减了一份：都不继续点，也不领取。
        for name, frames in (('跳两份再回到少一份', [13, 14, 14, 14]), ('只有一帧少了一份', [14, 15])):
            with self.subTest(name):
                dial = Dial(15, 15, step=lambda n: 14)
                shown = []

                def show(d, frames=frames, shown=shown):
                    if not d.presses:
                        n = 15
                    else:
                        n = frames[min(len(shown), len(frames)-1)]
                        shown.append(n)
                    return f'{n}/15', f'消耗:{n*5}'
                dial.show = show
                game = self.reduce(dial)
                self.assertEqual(game.keys, ['vine_minus'])
                self.assertIn('调整份数后读数不符', game.result)
                self.assert_nothing_spent(game)

    def test_selection_changing_under_the_pointer_is_not_pressed(self):
        game = Settlement(self.journal, [*START, Dial(15, 15), 'challenge'], **{**PAY, '领取次数': 10})
        step = game.advance
        game.advance = lambda: (step(), setattr(game, 'hover', preview('14/15', '消耗:70') if game.at == 4 else None))
        game.play()
        self.assertEqual(game.keys, START)
        self.assertIn('调整份数前读数变化，未点击', game.result)
        self.assertFalse(self.journal.has_pending())

    def test_unreadable_frame_before_minus_needs_fresh_confirmation(self):
        dial = Dial(3, 16)
        game = Settlement(self.journal, [*START, dial, received(230, '10000')], **{**PAY, '领取次数': 2})
        clear = dial.page()
        gap = preview('3/16', None)
        step = game.advance

        def advance():
            step()
            if game.screen is dial:
                game.hover = [gap, clear, clear, clear, gap]
        game.advance = advance

        def press(n):
            self.assertEqual(game.hover, [gap])
            game.hover = None
            return n-1
        dial.step = press
        game.play()
        self.assertEqual(game.keys, START + ['vine_minus', 'vine_claim'])
        self.assertFalse(self.journal.has_pending())

    def test_never_presses_when_the_selection_already_fits(self):
        for selected, count in ((8, 10), (10, 10), (1, 1)):
            dial = Dial(selected, 15)
            game = self.reduce(dial, count, received(240-selected*5, str(selected*5000)))
            self.assertEqual((dial.presses, game.keys[0]), (0, 'vine_claim'))

    def test_a_point_outside_the_preview_area_is_never_pressed(self):
        for point in (CLAIM_POINT, (799, 989), (1330, 880), (100, 600), None):
            with self.subTest(point=point), patch.object(vine_reward, 'share_minus', new=lambda *a: point):
                game = self.reduce(Dial(15, 15))
                self.assertEqual(game.keys, [])
                self.assert_nothing_spent(game)

    def test_control_lost_halfway_stops(self):
        dial = Dial(15, 15)
        with patch.object(vine_reward, 'share_minus', new=lambda *a: MINUS if dial.selected > 12 else None):
            game = self.reduce(dial)
        self.assertEqual(game.keys, ['vine_minus']*3)
        self.assert_nothing_spent(game)

    def test_allowance_removed_while_reducing_is_not_claimed(self):
        dial = Dial(15, 15)
        game = Settlement(self.journal, [*START, dial, received(190, '50000'), 'challenge'], **{**PAY, '领取次数': 10})
        dial.step = lambda n: game.config.update({'领取次数': 1 if n == 12 else game.config['领取次数']}) or n-1
        game.play()
        self.assertEqual(game.keys, START + ['vine_minus']*4)
        self.assertIn('领取次数已变更，停止本轮', game.result)
        self.assertFalse(self.journal.has_pending())


if __name__ == '__main__':
    unittest.main()
