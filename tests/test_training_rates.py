"""用模拟画面走一键日常的历练入口，按实际点选的倍率扣费。"""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.daily_flow import consumption_plan as cp, failure, reward_budget as rb
from src.daily_flow.actions import acquire_window_lease
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.journal import PendingOperationError
from tests import test_training_run as simulation

tr = simulation.tr
A, B = '实战锻炼', '资金筹集'


@unittest.skipIf(tr is None, '需要 NumPy')
class TrainingRatesTests(unittest.TestCase):
    def setUp(self):
        simulation.TrainingRunTest.setUp(self)
        from src.daily_flow.modules import daily_training
        self.daily = daily_training
        self.task._daily_simple_confirmed = True
        self.task.config['自动历练'] = True
        self.lease = self.enterContext(acquire_window_lease())
        self.gateway = SimpleNamespace(journal=self.journal, expired=lambda: False)
        self.native = SimpleNamespace(hwnd_window=SimpleNamespace(visible_monitors=[]),
                                      click_client=self.click, activity_keys=self.keys)
        self.task.executor = SimpleNamespace(interaction=SimpleNamespace(foreground_input=lambda: self.native))
        self.enterContext(patch.object(tr, 'open_session', self.session))
        self.enterContext(patch.object(tr.combat, 'run_combat', self.combat))
        self.enterContext(patch.object(daily_training, '_back_in_world', return_value=True))
        self.enterContext(patch.object(daily_training.training_return, 'back', return_value='world'))
        self.enterContext(patch.object(tr, 'monotonic', side_effect=lambda: self.now))
        self.now = 0
        self.task.sleep = lambda seconds: setattr(self, 'now', self.now + seconds)
        self.fault = None

    def session(self, *args, target, settings, **kwargs):
        self.target = target
        self.view = tr.Scene('list', (872, 458), self.balance)
        return SimpleNamespace(sample=self.sample, guard=settings, turn_probe=None, measure_turn=None)

    def sample(self, reward=False):
        view = self.view
        if self.fault == '角标消失' and view.page == 'result':
            self.view = tr.replace(view, double_badge=False)
        return view

    def combat(self, *args, **kwargs):
        if self.fault == '改成单倍':
            self.task.config[tr.RATE] = tr.SINGLE
        elif self.fault == '调低预算':
            self.task.config[cp.TRAIN_COUNT_PLAN_KEY] = cp.training_count_to_config(((A, 30),))
        elif self.fault == '提高预留':
            self.task.config[tr.RESERVE] = self.balance
        elif self.fault == '余额减少':
            self.balance -= 30
        self.view = tr.Scene('reward_prompt')
        return '模拟战斗结束'

    def keys(self, buttons, seconds, guard):
        guard()
        if self.view.page == 'open_prompt':
            self.view = tr.Scene('enter', (1675, 987), self.balance, 4)
            return
        self.assertEqual(self.view.page, 'reward_prompt')
        self.view = tr.Scene('single', (1132, 762), self.balance, alternate=(1314, 611))
        if self.fault == '价格不明':
            self.view = tr.Scene()

    def click(self, name, point, guard):
        guard()
        self.moves.append(name)
        if name == 'training_result' and self.fault == '退出时中断':
            raise RuntimeError('历练窗口或客户区变化')
        if name == 'training_confirm':
            self.assertTrue(self.journal.has_pending())
            fee = {'single': 30, 'double': 60}[self.view.page]
            self.claims.append((self.target, fee))
            self.balance -= fee
            self.view = tr.Scene('result', (708, 988), double_badge=fee == 60)
        else:
            self.view = {
                'training_list': tr.Scene('travel', (1624, 986)),
                'training_travel': tr.Scene('enter', (1675, 987), self.balance, 4),
                'training_enter': tr.Scene('battle'),
                'training_single': tr.Scene('double', (1132, 762), self.balance, alternate=(1314, 477)),
                'training_result': tr.Scene('open_prompt'),
            }[name]

    def start(self, balance, limit, reserve=0, shared_reserve=0):
        self.balance, self.claims = balance, []
        self.moves.clear()
        self.task.config.update({rb.ENABLED: limit is not None, rb.ENERGY_LIMIT: limit or 0,
                                 rb.ENERGY_RESERVE: shared_reserve, tr.RESERVE: reserve})
        self.task.shared_budget = rb.SharedBudget.start(self.task.config)

    def count(self, budget, rate=cp.RATE_AUTO, extra=()):
        entries = ((A, budget), *extra)
        self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_COUNT, tr.RATE: rate,
                                 cp.TRAIN_COUNT_PLAN_KEY: cp.training_count_to_config(entries)})
        return self.daily.DailyTrainingCount(rate, entries).run(self.task, self.lease, self.gateway)

    def all_energy(self, targets=(A,)):
        self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_ALL,
                                 cp.TRAIN_ALL_PLAN_KEY: cp.training_all_to_config(targets)})
        return self.daily.DailyTrainingAll(targets).run(self.task, self.lease, self.gateway)

    def check(self, result, claims, status=ModuleStatus.COMPLETED, previous=0):
        self.assertEqual(self.claims, claims, result.note)
        self.assertEqual(self.moves.count('training_enter'), len(claims))
        self.assertEqual((result.status, result.actions, result.verified_actions),
                         (status, len(claims), len(claims)), result.note)
        self.assertFalse(self.journal.has_pending())
        self.assertNotIn('单项授权不足', result.note)
        for target, fee in claims:
            self.assertIn(target, result.note)
            self.assertIn('已显示双倍奖励' if fee == 60 else '已按单倍提交', result.note)
        shared = self.task.shared_budget
        if shared:
            used = previous + sum(fee for _, fee in claims)
            self.assertEqual(shared.energy_used, used)
            booked = [fee for _, fee, _, after in shared.energy.snapshot()['entries'] if after == 'verified_charge']
            self.assertEqual(booked, ([previous] if previous else []) + [fee for _, fee in claims])
            self.assertFalse(shared.locked)
            summary = next(shared.summary())
            self.assertIn(f'已核验消耗 {used}，剩余额度 {shared.energy.limit-used}', summary)
            self.assertNotIn('单项授权不足', summary)

    def test_count_rates_and_limits(self):
        for rate in cp.RATE_OPTIONS:
            for budget in (30, 60, 90, 120):
                for limit in (budget, budget-30, budget+30, None):
                    with self.subTest(rate=rate, budget=budget, limit=limit):
                        self.start(180, limit)
                        result = self.count(budget, rate)
                        if rate == cp.DOUBLE and budget % 60:
                            self.check(result, [], ModuleStatus.NOT_AUTHORIZED)
                            self.assertIn('授权未确认', result.note)
                            continue
                        available = budget if limit is None else min(limit, budget)
                        if rate == cp.SINGLE:
                            fees = [30] * (available // 30)
                        else:
                            fees = [60] * (available // 60)
                            if rate == cp.RATE_AUTO and available % 60:
                                fees.append(30)
                        partial = fees and sum(fees) < budget
                        self.check(result, [(A, fee) for fee in fees],
                                   ModuleStatus.PARTIAL if partial else ModuleStatus.COMPLETED)
                        if not fees:
                            self.assertIn('共享额度剩余', result.note)
                        elif partial:
                            self.assertIn('已核验', result.note)

    def test_count_budget_is_per_target(self):
        self.start(180, 150)
        result = self.count(90, extra=((B, 60),))
        self.check(result, [(A, 60), (A, 30), (B, 60)])

    def test_count_auto_uses_last_affordable_single(self):
        self.start(90, None)
        result = self.count(120)
        self.check(result, [(A, 60), (A, 30)], ModuleStatus.PARTIAL)
        self.assertIn('消耗 90/120 精力', result.note)
        self.assertEqual(failure.known_cause(result.note).kind, failure.Kind.PARTIAL)

    def test_changed_plan_is_not_authorized(self):
        self.start(90, 90)
        self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_COUNT, tr.RATE: cp.RATE_AUTO,
                                 cp.TRAIN_COUNT_PLAN_KEY: cp.training_count_to_config(((A, 30),))})
        module = self.daily.DailyTrainingCount(cp.RATE_AUTO, ((A, 90),))
        self.check(module.run(self.task, self.lease, self.gateway), [], ModuleStatus.NOT_AUTHORIZED)
        self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_ALL, cp.TRAIN_ALL_PLAN_KEY: cp.training_all_to_config((B,))})
        module = self.daily.DailyTrainingAll((A,))
        self.check(module.run(self.task, self.lease, self.gateway), [], ModuleStatus.NOT_AUTHORIZED)

    def test_changed_authorization_in_battle_prevents_claim(self):
        for fault in ('改成单倍', '调低预算', '提高预留'):
            with self.subTest(fault=fault):
                self.start(90, 90)
                self.fault = fault
                result = self.count(90)
                self.assertEqual(result.status, ModuleStatus.FAILED)
                self.assertIn('历练倍率或授权变化', result.note)
                self.assertEqual((self.claims, self.task.shared_budget.energy_used), ([], 0))
                self.assertFalse(self.journal.has_pending())

    def test_count_reserve_and_effective_total(self):
        for reserve, shared_reserve in ((30, 0), (0, 30), (30, 15)):
            with self.subTest(reserve=reserve, shared_reserve=shared_reserve):
                self.start(120, 120, reserve, shared_reserve)
                self.check(self.count(120), [(A, 60), (A, 30)], ModuleStatus.PARTIAL)
                self.assertEqual(self.balance, 30)
                if reserve:
                    info = dict(call.args for call in self.task.info_set.call_args_list)
                    self.assertIn('2 场 · 预计最多消耗 90 精力', info[tr.EFFECTIVE])

    def test_reserve_stops_before_reopening_list(self):
        self.start(90, None, reserve=30)
        nav = self.daily.training_nav
        with patch.object(nav, 'prepare', wraps=nav.prepare) as prepare:
            result = self.count(90)
        self.check(result, [(A, 60)], ModuleStatus.PARTIAL)
        self.assertIn('低于预留 30', result.note)
        self.assertEqual(prepare.call_count, 1)

    def test_all_uses_available_energy_for_groups_and_stops_at_limit(self):
        for limit, balance, reserve, shared_reserve, fees in (
                (60, 60, 0, 0, [60]), (30, 60, 0, 0, [30]), (90, 120, 0, 0, [60, 30]),
                (120, 120, 30, 0, [60, 30]), (120, 120, 0, 30, [60, 30]),
                (None, 90, 60, 0, [30]), (None, 120, 0, 0, [60, 60])):
            with self.subTest(limit=limit, balance=balance, reserve=reserve, shared_reserve=shared_reserve):
                self.start(balance, limit, reserve, shared_reserve)
                self.check(self.all_energy(), [(A, fee) for fee in fees])
                self.assertEqual(self.task._daily_all_schedule, (A,) * len(fees))
        self.start(180, 90)
        self.check(self.all_energy((A, B)), [(A, 60), (B, 30)])

    def test_resume_keeps_verified_spending(self):
        self.start(120, 90)
        shared = self.task.shared_budget
        self.assertTrue(shared.energy.begin('前一项', 60, balance=180, authorized=60))
        self.assertTrue(shared.energy.confirm_charge('前一项', 60, verified=True))
        shared.energy = rb.ResourceBudget.resume(shared.energy.snapshot())
        self.check(self.all_energy(), [(A, 30)], previous=60)

    def test_interruption_after_verification_does_not_repeat_claim(self):
        self.start(90, 90)
        self.fault = '退出时中断'
        entries = ((A, 90),)
        self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_COUNT, tr.RATE: cp.RATE_AUTO,
                                 cp.TRAIN_COUNT_PLAN_KEY: cp.training_count_to_config(entries)})
        module = self.daily.DailyTrainingCount(cp.RATE_AUTO, entries)
        first = module.run(self.task, self.lease, self.gateway)
        self.assertIn('历练窗口或客户区变化', first.note)
        resumed = module.run(self.task, self.lease, self.gateway)
        self.assertIn('本轮已提交', resumed.note)
        self.assertEqual(first.verified_receipts, resumed.verified_receipts)
        self.assertEqual((resumed.verified_actions, self.task.shared_budget.energy_used), (1, 60))
        self.assertEqual(self.claims, [(A, 60)])
        self.assertFalse(self.journal.has_pending())

    def test_all_rechecks_balance_and_reserve_at_reward(self):
        self.fault = '余额减少'
        self.start(90, 60, reserve=30)
        self.check(self.all_energy(), [(A, 30)])
        self.assertEqual(self.balance, 30)
        for balance, reserve, reason in ((60, 30, '低于预留'), (30, 0, '不足单倍')):
            with self.subTest(balance=balance):
                self.start(balance, 60, reserve)
                result = self.all_energy()
                self.assertEqual(result.status, ModuleStatus.FAILED)
                self.assertIn(reason, result.note)
                self.assertEqual((self.claims, self.task.shared_budget.energy_used), ([], 0))
                self.assertFalse(self.journal.has_pending())

    def test_all_below_minimum_stops_before_entry(self):
        for limit, reserve, reason in ((29, 0, '共享额度剩余 29'), (60, 31, '低于预留 31')):
            with self.subTest(limit=limit):
                self.start(60, limit, reserve)
                result = self.all_energy()
                self.check(result, [])
                self.assertIn(reason, result.note)

    def test_lost_double_badge_keeps_both_locks_on_resume(self):
        self.start(60, 60)
        self.fault = '角标消失'
        result = self.all_energy()
        self.assertEqual((result.status, result.actions, result.verified_actions), (ModuleStatus.UNCERTAIN, 1, 0))
        self.assertIn('保留待核记录', result.note)
        shared = self.task.shared_budget
        shared.energy = rb.ResourceBudget.resume(shared.energy.snapshot())
        self.assertTrue(shared.locked)
        self.assertIn('剩余额度已锁定', next(shared.summary()))
        with self.assertRaises(PendingOperationError):
            self.all_energy()
        self.assertEqual((self.claims, shared.energy_used), ([(A, 60)], 0))

    def test_unread_price_never_submits(self):
        self.start(90, 90)
        self.fault = '价格不明'
        result = self.count(90)
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn('未确认历练下一步', result.note)
        self.assertEqual((self.claims, self.task.shared_budget.energy_used), ([], 0))
        self.assertFalse(self.journal.has_pending())

    def test_unknown_charge_is_not_a_rate(self):
        self.start(90, 90)
        with self.assertRaisesRegex(tr.TrainingSkip, '历练限次扣费计划无效'):
            tr.run_training(self.task, self.native, self.lease, self.journal, direct_only=True, charge_limits=(45,))
        self.assertEqual((self.moves, self.task.shared_budget.energy_used), ([], 0))

    def test_goal_keeps_standalone_double_and_own_budget(self):
        from tests.test_training_cost_display import _training_task
        self.start(120, 30)
        module, task = _training_task()
        task.config = {tr.ALLOW: True, module.training_goal.GOAL: True, tr.RATE: tr.DOUBLE, tr.BUDGET: 90, tr.RUNS: 2}
        task.shared_budget = self.task.shared_budget
        task._potions = []
        task.info_set, task.sleep = Mock(), self.task.sleep
        task.show_outcome, task.check_exit_policy = Mock(), Mock()
        with patch.object(module.training_goal, 'choose', return_value=B):
            self.assertTrue(task._run_goal(self.native, self.lease, self.journal))
        self.assertEqual((self.claims, task.shared_budget.energy_used), ([(B, 60)], 0))
        self.assertEqual(self.balance, 60)
        self.assertIn('已显示双倍奖励', task.show_outcome.call_args.args[1])
        self.assertIn('预算或剩余精力不足', task.show_outcome.call_args.args[1])

    def test_legacy_target_keeps_fixed_rate(self):
        self.start(120, 90)
        self.task.config.update({tr.TARGET: '日常筹备', '日常筹备': A, tr.RATE: tr.DOUBLE, tr.BUDGET: 120})
        result = self.daily.DailyTraining(A).run(self.task, self.lease, self.gateway)
        self.assertIn('共享额度剩余 30，不足 60', result.note)
        self.assertIn('已显示双倍奖励', result.note)
        self.assertEqual((self.claims, self.task.shared_budget.energy_used), ([(A, 60)], 60))
