"""一键日常断点续跑进度存储、恢复预览与离线决策测试（#376）。"""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from src.daily_flow.contracts import ActionPlan, EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.daily_resume import (
    BudgetSnapshot,
    CheckpointError,
    CheckpointStore,
    DailyCheckpoint,
    compute_config_digest,
    decide_resume,
    from_daily_report,
    preview_resume,
)
from src.daily_flow.journal import ActionJournal
from src.daily_flow.report import DailyReport

ORDER = ('estate', 'mail', 'training', 'roam', 'extra_coffee', 'extra_bounty')


def _make_interrupted_report() -> DailyReport:
    rep = DailyReport.create()
    rep.modules.extend([
        ModuleResult('estate', ModuleStatus.COMPLETED, '城市地产', EvidenceLevel.LIVE_PARTIAL,
                     actions=1, verified_actions=1, returned_home=True, note='普通收益已清零'),
        ModuleResult('mail', ModuleStatus.COMPLETED, '邮件', EvidenceLevel.LIVE_PARTIAL,
                     actions=1, verified_actions=1, returned_home=True, note='已领取'),
        ModuleResult('training', ModuleStatus.PARTIAL, '自动历练', EvidenceLevel.LIVE_PARTIAL,
                     actions=1, verified_actions=1, returned_home=True, note='已完成 1/2 轮后手动停止'),
    ])
    rep.finish('partial')
    return rep


class DailyCheckpointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.store = CheckpointStore(self.tmp / 'daily-resume.json')
        self.digest = compute_config_digest(ORDER, {'preset': 'workday', 'idle_budget': 40})

    def test_between_task_exit_save_preview_resume_order_and_budget_carryover(self):
        """任务间退出 + 预算已用一部分：跳过已完成项，部分完成仅继续剩余次数，保留原顺序和剩余预算。"""
        budget = BudgetSnapshot(
            confirmed=True,
            energy_used=40,
            energy_remaining=60,
            idle_trip_used=20,
            idle_trip_remaining=20,
            locked=False,
            source='shared_budget_374',
        )
        cp = from_daily_report(
            _make_interrupted_report(),
            ORDER,
            cycle_key='2026-12-26',
            account_digest='acct_hash_a1',
            config_digest=self.digest,
            budget=budget,
            partial_remaining={'training': 1},
            stop_reason='manual_takeover',
        )
        saved = self.store.save(cp)
        raw = json.loads(saved.read_text(encoding='utf-8'))
        self.assertNotIn('account', raw)
        self.assertNotIn('uid', raw)
        self.assertNotIn('screenshot', raw)
        self.assertTrue(raw['requires_explicit_start'])

        loaded = self.store.load()
        self.assertEqual(loaded, cp)

        preview = preview_resume(
            loaded,
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=self.digest,
            current_order=ORDER,
            live_pending_records=(),
        )
        self.assertTrue(preview.can_resume)
        self.assertTrue(preview.requires_user_action)
        self.assertEqual(tuple(i.module_id for i in preview.done), ('estate', 'mail'))
        self.assertEqual(tuple(i.module_id for i in preview.partial), ('training',))
        self.assertEqual(tuple(i.module_id for i in preview.not_started), ('roam', 'extra_coffee', 'extra_bounty'))

        plan = decide_resume(
            loaded,
            mode='resume',
            current_budget=budget,  # 用当前已核实的账本对照磁盘快照
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=self.digest,
            current_order=ORDER,
            live_pending_records=(),
        )
        self.assertTrue(plan.allowed)
        self.assertEqual(plan.runnable_module_ids, ('training', 'roam', 'extra_coffee', 'extra_bounty'))
        by_id = {s.module_id: s for s in plan.steps}
        self.assertEqual(by_id['estate'].action, 'skip_done')
        self.assertEqual(by_id['mail'].action, 'skip_done')
        self.assertEqual((by_id['training'].action, by_id['training'].remaining_units), ('run_remaining', 1))
        self.assertEqual((by_id['extra_coffee'].action, by_id['extra_coffee'].budget_remaining), ('run', 20))

    def test_partial_without_confirmed_remaining_never_replays_whole_module(self):
        """部分完成但剩余次数未核清时，不得无条件整项重放。"""
        cp = from_daily_report(
            _make_interrupted_report(),
            ORDER,
            cycle_key='2026-12-26',
            account_digest='acct_hash_a1',
            config_digest=self.digest,
            budget=BudgetSnapshot(confirmed=True, energy_remaining=60, idle_trip_remaining=20, source='shared_budget_374'),
            partial_remaining={},  # training 未核清剩余次数
        )
        plan = decide_resume(
            cp,
            mode='resume',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=self.digest,
            current_order=ORDER,
            live_pending_records=(),
        )
        by_id = {s.module_id: s for s in plan.steps}
        self.assertEqual(by_id['training'].action, 'recheck_partial')
        self.assertNotIn('training', plan.runnable_module_ids)

    def test_crash_after_claim_before_verify_keeps_resume_lock_until_actual_restart(self):
        """点击领取后、核验前崩溃：保留实时待核验锁，续跑仍锁定，预览新一轮不会写盘。"""
        journal = ActionJournal(self.tmp / 'daily-pending.json', self.tmp / 'estate-pending.txt')
        training_journal = journal.for_module('training')
        training_journal.begin(ActionPlan('training', 'training_reward', 'single', 'training_confirm', '领奖到账', mutating=True))

        cp = from_daily_report(
            _make_interrupted_report(),
            ORDER,
            cycle_key='2026-12-26',
            account_digest='acct_hash_a1',
            config_digest=self.digest,
            budget=BudgetSnapshot(confirmed=True, energy_remaining=60, idle_trip_remaining=20, source='shared_budget_374'),
            partial_remaining={'training': 1},
        )

        # 续跑：training 被实时待核验锁拦截，且锁文件完好保留
        resume_plan = decide_resume(
            cp,
            mode='resume',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=self.digest,
            current_order=ORDER,
            journal=journal,
        )
        self.assertIn('training', resume_plan.blocked_pending_modules)
        self.assertNotIn('training', resume_plan.runnable_module_ids)
        self.assertTrue(training_journal.has_pending())  # 绝不清锁或自动归档

        # 新一轮允许开跑，预览不动原件
        new_plan = decide_resume(
            cp,
            mode='new_round',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=self.digest,
            current_order=ORDER,
            journal=journal,
            current_budget=BudgetSnapshot.disabled(),
        )
        self.assertNotIn('training', new_plan.blocked_pending_modules)
        self.assertIn('training', new_plan.runnable_module_ids + new_plan.blocked_budget_modules)
        self.assertTrue(training_journal.has_pending())

    def test_unconfirmed_budget_blocks_spending_while_allowing_free_tasks(self):
        """未确认剩余额度或预算锁定时，消费项阻断，免费项照常可继续。"""
        cp = from_daily_report(
            _make_interrupted_report(),
            ORDER,
            cycle_key='2026-12-26',
            account_digest='acct_hash_a1',
            config_digest=self.digest,
            budget=BudgetSnapshot(confirmed=False, energy_used=40, energy_remaining=None, source='unconnected'),
            partial_remaining={'training': 1},
        )
        plan = decide_resume(
            cp,
            mode='resume',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=self.digest,
            current_order=ORDER,
            live_pending_records=(),
        )
        self.assertEqual(set(plan.blocked_budget_modules), {'training', 'extra_coffee'})
        self.assertEqual(plan.runnable_module_ids, ('roam', 'extra_bounty'))

    def test_cross_day_account_change_config_change_duplicate_click_and_corrupt_file_block_resume(self):
        cp = from_daily_report(
            _make_interrupted_report(),
            ORDER,
            cycle_key='2026-12-26',
            account_digest='acct_hash_a1',
            config_digest=self.digest,
        )

        cases = (
            ('跨日刷新', dict(current_cycle_key='2026-12-27', current_account_digest='acct_hash_a1', current_config_digest=self.digest), 'cycle_changed'),
            ('周期未确认', dict(current_cycle_key='', current_account_digest='acct_hash_a1', current_config_digest=self.digest), 'cycle_changed'),
            ('切换账号', dict(current_cycle_key='2026-12-26', current_account_digest='acct_hash_b2', current_config_digest=self.digest), 'account_changed'),
            ('方案或配置变化', dict(current_cycle_key='2026-12-26', current_account_digest='acct_hash_a1', current_config_digest='different_digest'), 'config_changed'),
            ('重复点击继续', dict(current_cycle_key='2026-12-26', current_account_digest='acct_hash_a1', current_config_digest=self.digest, in_progress=True), 'already_running'),
        )
        for label, kwargs, expected_code in cases:
            with self.subTest(label=label):
                plan = decide_resume(cp, mode='resume', current_order=ORDER, live_pending_records=(), **kwargs)
                self.assertFalse(plan.allowed)
                self.assertEqual(plan.reason_code, expected_code)
                self.assertTrue(plan.message)

        # 断点文件损坏或含敏感字段均拒绝沿用
        (self.tmp / 'daily-resume.json').write_text('{bad json', encoding='utf-8')
        with self.assertRaises(CheckpointError) as ctx:
            self.store.load()
        self.assertEqual(ctx.exception.code, 'corrupt')
        bad_plan = decide_resume(
            None,
            mode='resume',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=self.digest,
            current_order=ORDER,
            live_pending_records=(),
            load_error=ctx.exception,
        )
        self.assertFalse(bad_plan.allowed)
        self.assertEqual(bad_plan.reason_code, 'corrupt')

        # 拒绝写入账号明文或截图字段
        bad_dict = cp.to_dict()
        bad_dict['uid'] = '100200300'
        with self.assertRaises(CheckpointError) as ctx2:
            DailyCheckpoint.from_dict(bad_dict)
        self.assertEqual(ctx2.exception.code, 'unsafe')

    def test_review_408_missing_pending_source_and_three_budget_states_with_street_and_weekly(self):
        """#408 审查复现：
        1. 缺失 journal/live_pending_records 不得视为已核实零笔待核验（resume 与 new_round 均阻断）；
        2. 区分明确关闭共享预算、已启用但额度未知、已核实有余额，且 new_round 与 resume 共用检查；
        3. 覆盖狼人（extra_street）与周本（weekly）的实际消费范围。
        """
        full_order = ('estate', 'training', 'weekly', 'extra_coffee', 'extra_vine', 'extra_idle', 'extra_street', 'extra_bounty')
        digest = compute_config_digest(full_order, {'preset': 'full'})
        cp = from_daily_report(
            _make_interrupted_report(),
            full_order,
            cycle_key='2026-12-26',
            account_digest='acct_hash_a1',
            config_digest=digest,
            budget=BudgetSnapshot(enabled=True, confirmed=False, energy_remaining=None, idle_trip_remaining=None),
            partial_remaining={'training': 1},
        )

        # 1. 不提供 journal 或 live_pending_records：preview 与两种 decide_resume 均不得按无锁放行
        pv_missing = preview_resume(
            cp,
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=digest,
            current_order=full_order,
        )
        self.assertFalse(pv_missing.can_resume)
        self.assertEqual(pv_missing.reason_code, 'pending_unverified')

        for mode in ('resume', 'new_round'):
            plan_no_src = decide_resume(
                cp,
                mode=mode,
                current_cycle_key='2026-12-26',
                current_account_digest='acct_hash_a1',
                current_config_digest=digest,
                current_order=full_order,
                current_budget=BudgetSnapshot.disabled(),
            )
            self.assertFalse(plan_no_src.allowed, mode)
            self.assertEqual(plan_no_src.reason_code, 'pending_unverified', mode)

        # 2. new_round 传入 current_budget=None（或 enabled=True 且 confirmed=False）：全部 6 个消费项（含狼人、周本）均被阻断
        all_spending = {'training', 'weekly', 'extra_coffee', 'extra_vine', 'extra_idle', 'extra_street'}
        for bad_budget in (None, BudgetSnapshot(enabled=True, confirmed=False, source='shared_budget_374')):
            new_unknown = decide_resume(
                cp,
                mode='new_round',
                current_cycle_key='2026-12-26',
                current_account_digest='acct_hash_a1',
                current_config_digest=digest,
                current_order=full_order,
                live_pending_records=(),
                current_budget=bad_budget,
            )
            self.assertTrue(new_unknown.allowed)
            self.assertEqual(set(new_unknown.blocked_budget_modules), all_spending)
            self.assertEqual(new_unknown.runnable_module_ids, ('estate', 'extra_bounty'))

        # 3. 明确关闭共享预算（BudgetSnapshot.disabled()）：沿用各任务独立授权，new_round 与 resume 均不因共享预算拦下
        new_disabled = decide_resume(
            cp,
            mode='new_round',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=digest,
            current_order=full_order,
            live_pending_records=(),
            current_budget=BudgetSnapshot.disabled(),
        )
        self.assertEqual(new_disabled.blocked_budget_modules, ())
        self.assertEqual(new_disabled.runnable_module_ids, full_order)

        res_disabled = decide_resume(
            cp,
            mode='resume',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=digest,
            current_order=full_order,
            live_pending_records=(),
            current_budget=BudgetSnapshot.disabled(),
        )
        self.assertEqual(res_disabled.blocked_budget_modules, ())
        self.assertEqual(res_disabled.runnable_module_ids, ('training', 'weekly', 'extra_coffee', 'extra_vine', 'extra_idle', 'extra_street', 'extra_bounty'))

        # 4. 已启用且已核实余额：仅放行有余额的资源类型（精力有余额 40、空闲行程为 0 时，历练与周本可跑，咖啡/红藤/速清/狼人跳过）
        verified_budget = BudgetSnapshot(
            enabled=True,
            confirmed=True,
            energy_used=20,
            energy_remaining=40,
            idle_trip_used=40,
            idle_trip_remaining=0,
            source='shared_budget_374',
        )
        res_verified = decide_resume(
            cp,
            mode='resume',
            current_cycle_key='2026-12-26',
            current_account_digest='acct_hash_a1',
            current_config_digest=digest,
            current_order=full_order,
            live_pending_records=(),
            current_budget=verified_budget,
        )
        self.assertEqual(res_verified.blocked_budget_modules, ())
        self.assertEqual(res_verified.runnable_module_ids, ('training', 'weekly', 'extra_bounty'))
        by_id = {s.module_id: s for s in res_verified.steps}
        self.assertEqual(by_id['weekly'].budget_remaining, 40)
        self.assertEqual(by_id['extra_street'].action, 'skip_budget_exhausted')


if __name__ == '__main__':
    unittest.main()
