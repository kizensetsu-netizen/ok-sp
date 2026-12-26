"""#142 一键日常历练不设场数：按实际余额、领取倍率、剩余预算和预留精力逐场续战。

用替身 execute 模拟每场的入场余额与结算回执，只验证续战决策；不连接游戏、不发输入。
"""
from types import SimpleNamespace
from unittest import TestCase, skipIf
from unittest.mock import Mock, patch

from src.daily_flow.actions import acquire_window_lease
from src.daily_flow import consumption_plan as cp
from src.daily_flow import reward_budget
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.journal import NoPendingJournal

try:
    from src.daily_flow.modules import daily_training, training_run as tr
    from tests import test_daily_training
except ModuleNotFoundError as error:
    if error.name != 'numpy':
        raise
    tr = None


class Game:
    """入场前读到的余额、每场扣费和回执。outcomes[i] 决定第 i 场的回执。"""

    def __init__(self, task, balance, outcomes=None, on_round=None):
        self.task, self.balance, self.outcomes = task, balance, outcomes or {}
        self.on_round = on_round or {}
        self.calls = []

    def execute(self, task, native, lease, journal, sample, guard, *, receipt, expected_energy=None,
                reserve=0, **kwargs):
        index = len(self.calls)
        self.calls.append(expected_energy)
        fee = tr.cost(task)
        if expected_energy is not None and expected_energy != self.balance:
            raise tr.TrainingSkip('精力读数和上场扣减不符')  # 真实 execute 同样不入场
        if self.balance < fee or (reserve and self.balance - fee < reserve):
            raise tr.TrainingSkip('入场前核实余额不足或低于预留')
        outcome = self.outcomes.get(index, 'ok')
        receipt.entered = True
        receipt.energy_before = None if outcome == 'unread' else self.balance
        if outcome == 'unclear':
            receipt.submitted = True
            raise RuntimeError('历练领取结果不明，不重试')
        receipt.submitted = True
        receipt.verified = outcome != 'unverified'
        receipt.exited = receipt.verified
        if receipt.verified:
            self.balance -= fee
        if index in self.on_round:
            self.on_round[index](self)
        return '已核验'


