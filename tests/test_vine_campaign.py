"""隔离的原生活动循环。只提供内存画面和模拟点击。"""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import numpy as np

from src.daily_flow.actions import acquire_window_lease
from src.daily_flow.activities import run_activity
from src.daily_flow.modules import vine


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.window = NS(hwnd=3)
        self.executor = NS(method=NS(hwnd_window=self.window), feature_set=Mock(), _last_frame_time=0)
        self.native = NS(hwnd_window=self.window, target=3, size=(1920,1080), point=None,
                         check=Mock(), click_client=Mock(side_effect=self.click))
        self.settings = {'领取次数':0, '当前关为末关':False, '通关后进入下一关':True,
                         '末关额外次数':0, '总超时（秒）':100, vine.RETRY_OPTION:1}
        self.task = NS(executor=self.executor, next_frame=self.capture, config=self.settings,
                       ocr=Mock(return_value=[NS(name='重新挑战')]), sleep=Mock(), info_set=Mock())
        self.done = dict(page='stuck', label='结束')
        self.start = dict(page='round', label='回合开始', click=(960,969))
        self.end = dict(page='result', won=False, again=(965,988))
        self.journal = NS(assert_clear=Mock(), begin=Mock(), has_pending=Mock(return_value=False))
        self.inputs = []
        self.players = []

    def capture(self):
        self.executor._last_frame_time += 1
        return np.zeros((1080,1920,3), np.uint8)

    def click(self, key, point, guard):
        guard()
        self.native.point = point
        guard()
        self.inputs.append((key, point))
        self.native.point = None

    def follow(self, stream):
        """逐次给出下一个状态。回合开始页点击前的复核读到的仍是同一页，不占用脚本里的状态（#241）。"""
        last = [None]

        def step(*args):
            if self.native.point is None or last[0] is not self.start:
                last[0] = next(stream, self.done)
            return last[0]
        return step

    def simulate(self, states):
        stream = iter(states)
        def player():
            p = vine.Player()
            p.step = Mock(side_effect=CampaignTests.follow(self, stream))
            self.players.append(p)
            return p
        with acquire_window_lease() as lease:
            return run_activity(self.task, self.native, lease, self.journal, 'vine', player, ())

    def test_exit_winning_role_does_not_open_default_other_role(self):
        first = dict(page='challenge', label='挑战阿芙', chapter=(2,3),
                     chapter_progress=(0,3), click=(1680,940))
        skip = dict(page='skip_reward', label='跳过行程奖励', click=(799,989))
        exit_win = dict(page='exit_win', label='退出结算，前往下一关', click=(799,989))
        wrong = dict(page='challenge', label='挑战红蔷薇', chapter=(1,8),
                     chapter_progress=(0,8), click=(1680,940))
        result = self.simulate([first]*3 + [skip]*3 + [exit_win]*3 + [wrong]*3)
        self.assertIn('角色已切换',result)
        self.assertEqual(self.inputs.count(('activity_challenge',(1680,940))),1)
        self.assertEqual(self.players[-1].chapter,(2,3))

    def test_consecutive_failure_limit_and_new_run(self):
        result = self.simulate([self.start]*2 + [self.end]*3 + [self.start]*2 + [self.end]*3)
        self.assertIn('重挑战', result)
        self.assertEqual([k for k, _ in self.inputs], ['activity_round','activity_result','activity_round'])
        self.assertEqual(len(self.players), 2)
        self.journal.begin.assert_not_called()

    def test_no_retry_on_unverified_page_or_at_start(self):
        for point in ((1213, 989), (965, 900), None):
            self.assertIsNone(vine.free_retry(dict(self.end, again=point), 0, 1))
        for limit in (False, True, 0, 5, -1, '1'):
            self.assertIsNone(vine.free_retry(self.end, 0, limit))
        self.simulate([self.end]*3)
        self.assertFalse(self.inputs)

    def test_reward_cannot_replace_retry_on_hover(self):
        changed = dict(self.end, again=(1213, 989))
        with self.assertRaises(RuntimeError):
            self.simulate([self.start]*2 + [self.end]*2 + [changed])
        self.assertEqual(self.inputs, [('activity_round', (960,969))])

    def test_recheck_selection_before_submit(self):
        hand = dict(page='hand', cards=tuple('aR aB kG qR tY 8Y 5G 3B'.split()),
                    hand_size=8, selected=(0, 1), choice=(0, 1), action='play', plays=3,
                    discards=1, scores=(123, 6000), label='出牌·成对', click=(1117,692))
        with self.assertRaises(RuntimeError):
            self.simulate([hand, hand, dict(hand, selected=(0, 3))])
        self.assertFalse(self.inputs)
        self.assertIsNone(self.players[0]._submitted)

    def test_confirmed_selection_uses_next_hover_frame_and_checks_for_change(self):
        hand = dict(page='hand', cards=tuple('aR aB kG qR tY 8Y 5G 3B'.split()),
                    hand_size=8, selected=(), choice=(0, 1), action='play', plays=3,
                    discards=1, scores=(123, 6000), label='选择第1张', click=(581,965))
        second = dict(hand, selected=(0,), label='选择第2张', click=(691,965))
        with patch.object(vine.Player, 'selection_confirmed', side_effect=lambda s: s == second):
            self.simulate([hand]*3 + [second]*2)
            self.assertEqual(self.inputs, [('activity_hand',(581,965)),('activity_hand',(691,965))])
            self.inputs.clear()
            with self.assertRaisesRegex(RuntimeError,'牌面或选中位置变化'):
                self.simulate([hand]*3 + [second, dict(second, scores=(124,6000))])
            self.assertEqual(self.inputs, [('activity_hand',(581,965))])

    def test_strategy_reaches_shop_only_when_enabled(self):
        shop = dict(page='shop', label='下一回合', click=(1209,968))
        with patch('src.daily_flow.modules.vine_shop.handle_shop', return_value={}) as handle:
            self.simulate([shop]*3)
            handle.assert_not_called()
            self.settings['使用秘密线索升级牌型'] = True
            self.simulate([shop]*5)
            handle.assert_called_once()
            self.assertIs(handle.call_args.kwargs['strategy'], self.players[-1].strategy)

    def test_old_shop_record_does_not_block_ending_shop_or_a_confirmed_new_game(self):
        shop = dict(page='shop', label='下一回合', click=(1209,968))
        stage = dict(page='stage', label='开始竞秘', click=(1668,990))
        hand = dict(page='hand', cards=('aR','aB','kG','qR','tY','8Y','5G','3B'), hand_size=8)
        active = [True]
        def archive(expected):
            self.assertEqual(expected, 'old-record')
            active[0] = False
            return True
        local = NS(has_pending=lambda:active[0],vine_shop_record_id=lambda:'old-record',archive_problem='',
                   archive_vine_shop_after_new_game=Mock(side_effect=archive))
        self.journal.vine_shop = lambda:local
        self.settings['使用秘密线索升级牌型'] = True
        with patch('src.daily_flow.modules.vine_shop.handle_shop', return_value={}) as handle:
            self.simulate([shop]*5)
            handle.assert_not_called()
            local.archive_vine_shop_after_new_game.assert_not_called()
            self.assertIn(('activity_shop',(1209,968)),self.inputs)
            self.simulate([stage]*3+[hand]*2+[shop]*4)
            local.archive_vine_shop_after_new_game.assert_called_once()
            handle.assert_called_once()

    def test_hover_rereads_only_incomplete_card_without_reclick_or_submit(self):
        hand = dict(page='hand', cards=tuple('jG 9G 7G 5R 4Y 4B 2R 2B'.split()),
                    hand_size=8, selected=(0,), choice=(0,4,5,6,7), action='play', plays=3,
                    discards=2, scores=(4225,8000), label='选择第5张', click=(1021,965))
        unread = dict(page='unknown',reason='手牌未读全')
        self.simulate([hand,hand,unread,dict(page='unknown',reason='出牌或弃牌剩余次数未读全'),
                       dict(page='unknown',reason='我方或对方分数未确认'),hand])
        self.assertEqual(self.inputs,[('activity_hand',(1021,965))])
        self.assertEqual(self.players[0].read_pass,0)
        self.inputs.clear()
        for changed in (dict(hand,selected=(0,2)), dict(hand,plays=2), dict(page='result'), unread):
            with self.assertRaisesRegex(RuntimeError,'未提交'):
                self.simulate([hand,hand,unread,unread,unread,changed,hand])
            self.assertFalse(self.inputs)
        submit = dict(hand,selected=hand['choice'],click=(1117,692),label='出牌·双发')
        with self.assertRaisesRegex(RuntimeError,'未提交'):
            self.simulate([submit,submit,unread,submit])
        self.assertFalse(self.inputs)

    def test_hover_never_rereads_a_conflicting_selection(self):
        hand = dict(page='hand', cards=tuple('jG 9G 7G 5R 4Y 4B 2R 2B'.split()),
                    hand_size=8,selected=(0,),choice=(0,4,5,6,7),action='play',plays=3,
                    discards=2,scores=(4225,8000),label='选择第5张',click=(1021,965))
        conflict = dict(page='unknown',reason='选牌后牌面、位置或次数不一致，未提交')
        with self.assertRaisesRegex(RuntimeError,'未提交'):
            self.simulate([hand,hand,dict(page='unknown',reason='出牌按钮未确认'),conflict,hand])
        self.assertEqual(self.players[0].step.call_count,4)
        self.assertEqual(self.players[0].read_pass,0)
        self.assertFalse(self.inputs)


    def test_campaign_clicks_next_role_once_then_enters_confirmed_successor(self):
        from src.daily_flow.modules.vine_roles import AUTO_ROLE_OPTION
        self.settings[AUTO_ROLE_OPTION]=True
        first=dict(page='challenge',label='挑战红蔷薇',chapter=(1,8),
                   chapter_progress=(7,8),click=(1680,940))
        skip=dict(page='skip_reward',label='跳过行程奖励',click=(799,989))
        end=dict(page='exit_win',label='退出结算，前往下一关',click=(799,989))
        done=dict(first,chapter_progress=(8,8))
        other=dict(first,label='挑战阿芙',chapter=(2,3),chapter_progress=(0,3))
        with patch('src.daily_flow.modules.vine_roles.next_role_arrow',return_value=(1848,533)):
            self.simulate([first]*3+[skip]*3+[end]*3+[done]*3+[other]*4)
        self.assertEqual([k for k,_ in self.inputs],[
           'activity_challenge','activity_skip_reward','activity_exit_win',
           'vine_next_role','activity_challenge'])
        self.assertEqual(self.players[-1].chapter,(2,3))

    def test_next_role_arrow_may_move_by_a_pixel_but_not_away_between_looks(self):
        from itertools import cycle
        from src.daily_flow.modules.vine_roles import AUTO_ROLE_OPTION
        self.settings[AUTO_ROLE_OPTION]=True
        first=dict(page='challenge',label='挑战红蔷薇',chapter=(1,8),
                   chapter_progress=(7,8),click=(1680,940))
        end=dict(page='exit_win',label='退出结算，前往下一关',click=(799,989))
        done=dict(first,chapter_progress=(8,8))
        other=dict(first,label='挑战阿芙',chapter=(2,3),chapter_progress=(0,3))
        game=[first]*3+[dict(page='skip_reward',label='跳过行程奖励',click=(799,989))]*3+[end]*3+[done]*3+[other]*4
        with patch('src.daily_flow.modules.vine_roles.next_role_arrow',side_effect=cycle(((1848,533),(1849,534)))):
            self.simulate(game)
        self.assertEqual([k for k,_ in self.inputs][-2:],['vine_next_role','activity_challenge'])
        self.inputs.clear()
        with (patch('src.daily_flow.modules.vine_roles.next_role_arrow',side_effect=cycle(((1848,533),(1848,533),(1858,533)))),
              self.assertRaisesRegex(RuntimeError,'右箭头')):
            self.simulate(game)
        self.assertNotIn('vine_next_role',[k for k,_ in self.inputs])

    def test_paid_win_continues_to_exit_only_after_receipt_below_cap(self):
        self.settings.update({'领取次数':2, vine.PAID_ADVANCE_OPTION:True})
        result=dict(page='result',won=True)
        exit_win=dict(page='exit_win',label='退出结算，前往下一关',click=(799,989))
        stage=dict(page='stage',label='开始竞秘',click=(1668,988))  # 从关卡页开始，才知道是哪位角色
        with patch('src.daily_flow.modules.vine_reward.claim_once',return_value=5) as claim:
            self.simulate([stage]*3+[self.start]*2+[result]*2+[exit_win]*3)
        self.assertEqual([k for k,_ in self.inputs],['activity_stage','activity_round','activity_exit_win'])
        self.assertEqual(claim.call_args.args[-1],10)

    def test_entry_gap_between_paid_claims_keeps_the_verified_total(self):
        # #138：入口页复核不能改写已核验的累计消耗。两笔各 5 点，中间一帧证据暂缺，仍报 10 点。
        self.settings.update({'领取次数':2, vine.PAID_ADVANCE_OPTION:True})
        result=dict(page='result',won=True)
        exit_win=dict(page='exit_win',label='退出结算，前往下一关',click=(799,989))
        gap=dict(page='unknown',unconfirmed='角色',where='stage',detail='关卡页角色规则未读出')
        pick=dict(page='challenge',label='挑战红蔷薇',chapter=(1,8),chapter_progress=(0,8),click=(1680,940))
        again=dict(pick,chapter_progress=(1,8))
        stage=dict(page='stage',label='开始竞秘',click=(1668,988))
        game=[stage]*3+[self.start]*3+[result]*2
        for gaps in (0,1,3):
            with self.subTest(gaps=gaps):
                self.inputs.clear()
                with patch('src.daily_flow.modules.vine_reward.claim_once',return_value=5) as claim, \
                        patch('src.daily_flow.modules.vine_progress.next_stage_ready',return_value=True):
                    text=self.simulate([pick]*3+game+[exit_win]*3+[gap]*gaps+[again]*3+game)
                self.assertEqual(claim.call_count,2)
                self.assertIn('已核验领取 2/2，消耗 10 点空闲行程',text)
                self.assertEqual(self.task.info_set.call_args_list[-1].args,('本轮已核验行程消耗',10))


