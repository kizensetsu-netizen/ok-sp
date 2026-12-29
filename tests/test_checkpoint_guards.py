"""#438 只用临时账本与合成断点，核对真实待核范围及保存内容。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from src.daily_flow import daily_resume as resume
from src.daily_flow.contracts import ActionPlan, ModuleResult, ModuleStatus
from src.daily_flow.journal import ActionJournal, list_pending_records
from src.daily_flow.report import DailyReport
from src.daily_resume_dialog import inspect_resume


class CheckpointGuardTests(unittest.TestCase):
    order = ('estate', 'mail', 'training', 'extra_coffee', 'extra_vine', 'extra_hotel')

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = resume.CheckpointStore(root / 'daily-resume.json')
        self.journal = ActionJournal(root / 'daily-pending.json', root / 'estate-pending.txt')
        self.keys = dict(cycle_key='today', account_digest='acct_hash', config_digest='cfg_hash')
        self.args = {'current_' + key: value for key, value in self.keys.items()}
        self.args['current_order'] = self.order
        self.report = DailyReport.create()
        self.cp = resume.from_daily_report(self.report, self.order, **self.keys)

    def plan(self, mode, **kwargs):
        return resume.decide_resume(
            self.cp, mode=mode, **self.args, current_budget=resume.BudgetSnapshot.disabled(), **kwargs)

    def check_global(self, **kwargs):
        preview = resume.preview_resume(self.cp, **self.args, **kwargs)
        self.assertFalse(preview.can_resume)
        for mode in ('resume', 'new_round'):
            plan = self.plan(mode, **kwargs)
            self.assertFalse(plan.allowed, mode)
            self.assertFalse(plan.runnable_module_ids, mode)
            self.assertEqual(plan.blocked_pending_modules, self.order, mode)
        return preview

    def test_legacy_record_blocks_all_without_changing_ownership_or_files(self):
        self.store.save(self.cp)
        legacy = self.journal.legacy_path
        raw = '2026-12-26 10:00:00 可获得奖励'.encode('utf8')
        legacy.write_bytes(raw)
        preview = self.check_global(journal=self.journal)
        self.assertEqual([item.module_id for item in preview.pending], ['estate'])
        model = inspect_resume(self.store, journal=self.journal, **self.args,
                               current_budget=resume.BudgetSnapshot.disabled())
        self.assertEqual(model.pending_titles, ('城市地产',))
        self.assertFalse(model.can_execute_spending)
        self.assertFalse(model.runnable_titles)
        self.assertEqual(legacy.read_bytes(), raw)

    def test_bad_scoped_record_blocks_all_without_migration(self):
        bad = self.journal.for_module('mail').path
        bad.write_bytes(b'{not-json')
        record, = list_pending_records(self.journal)
        self.assertFalse(record.archivable)
        preview = self.check_global(journal=self.journal)
        self.assertEqual([item.module_id for item in preview.pending], ['mail'])
        self.assertEqual(bad.read_bytes(), b'{not-json')

    def test_global_and_unknown_inputs_cannot_be_mistaken_for_no_lock(self):
        for record in ('daily', 'legacy_estate', 'blocker', 'unknown', None,
                       SimpleNamespace(kind='mail', archivable=False)):
            with self.subTest(record=record):
                self.check_global(live_pending_records=[record])

    def test_archive_guard_blocks_free_steps_without_assigning_an_owner(self):
        self.store.save(self.cp)
        guard = self.store.path.with_name('daily-pending-blocked-1.json')
        guard.write_bytes(b'{}')
        preview = self.check_global(journal=self.journal)
        self.assertFalse(preview.pending)
        self.assertEqual(preview.live_pending_files, (guard.name,))
        model = inspect_resume(self.store, journal=self.journal, **self.args)
        self.assertFalse(model.can_resume)
        self.assertFalse(model.runnable_titles)
        self.assertEqual(model.pending_titles, ('全局待核验记录',))
        self.assertEqual(guard.read_bytes(), b'{}')

    def test_normal_scope_is_not_a_global_lock(self):
        journal = self.journal.for_module('training')
        journal.begin(ActionPlan('training', 'training_reward', 'single', 'training_confirm', '到账',
                                 mutating=True))
        raw = journal.path.read_bytes()
        for mode in ('resume', 'new_round'):
            for evidence in (dict(journal=self.journal), dict(live_pending_records=['training'])):
                plan = self.plan(mode, **evidence)
                self.assertTrue(plan.allowed)
                if mode == 'new_round':
                    self.assertEqual(plan.runnable_module_ids, self.order)
                    self.assertFalse(plan.blocked_pending_modules)
                    continue
                self.assertEqual(plan.blocked_pending_modules, ('training', 'extra_hotel'))
                self.assertEqual(plan.runnable_module_ids, ('estate', 'mail', 'extra_coffee', 'extra_vine'))
        self.assertEqual(journal.path.read_bytes(), raw)

    def test_skip_due_to_pending_is_not_an_ordinary_failure(self):
        self.report.modules.append(ModuleResult('mail', ModuleStatus.SKIPPED_PENDING, '邮件'))
        self.cp = resume.from_daily_report(self.report, self.order, **self.keys)
        self.assertEqual(self.cp.items[1].state, 'pending')
        plan = self.plan('resume', live_pending_records=())
        self.assertIn('mail', plan.blocked_pending_modules)
        self.assertNotIn('mail', plan.runnable_module_ids)

    def interrupt_round(self, before_stop):
        from src.daily_flow.actions import ActionGateway
        from src.daily_flow.daily_checkpoint_runtime import RuntimeCheckpointRecorder
        from src.daily_flow.orchestrator import DailyOrchestrator
        from src.daily_flow.window_retry import INTERRUPTIONS, hard_stop
        from tests.test_daily_flow import FakeModule

        self.addCleanup(INTERRUPTIONS.clear)
        task = SimpleNamespace()
        step = FakeModule('mail', '邮件')

        def interrupt(*args, **kwargs):
            before_stop()
            raise hard_stop('按下 F10，停止本次前台操作')

        step.run = interrupt
        report = DailyOrchestrator(task, [step], ActionGateway(task, self.journal),
                                   config={'自动执行授权': True}).run()
        recorder = RuntimeCheckpointRecorder(self.store, self.order, **self.keys)
        self.assertTrue(recorder.try_begin())
        try:
            self.assertTrue(recorder.on_progress(report, activated=True))
        finally:
            recorder.close()
        self.cp = self.store.load()
        self.assertEqual(self.cp.stop_reason, 'f10')

    def test_f10_resume_only_accepts_the_exact_record_from_before_the_round(self):
        estate = self.journal.for_module('estate')
        token = estate.begin_estate('当前可领取')
        self.interrupt_round(lambda: None)
        self.assertIn('extra_hotel', self.plan('resume', journal=self.journal).runnable_module_ids)
        estate.mark_uncertain(token, '同名记录有变化')
        self.assertFalse(self.plan('resume', journal=self.journal).allowed)
        self.assertIn('extra_hotel', self.plan('new_round', journal=self.journal).runnable_module_ids)
        self.assertTrue(estate.has_pending())

    def test_f10_after_writing_a_record_cannot_resume_unrelated_extras(self):
        from tests.test_daily_scopes import MAIL
        mail = self.journal.for_module('mail')
        self.journal.for_module('estate').begin_estate('当前可领取')
        self.interrupt_round(lambda: mail.begin(MAIL))
        self.assertFalse(resume.preview_resume(self.cp, journal=self.journal, **self.args).can_resume)
        self.assertFalse(self.plan('resume', journal=self.journal).runnable_module_ids)
        self.assertTrue(mail.has_pending())

    def test_f10_old_checkpoint_without_snapshot_does_not_assume_old_record(self):
        old = self.cp.to_dict()
        old.pop('initial_digests', None)
        old['stop_reason'] = 'manual_f10'
        self.cp = resume.DailyCheckpoint.from_dict(old)
        self.journal.for_module('estate').begin_estate('当前可领取')
        self.assertFalse(self.plan('resume', journal=self.journal).allowed)
        self.assertTrue(self.plan('new_round', journal=self.journal).allowed)

    def test_snapshot_accepts_only_record_digests(self):
        for value in ('x', [None], ['私' * 64]):
            with self.subTest(value=value), self.assertRaises(resume.CheckpointError):
                resume.DailyCheckpoint.from_dict(dict(self.cp.to_dict(), initial_digests=value))

    def test_ordinary_status_and_stop_code_still_round_trip(self):
        self.report.modules.append(ModuleResult('mail', ModuleStatus.FAILED, '邮件'))
        self.cp = resume.from_daily_report(self.report, self.order, **self.keys, stop_reason='manual_f10')
        self.store.save(self.cp)
        loaded = self.store.load()
        self.assertEqual(loaded.stop_reason, 'manual_f10')
        self.assertEqual(loaded.items[1].state, 'failed')
        self.assertIn('mail', self.plan('resume', live_pending_records=()).runnable_module_ids)

    def test_report_free_text_is_not_persisted(self):
        self.report.modules.append(ModuleResult(
            'mail', ModuleStatus.PARTIAL, '邮件', verified_actions=1,
            note='UID 123456789；OCR 原文：敏感样本；玩家昵称：测试玩家；任意原文'))
        reason = r'账号：示例玩家；C:\Users\Somebody\docs；token=sampleSecret'
        cp = resume.from_daily_report(self.report, self.order, **self.keys, stop_reason=reason,
                                      partial_remaining={'mail': 2})
        self.store.save(cp)
        for text in (str(cp.to_dict()), self.store.path.read_text('utf8')):
            for sensitive in ('123456789', '敏感样本', '测试玩家', '示例玩家', 'Somebody', 'sampleSecret', '任意原文'):
                self.assertNotIn(sensitive, text)
        loaded = self.store.load()
        self.assertEqual(loaded, cp)
        self.assertEqual((loaded.items[1].title, loaded.items[1].verified_actions,
                          loaded.items[1].remaining_units), ('邮件', 1, 2))

    def test_schema_one_descriptions_are_scrubbed_before_resave(self):
        old = self.cp.to_dict()
        old['items'][1].update(title='账号：示例玩家', note='UID 123456789')
        old['stop_reason'] = 'OCR：敏感样本'
        self.store.path.write_text(json.dumps(old), encoding='utf8')
        loaded = self.store.load()
        self.assertEqual(loaded.order, self.order)
        self.assertEqual(loaded.config_digest, 'cfg_hash')
        self.store.save(loaded)
        saved = self.store.path.read_text('utf8')
        for value in ('123456789', '示例玩家', '敏感样本'):
            self.assertNotIn(value, saved)
