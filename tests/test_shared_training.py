"""#374 用历练模拟画面、真实待核记录验证共享精力预算，不发送游戏输入。"""
import unittest
from unittest.mock import Mock, patch

from src.daily_flow import reward_budget
from tests import test_training_run as simulation

tr = simulation.tr


@unittest.skipIf(tr is None, '需要 NumPy')
class SharedTrainingTests(unittest.TestCase):
    setUp = simulation.TrainingRunTest.setUp
    play = simulation.TrainingRunTest.play

    def daily(self, shared, outcome=None, **kwargs):
        self.receipt = tr.TrainingReceipt()
        with patch.object(reward_budget, 'shared_resource', return_value=shared) as lookup:
            message = self.play(tr.Scene('list', (872, 458), 240), outcome,
                                policy=tr.RunPolicy.read(self.task, daily=True), receipt=self.receipt, **kwargs)
            lookup.assert_called_with(self.task, 'energy')
            return message

    def test_insufficient_limit_or_reserve_stops_before_travel(self):
        for limit, reserve in ((59, 0), (180, 181)):
            with self.subTest(limit=limit), self.assertRaises(tr.LimitReached):
                self.daily(reward_budget.ResourceBudget(limit, reserve))
        self.assertEqual(self.moves, [])
        self.assertFalse(self.journal.has_pending())

    def test_changed_shared_settings_after_travel_prevent_entry(self):
        self.task.config.update({reward_budget.ENABLED: True, reward_budget.ENERGY_LIMIT: 180})
        self.task.shared_budget = reward_budget.SharedBudget.start(self.task.config)

        def guard():
            if 'training_travel' in self.moves:
                self.task.config[reward_budget.ENERGY_LIMIT] = 0

        with self.assertRaises(RuntimeError):
            self.play(tr.Scene('list', (872, 458), 240), guard=guard,
                      policy=tr.RunPolicy.read(self.task, daily=True))
        self.assertIn('training_travel', self.moves)
        self.assertNotIn('training_enter', self.moves)
        self.assertFalse(self.journal.has_pending())

    def test_recheck_after_entry_before_creating_journal(self):
        shared = reward_budget.ResourceBudget(60, 0)

        def guard():
            if 'combat' in self.moves and not shared.pending:
                self.assertTrue(shared.begin('other', 60, balance=240, authorized=60))

        with self.assertRaises(RuntimeError):
            self.daily(shared, guard=guard)
        self.assertNotIn('training_confirm', self.moves)
        self.assertFalse(self.journal.has_pending())
        self.assertEqual(shared.pending, 'other')

    def test_verified_charges_stop_before_retry_even_with_retry_button(self):
        for limit, reserve in ((125, 0), (180, 115)):
            self.moves.clear()
            shared = reward_budget.ResourceBudget(limit, reserve)
            with self.subTest(limit=limit), patch.object(shared, 'begin', wraps=shared.begin) as begin:
                self.daily(shared, 'retry')
                self.assertEqual([call.kwargs for call in begin.call_args_list],
                                 [dict(balance=240, authorized=180), dict(balance=180, authorized=120)])
                self.assertTrue(self.receipt.limit_reached)
                self.assertEqual(self.moves.count('training_enter'), 2)
                self.assertEqual(self.moves.count('training_confirm'), 2)
                self.assertNotIn('training_retry', self.moves)
                self.assertEqual(shared.spent, 120)
                self.assertIsNone(shared.pending)
                self.assertFalse(self.journal.has_pending())

    def test_single_uses_fresh_balance_and_keeps_zero_budget_at_one_round(self):
        self.task.config.update({tr.RATE: tr.SINGLE, tr.BUDGET: 0})
        shared = reward_budget.ResourceBudget(180, 0)
        with patch.object(shared, 'begin', wraps=shared.begin) as begin:
            self.daily(shared, 'regen')
            self.assertEqual(begin.call_args.kwargs, dict(balance=241, authorized=30))
        self.assertEqual(shared.spent, 30)
        self.assertEqual(self.moves.count('training_enter'), 1)

    def test_count_plan_stops_at_shared_limit_for_both_rates(self):
        from src.daily_flow import consumption_plan as cp

        for rate, fee in ((tr.SINGLE, 30), (tr.DOUBLE, 60)):
            with self.subTest(rate=rate):
                self.moves.clear()
                self.task.config.update({
                    tr.training_options.AUTO: True, cp.TRAIN_MODE_KEY: cp.MODE_COUNT, cp.RATE_KEY: rate,
                    cp.TRAIN_COUNT_PLAN_KEY: cp.training_count_to_config(((tr.EXERCISE, 2*fee),)),
                    reward_budget.ENABLED: True, reward_budget.ENERGY_LIMIT: fee,
                })
                shared = self.task.shared_budget = reward_budget.SharedBudget.start(self.task.config)
                receipt = tr.TrainingReceipt()
                self.play(tr.Scene('list', (872, 458), 240), 'retry', receipt=receipt,
                          policy=tr.RunPolicy(fee, 2, 2*fee, 0, True), charge_limits=(fee, fee))
                self.assertEqual((shared.energy_used, shared.energy_remaining), (fee, 0))
                self.assertEqual((receipt.charged, receipt.verified, receipt.limit_reached), (fee, True, True))
                self.assertEqual(self.moves.count('training_enter'), 1)
                self.assertEqual(self.moves.count('training_confirm'), 1)
                self.assertNotIn('training_retry', self.moves)
                self.assertFalse(self.journal.has_pending())

    def test_rejected_binding_keeps_journal_without_click(self):
        shared = reward_budget.ResourceBudget(180, 0)
        with patch.object(shared, 'begin', return_value=False), self.assertRaises(RuntimeError):
            self.daily(shared)
        self.assertNotIn('training_confirm', self.moves)
        self.assertTrue(self.journal.has_pending())

    def test_interruption_keeps_both_locks_without_retry(self):
        shared = reward_budget.ResourceBudget(180, 0)
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            self.daily(shared, 'interrupt')
        self.assertTrue(shared.pending)
        self.assertTrue(self.journal.has_pending())
        self.assertEqual(shared.spent, 0)
        self.assertEqual(self.moves.count('training_confirm'), 1)

    def test_failed_charge_confirmation_leaves_journal_pending(self):
        shared = reward_budget.ResourceBudget(180, 0)
        with patch.object(shared, 'confirm_charge', return_value=False), self.assertRaises(RuntimeError):
            self.daily(shared)
        self.assertTrue(shared.pending)
        self.assertTrue(self.journal.has_pending())
        self.assertFalse(self.receipt.verified)
        self.assertEqual(self.moves.count('training_enter'), 1)

    def test_revoked_after_binding_never_presses_reward(self):
        self.task.config.update({reward_budget.ENABLED: True, reward_budget.ENERGY_LIMIT: 60})
        shared = self.task.shared_budget = reward_budget.SharedBudget.start(self.task.config)

        def guard():
            if shared.energy.pending:
                self.task.config[reward_budget.ENERGY_LIMIT] = 0

        with self.assertRaisesRegex(RuntimeError, '共享预算设置已变更'):
            self.play(tr.Scene('list', (872, 458), 240), guard=guard,
                      policy=tr.RunPolicy.read(self.task, daily=True))
        self.assertNotIn('training_confirm', self.moves)
        self.assertTrue(self.journal.has_pending())
        self.assertTrue(shared.locked)

    def test_weekly_pending_locks_energy_and_caps_training_refills(self):
        """周本领奖待核让下一轮历练把补药场数收为 0；待核清算后才按共享额度补药。"""
        from src.daily_flow.journal import ActionPlan
        self.task.config.update({reward_budget.ENABLED: True, reward_budget.ENERGY_LIMIT: 180,
                                 reward_budget.ENERGY_RESERVE: 0})
        self.task.shared_budget = reward_budget.SharedBudget.start(self.task.config)
        shared = self.task.shared_budget.energy
        token = self.journal.begin(ActionPlan('weekly_review', 'weekly_reward', '永恒与瞬息',
                                              'weekly_claim_confirm', '待核验测试', mutating=True))
        self.assertTrue(self.journal.has_pending())
        self.task.shared_budget.check_records(self.journal)
        self.assertTrue(shared.journal_locked)
        self.assertEqual(shared.available(balance=240, authorized=60), 0)
        self.assertIn('上笔消费待核验', shared.blocked(60, balance=240, authorized=60))

        from types import SimpleNamespace
        session = SimpleNamespace(sample=lambda: tr.Scene('list', (872, 458), 240),
                                  guard=lambda: None, turn_probe=None, measure_turn=None)
        with patch.object(tr, 'open_session', return_value=session), \
                patch.object(tr.training_options, 'selected', return_value=tr.EXERCISE), \
                patch.object(tr.RunPolicy, 'read', return_value=tr.RunPolicy(60, 1, 60)), \
                patch.object(tr, 'run_rounds', return_value='ok'), \
                patch.object(tr.energy_refill, 'before_training') as before:
            self.assertEqual(tr.run_training(self.task, Mock(), Mock(), self.journal,
                                              target=tr.EXERCISE, direct_only=True, potions=object()), 'ok')
            before.assert_not_called()

            # 待核确认清除后再检查账本：锁解除，可恢复按额度补药。
            self.journal.for_module('weekly_review').confirm(token, '人工核对完成')
            self.task.shared_budget.check_records(self.journal)
            self.assertFalse(shared.journal_locked)
            self.assertEqual(tr.run_training(self.task, Mock(), Mock(), self.journal,
                                              target=tr.EXERCISE, direct_only=True, potions=object()), 'ok')
            before.assert_called_once()
            self.assertEqual(before.call_args.args[5].runs, 1)


    def test_reserve_must_not_waste_or_increase_refills(self):
        from unittest.mock import Mock
        from types import SimpleNamespace
        refill = tr.energy_refill
        policy = tr.RunPolicy(60, 1, 60)
        for balance, reserve, expected in ((0, 60, 0), (60, 60, 0), (0, 0, 1)):
            task = SimpleNamespace(config={refill.LIMIT: 2}, sleep=Mock(), info_set=Mock())
            with self.subTest(balance=balance, reserve=reserve), patch.object(refill, 'refill') as use:
                refill.before_training(task, Mock(), Mock(), lambda: tr.Scene('list', (872, 458), balance),
                                       Mock(), policy, shared_reserve=reserve)
                self.assertEqual(use.call_count, expected)
                if expected:
                    self.assertEqual(use.call_args.args[-2], 1)
