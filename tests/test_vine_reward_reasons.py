"""红藤整局领奖的具体停止原因、提交前有限复读和三种结果（#66）。仅合成读数，无游戏输入。"""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import vine_reward
from src.daily_flow.modules.vine_reward import Reward, claim_once, read_reward


class Reads:
    """按序给出读数。字符串代表 read_reward 在 why 中写入的原因并返回 None。"""

    def __init__(self, *samples):
        self.samples = list(samples)
        self.calls = 0
        self.why_given = []

    def __call__(self, why=None, **kwargs):
        self.calls += 1
        self.why_given.append(why is not None)
        sample = self.samples.pop(0) if self.samples else None
        if isinstance(sample, str):
            if why is not None:
                why.append(sample)
            return None
        return sample


class ClaimReasonTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.journal = ActionJournal(root/'pending.json', root/'estate.txt')
        self.task = SimpleNamespace(config={'领取次数': 1}, sleep=Mock())
        self.native, self.guard = Mock(), Mock()
        self.lease = SimpleNamespace(assert_valid=Mock())
        self.before = Reward('ready', '竞秘失败', 240, (1306, 988))
        self.after = Reward('paid', '竞秘失败', 235)

    def attempt(self, *samples, budget=5):
        self.reads = Reads(*samples)
        return claim_once(self.task, self.native, self.lease, self.journal,
                          self.reads, self.guard, budget)

    def assert_unsent(self, result, code):
        self.assertEqual(result, 0)
        self.assertEqual(result.stage, vine_reward.NOT_SUBMITTED)
        self.assertEqual(result.reason, code)
        self.assertIn(vine_reward.REASONS[code], result.text)
        self.assertIn('未提交', result.text)
        self.native.click_client.assert_not_called()
        self.assertFalse(self.journal.has_pending())

    def test_not_authorised_reads_nothing(self):
        for budget in (0, 4, 6, 10, True, 5.):
            self.assert_unsent(self.attempt(self.before, budget=budget), 'unauthorised')
        for count in (0, True, 11, '2'):
            with patch.dict(self.task.config, {'领取次数': count}):
                self.assert_unsent(self.attempt(self.before), 'unauthorised')
        self.guard.assert_not_called()

    def test_each_pre_submit_branch_has_its_reason(self):
        cases = [
            (('round_win',), 'round_win'),
            ((replace(self.before, outcome='回合胜利'),), 'round_win'),
            (('energy',), 'energy'),
            ((replace(self.before, energy=4),), 'energy'),
            (('price',), 'price'),
            ((self.after,), 'claimed'),
            ((None,), 'unknown'),
            (('unknown',), 'unknown'),
            ((replace(self.before, point=(974, 988)),), 'unknown'),
            ((replace(self.before, energy=301),), 'unknown'),
            ((Reward('ready', '竞秘失败', 240, None),), 'unknown'),
        ]
        for samples, code in cases:
            with self.subTest(code=code, samples=samples):
                self.assert_unsent(self.attempt(*samples), code)

    def test_disabled_between_reads_is_not_authorised(self):
        def flip():
            self.task.config['领取次数'] = 0
        self.task.sleep.side_effect = lambda *_: flip()
        self.assert_unsent(self.attempt(self.before, self.before, self.before), 'unauthorised')

    def test_brief_missing_price_or_energy_rereads_fresh_frames_then_submits_once(self):
        clicks = []

        def click(name, point, guard):
            self.assertTrue(self.journal.has_pending())
            clicks.append((name, point))
            self.native.point = point
            guard()
        self.native.point = None
        self.native.click_client.side_effect = click
        result = self.attempt('price_missing', 'energy_missing', self.before, self.before,
                              self.before, self.before, self.after, self.after)
        self.assertEqual(result, 5)
        self.assertEqual(result.stage, vine_reward.VERIFIED)
        self.assertEqual(clicks, [('vine_claim', (1306, 988))])
        self.assertFalse(self.journal.has_pending())
        # 每次复读都是一次新的 read 调用；不重用旧读数。
        self.assertEqual(self.reads.calls, 8)
        self.assertTrue(all(self.reads.why_given[:5]))

    def test_missing_reading_during_stability_check_restarts_from_fresh_frames(self):
        self.native.point = None
        self.native.click_client.side_effect = lambda n, p, g: g()
        result = self.attempt(self.before, 'price_missing', self.before, self.before, self.before,
                              self.after, self.after)
        self.assertEqual(result, 5)
        self.native.click_client.assert_called_once()

    def test_three_fresh_matching_views_after_fade_or_recovery(self):
        self.task.config['领取次数'] = 2
        ready = Reward('ready', '竞秘成功', 48, (1330, 989), 2, 16)
        paid = Reward('paid', '竞秘成功', 38, shares=2)
        fewer = replace(ready, shares=1)
        for prefix in ([fewer], [fewer, 'energy_missing'], [ready, ready, 'unstable'],
                       [replace(ready, energy=47)], ['page_missing']*5):
            with self.subTest(prefix=prefix):
                def click(name, point, guard):
                    self.assertTrue(self.journal.has_pending())
                    self.assertEqual(self.reads.calls, len(prefix)+3)
                    self.assertEqual(name, 'vine_claim')
                    guard()
                self.native.click_client.side_effect = click
                result = self.attempt(*prefix, ready, ready, ready, paid, paid, budget=10)
                self.assertEqual(result, 10)
                self.native.click_client.assert_called_once()
                self.native.click_client.reset_mock()
                self.assertFalse(self.journal.has_pending())

    def test_one_deadline_for_all_unsteady_or_missing_views(self):
        for cycle, code in (([self.before, replace(self.before, energy=241)], 'unstable'),
                            (['unstable'], 'unstable'), (['price_missing'], 'price_missing'),
                            (['energy_missing'], 'energy_missing')):
            with self.subTest(code=code):
                # 每张画面耗时 0.4 秒，另计任务主动等待的时间。
                self.task.sleep.reset_mock()
                def clock():
                    return self.reads.calls*.4 + sum(c.args[0] for c in self.task.sleep.call_args_list)
                with patch.object(vine_reward, 'monotonic', new=clock):
                    result = self.attempt(*(cycle*30))
                self.assert_unsent(result, code)
                self.assertIn('5 秒', result.text)
                self.assertGreaterEqual(clock(), 5)
                self.assertLess(clock(), 5.53)

    def test_permission_lost_while_waiting(self):
        self.task.sleep.side_effect = lambda _: self.task.config.update({'领取次数': 0})
        self.assert_unsent(self.attempt('unstable', self.before, self.before, self.before), 'unauthorised')
        self.assertEqual(self.reads.calls, 1)

    def test_definite_reasons_are_not_reread(self):
        for code in ('price', 'energy', 'round_win', 'page', 'unknown', 'notice'):
            with self.subTest(code=code):
                for prefix in ([], [self.before], [self.before, self.before]):
                    self.assert_unsent(self.attempt(*prefix, code, code, code), code)
                    self.assertEqual(self.reads.calls, len(prefix)+1)

    def test_missing_receipt_keeps_record_never_resends_and_never_claims_zero(self):
        self.native.point = None
        self.native.click_client.side_effect = lambda n, p, g: g()
        with self.assertRaises(vine_reward.RewardUncertain) as raised:
            self.attempt(self.before, self.before, self.before, *[None]*30)
        error = raised.exception
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(error.stage, vine_reward.PENDING)
        self.assertEqual(error.reason, 'receipt')
        text = str(error)
        for part in ('结果不明', '已提交待核验', vine_reward.REASONS['receipt'], '不重发', '消耗未确认'):
            self.assertIn(part, text)
        self.assertNotIn('消耗 0', text)
        self.assertTrue(self.journal.has_pending())
        self.assertIn('提交后回执不明', self.journal._read()['uncertain'])
        # 同一会话或恢复后再次调用：待核记录阻止，不再点击。
        with self.assertRaises(RuntimeError):
            self.attempt(self.before, self.before, self.before)
        self.native.click_client.assert_called_once()
        self.assertTrue(self.journal.has_pending())

    def test_pre_click_change_after_record_is_pending_not_unsent(self):
        def click(name, point, guard):
            self.native.point = point
            guard()
        self.native.click_client.side_effect = click
        with self.assertRaises(vine_reward.RewardUncertain) as raised:
            self.attempt(self.before, self.before, self.before, replace(self.before, energy=235))
        self.assertEqual(raised.exception.stage, vine_reward.PENDING)
        self.assertTrue(self.journal.has_pending())

    def test_mismatched_receipt_is_pending_with_reason(self):
        self.native.point = None
        with self.assertRaises(vine_reward.RewardUncertain) as raised:
            self.attempt(self.before, self.before, self.before, replace(self.after, energy=240))
        self.assertIn('结果不明', str(raised.exception))
        self.assertTrue(self.journal.has_pending())

    def test_claim_survives_copy_and_pickle(self):
        import copy
        import pickle
        for value in (vine_reward._unsent('price'), vine_reward._unsent('energy_missing', '，备注'),
                      vine_reward.Claim(5, vine_reward.VERIFIED, None, '已核验：完成')):
            for clone in (copy.copy(value), copy.deepcopy(value), pickle.loads(pickle.dumps(value))):
                self.assertIs(type(clone), vine_reward.Claim)
                self.assertEqual((int(clone), clone.stage, clone.reason, clone.text),
                                 (int(value), value.stage, value.reason, value.text))

    def test_reason_result_does_not_leak_into_next_call(self):
        self.native.point = None
        self.native.click_client.side_effect = lambda n, p, g: g()
        self.task.config['领取次数'] = 2
        first = self.attempt('price', budget=10)
        self.assertEqual(first.reason, 'price')
        second = self.attempt(self.before, self.before, self.before, self.after, self.after, budget=10)
        self.assertEqual((second, second.stage, second.reason), (5, vine_reward.VERIFIED, None))