@skipIf(tr is None, '需要 NumPy')
class DailyBudgetRunTests(TestCase):
    def run_daily(self, balance, *, rate=None, budget=180, reserve=0, outcomes=None, on_round=None, runs=None):
        config = {tr.ALLOW: True, tr.RATE: rate or tr.SINGLE, tr.BUDGET: budget, tr.RESERVE: reserve}
        if runs is not None:
            config[tr.RUNS] = runs  # 旧版残留的场数键对一键日常不起作用
        task = SimpleNamespace(config=config, info_set=Mock())
        game = Game(task, balance, outcomes, on_round)
        receipt = tr.TrainingReceipt()
        with patch.object(tr, 'execute', side_effect=game.execute):
            try:
                policy = tr.RunPolicy.read(task, daily=True)
                message = tr.run_rounds(policy, task, Mock(), Mock(), NoPendingJournal(), Mock(), lambda: None,
                                        target=tr.EXERCISE, receipt=receipt, direct_only=True)
            except RuntimeError as error:
                message = error
        verified = sum(r.verified for r in receipt.rounds)
        return game, receipt, verified, message

    def test_authorised_daily_exceeds_three_rounds(self):
        for balance, budget, rate, expected in ((240, 180, tr.SINGLE, 6), (240, 480, tr.SINGLE, 8),
                                                (480, 480, tr.SINGLE, 16), (240, 240, tr.DOUBLE, 4)):
            with self.subTest(balance=balance, budget=budget, rate=rate):
                game, receipt, verified, _ = self.run_daily(balance, rate=rate, budget=budget, runs=3)
                self.assertEqual(verified, expected)
                self.assertGreater(verified, 3)
                self.assertEqual(len(game.calls), expected)
                # 第二场起都以上场核验后的余额为基线。
                self.assertEqual(game.calls[1:], [balance - i*tr.cost(SimpleNamespace(config={tr.RATE: rate}))
                                                  for i in range(1, expected)])

    def test_budget_stops_before_overspending(self):
        game, receipt, verified, message = self.run_daily(240, budget=100)
        self.assertEqual((verified, len(game.calls)), (3, 3))
        self.assertEqual(receipt.planned_runs, 3)
        game, receipt, verified, message = self.run_daily(240, budget=0)
        self.assertEqual((verified, len(game.calls)), (1, 1))  # 预算 0 只打一场，不是不限量

    def test_balance_stops_when_next_round_is_unaffordable(self):
        game, receipt, verified, message = self.run_daily(100)
        self.assertEqual((verified, len(game.calls)), (3, 3))
        self.assertIs(getattr(receipt, 'limit_reached', None), True)
        self.assertIn('不足以领取下一场', message)

    def test_reserve_stops_and_is_checked_against_verified_balance(self):
        game, receipt, verified, message = self.run_daily(240, budget=480, reserve=90)
        self.assertEqual(verified, 5)  # 240→90，下一场会低于预留
        self.assertIs(getattr(receipt, 'limit_reached', None), True)
        self.assertIn('低于预留 90', message)

    def test_multiplier_or_authorisation_change_stops_further_spending(self):
        for change in ({tr.RATE: tr.DOUBLE}, {tr.ALLOW: False}, {tr.RATE: '无效'}):
            with self.subTest(change=change):
                game, receipt, verified, message = self.run_daily(
                    240, on_round={0: lambda game, c=change: game.task.config.update(c)})
                self.assertEqual((verified, len(game.calls)), (1, 1))
                self.assertIs(getattr(receipt, 'limit_reached', None), False)
                self.assertIn('已变化', message)

    def test_abnormal_receipts_stop_without_another_round(self):
        for outcome in ('unverified', 'unread'):
            with self.subTest(outcome=outcome):
                game, receipt, verified, message = self.run_daily(240, outcomes={1: outcome})
                self.assertEqual(len(game.calls), 2)
                self.assertIs(getattr(receipt, 'limit_reached', None), False)
        game, receipt, verified, message = self.run_daily(240, outcomes={2: 'unclear'})
        self.assertIsInstance(message, RuntimeError)
        self.assertEqual((verified, len(game.calls)), (2, 3))

    def test_unexpected_balance_does_not_continue(self):
        # 上一场后实际余额与扣减不符（如另有消耗）：下一场不入场。
        game, receipt, verified, message = self.run_daily(240, on_round={0: lambda game: setattr(game, 'balance', 199)})
        self.assertEqual((verified, len(game.calls)), (1, 2))
        self.assertIn('不符', message)

    def test_verified_reserve_refusal_on_later_round_is_a_normal_limit(self):
        # 审查 N2：入场前核实余额后因预留拒绝，与预计值停止同样算正常到达上限；读数不符仍是异常。
        limit = getattr(tr, 'LimitReached', None)
        self.assertIsNotNone(limit, '缺少区分正常上限的拒绝类型')
        self.assertTrue(issubclass(limit, tr.TrainingSkip))
        for error, expected in ((limit('入场前核实余额 60，扣除本场 30 后低于预留 45，未进入'), True),
                                (tr.TrainingSkip('精力读数和上场扣减不符（应剩 210），不继续挑战'), False),
                                (tr.TrainingSkip('入场前未确认精力与授权，未进入'), False)):
            with self.subTest(error=str(error)):
                game = Game(None, 240)
                original = game.execute

                def execute(*args, error=error, **kwargs):
                    if len(game.calls) == 1:
                        game.calls.append(None)
                        raise error
                    return original(*args, **kwargs)
                task = SimpleNamespace(config={tr.ALLOW: True, tr.RATE: tr.SINGLE, tr.BUDGET: 180}, info_set=Mock())
                receipt = tr.TrainingReceipt()
                with patch.object(tr, 'execute', side_effect=execute):
                    message = tr.run_rounds(tr.RunPolicy.read(task, daily=True), task, Mock(), Mock(),
                                            NoPendingJournal(), Mock(), lambda: None, target=tr.EXERCISE,
                                            receipt=receipt, direct_only=True)
                self.assertEqual(len(game.calls), 2)
                self.assertIs(getattr(receipt, 'limit_reached', None), expected)
                self.assertIn('第 2 场未入场', message)

    def test_standalone_keeps_round_count(self):
        task = SimpleNamespace(config={tr.ALLOW: True, tr.RATE: tr.SINGLE, tr.RUNS: 3, tr.BUDGET: 180},
                               info_set=Mock())
        game = Game(task, 240)
        policy = tr.RunPolicy.read(task)
        with patch.object(tr, 'execute', side_effect=game.execute):
            tr.run_rounds(policy, task, Mock(), Mock(), NoPendingJournal(), Mock(), lambda: None,
                          target=tr.EXERCISE, receipt=tr.TrainingReceipt())
        self.assertEqual(len(game.calls), 3)