class RewardReasonCampaignTests(unittest.TestCase):
    """#66：真实活动循环、FrameGate、claim_once 与待核记录；只替换 read_reward 的读数。"""
    click = CampaignTests.click
    simulate = CampaignTests.simulate

    def setUp(self):
        CampaignTests.setUp(self)
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from src.daily_flow.journal import ActionJournal
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.journal = ActionJournal(root/'pending.json', root/'estate.txt')
        self.settings['领取次数'] = 1
        self.frames = []

    def capture(self):
        frame = CampaignTests.capture(self)
        self.frames.append(frame)
        return frame

    def run_reads(self, won, samples):
        from src.daily_flow.modules import vine_reward
        reads = list(samples)
        seen = []

        def read(frame, task, hit, *, why=None, **_):
            # 每次读数都必须是活动刚取得的新帧，且不重复。
            self.assertIs(frame, self.frames[-1])
            self.assertFalse(any(frame is f for f in seen))
            seen.append(frame)
            sample = reads.pop(0) if reads else None
            if isinstance(sample, str):
                if why is not None:
                    why.append(sample)
                return None
            return sample
        result = dict(page='result', won=won)
        with patch.object(vine_reward, 'read_reward', side_effect=read):
            outcome = self.simulate([self.start]*2 + [result]*2)
        return outcome, seen

    def ready(self, won):
        from src.daily_flow.modules.vine_reward import Reward
        title = '竞秘成功' if won else '竞秘失败'
        point = (1330, 989) if won else (1306, 988)
        return Reward('ready', title, 240, point), Reward('paid', title, 235)

    def test_win_and_loss_recover_brief_missing_reading_and_claim_once(self):
        for won in (True, False):
            with self.subTest(won=won):
                self.inputs.clear()
                before, after = self.ready(won)
                outcome, seen = self.run_reads(won, ['price_missing', 'energy_missing', before, before,
                                                     before, before, after, after])
                self.assertIn('已核验领取 1/1', outcome)
                self.assertEqual([k for k, _ in self.inputs], ['activity_round', 'vine_claim'])
                self.assertEqual(len(seen), 8)
                self.assertFalse(self.journal.has_pending())

    def test_win_and_loss_show_specific_unsent_reason(self):
        from dataclasses import replace
        from src.daily_flow.modules import vine_reward
        self.enterContext(patch.object(vine_reward, 'monotonic', new=lambda: len(self.frames)))
        for won in (True, False):
            before, after = self.ready(won)
            for samples, code, extra in (
                    ([replace(before, energy=3)], 'energy', ''),
                    (['price'], 'price', ''),
                    ([after], 'claimed', ''),
                    (['round_win'], 'round_win', ''),
                    ([before, replace(before, energy=245)]*4, 'unstable', '已等待 5 秒'),
                    ([None], 'unknown', ''),
                    (['price_missing']*6, 'price_missing', '已等待 5 秒')):
                with self.subTest(won=won, code=code):
                    self.inputs.clear()
                    self.frames.clear()
                    outcome, _ = self.run_reads(won, samples)
                    self.assertIn('红藤领奖未提交', outcome)
                    self.assertIn(vine_reward.REASONS[code], outcome)
                    self.assertIn(extra, outcome)
                    self.assertIn('已核验领取 0/1', outcome)
                    self.assertNotIn('奖励或行程未确认', outcome)
                    self.assertEqual([k for k, _ in self.inputs], ['activity_round'])
                    self.assertFalse(self.journal.has_pending())

    def test_missing_receipt_keeps_record_and_does_not_report_zero_cost(self):
        for won in (True, False):
            with self.subTest(won=won):
                self.inputs.clear()
                before, _ = self.ready(won)
                with self.assertRaises(RuntimeError) as raised:
                    self.run_reads(won, [before]*4 + [None]*30)
                from src.daily_flow.modules.vine_reward import PENDING, RewardUncertain
                self.assertIsInstance(raised.exception, RewardUncertain)
                self.assertEqual(raised.exception.stage, PENDING)
                text = str(raised.exception)
                for part in ('结果不明', '已提交待核验', '提交后回执不明', '不重发',
                             '本笔行程消耗未确认', '已核验领取 0/1', '不含本笔'):
                    self.assertIn(part, text)
                self.assertNotIn('奖励或行程未确认', text)
                self.assertEqual([k for k, _ in self.inputs], ['activity_round', 'vine_claim'])
                self.assertTrue(self.journal.for_module('vine').has_pending())
                # 恢复后再次运行：待核记录阻止领奖，不重发。
                self.inputs.clear()
                with self.assertRaises(RuntimeError):
                    self.run_reads(won, [before]*4)
                self.assertNotIn('vine_claim', [k for k, _ in self.inputs])
                self.journal.for_module('vine').path.unlink()

    def test_free_route_with_zero_claims_never_reads_reward(self):
        from src.daily_flow.modules import vine_reward
        self.settings['领取次数'] = 0
        with patch.object(vine_reward, 'read_reward', side_effect=AssertionError('免费路线不应读领奖')), \
                patch.object(vine_reward, 'claim_once', side_effect=AssertionError('免费路线不应领奖')):
            lost = self.simulate([self.start]*2 + [self.end]*3 + [self.start]*2 + [self.end]*3)
            self.assertIn('未领奖', lost)
            self.assertIn('activity_result', [k for k, _ in self.inputs])
            self.inputs.clear()
            self.settings['通关后进入下一关'] = False
            won = self.simulate([self.start]*2 + [dict(page='result', won=True)]*3)
            self.assertEqual(won, '到达结算页，未领取。本轮核验消耗 0 点空闲行程')
        self.assertFalse(self.journal.has_pending())
        self.assertNotIn('vine_claim', [k for k, _ in self.inputs])


