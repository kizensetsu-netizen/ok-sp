"""一键日常未确认记录的自动留档与交接。全部使用临时目录。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from src.daily_flow.actions import ActionGateway, WindowLeaseManager
from src.daily_flow.contracts import ActionPlan, ModuleResult, ModuleStatus
from src.daily_flow.journal import ARCHIVE_DIR_NAME, ActionJournal, PendingOperationError, file_for_return
from src.daily_flow.modules import gift
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.window_retry import INTERRUPTIONS, hard_stop
from tests.test_daily_flow import FakeModule
from tests.test_daily_flow_estate import load_task


class ContinueTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(INTERRUPTIONS.clear)
        self.path = Path(tmp.name)
        self.root = ActionJournal(self.path/'daily-pending.json', self.path/'estate-pending.txt')
        self.root.auto_file = True
        self.plan = ActionPlan('gift', 'gift_give', 'gift', 'gift_submit', '今日可赠送 12 → 9', mutating=True)
        self.task, _ = load_task()
        self.task.config.update({'自动执行授权': True, gift.ENABLED: True})
        self.task.executor.interaction = Mock()
        self.task.executor.interaction.foreground_input.return_value.hwnd_window.visible_monitors = []
        self.next = FakeModule('roam', '下一项', 50)
        self.gateway = ActionGateway(self.task, self.root)

    def play(self, first):
        return DailyOrchestrator(self.task, [first, self.next], self.gateway,
                                 lease_manager=WindowLeaseManager()).run()

    def archives(self):
        folder = self.path / ARCHIVE_DIR_NAME
        files = []
        for result in folder.glob('*.result.json'):
            meta = json.loads(result.read_text(encoding='utf-8'))
            if meta['status'] == '已归档，结果未核对':
                files.append(folder / meta['archived_file'])
                self.assertIn('不计入到账', meta['note'])
                self.assertIn('未确认游戏到账', meta['basis'])
        return files

    def test_gift_count_mismatch_returns_and_continues_once(self):
        def submit(run):
            journal = run.gateway.journal
            journal.mark_uncertain(journal.begin(self.plan), '送礼未核验')
            raise RuntimeError('剩余次数变化不符')
        with patch.object(gift.GiftRun, 'run', autospec=True, side_effect=submit) as send,              patch.object(gift.GiftRun, 'wait', side_effect=['gift', gift.HOME]),              patch.object(gift.GiftRun, 'back') as back, patch.object(self.task, 'sleep'):
            report = self.play(gift.GiftModule())
        self.assertEqual((send.call_count, back.call_count, self.next.calls), (1, 1, 1))
        self.assertEqual(report.modules[0].status, ModuleStatus.PARTIAL)
        self.assertEqual(report.verified_count, 0)
        self.assertFalse(report.pending or self.root.scoped_records())
        self.assertEqual(len(self.archives()), 1)

    def test_unclear_paid_claim_releases_next_energy_task_after_safe_return(self):
        from src.daily_flow.reward_budget import SharedBudget, ENERGY_LIMIT, ENABLED
        for kind, action, page, button, returned in (
                ('training', 'training_reward', 'single', 'training_confirm', 'menu'),
                ('weekly_review', 'weekly_reward', '永恒与瞬息', 'weekly_claim_confirm', 'home')):
            with self.subTest(kind=kind):
                first = FakeModule(kind)
                first.halt_on_failure = kind == 'weekly_review'
                first.supports_menu = True
                self.next = FakeModule('weekly_review' if kind == 'training' else 'training', order=50)
                self.next.supports_menu = True
                self.task.config.update({ENABLED: True, ENERGY_LIMIT: 120})
                self.task.shared_budget = SharedBudget.start(self.task.config)
                account = self.task.shared_budget.energy
                self.task.recover_daily = Mock(return_value=returned)
                def submit(task, lease, gateway, **options):
                    journal = gateway.journal
                    token = journal.begin(ActionPlan(kind, action, page, button, '精力', mutating=True))
                    self.assertTrue(account.begin(token, 60, balance=180, authorized=60))
                    journal.mark_uncertain(token, '没看清')
                    if kind == 'training':
                        from src.daily_flow.modules.daily_training import TrainingResult
                        return TrainingResult(kind, ModuleStatus.UNCERTAIN, actions=1,
                                              submitted_receipts=frozenset({1}))
                    return ModuleResult(kind, ModuleStatus.UNCERTAIN, actions=1, note='战斗结束' * 30)
                first.run = submit
                report = self.play(first)
                self.assertEqual((self.next.calls, report.overall_status), (1, 'partial'))
                self.assertEqual(report.unconfirmed_modules, [kind])
                self.assertFalse(report.pending or report.verified_count or self.root.scoped_records())
                self.assertEqual((account.unverified, account.remaining), (60, 60))
                from src.daily_flow.report import report_failure, result_rows
                view = report.to_observation()
                self.assertFalse(view.pending or report_failure(report).pending)
                self.assertIn('结果未确认，已自动留档', view.headline)
                self.assertIn('结果未确认，已自动留档', result_rows(report)[1][1])
        self.assertEqual(len(self.archives()), 2)

    def test_new_sibling_prevents_paid_filing(self):
        first = FakeModule('training')
        def submit(task, lease, gateway, **options):
            scope = gateway.journal
            scope.begin(ActionPlan('training', 'training_reward', 'single', 'training_confirm', '精力', mutating=True))
            self.root.for_module('gift').begin(self.plan)
            return ModuleResult('training', ModuleStatus.UNCERTAIN, returned_home=True)
        first.run = submit
        report = self.play(first)
        self.assertTrue(report.pending)
        self.assertFalse(self.next.calls or self.archives())
        self.assertEqual(set(self.root.scoped_records()), {'training', 'gift'})

    def test_old_record_preserved_without_lock(self):
        old = self.root.for_module('gift')
        old.begin(self.plan)
        data = old.path.read_bytes()
        first = FakeModule('gift', '送礼', 10)
        report = self.play(first)
        self.assertFalse(report.pending)
        self.assertEqual((first.calls, self.next.calls), (1, 1))
        self.assertEqual(self.archives()[0].read_bytes(), data)

    def test_estate_error_recovers_without_retry(self):
        def claim(task, lease, gateway):
            gateway.journal.begin_estate('当前可领取')
            return ModuleResult('estate', ModuleStatus.UNCERTAIN, '城市地产',
                                actions=1, returned_home=True)
        first = FakeModule('estate', '城市地产', 10)
        first.run = Mock(side_effect=claim)
        self.task.recover_daily = Mock(return_value='home')
        report = self.play(first)
        self.assertEqual((first.run.call_count, self.next.calls), (1, 1))
        self.assertFalse(report.pending or self.root.scoped_records())

    def test_hard_stop_prevents_navigation(self):
        def submit(run):
            run.gateway.journal.begin(self.plan)
            raise hard_stop('按下 F10')
        with patch.object(gift.GiftRun, 'run', submit), patch.object(gift.GiftRun, 'back') as back:
            self.play(gift.GiftModule())
        self.assertFalse(back.called or self.next.calls)
        self.assertIn('gift', self.root.scoped_records())
        self.assertFalse(self.archives())  # F10 后既不导航，也不解除原提交保护。

    def test_unknown_page_never_blindly_returns(self):
        def submit(run):
            run.gateway.journal.begin(self.plan)
            raise RuntimeError('剩余次数变化不符')
        self.task.recover_daily = Mock(return_value=None)
        with patch.object(gift.GiftRun, 'run', submit), patch.object(gift.GiftRun, 'wait', return_value=None),              patch.object(gift.GiftRun, 'back') as back:
            self.play(gift.GiftModule())
        self.assertFalse(back.called or self.next.calls)
        self.assertIn('gift', self.root.scoped_records())
        self.assertFalse(self.archives())

    def test_unverified_claim_is_not_repeated_by_same_round_final_claim(self):
        # 先模拟行令提交结果不明、归档后返回；追加玩法结束后，原入口补领不可重发该模块。
        self.task.config.update({'侦探行令': True, '城中漫游/足迹': True})
        first = FakeModule('detective', '侦探行令', 10)
        plan = ActionPlan('detective', 'detective-3', 'pass_tasks', 'pass_tasks_claim',
                          '同一行令领取未确认', mutating=True)
        attempts = []

        def claim(task, lease, gateway, **options):
            attempts.append(plan.target_key)
            journal = gateway.journal
            journal.mark_uncertain(journal.begin(plan), '回执未确认')
            return ModuleResult('detective', ModuleStatus.UNCERTAIN, '侦探行令',
                                actions=1, returned_home=True)

        first.run = Mock(side_effect=claim)
        report = self.play(first)
        self.assertEqual(attempts, [plan.target_key])
        self.assertEqual(report.modules[0].status, ModuleStatus.PARTIAL)
        self.assertFalse(report.pending or self.root.scoped_records())
        self.assertEqual(self.next.calls, 1)
        archived = self.archives()
        self.assertEqual(len(archived), 1)
        original = archived[0].read_bytes()

        def new_journal():
            return ActionJournal(self.root.path, self.root.legacy_path)

        with patch.object(self.task, 'build_modules', return_value=[first, self.next]), patch.dict(
            self.task.claim_again.__func__.__globals__, {'ActionJournal': new_journal}
        ):
            self.task.claim_again(self.task.config, report)
        self.assertEqual(attempts, [plan.target_key])
        self.assertEqual(self.next.calls, 2)  # 无关的足迹仍可按正常补领路径运行。
        self.assertEqual(archived[0].read_bytes(), original)
        self.assertFalse(report.pending)
        self.assertEqual(report.unconfirmed_modules, ['detective'])
        report.finish('completed')
        self.assertTrue(report.reconcile_completion())
        self.assertEqual(report.overall_status, 'partial')

        # 下一轮新画面通过核验时，仍能执行不同的真实目标，不永久封锁该模块。
        new_plan = ActionPlan('detective', 'detective-4', 'pass_track', 'pass_track_claim',
                              '新画面已确认新的可领取目标', mutating=True)

        def new_claim(task, lease, gateway, **options):
            attempts.append(new_plan.target_key)
            token = gateway.journal.begin(new_plan)
            gateway.journal.confirm(token, '替身确认新的回执')
            return ModuleResult('detective', ModuleStatus.COMPLETED, '侦探行令',
                                actions=1, verified_actions=1, returned_home=True)

        first.run = Mock(side_effect=new_claim)
        new_report = self.play(first)
        self.assertEqual(attempts, [plan.target_key, new_plan.target_key])
        self.assertFalse(new_report.unconfirmed_modules)
        self.assertEqual(archived[0].read_bytes(), original)

    def test_restart_each_scope_standalone_and_daily(self):
        from src.daily_flow.stop_outcome import StopReport
        paid = 'training hotel weekly_review coffee vine street gift hotel_perks hotel_refresh'.split()
        for case in (
            'training training_reward single training_confirm', 'hotel hotel_reward result 单倍领取',
            'weekly_review weekly_reward 永恒与瞬息 weekly_claim_confirm', 'coffee coffee_reward result coffee_claim',
            'vine vine_reward result vine_claim', 'street street_reward result street_claim',
            'gift gift_buy gift_shop gift_shop_confirm', 'hotel_perks activate 会员特权 激活',
            'hotel_refresh refresh 催化剂选择 刷新', 'estate income 城市地产 当前可领取',
            'estate_assist assist_claim 城市地产 assist_claim', 'mail mail-1 reward_mail mail_all',
            'reputation reputation-1 reward_reputation rep_claim',
            'achievement achievement-1 reward_achievement achievement_claim',
            'roam roam-1 reward_roam footprint_claim', 'detective detective-1 pass_tasks pass_tasks_claim',
        ):
            kind, action, page, target = case.split()
            for daily in (False, True):
                with self.subTest(kind=kind, daily=daily):
                    scope = self.root.for_module(kind)
                    scope.begin(ActionPlan(kind, action, page, target, '未确认', mutating=True))
                    original = scope.path.read_bytes()
                    if daily:
                        first = FakeModule(kind)
                        report = DailyOrchestrator(self.task, [first], self.gateway,
                                                   lease_manager=WindowLeaseManager()).run()
                        self.assertEqual(first.calls, 1)
                        self.assertFalse(report.pending or report.initial_locks or report.verified_count)
                        notes = ''.join(report.notes)
                        self.assertIn('不计到账', notes)
                        self.assertEqual('按已经扣过算' in notes, kind in paid)
                    else:
                        single = Mock(within=None)
                        with WindowLeaseManager().acquire() as lease:
                            StopReport.note_start(single, self.root, lease)
                            self.root.for_module(kind).assert_clear()
                        single.info_set.assert_called_once()
                    self.assertFalse(scope.path.exists())
                    self.assertIn(original, [file.read_bytes() for file in self.archives()])

    def test_previous_snapshot_replaced_or_blocked_is_never_filed(self):
        scope = self.root.for_module('gift')
        scope.begin(self.plan)
        old = self.root.scoped_records()
        changed = json.loads(scope.path.read_bytes())
        changed['uncertain'] = '新记录'
        scope.path.write_text(json.dumps(changed), encoding='utf8')
        original = scope.path.read_bytes()
        with WindowLeaseManager().acquire() as lease:
            self.assertFalse(self.root.file_previous(lease, old))
            for path in (self.root.path, self.root.legacy_path, self.root.for_module('mail').path,
                         self.path / 'daily-pending-archiving-test.json', self.path / 'daily-pending-blocked-test.json'):
                with self.subTest(path.name):
                    path.write_bytes(b'{')
                    self.assertFalse(self.root.file_previous(lease))
                    self.assertEqual(scope.path.read_bytes(), original)
                    path.unlink()
        self.assertFalse(self.archives())

    def test_shared_budget_and_shop_on_restart(self):
        from src.daily_flow.reward_budget import SharedBudget
        from tests.test_pending_records import vine_record
        shop = self.root.vine_shop()
        raw = json.dumps(vine_record()).encode()
        shop.path.write_bytes(raw)
        self.root.for_module('training').begin(ActionPlan('training', 'training_reward', 'single',
                                                          'training_confirm', '精力', mutating=True))
        self.root.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim',
                                                   '行程', mutating=True))
        budget = SharedBudget({'共享精力上限': 60, '共享空闲行程上限': 40})
        budget.check_records(self.root)
        self.assertTrue(budget.energy.journal_locked and budget.idle_trip.journal_locked)
        report = self.play(FakeModule('training'))
        budget.check_records(self.root)
        self.assertFalse(budget.locked or report.pending or report.verified_count)
        self.assertNotIn('已锁定', ''.join(budget.summary()))
        self.assertEqual(shop.path.read_bytes(), raw)
        self.assertEqual(len(self.archives()), 2)

    def test_extras_only_and_same_round(self):
        from src.daily_flow.stop_outcome import StopReport
        scope = self.root.for_module('training')
        scope.begin(ActionPlan('training', 'training_reward', 'single', 'training_confirm', '未确认', mutating=True))
        with WindowLeaseManager().acquire() as lease:
            StopReport.note_start(Mock(within=self.task), self.root, lease)
        self.assertTrue(scope.path.exists())
        run = DailyOrchestrator(self.task, [], self.gateway, lease_manager=WindowLeaseManager())
        report = run.run()
        self.assertFalse(report.initial_locks or report.pending or scope.path.exists())

    def test_hotel_refresh_keeps_local_lock_until_new_round(self):
        # #352 的付费刷新只约束本局，不能被日常留档解锁，也不阻断无关分项。
        scope = self.root.for_module('hotel_refresh')
        plan = ActionPlan('hotel_refresh', 'refresh', '催化剂选择', '刷新',
                          '招待券 200 → 180，刷新次数 3 → 2，原牌组回执不明', mutating=True)
        token = scope.begin(plan)
        scope.mark_uncertain(token, '未核验牌组与扣费')
        original = scope.path.read_bytes()
        record = self.root.scoped_records()['hotel_refresh']
        self.assertTrue(record.archivable)
        self.assertNotIn('hotel_refresh', self.root.orchestration_locks())
        with WindowLeaseManager().acquire() as lease:
            self.assertFalse(scope.file_unverified(lease))
            self.assertFalse(file_for_return(ActionGateway(self.task, scope), lease))
            reopened = self.root.for_module('hotel_refresh')
            self.assertFalse(reopened.file_unverified(lease, record))
        with self.assertRaises(PendingOperationError):
            self.root.for_module('hotel_refresh').assert_clear()
        first = FakeModule('gift', '送礼', 10)
        report = self.play(first)
        self.assertEqual((first.calls, self.next.calls), (1, 1))
        self.assertFalse(report.pending)
        self.assertEqual(self.archives()[0].read_bytes(), original)
        self.assertFalse(scope.path.exists())

    def test_existing_dedicated_review_takes_precedence(self):
        self.task.config['侦探行令'] = True
        old = self.root.for_module('detective')
        old.begin(ActionPlan('detective', 'detective-3', 'pass_tasks', 'pass_tasks_claim',
                             '旧账号或游戏日未核对', mutating=True))
        original = old.path.read_bytes()
        first = FakeModule('detective', '侦探行令', 10)
        first.check_pending = Mock(return_value=False)
        report = self.play(first)
        first.check_pending.assert_called_once()
        self.assertEqual((first.calls, self.next.calls), (1, 1))
        self.assertFalse(report.pending or report.initial_locks)
        self.assertEqual(self.archives()[0].read_bytes(), original)

    def test_stop_during_archive_keeps_original(self):
        scope = self.root.for_module('gift')
        scope.begin(self.plan)
        original = scope.path.read_bytes()

        def interrupt(stage):
            if stage == 'guard_written':
                hard_stop('按下 F10')

        with WindowLeaseManager().acquire() as lease, patch('src.daily_flow.journal._crash_point', side_effect=interrupt):
            self.assertFalse(scope.file_unverified(lease))
        self.assertEqual(scope.path.read_bytes(), original)
        self.assertFalse(self.archives())

    def test_independent_old_mode_and_unknown_global_keep_original(self):
        self.root.auto_file = False
        old = self.root.for_module('gift')
        old.begin(self.plan)
        original = old.path.read_bytes()
        first = FakeModule('gift', '送礼', 10)
        report = self.play(first)
        self.assertTrue(report.pending)
        self.assertEqual(first.calls, 0)
        self.assertEqual(old.path.read_bytes(), original)
        self.assertFalse(self.archives())

        self.root.auto_file = True
        self.root.path.write_bytes(b'invalid global pending')
        with WindowLeaseManager().acquire() as lease:
            self.assertFalse(self.root.for_module('gift').file_unverified(lease, self.root.scoped_records()['gift']))
        self.assertEqual(old.path.read_bytes(), original)
        self.assertEqual(self.root.path.read_bytes(), b'invalid global pending')
        self.assertFalse(self.archives())