@skipIf(tr is None, '需要 NumPy')
class DailyModuleStatusTests(TestCase):
    """接到 DailyTraining：按上限正常停下记为完成；未授权不进入历练。"""

    def setUp(self):
        test_daily_training.DailyTrainingTests.setUp(self)
        self.task.config.update({tr.TARGET: '日常筹备', '日常筹备': tr.EXERCISE, tr.ALLOW: True,
                                 tr.RATE: tr.SINGLE, tr.BUDGET: 480})
        self.task._daily_simple_confirmed = True

    def play(self, balance, outcomes=None):
        game = Game(self.task, balance, outcomes)

        def train(task, native, lease, journal, *, target, receipt, direct_only, **kwargs):
            policy = tr.RunPolicy.read(task, daily=direct_only)
            with patch.object(tr, 'execute', side_effect=game.execute):
                return tr.run_rounds(policy, task, native, lease, journal, Mock(), lambda: None,
                                     target=target, receipt=receipt, direct_only=direct_only)

        with acquire_window_lease() as lease, patch.object(tr, 'run_training', side_effect=train), \
                patch.object(self.task, 'in_world', return_value=True):
            return game, daily_training.DailyTraining(tr.EXERCISE).run(self.task, lease, self.gateway)

    def test_balance_limited_run_of_more_than_three_is_completed(self):
        game, result = self.play(150)
        self.assertEqual(len(game.calls), 5)
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.COMPLETED, 5))

    def test_unverified_receipt_is_uncertain_not_completed(self):
        game, result = self.play(240, {1: 'unverified'})
        self.assertEqual(len(game.calls), 2)
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)

    def test_unauthorised_never_starts(self):
        self.task.config[tr.ALLOW] = False
        with patch.object(tr, 'run_training') as run, acquire_window_lease() as lease:
            result = daily_training.DailyTraining(tr.EXERCISE).run(self.task, lease, self.gateway)
        run.assert_not_called()
        self.assertEqual(result.status, ModuleStatus.NOT_AUTHORIZED)
        self.task.executor.interaction.foreground_input.assert_not_called()


class PlanGame:
    """新消耗计划的单场替身：按执行器给出的逐场固定扣费（charge_limit）扣精力并回填回执。"""

    def __init__(self, balance, outcomes=None):
        self.balance = balance
        self.outcomes = outcomes or {}
        self.calls = []
        self.fees = []

    def execute(self, task, native, lease, journal, sample, guard, *, receipt, expected_energy=None,
                reserve=0, charge_limit=None, **kwargs):
        index = len(self.calls)
        self.calls.append(expected_energy)
        fee = charge_limit
        assert fee in (30, 60), fee
        if expected_energy is not None and expected_energy != self.balance:
            raise tr.TrainingSkip('精力读数和上场扣减不符')  # 真实 execute 同样不入场
        if self.balance < fee:
            raise tr.TrainingSkip('入场前核实余额不足')
        outcome = self.outcomes.get(index, 'ok')
        receipt.entered = True
        receipt.energy_before = self.balance
        receipt.charged = fee
        if outcome == 'unclear':
            receipt.submitted = True
            raise RuntimeError('历练领取结果不明，不重试')
        receipt.submitted = True
        receipt.verified = outcome != 'unverified'
        receipt.exited = receipt.verified
        if receipt.verified:
            self.balance -= fee
            self.fees.append(fee)
        return '已核验'


