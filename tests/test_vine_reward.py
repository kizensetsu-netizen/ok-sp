"""红藤整局奖励的授权、扣费和回执测试，无游戏输入。"""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules.vine_reward import Reward, claim_once, read_reward


class VineRewardTest(unittest.TestCase):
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
        reads = iter(samples)
        return claim_once(self.task, self.native, self.lease, self.journal,
                          lambda **_: next(reads, None), self.guard, budget)

    def test_exact_permission_limit_and_button(self):
        with patch.dict(self.task.config, {'自动领取红藤奖励': True, '本轮空闲行程上限': 5}, clear=True):
            self.assertEqual(self.attempt(), 0)
        for value in (0, 4, 6, 10, True, 5.):
            self.assertEqual(self.attempt(budget=value), 0)
        for wrong in (True, False, 0, 11, '2', -1):
            with patch.dict(self.task.config, {'领取次数': wrong}):
                self.assertEqual(self.attempt(), 0)
        self.guard.assert_not_called()
        for value in (None, self.after, replace(self.before, outcome='回合胜利'),
                      replace(self.before, point=(974, 988)), replace(self.before, energy=4)):
            self.assertEqual(self.attempt(value, value, value), 0)
            self.assertEqual(self.attempt(self.before, self.before, value), 0)
        self.native.click_client.assert_not_called()
        self.assertFalse(self.journal.has_pending())

    def test_single_click_and_same_outcome_debit(self):
        def click(name, point, guard):
            self.assertTrue(self.journal.has_pending())
            self.assertEqual((name, point), ('vine_claim',(1306,988)))
            guard()
        self.native.click_client.side_effect = click
        self.task.config['领取次数'] = 3
        for i, outcome in enumerate(('竞秘失败', '竞秘胜利', '竞秘成功')):
            before = replace(self.before, outcome=outcome, energy=240-i*5)
            after = replace(self.after, outcome=outcome, energy=235-i*5)
            cost = self.attempt(before, before, before, None, after, None, after, after, budget=15-i*5)
            self.assertEqual(cost, 5)
            self.assertEqual(self.attempt(after, budget=10-i*5), 0)
            self.native.click_client.assert_called_once()
            self.assertFalse(self.journal.has_pending())
            self.native.click_client.reset_mock()

    def test_mismatched_result_retains_journal_and_blocks_retry(self):
        with self.assertRaisesRegex(RuntimeError, '结果不明'):
            self.attempt(*([self.before]*3), replace(self.after, outcome='竞秘胜利'), self.after, self.after)
        self.assertTrue(self.journal.has_pending())
        with self.assertRaises(RuntimeError):
            self.attempt(*([self.before]*3))
        self.native.click_client.assert_called_once()

    def test_wrong_balance_is_not_a_receipt(self):
        with self.assertRaisesRegex(RuntimeError, '结果不明'):
            self.attempt(*([self.before]*3), replace(self.after, energy=240))
        self.assertTrue(self.journal.has_pending())
        self.native.click_client.assert_called_once()

    def test_preview_and_post_claim_ui(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('需要本地 OK 识别环境')
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[977:1005,1194:1242]=220
        anchors = {'vine_items', 'vine_failed', 'vine_reward_claim', 'vine_reward_preview',
                   'vine_cost', 'vine_exit', 'vine_again'}
        def hit(name, *args, **kwargs):
            return (1306,988) if name in anchors else None
        with patch('src.daily_flow.modules.vine_reward._energy', return_value=240) as energy, \
                patch('src.daily_flow.ocr.read_region_words') as read:
            def view(title='竞秘失败', fee='消耗:5', amount='5000'):
                read.side_effect = [(title,), *([()] if title == '竞秘胜利' else []), (fee,), ('领取奖励',), (amount,)]
                return read_reward(frame, self.task, hit)
            self.assertEqual(view(),self.before)
            self.assertIsNone(view(fee='消耗:15'))
            self.assertIsNone(view(amount='500'))
            self.assertIsNone(view(title='回合胜利'))
            self.assertIsNone(view(title='竞秘成功'))
            anchors.remove('vine_failed')
            self.assertEqual(view(title='竞秘胜利').outcome, '竞秘胜利')
            anchors.update(('vine_failed','vine_exit_free','vine_reward_coin'))
            self.assertIsNone(view())
            anchors.difference_update(('vine_cost','vine_exit','vine_reward_claim','vine_reward_preview','vine_again'))
            energy.return_value=235
            read.side_effect=[('竞秘失败',),('获得道具',),('5000',)]
            self.assertEqual(read_reward(frame,self.task,hit),self.after)