class ReadReasonTest(unittest.TestCase):
    """read_reward 给出原因；不传 why 时读取顺序和返回值与原来一致。"""

    def setUp(self):
        try:
            import cv2  # noqa: F401
            import numpy as np
        except ImportError:
            self.skipTest('需要本地 OK 识别环境')
        self.frame = np.zeros((1080, 1920, 3), np.uint8)
        self.frame[977:1005, 1194:1242] = 220
        self.task = SimpleNamespace()
        self.task.ocr = lambda **kwargs: ()      # 整页复读由各用例替换
        self.anchors = {'vine_items', 'vine_failed', 'vine_reward_claim', 'vine_reward_preview',
                        'vine_cost', 'vine_exit', 'vine_again'}

    def hit(self, name, *args, **kwargs):
        return (1306, 988) if name in self.anchors else None

    def view(self, words, energy=240):
        why = []
        texts = dict(words)

        def read(_frame, _task, *box):
            return texts.get(box, ())
        with patch.object(vine_reward, '_energy', return_value=energy), \
                patch('src.daily_flow.ocr.read_region_words', side_effect=read):
            value = read_reward(self.frame, self.task, self.hit, why=why)
        return value, why

    TITLE = (880, 175, 1048, 225)
    FEE = (1235, 906, 1380, 953)
    CLAIM = (1210, 957, 1402, 1020)
    AMOUNT = (908, 716, 1012, 770)

    def legacy(self, title='竞秘失败', fee='消耗:5', claim='领取奖励', amount='5000'):
        return {self.TITLE: (title,) if title else (), self.FEE: (fee,) if fee else (),
                self.CLAIM: (claim,) if claim else (), self.AMOUNT: (amount,) if amount else ()}

    def test_ready_view_has_no_reason(self):
        value, why = self.view(self.legacy())
        self.assertEqual(value, Reward('ready', '竞秘失败', 240, (1306, 988)))
        self.assertEqual(why, [])

    def test_notice_over_the_preview_stops_the_read(self):
        self.anchors.add('vine_notice')
        self.assertEqual(self.view(self.legacy()), (None, ['notice']))

    def test_loss_view_reasons(self):
        for words, energy, code in (
                (self.legacy(fee=''), 240, 'price_missing'),
                (self.legacy(fee='消耗:15'), 240, 'price'),
                (self.legacy(amount='500'), 240, 'price'),
                (self.legacy(amount=''), 240, 'price_missing'),
                (self.legacy(claim=''), 240, 'unstable'),
                (self.legacy(), 4, 'energy'),
                (self.legacy(), None, 'energy_missing'),
                (self.legacy(title=''), 240, 'unstable'),
                (self.legacy(title='竞秘胜利'), 240, 'unstable')):
            with self.subTest(code=code, energy=energy):
                value, why = self.view(words, energy)
                self.assertIsNone(value)
                self.assertEqual(why[-1:], [code])

    def test_round_win_is_not_whole_game_settlement(self):
        self.anchors = {'vine_win_banner', 'vine_win_clue'}
        value, why = self.view({})
        self.assertIsNone(value)
        self.assertEqual(why, ['round_win'])
        self.anchors = set()
        self.assertEqual(self.view({})[1], ['unknown'])

    def test_round_win_probe_errors_are_only_unknown(self):
        def hit(name, *a, **k):
            if name in ('vine_win_banner', 'vine_win_clue'):
                raise RuntimeError('视觉目标存在多个匹配')
            return None
        why = []
        self.assertIsNone(read_reward(self.frame, self.task, hit, why=why))
        self.assertEqual(why, ['unknown'])

    def test_claimed_view_and_conflicting_coin(self):
        self.anchors = {'vine_items', 'vine_failed', 'vine_reward_coin', 'vine_exit_free'}
        words = {self.TITLE: ('竞秘失败',), (883, 371, 1040, 456): ('获得道具',),
                 (894, 578, 1032, 633): ('5000',)}
        value, why = self.view(words, 235)
        self.assertEqual(value, Reward('paid', '竞秘失败', 235))
        self.assertEqual(why, [])
        self.anchors |= {'vine_reward_claim', 'vine_cost'}
        value, why = self.view(words, 235)
        self.assertIsNone(value)
        self.assertEqual(why[-1:], ['unstable'])

    def test_win_two_button_preview_reasons(self):
        self.anchors = {'vine_items'}
        slot = (899, 574, 1026, 628)
        fee = (1140, 907, 1295, 957)
        from src.daily_flow.modules import vine_skip
        for quantity, action, price, code in (
                # 多份预览（#230）：份数与标价相符但页面其他证据不成立、标价不符、标价暂缺，都不领取。
                ('2/3', None, '消耗:10', 'unstable'),
                ('2/3', None, '消耗:15', 'price'),
                ('2/3', None, '', 'price_missing'),
                ('1/3', None, '消耗:15', 'price'),
                ('1/3', None, '', 'price_missing'),
                ('', None, '', 'price_missing'),
                ('1/3', None, '消耗:5', 'unstable')):
            with self.subTest(quantity=quantity, price=price), \
                    patch.object(vine_skip, 'result_action', return_value=action):
                value, why = self.view({self.TITLE: ('竞秘成功',), slot: (quantity,) if quantity else (),
                                        fee: (price,) if price else ()})
                self.assertIsNone(value)
                self.assertEqual(why[-1:], [code])
        with patch.object(vine_skip, 'result_action', return_value='skip'), \
                patch.object(vine_skip, 'page_preview', return_value=vine_skip.parse_preview('1/3', '消耗:5')):
            value, why = self.view({self.TITLE: ('竞秘成功',), slot: ('1/3',), fee: ('消耗:5',)})
        self.assertEqual(value, Reward('ready', '竞秘成功', 240, (1330, 989), total=3))
        self.assertEqual(why, [])
        with patch.object(vine_skip, 'result_action', return_value='skip'), \
                patch.object(vine_skip, 'page_preview', return_value=vine_skip.parse_preview('1/3', '消耗:5')):
            value, why = self.view({self.TITLE: ('竞秘成功',), slot: ('1/3',)}, energy=3)
        self.assertIsNone(value)
        self.assertEqual(why[-1:], ['energy'])

    def test_without_why_ocr_calls_match_original_order(self):
        calls = []
        texts = self.legacy(fee='消耗:15')

        def read(_frame, _task, *box):
            calls.append(box)
            return texts.get(box, ())
        with patch.object(vine_reward, '_energy', return_value=240), \
                patch('src.daily_flow.ocr.read_region_words', side_effect=read), \
                patch('src.daily_flow.modules.vine_skip.result_action', return_value=None):
            self.assertIsNone(read_reward(self.frame, self.task, self.hit))
        # 原实现：标题、标价，随后因失败页不进入两按钮分支。
        self.assertEqual(calls, [self.TITLE, self.FEE])


if __name__ == '__main__':
    unittest.main()