@skipIf(tr is None, '需要 NumPy')
class DailyPlanExecutorTests(TestCase):
    """新消耗计划的两个执行器接入训练入口：清单换算成逐场固定扣费，正常上限和异常回执分别收口。"""

    def setUp(self):
        test_daily_training.DailyTrainingTests.setUp(self)
        self.task._daily_simple_confirmed = True
        # 合规约束：官方「允许消耗精力领奖」仍是所有历练路径（含新清单）的必需授权。
        self.task.config[tr.ALLOW] = True

    def test_count_refill_through_daily_entry(self):
        for rate, budget, balance, limit, shared, expected in (
                (cp.SINGLE, 90, 30, 1, 30, 0),
                (cp.SINGLE, 90, 30, 1, None, 1),
                (cp.SINGLE, 90, 30, 0, None, 0),
                (cp.DOUBLE, 180, 0, 3, None, 3),
                (cp.DOUBLE, 180, 0, 1, None, 1),
                (cp.RATE_AUTO, 90, 60, 3, 89, 0),
                (cp.RATE_AUTO, 90, 60, 3, 90, 1),
                (cp.RATE_AUTO, 90, 0, 3, None, 2)):
            entries = ((tr.EXERCISE, budget),)
            self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_COUNT, cp.RATE_KEY: rate,
                                     cp.TRAIN_COUNT_PLAN_KEY: cp.training_count_to_config(entries),
                                     tr.energy_refill.LIMIT: limit, reward_budget.ENABLED: shared is not None,
                                     reward_budget.ENERGY_LIMIT: shared or 0})
            self.task.shared_budget = reward_budget.SharedBudget.start(self.task.config)
            game = PlanGame(balance)
            session = SimpleNamespace(sample=lambda: tr.Scene('list', energy=game.balance),
                                      guard=lambda: None, turn_probe=None, measure_turn=None)

            def refill(*args):
                game.balance += args[-2] * tr.energy_refill.GAIN

            with self.subTest(rate=rate, limit=limit, shared=shared), acquire_window_lease() as lease, \
                    patch.object(tr, 'open_session', return_value=session), \
                    patch.object(daily_training.training_nav, 'prepare'), \
                    patch.object(tr.energy_refill, 'refill', side_effect=refill) as use, \
                    patch.object(tr, 'execute', side_effect=game.execute) as fight, \
                    patch.object(self.task, 'in_world', return_value=True):
                result = daily_training.DailyTrainingCount(rate, entries).run(self.task, lease, self.gateway)
                self.assertEqual([c.args[-2] for c in use.call_args_list], [expected] if expected else [])
                self.assertGreater(result.verified_actions, 0, result.note)
                if rate == cp.RATE_AUTO and shared == 90:
                    self.assertEqual(game.fees, [60, 30])
                    self.assertEqual(fight.call_args.kwargs['remaining_authorization'], 30)

    def test_target_all_and_unread_balance_at_training_entry(self):
        targets = (tr.EXERCISE,)
        self.task.config.update({tr.RATE: tr.SINGLE, tr.RUNS: 3, tr.BUDGET: 90, tr.energy_refill.LIMIT: 3,
                                 tr.TARGET: '日常筹备', '日常筹备': tr.EXERCISE,
                                 cp.TRAIN_COUNT_PLAN_KEY: cp.training_count_to_config(((tr.EXERCISE, 90),)),
                                 cp.TRAIN_ALL_PLAN_KEY: cp.training_all_to_config(targets)})
        for mode, balance, options, expected in (
                (cp.MODE_LEGACY, 30, dict(chosen=lambda: tr.EXERCISE), 1),
                (cp.MODE_LEGACY, 30, dict(direct_only=True), 1),
                (cp.MODE_ALL, 30, dict(direct_only=True, auto_rate=True, all_plan_targets=targets), 3),
                (cp.MODE_COUNT, None, dict(direct_only=True, charge_limits=(30, 30, 30)), 0)):
            self.task.config[cp.TRAIN_MODE_KEY] = mode
            session = SimpleNamespace(sample=lambda: tr.Scene('list', energy=balance),
                                      guard=lambda: None, turn_probe=None, measure_turn=None)
            with self.subTest(mode=mode, options=options), patch.object(tr, 'open_session', return_value=session), \
                    patch.object(tr.energy_refill, 'monotonic', side_effect=range(10)), \
                    patch.object(tr.energy_refill, 'refill') as use, patch.object(tr, 'run_rounds') as rounds:
                tr.run_training(self.task, self.native, Mock(), self.gateway.journal, potions=[], **options)
                rounds.assert_called_once()
                self.assertEqual([c.args[-2] for c in use.call_args_list], [expected] if expected else [])

    def play(self, game=None, *, entries=None, targets=None, balance=150, outcomes=None, rate=cp.SINGLE,
             skip_target=None, back_page=None, on_back=None):
        """skip_target：该副本模拟 prepare 后入场前抛 TrainingSkip；back_page：返回核实的现场页。"""
        from src.daily_flow.modules import training_return
        seen = []
        self.back_calls = []

        def train(task, native, lease, journal, *, prepare=None, target=tr.EXERCISE, receipt=None,
                  direct_only=False, auto_rate=False, planned_runs=None, all_plan_targets=None,
                  single_only=False, single_last=False, charge_limits=None, potions=None, **kwargs):
            seen.append({'target': target, 'charges': charge_limits, 'auto_rate': auto_rate,
                         'direct_only': direct_only, 'planned_runs': planned_runs,
                         'all_plan_targets': all_plan_targets, 'single_last': single_last,
                         'potions': potions})
            if target == skip_target:
                raise tr.TrainingSkip('当前实际精力不足以支付单场，未入场')
            if all_plan_targets is not None:
                # 与真实 run_training 一样：真正进入历练后按当时精力分配分组。
                allocations = cp.split_training_runs(tuple(all_plan_targets), game.balance)
                battles = tuple((name, (count + 1) // 2, bool(count % 2)) for name, count in allocations)
                task._daily_all_allocations = allocations
                task._daily_all_battles = battles
                task._daily_all_schedule = tuple(name for name, count, _odd in battles
                                                 for _ in range(count))
                planned_runs = next((count for _name, count, _odd in battles if count), 0)
                single_last = next((odd for name, count, odd in battles if name == target and count), False)
            if charge_limits is not None:
                policy = tr.RunPolicy(max(charge_limits), len(charge_limits), sum(charge_limits), 0, True)
                charges = tuple(charge_limits)
            else:
                # 全部消耗：偶数份→全双倍 60；奇数份→前面的双倍 60 加末场单倍 30。
                charges = (((60,) * (planned_runs - 1) + (30,)) if single_last else (60,) * planned_runs)
                policy = tr.RunPolicy(30, planned_runs, 30 * planned_runs, 0, True)
            if receipt is not None:
                receipt.planned_runs = policy.runs
            with patch.object(tr, 'execute', side_effect=game.execute):
                return tr.run_rounds(policy, task, native, lease, journal, Mock(), lambda: None,
                                     target=target, receipt=receipt, direct_only=direct_only,
                                     auto_rate=auto_rate, charge_limits=charges, single_only=single_only,
                                     single_last=single_last)

        def back(task, native, lease, gateway, target, **kwargs):
            self.back_calls.append(dict(target=target, **kwargs))
            settings = kwargs.get('settings')
            if on_back is not None:
                on_back(task.config)
            if settings is not None:
                settings()  # 新计划守卫必须能接受新配置（即使官方联动下拉框仍是未选择）
            return back_page

        with patch.object(tr, 'run_training', side_effect=train), \
                patch.object(training_return, 'back', side_effect=back), \
                patch.object(self.task, 'in_world', return_value=True), \
                acquire_window_lease() as lease:
            if entries is not None:
                self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_COUNT, cp.RATE_KEY: rate,
                                         cp.TRAIN_COUNT_PLAN_KEY: cp.training_count_to_config(entries)})
                module = daily_training.DailyTrainingCount(rate, entries)
            else:
                self.task.config.update({cp.TRAIN_MODE_KEY: cp.MODE_ALL,
                                         cp.TRAIN_ALL_PLAN_KEY: cp.training_all_to_config(targets)})
                module = daily_training.DailyTrainingAll(targets)
            result = module.run(self.task, lease, self.gateway)
        return module, game, seen, result

    def test_count_executor_uses_plan_charges_per_entry_and_shares_potions(self):
        entries = (('凶手的执意', 90), ('资金筹集', 30))
        module, game, seen, result = self.play(PlanGame(150), entries=entries)
        self.assertEqual([item['target'] for item in seen], ['凶手的执意', '资金筹集'])
        self.assertEqual([item['charges'] for item in seen], [(30, 30, 30), (30,)])
        self.assertTrue(all(item['direct_only'] and not item['auto_rate'] for item in seen))
        self.assertIs(seen[0]['potions'], seen[1]['potions'])
        self.assertEqual(game.fees, [30, 30, 30, 30])
        self.assertEqual(game.balance, 30)
        self.assertEqual((result.status, result.verified_actions, result.actions),
                         (ModuleStatus.COMPLETED, 4, 4))
        self.assertEqual(result.submitted_receipts, result.verified_receipts)
        self.assertEqual(len(result.verified_receipts), 4)
        self.assertTrue(result.returned_home)

    def test_count_executor_stops_at_unaffordable_round_and_skips_remaining_entries(self):
        entries = (('凶手的执意', 120), ('资金筹集', 30))
        module, game, seen, result = self.play(PlanGame(100), entries=entries)
        self.assertEqual(len(seen), 1)  # 第一个副本余额不足后，后续清单不再入场
        self.assertEqual(game.fees, [30, 30, 30])
        self.assertEqual(game.balance, 10)
        self.assertEqual((result.status, result.verified_actions, result.actions),
                         (ModuleStatus.PARTIAL, 3, 3))
        self.assertEqual(len(module.receipts), 1)
        self.assertTrue(module.receipts[0].limit_reached)
        self.assertIn('计划 4 场，已核验 3 场', result.note)
        self.assertTrue(result.returned_home)

    def test_count_executor_stops_on_unverified_receipt_as_uncertain(self):
        entries = (('凶手的执意', 90),)
        module, game, seen, result = self.play(PlanGame(150, {1: 'unverified'}), entries=entries)
        self.assertEqual(game.fees, [30])
        self.assertEqual(game.balance, 120)
        self.assertEqual((result.status, result.verified_actions, result.actions),
                         (ModuleStatus.UNCERTAIN, 1, 2))
        self.assertFalse(result.returned_home)

    def test_all_executor_distributes_actual_energy_across_groups(self):
        targets = ('资金筹集', '凶手的执意')
        module, game, seen, result = self.play(PlanGame(170), targets=targets)
        self.assertEqual(seen[0]['all_plan_targets'], targets)
        self.assertIs(seen[0]['potions'], module.potions)
        self.assertIsNone(seen[1]['potions'])
        self.assertEqual((seen[0]['target'], seen[0]['auto_rate'], seen[0]['direct_only']),
                         ('资金筹集', True, True))
        # 170 精力 = 5 份单倍等效次数 → A 3 份（双倍+单倍）、B 2 份（双倍）；组间不重新分配。
        self.assertEqual(seen[1]['all_plan_targets'], None)
        self.assertEqual((seen[1]['target'], seen[1]['planned_runs'], seen[1]['single_last']),
                         ('凶手的执意', 1, False))
        self.assertEqual(game.fees, [60, 30, 60])
        self.assertEqual(game.balance, 20)
        self.assertEqual((result.status, result.verified_actions, result.actions),
                         (ModuleStatus.COMPLETED, 3, 3))
        self.assertEqual(len(result.verified_receipts), 3)
        self.assertTrue(result.returned_home)

    def test_all_executor_uses_double_then_single_for_odd_units(self):
        targets = ('资金筹集',)
        module, game, seen, result = self.play(PlanGame(100), targets=targets)
        self.assertEqual(seen[0]['all_plan_targets'], targets)
        # 100 精力 = 3 份单倍等效次数 → 1 次双倍 60 + 1 次单倍 30，余 10 不足 30 正常结束。
        self.assertEqual(game.fees, [60, 30])
        self.assertEqual(game.balance, 10)
        self.assertEqual((result.status, result.verified_actions, result.actions),
                         (ModuleStatus.COMPLETED, 2, 2))
        self.assertEqual(len(module.receipts), 1)
        self.assertEqual(len(module.receipts[0].rounds), 2)
        self.assertTrue(result.returned_home)