class SettlementCampaignTests(unittest.TestCase):
    """#148：真实 run_activity、FrameGate、vine.Player 和 result_action，从跳过领奖走到下一关或停止。

    画面、OCR 读数、时钟和点击为替身；左栏「下一关」判断沿用 Game 的替身。不证明游戏真的切关。"""

    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from src.daily_flow.journal import ActionJournal
        from tests.test_vine_skip import COST, PAID, SENTENCE, SHARE, Page, row
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.journal = ActionJournal(root/'pending.json', root/'estate.txt')
        self.preview = lambda: Page(SHARE, SENTENCE, COST, **PAID)
        self.items = lambda *words, **kw: Page(*(words or row('30', '15', gap=132)), **kw)
        self.cost = COST

    def play(self, script, *, on_hover=None, **config):
        """script 从角色页开始；Page 项为结算页，列表项为逐帧交替的结算页。on_hover(game) 在指针已落位、发送前取帧时调用。"""
        from src.daily_flow.modules import vine_skip
        from tests.test_vine_shop_newgame import Game
        from tests.test_vine_redeal import Scene
        from tests.test_vine_skip import Page

        class Settlement(Game):
            clicks = ()
            action = staticmethod(vine_skip.result_action)

            def read(self, frame, task, *box):
                page = self.frames[id(frame)][1].page
                return page.read(page.base, task, *box)

            def capture(self):
                if self.native.point is not None and on_hover:
                    on_hover(self)
                page = self.screen
                if isinstance(page, list):          # 逐帧交替的画面
                    page = page[self.reads % len(page)]
                if not isinstance(page, Page):
                    return super().capture()
                self.executor._last_frame_time += 1
                self.reads += 1
                scene = Scene(marks={'items': .9})
                # 每次取帧都是新数组；读数按 Page 的坐标给出。
                scene.page, scene.base = page, page.base.copy()
                self.frames = {**dict(list(self.frames.items())[-3:]), id(scene.base): (scene.base, scene)}
                return scene.base

            def click(self, key, point, guard):
                super().click(key, point, guard)
                self.clicks += ((key, point),)

            def text(self, frame, task, box):
                page = getattr(self.frames[id(frame)][1], 'page', None)
                return ''.join(page.read(page.base, task, *box)) if page else super().text(frame, task, box)

            def ocr(self, frame=None, **kwargs):
                for base, scene in self.frames.values():
                    if hasattr(scene, 'page') and np.may_share_memory(base, frame):
                        return scene.page.ocr(frame, **kwargs)
                return super().ocr(frame, **kwargs)

        game = Settlement(self.journal, script, **{'通关后进入下一关': True, vine.RETRY_OPTION: 0, **config})
        with patch.object(vine_skip, '_read', new=game.read):
            try:
                game.result = game.run()
            except RuntimeError as error:
                game.result = str(error)
        game.keys = [key.removeprefix('activity_') for key, _ in game.clicks]
        for key, point in game.clicks:
            if key in ('activity_skip_reward', 'activity_exit_win'):
                self.assertEqual(point, (799, 989))       # 只点左按钮
            self.assertNotEqual(key, 'activity_result')
        self.assertEqual(game.claims, [])                 # claim_once 是替身，领奖不会留下点击或待核记录
        return game

    ENTER = ['challenge', 'stage', 'round']

    def test_every_layout_leaves_through_the_left_button_and_starts_next_stage_once(self):
        from tests.test_vine_skip import LAYOUTS, Page
        for name, words in LAYOUTS.items():
            with self.subTest(name):
                game = self.play([*self.ENTER, self.preview(), Page(*words), 'challenge', 'stage'])
                self.assertEqual(game.keys, ['challenge', 'stage', 'round', 'skip_reward', 'exit_win',
                                             'challenge', 'stage'])
                self.assertIn('确认提示', game.result)       # 走完脚本后的结束画面

    def test_unclear_settlement_is_never_clicked(self):
        for name, page in {'费用残留': self.items(('30', 960, 600), self.cost),
                           '份数残留': self.items(('30', 860, 600), ('2/15', 1060, 600)),
                           '退出被遮': self.items(left=None), '右按钮被遮': self.items(right=None),
                           '失败': self.items(title='竞秘失败'), '弹窗': self.items(('是否确认', 960, 700)),
                           '左右互换': self.items(left='重新挑战', right='退出')}.items():
            with self.subTest(name):
                game = self.play([*self.ENTER, self.preview(), page, 'challenge'])
                self.assertEqual(game.keys, ['challenge', 'stage', 'round', 'skip_reward'])
                self.assertIn('未确认活动画面', game.result)

    def test_stop_and_status_say_why_the_settlement_was_not_left(self):
        for word, reason in ((self.cost, '付费'), (('2/15', 1100, 600), '份数')):
            with self.subTest(reason):
                game = self.play([*self.ENTER, self.preview(), self.items(('30', 800, 600), word), 'challenge'])
                self.assertIn('「跳过行程奖励」后未确认活动画面', game.result)
                self.assertIn(reason, game.result)
                notes = [v for k, v in game.infos if k == '牌局状态' and reason in v]
                self.assertEqual(len(notes), 1)          # 同一原因只提示一次
                self.assertIn(reason, self.status(game)[-1])         # 玩家最后看到的就是原因

    @staticmethod
    def status(game):
        return [v for k, v in game.infos if k == '牌局状态']

    def test_reason_clears_once_the_block_is_gone(self):
        blocked = self.items(('30', 800, 600), self.cost)
        for name, later, keys in (('可以退出', self.items(), ['exit_win', 'challenge', 'stage']),
                                  ('按钮读不到', self.items(left=None), [])):
            with self.subTest(name):
                game = self.play([*self.ENTER, self.preview(), [blocked]*6+[later]*400, 'challenge', 'stage'])
                self.assertEqual(game.keys, ['challenge', 'stage', 'round', 'skip_reward', *keys])
                status = self.status(game)
                at = [i for i, v in enumerate(status) if '付费' in v]
                self.assertEqual(len(at), 1)
                self.assertLess(at[0], len(status)-1, status)
                self.assertNotIn('付费', game.result)
                if not keys:            # 仍未确认画面时，恢复原来的等待提示
                    self.assertIn('等待牌局动画结束', status[-1])

    def test_reason_returns_if_the_same_block_comes_back(self):
        blocked, clear = self.items(('30', 800, 600), self.cost), self.items(left=None)
        game = self.play([*self.ENTER, self.preview(), [blocked]*6+[clear]*6+[blocked]*400, 'challenge'])
        self.assertEqual(sum('付费' in v for v in self.status(game)), 2)
        self.assertIn('付费', self.status(game)[-1])

    def test_pointer_left_on_the_button_does_not_stop_the_campaign(self):
        page = self.items(('30', 960, 600), ('A', 806, 1001, 24))
        game = self.play([*self.ENTER, self.preview(), page, 'challenge', 'stage'])
        self.assertEqual(game.keys[-3:], ['exit_win', 'challenge', 'stage'])

    def test_page_changing_under_the_pointer_is_not_clicked(self):
        for name, late in {'付费预览': self.preview(), '费用残留': self.items(('30', 960, 600), self.cost),
                           '遮挡': self.items(left=None), '离开': 'challenge'}.items():
            def hover(game):
                if game.at == 4:
                    game.script[4] = late
            with self.subTest(name):
                game = self.play([*self.ENTER, self.preview(), self.items(), 'challenge'], on_hover=hover)
                self.assertEqual(game.keys, ['challenge', 'stage', 'round', 'skip_reward'])
                self.assertIn('复核未通过', game.result)

    def test_animation_must_settle_for_two_new_frames(self):
        # 退出文字隔帧出现，始终没有连续两帧。
        game = self.play([*self.ENTER, self.preview(), [self.items(), self.items(left=None)], 'challenge'])
        self.assertGreater(game.reads, 10)
        self.assertIn('牌局停滞', game.result)     # #178 前一直等到任务总超时
        self.assertEqual(game.keys, ['challenge', 'stage', 'round', 'skip_reward'])

    def test_settlement_reappearing_after_exit_is_not_clicked_again(self):
        for name, again, reason in (('同一结算页', self.items(), '界面未变化'),
                                    ('付费预览', self.preview(), '未确认通关后的下一步')):
            with self.subTest(name):
                game = self.play([*self.ENTER, self.preview(), self.items(), again, 'challenge'])
                self.assertEqual(game.keys, ['challenge', 'stage', 'round', 'skip_reward', 'exit_win'])
                self.assertIn(reason, game.result)

    def test_settlement_reappearing_after_role_page_stops(self):
        game = self.play([*self.ENTER, self.preview(), self.items(), 'challenge', self.items(), 'stage'])
        self.assertEqual(game.keys, ['challenge', 'stage', 'round', 'skip_reward', 'exit_win', 'challenge'])
        self.assertIn('未确认通关后的下一步', game.result)

    def test_returned_page_must_be_the_same_role_and_a_new_stage(self):
        for name, back, reason in (('其他角色', 'challenge_afu', '角色已切换'),
                                   ('整条已通关', 'challenge_done', '已全部通关')):
            with self.subTest(name):
                game = self.play([*self.ENTER, self.preview(), self.items(), back, 'stage'])
                self.assertEqual(game.keys[-1], 'exit_win')
                self.assertIn(reason, game.result)

    def test_last_stage_or_advance_off_stops_without_exit_or_claim(self):
        for config in ({'当前关为末关': True}, {'通关后进入下一关': False}):
            with self.subTest(config):
                game = self.play([*self.ENTER, self.items(), 'challenge'], **config)
                self.assertEqual(game.keys, ['challenge', 'stage', 'round'])
                self.assertIn('未领取', game.result)