@skipIf(tr is None, '需要 NumPy')
class DailyPlanSkipReturnTests(TestCase):
    """后续副本/分组未入场（TrainingSkip）时，不得沿用上一场的 home=True，必须核实返回现场。"""

    setUp = DailyPlanExecutorTests.setUp
    play = DailyPlanExecutorTests.play

    def test_count_later_entry_skip_verifies_world_return(self):
        entries = (('凶手的执意', 60), ('资金筹集', 30))
        module, game, seen, result = self.play(PlanGame(90), entries=entries,
                                                 skip_target='资金筹集', back_page='world')
        self.assertEqual([item['target'] for item in seen], ['凶手的执意', '资金筹集'])
        self.assertEqual(game.fees, [30, 30])
        self.assertEqual(len(self.back_calls), 1)
        call = self.back_calls[0]
        self.assertEqual(call['target'], '资金筹集')
        self.assertIn('settings', call)
        self.assertIsNotNone(call['settings'])
        # 官方「历练目标 → 分类/副本」联动下拉框仍是未选择：新计划不能因为它而拒绝核对现场。
        self.assertIsNone(tr.training_options.selected(self.task.config, daily=True))
        self.assertEqual((result.status, result.verified_actions, result.actions),
                         (ModuleStatus.PARTIAL, 2, 2))
        self.assertTrue(result.returned_home)
        self.assertFalse(result.returned_menu)
        self.assertIn('未入场', result.note)

    def test_count_later_entry_skip_without_confirmed_return_is_not_home(self):
        entries = (('凶手的执意', 60), ('资金筹集', 30))
        module, game, seen, result = self.play(PlanGame(90), entries=entries,
                                                 skip_target='资金筹集', back_page=None)
        self.assertEqual(len(self.back_calls), 1)
        self.assertEqual(result.status, ModuleStatus.NOT_RETURNED)
        self.assertFalse(result.returned_home)
        self.assertFalse(result.returned_menu)
        self.assertIn('未确认返回', result.note)
        self.assertEqual(result.verified_actions, 2)  # 已核验的第一副本仍然计入

    def test_all_later_group_skip_verifies_world_return(self):
        targets = ('资金筹集', '凶手的执意')
        module, game, seen, result = self.play(PlanGame(170), targets=targets,
                                                 skip_target='凶手的执意', back_page='world')
        self.assertEqual([item['target'] for item in seen], ['资金筹集', '凶手的执意'])
        self.assertEqual(game.fees, [60, 30])
        self.assertEqual(len(self.back_calls), 1)
        self.assertEqual(self.back_calls[0]['target'], '凶手的执意')
        self.assertIsNotNone(self.back_calls[0]['settings'])
        self.assertEqual((result.status, result.verified_actions, result.actions),
                         (ModuleStatus.PARTIAL, 2, 2))
        self.assertTrue(result.returned_home)
        self.assertIn('未入场', result.note)

    def test_all_later_group_skip_without_confirmed_return_is_not_home(self):
        targets = ('资金筹集', '凶手的执意')
        module, game, seen, result = self.play(PlanGame(170), targets=targets,
                                                 skip_target='凶手的执意', back_page=None)
        self.assertEqual(result.status, ModuleStatus.NOT_RETURNED)
        self.assertFalse(result.returned_home)
        self.assertIn('未确认返回', result.note)

    def test_all_first_group_skip_goes_through_verified_return(self):
        targets = ('资金筹集', '凶手的执意')
        module, game, seen, result = self.play(PlanGame(170), targets=targets,
                                                 skip_target='资金筹集', back_page='world')
        self.assertEqual([item['target'] for item in seen], ['资金筹集'])
        self.assertEqual(len(self.back_calls), 1)
        self.assertEqual(result.status, ModuleStatus.COMPLETED)
        self.assertTrue(result.returned_home)
        self.assertIn('未执行', result.note)

    def test_all_first_group_skip_unconfirmed_return_is_not_returned(self):
        targets = ('资金筹集', '凶手的执意')
        module, game, seen, result = self.play(PlanGame(170), targets=targets,
                                                 skip_target='资金筹集', back_page=None)
        self.assertEqual(result.status, ModuleStatus.NOT_RETURNED)
        self.assertFalse(result.returned_home)
        self.assertIn('未确认返回', result.note)

    def test_count_guard_rejects_changed_entries_during_return_check(self):
        entries = (('凶手的执意', 60), ('资金筹集', 30))
        changed = cp.training_count_to_config((('凶手的执意', 90), ('资金筹集', 30)))
        module, game, seen, result = self.play(
            PlanGame(90), entries=entries, skip_target='资金筹集', back_page='world',
            on_back=lambda config: config.update({cp.TRAIN_COUNT_PLAN_KEY: changed}))
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn('历练次数消耗清单已变化', result.note)
        self.assertFalse(result.returned_home)

    def test_all_guard_rejects_revoked_authorization_during_return_check(self):
        targets = ('资金筹集', '凶手的执意')
        module, game, seen, result = self.play(
            PlanGame(170), targets=targets, skip_target='凶手的执意', back_page='world',
            on_back=lambda config: config.update({tr.ALLOW: False}))
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn('历练消耗计划或授权已变化', result.note)
        self.assertFalse(result.returned_home)
